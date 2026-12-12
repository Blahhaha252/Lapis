"""Shared Lapis progress events, terminal rendering and FFmpeg logs."""
import json
import math
import os
import re
import shlex
import subprocess
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from tqdm import tqdm

JSON_MODE = ContextVar("json_mode", default=False)
PROGRESS = ContextVar("progress", default=None)

def emit(event, **fields):
    if JSON_MODE.get():
        print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)

class EventStream:
    """Convert legacy status prints to JSON lines, without changing their callers."""
    def __init__(self, target):
        self.target = target
        self.pending = ""
    def write(self, data):
        self.pending += data
        while "\n" in self.pending:
            line, self.pending = self.pending.split("\n", 1)
            if line.strip():
                self.target.write(json.dumps({"event":"message","message":line}, ensure_ascii=False)+"\n")
        return len(data)
    def flush(self):
        if self.pending.strip():
            self.target.write(json.dumps({"event":"message","message":self.pending}, ensure_ascii=False)+"\n")
            self.pending = ""
        self.target.flush()

@contextmanager
def json_output(enabled):
    token = JSON_MODE.set(enabled)
    original = sys.stdout
    # Structured events bypass the legacy-print wrapper.
    if enabled:
        sys.stdout = EventStream(original)
    try:
        yield
    finally:
        if enabled:
            sys.stdout.flush()
            sys.stdout = original
        JSON_MODE.reset(token)

def event(event_type, **fields):
    if JSON_MODE.get():
        target = sys.stdout.target if isinstance(sys.stdout, EventStream) else sys.stdout
        target.write(json.dumps({"event":event_type, **fields}, ensure_ascii=False)+"\n")
        target.flush()

def reference(playlist):
    try:
        lines = playlist.read_text(encoding="utf-8").splitlines()
        if "#EXT-X-ENDLIST" not in lines:
            return None
        durations = [float(line.split(":",1)[1].split(",",1)[0])
                     for line in lines if line.startswith("#EXTINF:")]
        if durations and sum(durations)>0:
            return len(durations), sum(durations)
    except (OSError, ValueError, UnicodeError):
        pass
    return None

def estimate(duration, baseline=None):
    try:
        seconds = float(duration)
        if not math.isfinite(seconds) or seconds<=0:
            seconds = None
    except (TypeError, ValueError):
        seconds = None
    if baseline:
        count, length = baseline
        if seconds is None or abs(seconds-length)<1:
            return count
        return max(1, math.ceil(seconds*count/length))
    return max(1, math.ceil(seconds/10)) if seconds is not None else None

@contextmanager
def encoding(dest, label, duration, baseline=None):
    token = PROGRESS.set((dest, label, estimate(duration, baseline)))
    try:
        yield
    finally:
        PROGRESS.reset(token)

def log_file():
    root = Path(os.environ.get("LAPIS_LOG_DIR", str(Path(__file__).resolve().parent/"logs"/"ffmpeg")))
    root.mkdir(parents=True, exist_ok=True)
    path = root/(datetime.now().strftime("%Y-%m-%d")+".log")
    path.touch(exist_ok=True)
    logs = sorted(p for p in root.iterdir()
                  if p.is_file() and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.log", p.name))
    for old in logs[:-20]:
        old.unlink(missing_ok=True)
    return path

def run(cmd):
    args = [str(c) for c in cmd]
    if Path(args[0]).name != "ffmpeg":
        subprocess.run(args, check=True, stdout=sys.stderr if JSON_MODE.get() else None)
        return
    path = log_file()
    with path.open("a", encoding="utf-8") as log:
        log.write("\n["+datetime.now().isoformat(timespec="seconds")+"] $ "+shlex.join(args)+"\n")
        log.flush()
        context = PROGRESS.get()
        if context is None:
            try:
                subprocess.run(args, check=True, stdout=log, stderr=log)
            except subprocess.CalledProcessError:
                event("ffmpeg_error", log=str(path))
                print("FFmpeg failed; see "+str(path), file=sys.stderr)
                raise
            return
        dest, label, total = context
        # A new stage contains only this encode's output. Exclude init.mp4
        # and temporary files; the last open segment is not yet complete.
        def count():
            return sum(1 for p in dest.iterdir()
                       if re.fullmatch(r"segment-\d+\.(ts|m4s)", p.name) and p.is_file())
        bar = None if JSON_MODE.get() else tqdm(total=total, desc=label, unit="seg", dynamic_ncols=True)
        previous = -1
        def report(n, done=False):
            nonlocal previous
            if n == previous and not done:
                return
            previous = n
            if bar is not None:
                if done:
                    bar.total = n
                elif bar.total is not None and n >= bar.total:
                    bar.total = n+1
                bar.n = n
                bar.refresh()
            event("progress", label=label, completed=n, total=n if done else total,
                  estimated=not done, percent=100 if done else
                  (min(99,100*n/total) if total else None), done=done)
        try:
            report(0)
            with subprocess.Popen(args, stdout=log, stderr=log) as proc:
                try:
                    while True:
                        try:
                            code = proc.wait(timeout=2)
                            break
                        except subprocess.TimeoutExpired:
                            report(max(0,count()-1))
                except BaseException:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    raise
            if code:
                event("ffmpeg_error", label=label, log=str(path), returncode=code)
                print("FFmpeg failed; see "+str(path), file=sys.stderr)
                raise subprocess.CalledProcessError(code,args)
            actual = reference(dest/"playlist.m3u8")
            report(actual[0] if actual else count(), True)
        finally:
            if bar is not None:
                bar.close()
