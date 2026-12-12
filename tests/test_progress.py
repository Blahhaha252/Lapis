from pathlib import Path
from lapis_progress import estimate, reference, log_file, json_output, event
import json

def test_reference_and_estimate(tmp_path):
    p=tmp_path/"playlist.m3u8"
    p.write_text("#EXTM3U\n#EXTINF:10,\na.ts\n#EXTINF:2,\nb.ts\n#EXT-X-ENDLIST\n")
    assert reference(p)==(2,12)
    assert estimate(12,reference(p))==2
    assert estimate(21)==3
    assert estimate(None) is None

def test_rotation(tmp_path,monkeypatch):
    monkeypatch.setenv("LAPIS_LOG_DIR",str(tmp_path))
    for day in range(1,26):
        (tmp_path/f"2000-01-{day:02}.log").touch()
    (tmp_path/"unrelated.log").touch()
    assert log_file().exists()
    assert len(list(tmp_path.glob("????-??-??.log")))==20
    assert (tmp_path/"unrelated.log").exists()

def test_json_output(capsys):
    with json_output(True):
        print("status")
        event("progress",completed=1)
    rows=[json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows==[{"event":"message","message":"status"},{"event":"progress","completed":1}]
