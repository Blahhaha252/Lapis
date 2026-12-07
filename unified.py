"""Strict, explicitly labelled single-stream media to standalone HLS tracks."""
import argparse, collections, fcntl, json, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path
from fractions import Fraction
from contextlib import contextmanager, ExitStack
import langcodes, yaml
from PIL import Image, ImageOps, UnidentifiedImageError

HEIGHTS=(2160,1440,1080,720,480,360,240,144)
CRF={2160:23,1440:23,1080:25,720:25}
RATE={480:(1000000,1250000,2000000),360:(600000,750000,1200000),
      240:(300000,375000,600000),144:(150000,190000,300000)}
RATINGS={"TV-Y":0,"G":1,"TV-Y7":2,"TV-Y7-FV":3,"TV-G":4,"PG":5,
         "TV-PG":6,"PG-13":7,"TV-14":8,"R":9,"TV-MA":10,"NC-17":11}
SUBS={"subrip","ass","ssa","webvtt","mov_text","text"}
LOSSLESS={"flac","alac","wavpack","tta","ape","truehd","mlp"}
ID=re.compile(r"tt[0-9]+$")
def command(cmd):
    subprocess.run([str(c) for c in cmd],check=True)
def probe(path):
    p=subprocess.run(["ffprobe","-v","error","-show_streams","-show_format",
       "-of","json",str(path)],check=True,capture_output=True,text=True)
    return json.loads(p.stdout)
HDR_TRANSFERS={"smpte2084","arib-std-b67"}
SDR_COLOR_ARGS=["-color_primaries","bt709","-color_trc","bt709",
                "-colorspace","bt709","-color_range","tv"]
HDR_SIDE_DATA=("mastering display","content light","hdr10+","dynamic hdr","dovi","dolby vision")
def hdr_metadata(info):
    return any(any(marker in str(item.get("side_data_type","")).lower()
                   for marker in HDR_SIDE_DATA)
               for item in info.get("side_data_list",[]))
def video_color_info(stream):
    return {k:stream[k] for k in ("color_transfer","color_primaries","color_space","color_range")
            if stream.get(k) not in (None,"unknown","unspecified")}
def video_filter(t,w,h):
    transfer=t.get("color_transfer")
    if transfer not in HDR_TRANSFERS:
        return f"scale={w}:{h}",(SDR_COLOR_ARGS.copy() if t.get("_sdr_intermediate") else [])
    # Explicitly establish the decoded HDR color interpretation before linearization.
    primaries=t.get("color_primaries","bt2020")
    matrix=t.get("color_space","bt2020nc")
    range_name="full" if t.get("color_range")=="pc" else "limited"
    filters=[
        f"setparams=color_primaries={primaries}:color_trc={transfer}:colorspace={matrix}:range={range_name}",
        "zscale=t=linear:npl=100","format=gbrpf32le","zscale=p=bt709",
        "tonemap=tonemap=hable:desat=2",
        f"zscale=w={w}:h={h}:t=bt709:m=bt709:r=limited:d=error_diffusion",
        "format=yuv420p"]
    filters.extend("sidedata=mode=delete:type="+kind for kind in
                   ("MASTERING_DISPLAY_METADATA","CONTENT_LIGHT_LEVEL","DYNAMIC_HDR_PLUS",
                    "DOVI_RPU_BUFFER","DOVI_METADATA"))
    return ",".join(filters),["-color_primaries","bt709","-color_trc","bt709",
                              "-colorspace","bt709","-color_range","tv"]

