#!/usr/bin/env python3
"""Run Lapis jobs from YAML, using its strict single-stream input CLI.

Use `python runner.py --list list.yaml` or `python runner.py --dry-run` to
preview all commands without invoking Lapis. Paths in YAML are relative to the
YAML file's directory. Job ordering is preserved.
"""

import argparse
import json
from tqdm import tqdm
import shlex
import subprocess
import sys
from pathlib import Path

import yaml


TRACK_FLAGS = {
    "video": ("-v", "-vl"),
    "audio": ("-a", "-al"),
    "subtitle": ("-s", "-sl"),
}
METADATA_FLAGS = {
    "movie_name": "--movie-name",
    "show_name": "--show-name",
    "episode_name": "--episode-name",
    "year": "--year",
    "season": "--season",
    "episode": "--episode",
    "show_imdb": "--show-imdb",
    "anime_imdb": "--anime-imdb",
}


def require(value, name, job_name):
    if value is None or isinstance(value, bool) or not str(value).strip():
        raise ValueError(f"Job '{job_name}': missing {name}")
    return str(value).strip()


def file_path(value, config_dir, name, job_name):
    value = require(value, name, job_name)
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = config_dir / path
    return str(path.resolve())


def collect_streams(job, job_name):
    """Accept a single canonical `streams` list or convenient typed lists.

    A legacy `source` may only be used with both `stream_type` and `language`.
    Never infer type or language from file contents or names.
    """
    stream_groups = [key for key in ("streams", "inputs") if key in job]
    typed = [key for key in ("video", "audio", "subtitle", "videos", "audios", "subtitles") if key in job]
    legacy = "source" in job
    if int(bool(stream_groups)) + int(bool(typed)) + int(legacy) != 1:
        raise ValueError(
            f"Job '{job_name}': specify exactly one of 'streams', 'inputs', "
            "typed video/audio/subtitle entries, or 'source' with stream_type and language"
        )
    if stream_groups:
        if len(stream_groups) != 1:
            raise ValueError(f"Job '{job_name}': use 'streams' or 'inputs', not both")
        streams = job[stream_groups[0]]
        if not isinstance(streams, list) or not streams:
            raise ValueError(f"Job '{job_name}': streams must be a nonempty list")
    elif typed:
        streams = []
        for name in ("video", "videos", "audio", "audios", "subtitle", "subtitles"):
            if name not in job:
                continue
            kind = {"videos": "video", "audios": "audio", "subtitles": "subtitle"}.get(name, name)
            value = job[name]
            entries = value if isinstance(value, list) else [value]
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(f"Job '{job_name}': {name} items need path and language")
                streams.append({"type": kind, **entry})
    else:
        streams = [{"type": job.get("stream_type"), "path": job.get("source"),
                    "language": job.get("language")}]
    if not streams:
        raise ValueError(f"Job '{job_name}': at least one stream is required")
    return streams


def overlap_mode(job, job_name):
    """Explicit conflict policy: add / replace / none; never silently assume."""
    mode = job.get("overlap")
    if mode is not None:
        if not isinstance(mode, str) or mode.strip().lower() not in ("add", "replace", "none"):
            raise ValueError(f"Job '{job_name}': overlap must be add, replace, or none")
        mode = mode.strip().lower()
    for key in ("add", "replace"):
        if key in job:
            if not isinstance(job[key], bool):
                raise ValueError(f"Job '{job_name}': '{key}' must be a boolean")
            if job[key]:
                if mode not in (None, key):
                    raise ValueError(f"Job '{job_name}': conflicting overlap settings")
                mode = key
    if job.get("add") and job.get("replace"):
        raise ValueError(f"Job '{job_name}': --add and --replace are mutually exclusive")
    if mode == "none":
        mode = None
    return mode


def build_command(job, job_name, base_dir, lapis_dir, python_exe):
    if not isinstance(job, dict):
        raise ValueError(f"Job '{job_name}': expected a YAML mapping")
    kind = require(job.get("content_type"), "content_type", job_name).lower()
    if kind not in ("movie", "show", "anime"):
        raise ValueError(f"Job '{job_name}': unsupported content_type {kind!r}")
    imdb = require(job.get("imdb"), "imdb (movie or episode IMDb ID)", job_name)
    rating = require(job.get("rating"), "rating", job_name)
    command = [str(python_exe), str(lapis_dir / "main.py"),
               "--content-type", kind, "--imdb", imdb, "--rating", rating]

    if kind == "movie":
        if any(job.get(key) is not None for key in ("season", "episode", "show_imdb", "anime_imdb", "show_name", "episode_name")):
            raise ValueError(f"Job '{job_name}': movie cannot contain show/anime episode properties")
    else:
        series_key = "show_imdb" if kind == "show" else "anime_imdb"
        invalid_key = "anime_imdb" if kind == "show" else "show_imdb"
        if job.get(invalid_key) is not None:
            raise ValueError(f"Job '{job_name}': use {series_key} for {kind}")
        require(job.get(series_key), series_key, job_name)
        for name in ("season", "episode"):
            value = job.get(name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"Job '{job_name}': {name} must be a positive integer")
        if job.get("movie_name") is not None:
            raise ValueError(f"Job '{job_name}': movie_name is only valid for movies")

    for key, flag in METADATA_FLAGS.items():
        if job.get(key) is not None:
            command.extend([flag, require(job[key], key, job_name)])

    if job.get("cover_art") is not None:
        command.extend(["--cover-art", file_path(job["cover_art"], base_dir, "cover_art", job_name)])
    if job.get("output") is not None:
        command.extend(["--output", file_path(job["output"], base_dir, "output", job_name)])
    if job.get("config") is not None:
        command.extend(["--config", file_path(job["config"], base_dir, "config", job_name)])
    if job.get("dry_run") is not None:
        if not isinstance(job["dry_run"], bool):
            raise ValueError(f"Job '{job_name}': dry_run must be boolean")
        if job["dry_run"]:
            command.append("--dry-run")
    mode = overlap_mode(job, job_name)
    if mode:
        command.append("--" + mode)

    for index, stream in enumerate(collect_streams(job, job_name)):
        if not isinstance(stream, dict):
            raise ValueError(f"Job '{job_name}': stream #{index + 1} must be a mapping")
        stream_type = require(stream.get("type", stream.get("kind")),
                              f"stream #{index + 1} type", job_name).lower()
        if stream_type not in TRACK_FLAGS:
            raise ValueError(f"Job '{job_name}': invalid stream type {stream_type!r}")
        language = require(stream.get("language"), f"stream #{index + 1} language", job_name)
        path = file_path(stream.get("path", stream.get("source")), base_dir,
                         f"stream #{index + 1} path", job_name)
        input_flag, language_flag = TRACK_FLAGS[stream_type]
        command.extend([input_flag, path, language_flag, language])
    return command


