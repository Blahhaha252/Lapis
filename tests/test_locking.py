"""Concurrency regression tests for the per-title and global catalog locks."""
import fcntl
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import unified as u


def free(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(f, fcntl.LOCK_UN)
        return True


def movie(imdb):
    return SimpleNamespace(imdb=imdb, content_type='movie', movie_name=imdb,
                           rating='PG', year=None)


def test_independent_movies_and_shared_series(tmp_path):
    with u.content_locks(tmp_path, 'tt2', 'tt1'):
        assert not free(tmp_path/'.lapis-locks/tt1.lock')
        assert not free(tmp_path/'.lapis-locks/tt2.lock')
        assert free(tmp_path/'.lapis.lock')
        with u.content_locks(tmp_path, 'tt3', 'tt4'):
            assert not free(tmp_path/'.lapis-locks/tt3.lock')
        entered = threading.Event()
        started = threading.Event()
        def sibling():
            started.set()
            with u.content_locks(tmp_path, 'tt5', 'tt1'):
                entered.set()
        t = threading.Thread(target=sibling, daemon=True)
        t.start()
        assert started.wait(2)
        assert not entered.wait(.1)
    t.join(2)
    assert entered.is_set()
    assert free(tmp_path/'.lapis-locks/tt1.lock')


def test_episode_repair_locks_parent(tmp_path):
    u.write_json(tmp_path/'tt2/episode.json', {'series_imdb':'tt1'})
    with u.content_locks(tmp_path, 'tt2'):
        assert not free(tmp_path/'.lapis-locks/tt1.lock')
        assert not free(tmp_path/'.lapis-locks/tt2.lock')
        assert free(tmp_path/'.lapis.lock')


def test_parent_discovered_after_wait(tmp_path, monkeypatch):
    actual = u.existing_series
    first_read = threading.Event()
    def tracked(root, imdb):
        result = actual(root, imdb)
        first_read.set()
        return result
    monkeypatch.setattr(u, 'existing_series', tracked)
    def repair():
        with u.content_locks(tmp_path, 'tt2'):
            assert not free(tmp_path/'.lapis-locks/tt1.lock')
            assert not free(tmp_path/'.lapis-locks/tt2.lock')
    with ThreadPoolExecutor(max_workers=1) as pool:
        with u.imdb_locks(tmp_path, ['tt1', 'tt2']):
            future = pool.submit(repair)
            assert first_read.wait(2)
            u.write_json(tmp_path/'tt2/episode.json', {'series_imdb':'tt1'})
        future.result(timeout=3)


def test_concurrent_catalog_updates(tmp_path, monkeypatch):
    real_read = u.read_json
    barrier = threading.Barrier(8, timeout=5)
    real_write = u.write_json
    def write(path, data):
        if path.name == 'movie.json':
            real_write(path, data)
            barrier.wait()
        else:
            assert not free(tmp_path/'.lapis.lock')
            real_write(path, data)
    def read(path, default):
        if path.name == 'global.json':
            assert not free(tmp_path/'.lapis.lock')
        return real_read(path, default)
    monkeypatch.setattr(u, 'write_json', write)
    monkeypatch.setattr(u, 'read_json', read)
    def publish(i):
        a = movie(f'tt{i}')
        with u.content_locks(tmp_path, a.imdb):
            u.catalogs(tmp_path, a, None)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(publish, range(100,108)))
    assert {e['imdb'] for e in real_read(tmp_path/'global.json',{})['contents']} == {f'tt{i}' for i in range(100,108)}
    assert free(tmp_path/'.lapis.lock')


def test_cover_conversion_outside_global_lock(tmp_path, monkeypatch):
    a = movie('tt3')
    a.cover_art = 'dummy'
    u.catalogs(tmp_path, a, None)
    u.write_json(tmp_path/'tt3/hls/tracks.json', {})
    def convert(source, dest):
        assert free(tmp_path/'.lapis.lock')
        assert not free(tmp_path/'.lapis-locks/tt3.lock')
        # Another title can commit while artwork is being prepared.
        u.catalogs(tmp_path, movie('tt4'), None)
        staged = dest.parent/'cover.tmp'
        staged.write_bytes(b'fake artwork')
        return staged
    monkeypatch.setattr(u, 'prepare_cover', convert)
    with u.content_locks(tmp_path, a.imdb):
        u.update_cover_only(tmp_path, a, None)
    result = {e['imdb']:e for e in u.read_json(tmp_path/'global.json',{})['contents']}
    assert set(result) == {'tt3','tt4'}
    assert result['tt3']['cover_art'] == 'tt3/cover_art.png'


def test_exception_and_process_exit_release_lock(tmp_path):
    path = tmp_path/'test.lock'
    with pytest.raises(RuntimeError):
        with u.file_lock(path):
            raise RuntimeError('test')
    assert free(path)
    code = 'import fcntl,os,sys; f=open(sys.argv[1],"a+"); fcntl.flock(f,fcntl.LOCK_EX); os._exit(7)'
    result = subprocess.run([sys.executable, '-c', code, str(path)], timeout=5)
    assert result.returncode == 7
    assert path.exists() and free(path)


def test_publish_encodes_without_global_lock(tmp_path, monkeypatch):
    a = movie('tt8')
    a.output = str(tmp_path)
    a.dry_run = a.add = a.replace = False
    a.cover_art = None
    a.tracks = [{'kind':'video','duration':1,'id':'english-01',
                 'prefix':'english/video/english-01','language':'en'}]
    monkeypatch.setattr(u, 'prepare', lambda a: None)
    monkeypatch.setattr(u, 'named_tracks', lambda old,new,replace: (new, []))
    def encode(track, stage):
        assert not free(tmp_path/'.lapis-locks/tt8.lock')
        assert free(tmp_path/'.lapis.lock')
        with u.content_locks(tmp_path, 'tt9'):
            u.catalogs(tmp_path, movie('tt9'), None)
        return []
    monkeypatch.setattr(u, 'renditions', encode)
    monkeypatch.setattr(u, 'remux', lambda *args: None)
    monkeypatch.setattr(u, 'manifest', lambda *args: None)
    u.publish(a)
    assert {x['imdb'] for x in u.read_json(tmp_path/'global.json',{})['contents']} == {'tt8','tt9'}
    assert free(tmp_path/'.lapis-locks/tt8.lock')