def write_json(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=".lapis-",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(data,f,ensure_ascii=False,indent=2);f.write("\n")
            f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
def read_json(path,default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default
@contextmanager
def file_lock(path):
    """Lock a stable sidecar inode, never the atomically replaced JSON itself."""
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle,fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle,fcntl.LOCK_UN)

@contextmanager
def imdb_locks(root,ids):
    """All jobs acquire unique IMDb locks in the same order to avoid deadlocks."""
    with ExitStack() as stack:
        for imdb in sorted(set(ids)):
            if not isinstance(imdb,str) or not ID.fullmatch(imdb):
                raise ValueError("Invalid IMDb lock ID: "+str(imdb))
            stack.enter_context(file_lock(root/".lapis-locks"/(imdb+".lock")))
        yield

def existing_series(root,imdb):
    # Atomic JSON publication makes this optimistic read safe. Recheck under locks.
    data=read_json(root/imdb/"episode.json",{})
    series=data.get("series_imdb")
    if series is not None and (not isinstance(series,str) or not ID.fullmatch(series)):
        raise ValueError("Invalid existing series IMDb for "+imdb)
    return series

@contextmanager
def content_locks(root,imdb,series=None):
    """Serialize a title and its series, including repairs identified by episode ID."""
    while True:
        previous=existing_series(root,imdb)
        ids={imdb}
        if series:ids.add(series)
        if previous:ids.add(previous)
        with imdb_locks(root,ids):
            # A concurrent publisher might have assigned the episode while we waited.
            current=existing_series(root,imdb)
            if current and current not in ids:
                continue
            yield
            return

def global_lock(root):
    # Reuse the old stable sidecar, now held only for global catalog transactions.
    return file_lock(root/".lapis.lock")

def lang(value):
    if not value:raise ValueError("Each input requires explicit -vl, -al or -sl")
    if langcodes.tag_is_valid(value):return langcodes.standardize_tag(value)
    try:tag=str(langcodes.find(value))
    except (LookupError,ValueError) as e:raise ValueError("Invalid language: "+value) from e
    if not langcodes.tag_is_valid(tag):raise ValueError("Invalid language: "+value)
    return tag
def folder(tag):
    name=langcodes.Language.get(tag).display_name("en").lower()
    name=re.sub("[^a-z0-9]+","-",name).strip("-")
    return name or tag.lower().replace("-","_")
class Input(argparse.Action):
    def __call__(self,p,ns,value,option_string=None):
        tracks=getattr(ns,"tracks",None) or []
        kind={"-v":"video","-a":"audio","-s":"subtitle"}[option_string]
        tracks.append(dict(kind=kind,path=value,language=None));ns.tracks=tracks
class Label(argparse.Action):
    def __call__(self,p,ns,value,option_string=None):
        kind={"-vl":"video","-al":"audio","-sl":"subtitle"}[option_string]
        tracks=getattr(ns,"tracks",None) or []
        selected=next((t for t in reversed(tracks) if t["kind"]==kind),None)
        if not selected or selected["language"] is not None:
            p.error(option_string+" needs an unlabelled "+kind+" input")
        selected["language"]=value
def get_parser():
    p=argparse.ArgumentParser(description=__doc__)
    for flag,kind in [("-v","video"),("-a","audio"),("-s","subtitle")]:
        p.add_argument(flag,action=Input,metavar="FILE")
    for flag in ("-vl","-al","-sl"):p.add_argument(flag,action=Label,metavar="LANG")
    p.add_argument("--content-type",choices=("movie","show","anime"))
    p.add_argument("--imdb",required=True)
    p.add_argument("--show-imdb");p.add_argument("--anime-imdb")
    p.add_argument("--movie-name");p.add_argument("--show-name");p.add_argument("--episode-name")
    p.add_argument("--season",type=int);p.add_argument("--episode",type=int)
    p.add_argument("--rating");p.add_argument("--year",type=int)
    p.add_argument("--cover-art",metavar="IMAGE",help="Title-wide cover: optimized PNG, maximum 1080px tall")
    group=p.add_mutually_exclusive_group()
    group.add_argument("--add",action="store_true")
    group.add_argument("--replace",action="store_true")
    p.add_argument("--output");p.add_argument("--config",default="config.yml")
    p.add_argument("--dry-run",action="store_true")
    p.add_argument("--delete-track", "--delete", metavar="TRACK_ID", help="Delete one track from HLS and master.mkv")
    p.add_argument("--replace-track", nargs=2, metavar=("TRACK_ID","FILE"), help="Replace exactly one track, preserving its ID and language")
    p.add_argument("--rename",nargs=2,metavar=("TRACK_ID","LANG"),help="Rename an existing track language without re-encoding (requires mkvpropedit)")
    p.add_argument("--check",action="store_true",help="Repair missing or incompatible HLS renditions and refresh the master manifest")
    p.add_argument("--video",action="store_true",help="With --check: video only")
    p.add_argument("--audio",action="store_true",help="With --check: audio only")
    p.add_argument("--subtitles",action="store_true",help="With --check: subtitles only")
    p.set_defaults(tracks=[])
    return p
def prepare(a):
    if not a.content_type or not a.rating:
        raise ValueError("Publishing requires --content-type and --rating")
    if not ID.fullmatch(a.imdb):raise ValueError("Invalid IMDb ID")
    if a.rating.upper() not in RATINGS and a.rating.upper()!="NR":
        raise ValueError("Unsupported content rating")
    if a.content_type=="movie":
        if any((a.show_imdb,a.anime_imdb,a.season,a.episode)):
            raise ValueError("Movie cannot have series or episode flags")
        series=None
    else:
        series=a.show_imdb if a.content_type=="show" else a.anime_imdb
        if not series or not ID.fullmatch(series) or series==a.imdb:
            raise ValueError("Series and episode require distinct IMDb IDs")
        if a.content_type=="show" and a.anime_imdb or a.content_type=="anime" and a.show_imdb:
            raise ValueError("Use only the matching series IMDb flag")
        if not a.season or not a.episode or a.season<1 or a.episode<1:
            raise ValueError("Positive --season and --episode required")
    if a.cover_art:
        artwork=Path(a.cover_art).resolve()
        if not artwork.is_file():raise ValueError("Cover image does not exist: "+str(artwork))
        try:
            with Image.open(artwork) as image:
                image.verify()
        except (OSError,ValueError,UnidentifiedImageError) as error:
            raise ValueError("Invalid cover art image: "+str(artwork)) from error
        a.cover_art=str(artwork)
    if not a.tracks and not (a.add and a.cover_art):
        raise ValueError("At least one input is required (or --add --cover-art for an existing title)")
    for t in a.tracks:
        t["language"]=lang(t["language"])
        path=Path(t["path"]).resolve()
        if not path.is_file():raise ValueError("Missing input: "+str(path))
        t["path"]=str(path)
        info=probe(path);streams=info.get("streams",[])
        if len(streams)!=1 or streams[0].get("codec_type")!=t["kind"]:
            raise ValueError(str(path)+" must contain exactly ONE "+t["kind"]+" stream")
        s=streams[0];t["codec"]=s.get("codec_name","")
        t["width"]=s.get("width");t["height"]=s.get("height")
        if t["kind"]=="video":t.update(video_color_info(s))
        t["channels"]=s.get("channels")
        t["sample_rate"]=s.get("sample_rate")
        t["fps"]=s.get("avg_frame_rate") or s.get("r_frame_rate") or "25/1"
        t["duration"]=s.get("duration") or info.get("format",{}).get("duration")
        if t["kind"]=="subtitle" and t["codec"] not in SUBS:
            raise ValueError("Subtitle cannot be converted to WebVTT: "+t["codec"])
    return series
def named_tracks(old,new,replace):
    retained=list(old);fresh=[]
    for t in new:
        if replace:
            retained=[x for x in retained if not(x["kind"]==t["kind"] and x["language"]==t["language"])]
        used={x["id"] for x in old+fresh}
        base=folder(t["language"]);num=1
        while base+"-%02d"%num in used:num+=1
        t["id"]=base+"-%02d"%num
        t["prefix"]=base+"/"+t["kind"]+"/"+t["id"]
        fresh.append(t)
    return retained+fresh,retained
# Allow near-standard and non-16:9 sources to retain their named tier.
# Either source dimension can qualify against its 16:9 reference, with tolerance.
RENDITION_TOLERANCE_PX = 200

def eligible_rendition(width, height, target_height):
    target_width = round(target_height * 16 / 9)
    return (width >= target_width - RENDITION_TOLERANCE_PX or
            height >= target_height - RENDITION_TOLERANCE_PX)

def source_map(t):
    return "0:"+str(t.get("source_stream",0))

def rendition_dimensions(width,height,tier):
    """Fit inside both the source size and standard 16:9 tier box; never upscale."""
    target_width=round(tier*16/9)
    factor=min(1,target_width/width,tier/height)
    # yuv420p requires even dimensions; always round down to avoid upscaling.
    out_width=max(2,int(width*factor)//2*2)
    out_height=max(2,int(height*factor)//2*2)
    return out_width,out_height

@contextmanager
def sdr_source(t,stage):
    """Create one private, lossless SDR intermediate per HDR source stream."""
    if t.get("color_transfer") not in HDR_TRANSFERS:
        yield t
        return
    width,height=t["width"],t["height"]
    # Match the full source dimensions, rounded to even for 4:2:0.
    w,h=max(2,width//2*2),max(2,height//2*2)
    # Never put the intermediate inside the publishable staging tree.
    with tempfile.TemporaryDirectory(prefix=".lapis-sdr-",dir=stage.parent) as work:
        path=Path(work)/"sdr.mkv"
        filters,color_args=video_filter(t,w,h)
        print("Tone mapping HDR to SDR once for",t.get("id",t["path"]),flush=True)
        command(["ffmpeg","-nostdin","-v","error","-y","-i",t["path"],
                 "-map",source_map(t),"-an","-sn","-dn","-map_metadata","-1",
                 "-map_chapters","-1","-vf",filters,"-fps_mode","passthrough",
                 "-c:v","libx264","-preset","ultrafast","-crf","0",
                 "-pix_fmt","yuv420p"]+color_args+[str(path)])
        # Do not mutate the original source or its master stream mapping.
        prepared=dict(t,path=str(path),source_stream=0,
                      color_transfer="bt709",color_primaries="bt709",
                      color_space="bt709",color_range="tv",_sdr_intermediate=True)
        print("SDR intermediate ready; encoding HLS renditions",flush=True)
        yield prepared

def renditions(t,stage,only_heights=None):
    # A repair or non-progressive encode shares the intermediate for all tiers.
    with sdr_source(t,stage) as prepared:
        return encode_renditions(prepared,stage,only_heights)

def encode_renditions(t,stage,only_heights=None):
    width,height=t["width"],t["height"]
    if not width or not height:raise ValueError("Video dimensions unknown")
    try:fps=Fraction(t["fps"])
    except (ZeroDivisionError,ValueError):fps=Fraction(25,1)
    if fps<=0:fps=Fraction(25,1)
    result=[]
    for h in reversed(HEIGHTS):
        if not eligible_rendition(width,height,h):continue
        if only_heights is not None and h not in only_heights:continue
        w,out_h=rendition_dimensions(width,height,h)
        limited=min(fps,Fraction(25 if h<=240 else 30 if h<=1080 else 60))
        dest=stage/t["prefix"]/(str(h)+"p");dest.mkdir(parents=True,exist_ok=True)
        filters,color_args=video_filter(t,w,out_h)
        cmd=["ffmpeg","-nostdin","-v","error","-y","-i",t["path"],"-map",source_map(t),
            "-an","-sn","-dn","-c:v","libx264","-preset","medium","-pix_fmt","yuv420p",
            "-vf",filters,"-r",str(limited)]+color_args
        if h in CRF:cmd+=["-crf",str(CRF[h])]
        else:
            b,m,buf=RATE[h];cmd+=["-b:v",str(b),"-maxrate",str(m),"-bufsize",str(buf)]
        gop=max(1,round(limited*10))
        cmd+=["-g",str(gop),"-keyint_min",str(gop),"-sc_threshold","0",
              "-force_key_frames","expr:gte(t,n_forced*10)","-muxpreload","0","-muxdelay","0",
              "-f","hls","-hls_time","10",
              "-hls_playlist_type","vod","-hls_flags","independent_segments",
              "-hls_segment_type","mpegts","-hls_segment_filename",str(dest/"segment-%05d.ts"),
              str(dest/"playlist.m3u8")]
        command(cmd)
        result.append(dict(height=h,width=w,encoded_height=out_h,
                           playlist=(dest/"playlist.m3u8").relative_to(stage).as_posix()))
    if not result:raise ValueError("Input video is smaller than 144p")
    return sorted(result,key=lambda r:r['height'],reverse=True)
def audio(t,stage):
    # Playback audio uses AAC in fragmented MP4 to avoid audio-only MPEG-TS
    # playback dropouts. remux() independently preserves original tracks.
    dest=stage/t["prefix"];dest.mkdir(parents=True,exist_ok=True)
    bitrate="384k" if (t.get("channels") or 0)>2 else "256k"
    c=["ffmpeg","-nostdin","-v","error","-y","-i",t["path"],"-map",source_map(t),
       "-vn","-sn","-dn","-c:a","aac","-b:a",bitrate]
    if t.get("channels")==6:
        # Standard AAC 5.1 configuration avoids PCE-only side-channel layouts.
        c+=["-af","aformat=channel_layouts=5.1"]
    c+=["-f","hls","-hls_time","10","-hls_playlist_type","vod",
       "-hls_segment_type","fmp4","-hls_fmp4_init_filename","init.mp4",
       "-hls_segment_filename",str(dest/"segment-%05d.m4s"),
       str(dest/"playlist.m3u8")]
    command(c)
    relative=(dest/"playlist.m3u8").relative_to(stage).as_posix()
    info=playback_audio_info(stage,relative)
    if not compatible_audio(info):
        raise ValueError("Encoded audio has incompatible or unknown layout: "+t["id"])
    t["channels"]=info["channels"]
    return relative
def subtitles(t,stage,video_duration=None):
    dest=stage/"subtitles";dest.mkdir(parents=True,exist_ok=True)
    vtt=dest/(t["id"]+".vtt")
    command(["ffmpeg","-nostdin","-v","error","-y","-i",t["path"],
             "-map",source_map(t),"-f","webvtt",str(vtt)])
    duration=max(1,float(video_duration or t["duration"] or 1));pl=dest/(t["id"]+".m3u8")
    pl.write_text("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:%d\n"
                  "#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-PLAYLIST-TYPE:VOD\n"
                  "#EXTINF:%.3f,\n%s\n#EXT-X-ENDLIST\n"%(int(duration+1),duration,vtt.name))
    return pl.relative_to(stage).as_posix()
def remux(master,retained,new,alltracks):
    if retained and not master.exists():raise ValueError("Existing master.mkv missing")
    old_streams=probe(master).get("streams",[]) if retained else []
    for t in retained:
        if "download_stream" not in t or t["download_stream"]>=len(old_streams):
            raise ValueError("Invalid old download mapping")
    temp=master.with_name(".lapis-master.tmp.mkv")
    try:
        cmd=["ffmpeg","-nostdin","-v","error","-y"]
        if retained:cmd+=["-i",str(master)]
        for t in new:cmd+=["-i",t["path"]]
        for t in retained:cmd+=["-map","0:"+str(t["download_stream"])]
        for i in range(len(new)):cmd+=["-map",str(i+bool(retained))+":0"]
        cmd+=["-map_metadata","-1","-c","copy"]
        for i,t in enumerate(alltracks):
            # BCP47 track tags are kept in tracks.json; Matroska supports tag metadata.
            cmd+=["-metadata:s:"+str(i),"language="+t["language"]]
        cmd.append(str(temp));command(cmd)
        for i,t in enumerate(alltracks):t["download_stream"]=i
        os.replace(temp,master)
    finally:
        if temp.exists():temp.unlink()
def manifest_text(tracks):
    """Publish every audio/video/subtitle stream through one master."""
    videos=[t for t in tracks if t["kind"]=="video"]
    audios=[t for t in tracks if t["kind"]=="audio"]
    subtitles_tracks=[t for t in tracks if t["kind"]=="subtitle"]
    lines=["#EXTM3U","#EXT-X-VERSION:7"]
    for i,t in enumerate(audios):
        # HLS requires CHANNELS when renditions in a group have different
        # channel counts. Advertise it whenever the source count is known.
        attrs=['TYPE=AUDIO','GROUP-ID="audio"',
               'NAME="%s"'%t["id"],'LANGUAGE="%s"'%t["language"],
               'DEFAULT=%s'%("YES" if i==0 else "NO"),'AUTOSELECT=YES']
        if t.get("channels") is not None:
            attrs.append('CHANNELS="%d"'%int(t["channels"]))
        attrs.append('URI="%s"'%t["playlist"])
        lines.append("#EXT-X-MEDIA:"+",".join(attrs))
    for t in subtitles_tracks:
        lines.append('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subtitles",NAME="%s",LANGUAGE="%s",DEFAULT=NO,AUTOSELECT=YES,URI="%s"'%
                     (t["id"],t["language"],t["playlist"]))
    # Group independently selectable video sources by quality, not as ABR substitutes.
    grouped={}
    for t in videos:
        for r in t["renditions"]:
            grouped.setdefault(r["height"],[]).append((t,r))
    for height,items in sorted(grouped.items(),reverse=True):
        group_id="video-%dp"%height
        for i,(t,r) in enumerate(items):
            lines.append('#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="%s",NAME="%s",LANGUAGE="%s",DEFAULT=%s,AUTOSELECT=YES,URI="%s"'%
                         (group_id,t["id"],t["language"],"YES" if i==0 else "NO",r["playlist"]))
    for t in videos:
        for r in t["renditions"]:
            h=r["height"]
            attrs=["BANDWIDTH="+str({2160:14000000,1440:8000000,1080:5000000,720:3000000,
                      480:1400000,360:900000,240:500000,144:300000}[h]),
                   "RESOLUTION=%dx%d"%(r["width"],r.get("encoded_height",h)),
                   'VIDEO="video-%dp"'%h]
            if audios:attrs.append('AUDIO="audio"')
            if subtitles_tracks:attrs.append('SUBTITLES="subtitles"')
            lines+=["#EXT-X-STREAM-INF:"+",".join(attrs),r["playlist"]]
    return "\n".join(lines)+"\n"

def manifest(root,tracks):
    path=root/"master.m3u8"
    fd,tmp=tempfile.mkstemp(prefix=".lapis-manifest-",dir=root)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            f.write(manifest_text(tracks));f.flush();os.fsync(f.fileno())
        os.chmod(tmp,0o644)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def cover_destination(root,a,series):
    """A single title cover, never an episode-specific cover."""
    if series:
        return root/(a.content_type+"_metadata")/(series+"-cover_art.png")
    return root/a.imdb/"cover_art.png"

def prepare_cover(source,destination):
    """Convert to fully optimized PNG, preserving aspect ratio and transparency."""
    destination.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix=".lapis-cover-",suffix=".png",dir=destination.parent)
    os.close(fd)
    try:
        with Image.open(source) as opened:
            image=ImageOps.exif_transpose(opened)
            image.load()
            if image.height>1080:
                width=max(1,round(image.width*1080/image.height))
                image=image.resize((width,1080),Image.Resampling.LANCZOS)
            if image.mode not in ("RGB","RGBA","L","LA","P"):
                image=image.convert("RGBA" if "A" in image.getbands() else "RGB")
            image.save(temp,format="PNG",compress_level=9,optimize=True)
        return Path(temp)
    except Exception:
        Path(temp).unlink(missing_ok=True)
        raise

def catalogs(root,a,series):
    base=root/a.imdb
    entry={"type":a.content_type,"imdb":a.imdb,
           "name":a.movie_name if not series else a.episode_name,
           "rating":a.rating.upper(),"master":"hls/master.m3u8","download":"master.mkv"}
    if a.year:entry["year"]=a.year
    if not series and cover_destination(root,a,series).is_file():
        entry["cover_art"]="cover_art.png"
    if series:entry.update(series_imdb=series,season=a.season,episode=a.episode)
    metadata=base/("episode.json" if series else "movie.json")
    write_json(metadata,entry)
    if series:
        path=root/(a.content_type+"_metadata")/(series+".json")
        data=read_json(path,{"type":a.content_type,"imdb":series,
                              "name":a.show_name,"seasons":{}})
        if data["type"]!=a.content_type:raise ValueError("Series type collision")
        if a.show_name:data["name"]=a.show_name
        if cover_destination(root,a,series).is_file():
            data["cover_art"]=series+"-cover_art.png"
        entries=data.setdefault("seasons",{}).setdefault(str(a.season),{"episodes":{}})["episodes"]
        for number,other in entries.items():
            if number!=str(a.episode) and other.get("imdb")==a.imdb:
                raise ValueError("Episode IMDb assigned twice in this season")
        entries[str(a.episode)]={"imdb":a.imdb,"name":a.episode_name,
          "rating":a.rating.upper(),"master":a.imdb+"/hls/master.m3u8",
          "download":a.imdb+"/master.mkv"}
        values=[e["rating"] for s in data["seasons"].values()
                for e in s.get("episodes",{}).values()]
        data["rating"]=max(values,key=lambda x:RATINGS.get(x,-1))
        write_json(path,data)
        content_id=series;rating=data["rating"]
    else:
        path=metadata;content_id=a.imdb;rating=a.rating.upper()
    globalpath=root/"global.json"
    registry_entry={"imdb":content_id,"type":a.content_type,
        "rating":rating,"metadata":path.relative_to(root).as_posix()}
    cover=cover_destination(root,a,series)
    if cover.is_file():registry_entry["cover_art"]=cover.relative_to(root).as_posix()
    with global_lock(root):
        # Read only after locking: another IMDb may have committed during encoding.
        g=read_json(globalpath,{"version":2,"contents":[]})
        if not isinstance(g.get("contents"),list):
            raise ValueError("Legacy global.json incompatible with v2")
        g["version"]=2
        g["contents"]=[e for e in g["contents"] if e.get("imdb")!=content_id]
        g["contents"].append(registry_entry)
        write_json(globalpath,g)

def move_tree(source,dest):
    # Merge individual track directories without deleting sibling tracks.
    for child in source.iterdir():
        target=dest/child.name
        if child.is_dir():
            target.mkdir(parents=True,exist_ok=True)
            move_tree(child,target)
        else:
            target.parent.mkdir(parents=True,exist_ok=True)
            os.replace(child,target)
def update_cover_only(root,a,series):
    """Change only artwork and cover references for an existing title."""
    base=root/a.imdb
    if (base/".lapis-pending.json").exists():raise ValueError("Run --check to finish progressive publishing first")
    episode_path=base/("episode.json" if series else "movie.json")
    if not episode_path.is_file() or not (base/"hls"/"tracks.json").is_file():
        raise ValueError("Image-only --add requires an existing Lapis title")
    episode=read_json(episode_path,{})
    if episode.get("imdb")!=a.imdb or episode.get("type")!=a.content_type:
        raise ValueError("Existing title does not match requested IMDb/type")
    if series:
        if (episode.get("series_imdb")!=series or
            episode.get("season")!=a.season or episode.get("episode")!=a.episode):
            raise ValueError("Existing episode does not match requested series/season/episode")
        metadata=root/(a.content_type+"_metadata")/(series+".json")
        if not metadata.is_file():
            raise ValueError("Existing series metadata missing")
        title=read_json(metadata,{})
        if title.get("imdb")!=series or title.get("type")!=a.content_type:
            raise ValueError("Existing series metadata does not match")
        content_id=series
    else:
        metadata=episode_path
        title=episode
        content_id=a.imdb
    globalpath=root/"global.json"
    destination=cover_destination(root,a,series)
    staged=prepare_cover(a.cover_art,destination)
    try:
        with global_lock(root):
            registry=read_json(globalpath,{"version":2,"contents":[]})
            entries=registry.get("contents")
            if not isinstance(entries,list):
                raise ValueError("Legacy global.json incompatible with v2")
            matches=[entry for entry in entries if entry.get("imdb")==content_id]
            if len(matches)!=1 or matches[0].get("type")!=a.content_type:
                raise ValueError("Existing global catalog entry missing or inconsistent")
            os.replace(staged,destination)
            title["cover_art"]=series+"-cover_art.png" if series else "cover_art.png"
            matches[0]["cover_art"]=destination.relative_to(root).as_posix()
            write_json(metadata,title)
            write_json(globalpath,registry)
    finally:
        staged.unlink(missing_ok=True)

def output_root(a):
    return (Path(a.output).resolve() if a.output else
            Path(yaml.safe_load(Path(a.config).read_text(encoding="utf-8"))["output"]).resolve())

def playlist_complete(hls, relative):
    """Check the finished playlist and all locally referenced media segments."""
    if not isinstance(relative,str) or not relative.endswith(".m3u8"):
        return False
    base=hls.resolve()
    p=(hls/relative).resolve()
    if not p.is_relative_to(base) or not p.is_file() or not p.stat().st_size:
        return False
    try:
        content=p.read_text(encoding="utf-8")
        if not content.startswith("#EXTM3U") or "#EXT-X-ENDLIST" not in content:
            return False
        refs=[line.strip() for line in content.splitlines() if line.strip() and not line.startswith("#")]
        refs+=re.findall(r'#EXT-X-MAP:URI="([^"]+)"',content)
        if not refs:
            return False
        for name in refs:
            if "://" in name or name.startswith("/") or "?" in name or "#" in name:
                return False
            media=(p.parent/name).resolve()
            if not media.is_relative_to(base) or not media.is_file() or not media.stat().st_size:
                return False
        return True
    except (OSError,UnicodeError):
        return False

def compatible_video(hls,relative):
    # Inspect actual media, not just tracks.json or the advertised resolution.
    if not playlist_complete(hls,relative):
        return False
    try:
        info=next((s for s in probe(hls/relative).get("streams",[])
                   if s.get("codec_type")=="video"),{})
        if (info.get("codec_name")!="h264" or info.get("pix_fmt")!="yuv420p" or
                info.get("color_transfer") in HDR_TRANSFERS or hdr_metadata(info)):
            return False
        # H.264 HDR SEI can be attached to decoded frames rather than the stream.
        p=subprocess.run(["ffprobe","-v","error","-select_streams","v:0",
                          "-read_intervals","%+1","-show_frames",
                          "-show_entries","frame=side_data_list,color_transfer",
                          "-of","json",str(hls/relative)],
                         check=True,capture_output=True,text=True)
        frames=json.loads(p.stdout).get("frames",[])
        return bool(frames) and not any(hdr_metadata(f) or
                    f.get("color_transfer") in HDR_TRANSFERS for f in frames)
    except (OSError,ValueError,subprocess.CalledProcessError):
        return False

def playback_audio_info(hls,relative):
    # Probe the actual playback stream, including its channel configuration.
    return next((s for s in probe(hls/relative).get("streams",[]) if s.get("codec_type")=="audio"),{})

def compatible_audio(info):
    layout=info.get("channel_layout")
    return bool(info.get("channels") and layout and layout!="unknown" and
                (info.get("codec_name")!="aac" or info.get("channels")!=6 or layout=="5.1"))

def check_existing(a):
    """Repair missing or incompatible HLS files and refresh the master manifest."""
    if not ID.fullmatch(a.imdb):
        raise ValueError("Invalid IMDb ID")
    if a.tracks or a.add or a.replace or a.cover_art or a.content_type or a.rating:
        raise ValueError("--check takes --imdb, optional --output/--config, and track selectors")
    wanted={kind for enabled,kind in ((a.video,"video"),(a.audio,"audio"),
                                     (a.subtitles,"subtitle")) if enabled}
    if not wanted:
        wanted={"video","audio","subtitle"}
    root=output_root(a);base=root/a.imdb;hls=base/"hls"
    master=base/"master.mkv";index=hls/"tracks.json"
    pending=base/".lapis-pending.json"
    recovery=read_json(pending,{})
    with content_locks(root,a.imdb,recovery.get("series")):
        recovery=read_json(pending,{})
        if not master.is_file():
            raise ValueError("Missing master.mkv: "+str(master))
        if not index.is_file() and not recovery:
            raise ValueError("Missing tracks.json: cannot infer the original track IDs/languages")
        data=read_json(index,{"version":2,"master":"master.m3u8","tracks":[]})
        if data.get("version")!=2 or not isinstance(data.get("tracks"),list):
            raise ValueError("Unsupported tracks.json format")
        if recovery:
            if wanted!={"video","audio","subtitle"}:
                raise ValueError("Interrupted progressive publish requires an unfiltered --check")
            plan=recovery.get("tracks")
            if not isinstance(plan,list):
                raise ValueError("Missing progressive recovery plan")
            current={t["id"]:t for t in data["tracks"]}
            data["tracks"]=[current.get(t["id"],t) for t in plan]
        tracks=data["tracks"];streams=probe(master).get("streams",[])
        repairs=[]
        metadata_changed=False
        for t in tracks:
            kind=t.get("kind")
            if kind not in wanted:
                continue
            i=t.get("download_stream")
            if not isinstance(i,int) or i<0 or i>=len(streams) or streams[i].get("codec_type")!=kind:
                raise ValueError("Invalid master stream mapping for "+str(t.get("id")))
            source=streams[i]
            if kind=="video":
                width,height=source.get("width"),source.get("height")
                if not width or not height:
                    raise ValueError("Video dimensions missing: "+t["id"])
                expected=[q for q in HEIGHTS if eligible_rendition(width,height,q)]
                existing={r["height"]:r for r in t.get("renditions",[])}
                missing=[q for q in expected if (
                         q not in existing or
                         (existing[q].get("width"),existing[q].get("encoded_height",q)) !=
                         rendition_dimensions(width,height,q) or
                         not compatible_video(hls,existing[q].get("playlist")))]
                if missing:
                    repairs.append((t,source,missing))
                    print("VIDEO",t["id"],"missing or incompatible (including HDR):",", ".join(str(q)+"p" for q in missing))
                else:
                    print("VIDEO",t["id"],"OK")
            elif kind=="audio":
                info={}
                if playlist_complete(hls,t.get("playlist")):
                    try:info=playback_audio_info(hls,t["playlist"])
                    except (OSError,ValueError,subprocess.CalledProcessError):pass
                if not compatible_audio(info):
                    repairs.append((t,source,None));print("AUDIO",t["id"],"missing, incomplete or incompatible layout")
                else:
                    if t.get("channels")!=info["channels"]:
                        t["channels"]=info["channels"];metadata_changed=True
                    print("AUDIO",t["id"],"OK")
            else:
                vtt=hls/"subtitles"/(t["id"]+".vtt")
                valid=playlist_complete(hls,t.get("playlist"))
                valid=valid and vtt.is_file() and vtt.stat().st_size>0 and vtt.read_bytes()[:6]==b"WEBVTT"
                if not valid:
                    repairs.append((t,source,None));print("SUBTITLE",t["id"],"missing or incomplete")
                else:
                    print("SUBTITLE",t["id"],"OK")
        manifest_path=hls/"master.m3u8"
        manifest_changed=bool(recovery) or not manifest_path.is_file() or manifest_path.read_text(encoding="utf-8")!=manifest_text(tracks)
        if a.dry_run:
            print("Dry run:",len(repairs),"track(s) need repair; manifest refresh:",manifest_changed or bool(repairs),"; metadata refresh:",metadata_changed,". Nothing changed.")
            return
        def finish_recovery():
            if recovery:
                catalogs(root,argparse.Namespace(**recovery["catalog"]),recovery.get("series"))
                data.pop("processing",None)
                write_json(index,data)
                pending.unlink(missing_ok=True)
        if not repairs:
            hls.mkdir(exist_ok=True)
            if manifest_changed:manifest(hls,tracks)
            if recovery:finish_recovery()
            elif metadata_changed:write_json(index,data)
            print("No media repairs needed for",a.imdb,"; manifest refreshed:",manifest_changed)
            return
        stage=Path(tempfile.mkdtemp(prefix=".lapis-check-",dir=base))
        try:
            for t,source,missing in repairs:
                source_track=dict(t,path=str(master),source_stream=t["download_stream"])
                if t["kind"]=="video":
                    source_track["width"],source_track["height"]=source["width"],source["height"]
                    source_track["fps"]=source.get("avg_frame_rate") or source.get("r_frame_rate") or "25/1"
                    for key in ("color_transfer","color_primaries","color_space","color_range"):
                        source_track.pop(key,None)
                    source_track.update(video_color_info(source))
                    done=renditions(source_track,stage,set(missing))
                    if not all(compatible_video(stage,r["playlist"]) for r in done):
                        raise ValueError("Regenerated video failed SDR compatibility validation: "+t["id"])
                    current={r["height"]:r for r in t.get("renditions",[])}
                    current.update({r["height"]:r for r in done})
                    t["renditions"]=[current[h] for h in HEIGHTS if h in current]
                elif t["kind"]=="audio":
                    source_track["channels"]=source.get("channels")
                    t["playlist"]=audio(source_track,stage)
                    t["channels"]=source_track["channels"]
                else:
                    source_track["duration"]=source.get("duration") or t.get("duration")
                    duration=max((float(x.get("duration") or 0) for x in tracks
                                  if x.get("kind")=="video"),default=1)
                    t["playlist"]=subtitles(source_track,stage,duration)
            # Only publish after all requested regeneration succeeds.
            hls.mkdir(exist_ok=True)
            move_tree(stage,hls)
            manifest(hls,tracks)
            if recovery:finish_recovery()
            else:write_json(index,data)
            print("Repaired",len(repairs),"track(s) for",a.imdb,"without remuxing master.mkv")
        finally:
            shutil.rmtree(stage,ignore_errors=True)

def rename_existing(a):
    """Relabel one existing track, retaining its encoded media and stream index."""
    if not ID.fullmatch(a.imdb):
        raise ValueError("Invalid IMDb ID")
    if any((a.check,a.tracks,a.add,a.replace,a.cover_art,a.content_type,a.rating,
            a.video,a.audio,a.subtitles,a.show_imdb,a.anime_imdb,a.movie_name,
            a.show_name,a.episode_name,a.season,a.episode,a.year)):
        raise ValueError("--rename takes TRACK_ID LANG, --imdb, optional --output/--config and --dry-run")
    old_id,value=a.rename
    new_language=lang(value)
    root=output_root(a);base=root/a.imdb;hls=base/"hls"
    index=hls/"tracks.json";master=base/"master.mkv"
    with content_locks(root,a.imdb):
        if not index.is_file() or not master.is_file():
            raise ValueError("Existing tracks.json and master.mkv required")
        if (root/a.imdb/".lapis-pending.json").exists():raise ValueError("Run --check to finish progressive publishing first")
        data=read_json(index,{})
        if data.get("version")!=2 or not isinstance(data.get("tracks"),list):
            raise ValueError("Unsupported tracks.json format")
        tracks=data["tracks"]
        matches=[t for t in tracks if t["id"]==old_id]
        if len(matches)!=1:
            raise ValueError("Expected one matching track: "+old_id)
        old=matches[0];kind=old["kind"]
        if kind not in ("video","audio","subtitle"):
            raise ValueError("Unsupported track kind")
        if old["language"]==new_language:
            print("Track already labelled",new_language,":",old_id)
            return
        streams=probe(master).get("streams",[])
        i=old.get("download_stream")
        if not isinstance(i,int) or not 0<=i<len(streams) or streams[i].get("codec_type")!=kind:
            raise ValueError("Invalid master stream mapping")
        # IDs are unique across all kinds, just as in named_tracks().
        used={t["id"] for t in tracks if t is not old}
        name=folder(new_language);n=1
        while name+"-%02d"%n in used:n+=1
        new_id=name+"-%02d"%n
        old_prefix=old["prefix"]
        new_prefix=name+"/"+kind+"/"+new_id
        if old_prefix!=folder(old["language"])+"/"+kind+"/"+old_id:
            raise ValueError("Unexpected existing track prefix")
        if not re.fullmatch(r"[a-z0-9-]+",old_id):
            raise ValueError("Invalid existing track ID")
        updated=dict(old,id=new_id,language=new_language,prefix=new_prefix)
        copies=[]
        if kind=="subtitle":
            if old["playlist"]!="subtitles/"+old_id+".m3u8":
                raise ValueError("Unexpected subtitle playlist path")
            updated["playlist"]="subtitles/"+new_id+".m3u8"
            for suffix in (".vtt",".m3u8"):
                copies.append((hls/"subtitles"/(old_id+suffix),
                               hls/"subtitles"/(new_id+suffix)))
        else:
            def relabel_path(path):
                if not path.startswith(old_prefix+"/"):
                    raise ValueError("Unexpected track playlist path: "+path)
                return new_prefix+path[len(old_prefix):]
            if kind=="video":
                updated["renditions"]=[dict(r,playlist=relabel_path(r["playlist"]))
                                       for r in old["renditions"]]
            else:
                updated["playlist"]=relabel_path(old["playlist"])
            copies.append((hls/old_prefix,hls/new_prefix))
        for source,destination in copies:
            if not source.exists() or source.is_symlink() or destination.exists() or destination.is_symlink():
                raise ValueError("Missing source or occupied destination: "+str(destination))
            if not source.resolve().is_relative_to(hls.resolve()) or not destination.resolve().is_relative_to(hls.resolve()):
                raise ValueError("Track path outside HLS")
        revised=dict(data,tracks=[updated if t is old else t for t in tracks])
        manifest_text(revised["tracks"])  # Validate before changing anything.
        print(kind.upper(),old_id,"->",new_id,"("+old["language"]+" -> "+new_language+")")
        if a.dry_run:
            print("Dry run. Nothing changed.")
            return
        if not shutil.which("mkvpropedit"):
            raise ValueError("Rename requires mkvpropedit (install mkvtoolnix)")
        # Keep original paths available until the new index and manifest are published.
        created=[]
        changed=False
        try:
            for source,destination in copies:
                destination.parent.mkdir(parents=True,exist_ok=True)
                created.append(destination)
                if source.is_dir():
                    shutil.copytree(source,destination,copy_function=os.link)
                elif source.suffix==".m3u8":
                    content=source.read_text(encoding="utf-8")
                    if old_id+".vtt" not in content.splitlines():
                        raise ValueError("Unexpected subtitle segment reference")
                    destination.write_text(content.replace(old_id+".vtt",new_id+".vtt"),encoding="utf-8")
                else:
                    os.link(source,destination)
            # Matroska track selectors are one-based, in file order.
            changed=True
            command(["mkvpropedit",master,"--edit","track:"+str(i+1),
                     "--set","language="+new_language])
            write_json(index,revised)
            manifest(hls,revised["tracks"])
        except Exception:
            # Restore the old metadata before removing newly published paths.
            try:
                if changed:
                    command(["mkvpropedit",master,"--edit","track:"+str(i+1),
                             "--set","language="+old["language"]])
                write_json(index,data)
                manifest(hls,tracks)
            except Exception as rollback_error:
                raise ValueError("Rename rollback failed; both media paths retained: "+str(rollback_error)) from rollback_error
            for destination in reversed(created):
                if destination.is_dir():shutil.rmtree(destination)
                else:destination.unlink(missing_ok=True)
            raise
        for source,destination in copies:
            try:
                if source.is_dir():shutil.rmtree(source)
                else:source.unlink()
            except OSError as error:
                print("Warning: old media path retained:",source,error,file=sys.stderr)
        print("Renamed",old_id,"to",new_id,"without re-encoding or remuxing master.mkv")

def edit_track(a):
    """Delete or replace exactly one track; stage all changes before publication."""
    if not ID.fullmatch(a.imdb):
        raise ValueError("Invalid IMDb ID")
    if any((a.check,a.rename,a.tracks,a.add,a.replace,a.cover_art,a.content_type,
            a.rating,a.video,a.audio,a.subtitles,a.show_imdb,a.anime_imdb,
            a.movie_name,a.show_name,a.episode_name,a.season,a.episode,a.year)):
        raise ValueError("Track editing takes only --imdb, --output/--config and --dry-run")
    if a.delete_track and a.replace_track:
        raise ValueError("Choose deletion or replacement, not both")
    target=a.delete_track or a.replace_track[0]
    root=output_root(a);base=root/a.imdb;hls=base/"hls"
    index=hls/"tracks.json";master=base/"master.mkv"
    with content_locks(root,a.imdb):
        if not index.is_file() or not master.is_file():
            raise ValueError("Existing tracks.json and master.mkv required")
        if (root/a.imdb/".lapis-pending.json").exists():raise ValueError("Run --check to finish progressive publishing first")
        data=read_json(index,{})
        if data.get("version")!=2 or not isinstance(data.get("tracks"),list):
            raise ValueError("Unsupported tracks.json format")
        tracks=data["tracks"]
        matches=[t for t in tracks if t["id"]==target]
        if len(matches)!=1:
            raise ValueError("Expected one matching track: "+target)
        old=matches[0];kind=old["kind"]
        if kind not in ("video","audio","subtitle") or not re.fullmatch(r"[a-z0-9-]+",target):
            raise ValueError("Invalid track kind or ID")
        prefix=folder(old["language"])+"/"+kind+"/"+target
        if old["prefix"]!=prefix:
            raise ValueError("Unexpected existing track prefix")
        streams=probe(master).get("streams",[])
        mapped=set()
        for t in tracks:
            i=t.get("download_stream")
            if not isinstance(i,int) or not 0<=i<len(streams) or i in mapped or streams[i].get("codec_type")!=t["kind"]:
                raise ValueError("Invalid master stream mapping for "+t["id"])
            mapped.add(i)
        if mapped!=set(range(len(streams))):
            raise ValueError("Unindexed master streams; refusing to discard them")
        retained=[dict(t) for t in tracks if t is not old]
        fresh=[]
        if a.replace_track:
            path=Path(a.replace_track[1]).resolve()
            if not path.is_file():raise ValueError("Missing replacement input: "+str(path))
            info=probe(path);inputs=info.get("streams",[])
            if len(inputs)!=1 or inputs[0].get("codec_type")!=kind:
                raise ValueError("Replacement must contain exactly ONE "+kind+" stream")
            src=inputs[0]
            t=dict(kind=kind,language=old["language"],id=target,prefix=prefix,path=str(path),
                   codec=src.get("codec_name",""),width=src.get("width"),height=src.get("height"),
                   channels=src.get("channels"),sample_rate=src.get("sample_rate"),
                   fps=src.get("avg_frame_rate") or src.get("r_frame_rate") or "25/1",
                   duration=src.get("duration") or info.get("format",{}).get("duration"))
            if kind=="video":t.update(video_color_info(src))
            if kind=="subtitle" and t["codec"] not in SUBS:
                raise ValueError("Subtitle cannot be converted to WebVTT: "+t["codec"])
            fresh.append(t)
        if not any(t["kind"]=="video" for t in retained+fresh):
            raise ValueError("Cannot delete the last video track; replace it instead")
        paths=[Path(prefix)] if kind!="subtitle" else [
            Path("subtitles")/(target+".vtt"),Path("subtitles")/(target+".m3u8")]
        for rel in paths:
            p=hls/rel
            if p.is_symlink() or not p.resolve().is_relative_to(hls.resolve()):
                raise ValueError("Unsafe HLS track path: "+str(p))
        print("REPLACE" if fresh else "DELETE",kind,target,"for",a.imdb)
        if a.dry_run:
            print("Dry run. Nothing changed.")
            return
        stage=Path(tempfile.mkdtemp(prefix=".lapis-edit-",dir=base))
        media=stage/"media";media.mkdir()
        backup=stage/"backup";backup.mkdir()
        moved=[];installed=[];committed=False;keep_stage=False
        try:
            if fresh:
                t=fresh[0]
                if kind=="video":t["renditions"]=renditions(t,media)
                elif kind=="audio":t["playlist"]=audio(t,media)
                else:
                    duration=max((float(x.get("duration") or 0) for x in retained
                                  if x["kind"]=="video"),default=1)
                    t["playlist"]=subtitles(t,media,duration)
            # Build new download separately; preserve original stream order for replacement.
            staged_master=stage/"master.mkv"
            cmd=["ffmpeg","-nostdin","-v","error","-y","-i",str(master)]
            if fresh:cmd+=["-i",fresh[0]["path"]]
            by_id={t["id"]:t for t in retained}
            ordered=[]
            for previous in tracks:
                if previous is old:
                    if not fresh:continue
                    t=fresh[0];cmd+=["-map","1:0"]
                else:
                    t=by_id[previous["id"]];cmd+=["-map","0:"+str(t["download_stream"])]
                ordered.append(t)
            cmd+=["-c","copy"]
            for i,t in enumerate(ordered):
                t["download_stream"]=i
                cmd+=["-metadata:s:"+str(i),"language="+t["language"]]
            command(cmd+[str(staged_master)])
            verified=probe(staged_master).get("streams",[])
            if [t.get("codec_type") for t in verified]!=[t["kind"] for t in ordered]:
                raise ValueError("Staged master stream verification failed")
            serial=[{k:v for k,v in t.items() if k!="path"} for t in ordered]
            write_json(stage/"tracks.json",dict(data,tracks=serial))
            manifest(stage,serial)
            # Back up old files using same-filesystem renames; roll back on errors.
            changes=[(master,staged_master),(index,stage/"tracks.json"),
                     (hls/"master.m3u8",stage/"master.m3u8")]
            changes=[(hls/rel,media/rel if fresh else None) for rel in paths]+changes
            for n,(destination,replacement) in enumerate(changes):
                saved=backup/str(n)
                if destination.exists():
                    os.replace(destination,saved);moved.append((destination,saved))
                if replacement is not None:
                    destination.parent.mkdir(parents=True,exist_ok=True)
                    os.replace(replacement,destination);installed.append(destination)
            committed=True
        except BaseException:
            try:
                for p in reversed(installed):
                    if p.is_dir():shutil.rmtree(p)
                    else:p.unlink(missing_ok=True)
                for destination,saved in reversed(moved):
                    os.replace(saved,destination)
            except BaseException as rollback_error:
                keep_stage=True
                raise ValueError("Track edit rollback failed; backups retained at "+str(stage)) from rollback_error
            raise
        finally:
            if not keep_stage:shutil.rmtree(stage,ignore_errors=True)
        if committed:
            print("Replaced" if fresh else "Deleted",target,
                  "and remuxed master.mkv without re-encoding retained tracks")

def publish_progressive(root,a,series,base,hls,stage,tracks,video_duration,staged_cover):
    # Progressive release invokes one tier at a time: keep intermediates alive
    # until the last release, rather than recreating them on every invocation.
    with ExitStack() as intermediates:
        return publish_progressive_cached(root,a,series,base,hls,stage,tracks,
                                          video_duration,staged_cover,intermediates)

def publish_progressive_cached(root,a,series,base,hls,stage,tracks,video_duration,staged_cover,intermediates):
    """Publish complete media incrementally, never advertise unfinished renditions."""
    prepared_videos={}
    def english(t):
        return t["language"].split("-")[0].lower()=="en"

    def prioritize(items):
        return sorted(items,key=lambda t:not english(t))

    videos=prioritize([t for t in tracks if t["kind"]=="video"])
    audios=prioritize([t for t in tracks if t["kind"]=="audio"])
    subs=prioritize([t for t in tracks if t["kind"]=="subtitle"])
    ordered=videos+audios+subs
    ready=set()
    pending=base/".lapis-pending.json"

    def serial(items):
        return [{k:v for k,v in t.items() if k!="path"} for t in items]

    def encode_track(t):
        if t["kind"]=="audio":
            t["playlist"]=audio(t,stage)
        else:
            t["playlist"]=subtitles(t,stage,video_duration)
        if not playlist_complete(stage,t["playlist"]):
            raise ValueError("Incomplete staged playlist: "+t["id"])
        ready.add(t["id"])

    def encode_video(t,height):
        if t["id"] not in prepared_videos:
            prepared_videos[t["id"]]=intermediates.enter_context(sdr_source(t,stage))
        result=encode_renditions(prepared_videos[t["id"]],stage,{height})
        if not all(playlist_complete(stage,r["playlist"]) for r in result):
            raise ValueError("Incomplete staged video: "+t["id"])
        t.setdefault("renditions",[]).extend(result)
        t["renditions"].sort(key=lambda r:r["height"],reverse=True)
        ready.add(t["id"])

    def release(first=False):
        hls.mkdir(exist_ok=True)
        move_tree(stage,hls)
        visible=serial([t for t in ordered if t["id"] in ready])
        write_json(hls/"tracks.json",{"version":2,"master":"master.m3u8",
                    "tracks":visible,"processing":True})
        manifest(hls,visible)
        if first:catalogs(root,a,series)

    # Prefer English; fall back to the first available audio/video.
    if audios:encode_track(audios[0])
    for t in subs:
        if english(t):encode_track(t)
    encode_video(videos[0],144)
    # Keep original stream mappings stable and the download complete.
    remux(base/"master.mkv",[],a.tracks,tracks)
    write_json(pending,{"tracks":serial(ordered),
        "catalog":{k:getattr(a,k) for k in ("imdb","content_type","rating","year",
            "movie_name","episode_name","show_name","season","episode")},
        "series":series})
    if staged_cover:
        destination=cover_destination(root,a,series)
        destination.parent.mkdir(parents=True,exist_ok=True)
        os.replace(staged_cover,destination)
    release(first=True)
    print("Published playable 144p release for",a.imdb,flush=True)

    for t in audios[1:]:
        encode_track(t);release()
    for t in subs:
        if t["id"] not in ready:
            encode_track(t);release()
    for height in reversed(HEIGHTS):
        for t in videos:
            if any(r["height"]==height for r in t.get("renditions",[])):continue
            if not eligible_rendition(t["width"],t["height"],height):continue
            encode_video(t,height);release()
            print("Published",t["id"],str(height)+"p",flush=True)
    write_json(hls/"tracks.json",{"version":2,"master":"master.m3u8",
                "tracks":serial(ordered)})
    pending.unlink(missing_ok=True)
    print("Completed all tracks and renditions for",a.imdb,flush=True)

def publish(a):
    series=prepare(a)
    root=output_root(a)
    if a.dry_run:
        print(json.dumps({"root":str(root),"series":series,"inputs":a.tracks},indent=2))
        return
    root.mkdir(parents=True,exist_ok=True)
    with content_locks(root,a.imdb,series):
        if not a.tracks:
            update_cover_only(root,a,series)
            return
        base=root/a.imdb;hls=base/"hls"
        if (base/".lapis-pending.json").exists():
            raise ValueError("Incomplete progressive publish; run --check before editing")
        old=read_json(hls/"tracks.json",{"tracks":[]})["tracks"]
        if old and not(a.add or a.replace):
            raise ValueError("IMDb exists: choose --add or --replace")
        if not old and (base/"master.mkv").exists():
            raise ValueError("Old structure detected; refusing unsafe migration")
        tracks,retained=named_tracks(old,a.tracks,a.replace)
        if not any(t["kind"]=="video" for t in tracks):
            raise ValueError("At least one video track is required")
        base.mkdir(parents=True,exist_ok=True)
        stage=Path(tempfile.mkdtemp(prefix=".lapis-stage-",dir=base))
        video_duration=max([float(t.get("duration") or 0) for t in a.tracks if t["kind"]=="video"]+[float(t.get("duration") or 0) for t in old if t["kind"]=="video"]+[1])
        try:
            staged_cover=prepare_cover(a.cover_art,stage/"cover_art.png") if a.cover_art else None
            if not old:
                publish_progressive(root,a,series,base,hls,stage,tracks,video_duration,staged_cover)
                return
            for t in a.tracks:
                if t["kind"]=="video":t["renditions"]=renditions(t,stage)
                elif t["kind"]=="audio":t["playlist"]=audio(t,stage)
                else:t["playlist"]=subtitles(t,stage,video_duration)
            # Remux preserved original tracks and newly provided streams without transcoding.
            remux(base/"master.mkv",retained,a.tracks,tracks)
            # Publish staged media paths only after all encodes and download succeed.
            hls.mkdir(exist_ok=True)
            if staged_cover:
                destination=cover_destination(root,a,series)
                destination.parent.mkdir(parents=True,exist_ok=True)
                os.replace(staged_cover,destination)
            move_tree(stage,hls)
            # Avoid leaving deleted tracks on the CDN when replacement was requested.
            oldids={t["id"] for t in retained}
            for t in old:
                if t["id"] not in oldids:
                    obsolete=hls/t["prefix"]
                    if obsolete.is_dir():shutil.rmtree(obsolete)
                    if t["kind"]=="subtitle":
                        for suffix in (".vtt",".m3u8"):
                            (hls/"subtitles"/(t["id"]+suffix)).unlink(missing_ok=True)
            serializable=[{k:v for k,v in t.items() if k!="path"} for t in tracks]
            manifest(hls,serializable)
            write_json(hls/"tracks.json",{"version":2,"master":"master.m3u8",
                         "tracks":serializable})
            catalogs(root,a,series)
        finally:shutil.rmtree(stage,ignore_errors=True)
def cli(argv=None):
    try:
        a=get_parser().parse_args(argv)
        if a.delete_track or a.replace_track:edit_track(a)
        elif a.rename:rename_existing(a)
        elif a.check:check_existing(a)
        else:
            if a.video or a.audio or a.subtitles:
                raise ValueError("--video/--audio/--subtitles require --check")
            publish(a)
        return 0
    except (ValueError,KeyError,OSError,UnidentifiedImageError,subprocess.CalledProcessError) as e:
        print("Lapis error:",e,file=sys.stderr);return 1