def iter_jobs(data):
    if isinstance(data, dict):
        jobs = data.get("jobs", data)
        if isinstance(jobs, dict):
            return list(jobs.items())
        if isinstance(jobs, list):
            return [(f"job-{i + 1}", job) for i, job in enumerate(jobs)]
    elif isinstance(data, list):
        return [(f"job-{i + 1}", job) for i, job in enumerate(data)]
    raise ValueError("YAML must contain a mapping of jobs or a list of jobs")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", default="list.yaml", help="YAML job list (default: list.yaml)")
    parser.add_argument("--lapis-dir", default=None, help="Lapis repository (default: runner's directory)")
    parser.add_argument("--python", default=None, help="Python interpreter for Lapis (default: <lapis-dir>/venv/bin/python if present)")
    parser.add_argument("--dry-run", action="store_true", help="Print commands without executing them")
    parser.add_argument("--json", action="store_true", help="Relay Lapis JSON Lines progress without terminal bars")
    args = parser.parse_args(argv)

    config_path = Path(args.list).expanduser().resolve()
    lapis_dir = Path(args.lapis_dir).expanduser().resolve() if args.lapis_dir else Path(__file__).resolve().parent
    python_exe = Path(args.python).expanduser().resolve() if args.python else lapis_dir / "venv/bin/python"
    if args.python is None and not python_exe.is_file():
        python_exe = Path(sys.executable)

    with config_path.open("r", encoding="utf-8") as file:
        jobs = iter_jobs(yaml.safe_load(file))
    if not jobs:
        raise ValueError("No jobs defined in YAML")

    # Fail validation before starting expensive encodes, including in dry-run mode.
    prepared = [(str(name), build_command(job, str(name), config_path.parent, lapis_dir, python_exe))
                for name, job in jobs]
    def emit(event, **fields):
        print(json.dumps({"event":event, **fields}, ensure_ascii=False), flush=True)
    jobs_bar = None if args.json or args.dry_run else tqdm(total=len(prepared), desc="Jobs", unit="job", position=0)
    try:
        for name, cmd in prepared:
            if args.json:
                emit("job_start", job=name, command=cmd, dry_run=args.dry_run)
            elif args.dry_run:
                print(f"[{name}] {shlex.join(cmd)}", flush=True)
            else:
                tqdm.write(f"[{name}] Starting Lapis")
            if args.dry_run:
                continue
            bar = None
            with subprocess.Popen(cmd+["--json"], cwd=lapis_dir, stdout=subprocess.PIPE,
                                  text=True, bufsize=1) as process:
                try:
                    for line in process.stdout:
                        try:
                            data = json.loads(line)
                            if not isinstance(data, dict):
                                raise ValueError("Expected JSON object")
                        except ValueError:
                            data = {"event":"message","message":line.rstrip()}
                        if args.json:
                            emit(data.pop("event","message"), **{**data,"job":name})
                        elif data.get("event")=="progress":
                            if bar is None:
                                bar = tqdm(total=data.get("total"), desc=data["label"],
                                           unit="seg", position=1, dynamic_ncols=True, leave=False)
                            n = data["completed"]
                            total = data.get("total")
                            bar.total = max(total,n+1) if total is not None and not data["done"] else total
                            bar.n = n
                            bar.refresh()
                            if data["done"]:
                                bar.close()
                                bar = None
                                tqdm.write(f'{data["label"]}: {n} segments (100%)')
                        elif data.get("event")=="message":
                            tqdm.write(data["message"])
                    code = process.wait()
                except BaseException:
                    process.terminate()
                    process.wait()
                    raise
                finally:
                    if bar is not None:
                        bar.close()
            if args.json:
                emit("job_result", job=name, returncode=code)
            if code:
                print(f"[{name}] Lapis failed with exit code {code}", file=sys.stderr)
                return code
            if jobs_bar is not None:
                jobs_bar.update(1)
        if args.json:
            emit("runner_result", returncode=0)
        return 0
    finally:
        if jobs_bar is not None:
            jobs_bar.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, FileNotFoundError, yaml.YAMLError) as error:
        if "--json" in sys.argv[1:]:
            print(json.dumps({"event":"error","message":str(error)}), flush=True)
        print(f"runner error: {error}", file=sys.stderr)
        sys.exit(1)
