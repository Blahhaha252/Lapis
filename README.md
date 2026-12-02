# Lapis — unified single-stream publisher

Lapis requires **one and only one stream per input file**, and an explicit language
on **every** input. MediaInfo-derived or filename-derived language inference is
forbidden. Multiple input videos are allowed. There are no joins or language
versions. All video, audio and WebVTT subtitle playlists are advertised in one
`hls/master.m3u8` per movie/episode. The downloadable `master.mkv` contains
all original codec streams, copied without transcoding.

## Usage

```sh
python main.py --content-type movie --imdb tt1234567 --rating PG \
  --movie-name 'Example' --output ./cdn \
  -v english.mkv -vl english -v japanese.mkv -vl japanese \
  -a english.mka -al english -a japanese.mka -al japanese \
  -s english.srt -sl english
```

```sh
python main.py --content-type anime --anime-imdb tt2222222 \
  --imdb tt3333333 --season 1 --episode 2 --rating TV-14 \
  --show-name 'Example anime' --episode-name 'Episode 2' --output ./cdn \
  -v japanese.mkv -vl ja -a japanese.mka -al ja -s english.srt -sl en
```

Use `--show-imdb` instead of `--anime-imdb` for shows. Each episode uses its
own IMDb directory. Series metadata is in `show_metadata/<series-id>.json` or
`anime_metadata/<series-id>.json` and includes episode ratings and season/episode
mappings; `global.json` indexes the series and its highest episode rating.

`--add` retains all existing tracks even when languages repeat. `--replace`
removes existing tracks whose type and language match any new input. On an existing
IMDb, one of these flags is required. Inputs can be added incrementally.
Tracks get stable numbered names (for example `english-01`).

Structure: `<imdb>/master.mkv`, `<imdb>/hls/master.m3u8`,
`<imdb>/hls/tracks.json`, `<imdb>/hls/<language>/video/<track>/<height>p/`,
`<imdb>/hls/<language>/audio/<track>/`, and
`<imdb>/hls/subtitles/<track>.vtt` plus its playlist.

Video renditions follow the 2160, 1440, 1080, 720, 480, 360, 240,
144 ladder. A tier is eligible when **either** the input width or height
meets its standard 16:9 reference dimension minus 200 pixels. A rendition
is encoded at the source resolution or scaled *down* to fit inside that
tier's 16:9 bounding box; it is never upscaled. Original aspect ratio is
preserved (apart from even-pixel rounding for YUV420). For example,
3840x1608 qualifies for the 2160p tier and is encoded at 3840x1608,
not 5158x2160. The tier label may therefore differ from its actual encoded
height; HLS RESOLUTION and tracks.json report the actual dimensions.
\n2160/1440 use CRF 23; 1080/720 use CRF 25; smaller sizes retain established
bitrate/maxrate/bufsize settings. Audio is not quality-coupled with video.
All HLS audio is encoded to AAC in fragmented MP4 `.m4s` segments with an `init.mp4` initialization segment (256 kbps for mono/stereo; 384 kbps for multichannel). The audio HLS muxer uses FFmpeg's default mux delay settings. HLS video remains libx264 in MPEG-TS `.ts` segments with the existing video muxer settings unchanged. Separate playlists retain independently selectable audio tracks. The HLS master advertises each audio rendition's known channel count using `CHANNELS` (for example, `CHANNELS="6"` for 5.1 and `CHANNELS="2"` for stereo), allowing players to identify differences between audio layouts. The downloadable `master.mkv` still stream-copies the original audio and video codecs without re-encoding. This audio-container change does not by itself guarantee A/V synchronization.
Every HLS subtitle is WebVTT; bitmap inputs are rejected.

**Player caution:** Standard HLS clients may not treat multiple language-labelled
video variants as independent source selectors. The master advertises TYPE=VIDEO rendition groups by quality, plus separate
AUDIO and SUBTITLES groups. Not all HLS players support switching TYPE=VIDEO
renditions. WBC still needs verification and likely custom source-stable ABR
selection.
Publishing an update does not provide transaction rollback for a power loss.
Always stage critical CDN updates and keep a backup.

Requirements: Python 3.10+, ffmpeg, ffprobe, PyYAML, langcodes.
```sh
python -m pip install -r requirements.txt
```

## Repair missing encodes from an existing IMDb

An existing title must contain `<imdb>/master.mkv` and `<imdb>/hls/tracks.json`.
The master supplies the original streams, while `tracks.json` preserves the
track IDs, languages and stream indexes. Check all media or choose individual
categories:

```sh
python main.py --check --imdb tt7526136
python main.py --check --imdb tt7526136 --video --audio --subtitles
python main.py --check --imdb tt7526136 --video
python main.py --check --imdb tt7526136 --dry-run
```

Uses the normal `config.yml` output location (or `--output /path/to/cdn`).
Every eligible video tier is compared with the saved rendition list, its\nactual encoded dimensions, and its
playlist/segment files. Audio HLS playlists, init segments and media segments,
plus subtitle WebVTT files and playlists, are also checked. Only missing or
incomplete outputs are re-encoded, with `master.mkv` as the input; original
media tracks are never remuxed or deleted. Existing good renditions are
preserved. Changes are encoded to staging before publishing. As with normal
publication, a power loss during publication has no automatic rollback.

If `tracks.json` or `master.mkv` is missing, repair stops instead of
guessing stream identities. `--dry-run` prints pending work without encoding.

## Cover art (title-wide)

Pass `--cover-art poster.jpg` with any movie, show, or anime publication,
including updates made with `--add` or `--replace`. The image is always
converted to **PNG**, with `optimize=True` and `compress_level=9`.
Orientation metadata is applied; images taller than 1080 pixels are resized to
1080 pixels in height using aspect-ratio-preserving Lanczos resampling.
Smaller images retain their original dimensions. Transparency is preserved
where possible. Invalid images are rejected before encoding.

* Movie: `<movie-imdb>/cover_art.png` beside `movie.json`.
* Show: `show_metadata/<show-imdb>-cover_art.png` beside series JSON.
* Anime: `anime_metadata/<anime-imdb>-cover_art.png` beside series JSON.

Artwork is **never stored in an episode's IMDb directory** for shows/anime.
The title metadata includes `cover_art` as a metadata-relative basename;
the `global.json` registry includes a CDN-root-relative `cover_art` path.
Subsequent episode uploads without `--cover-art` keep the existing cover.
Providing new artwork updates the shared title cover.

## Concurrent Lapis jobs

Independent IMDb titles may be processed by separate Lapis processes at the same
time. Each publishing or repair job takes an exclusive per-ID advisory lock in
`<output>/.lapis-locks/<imdb>.lock`. Shows and anime take both the episode ID
and the parent series ID, so episodes of the same series serialize, even for
`--check` (which discovers its parent from `episode.json`). All IDs share the
same lock namespace and are acquired in sorted order. `--add`, `--replace` and
cover-only updates use these locks as well.

The existing `<output>/.lapis.lock` is now only used for short `global.json`
read-modify-write transactions. The catalog is reread while locked, and JSON
is published by atomic replacement. Encoding, repairs and PNG conversion do
not hold the global lock. The cover-only commit also updates its title metadata
while holding the global lock; ordinary publishing updates title metadata first.

Lock files are persistent, empty sidecars, not indicators of active jobs. Do not
remove or rename them while Lapis may be running: the OS releases the actual
`flock` locks when the owning file descriptors close, including after a crash.
All writers must use the same output directory and a filesystem that supports
coherent advisory `flock` locking and atomic rename. Stop all older Lapis jobs
before upgrading; older builds do not honor the per-IMDb locks. Separate runner
invocations may overlap; `runner.py` still processes each YAML list sequentially.
