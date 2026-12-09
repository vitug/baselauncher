# -*- coding: utf-8 -*-
"""Тикет #13: ожидание файла /Out при живом процессе (procs.wait_file / procs.alive)."""
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import procs

PY = sys.executable


def _spawn(code: str):
    return subprocess.Popen([PY, '-c', code])


def test_alive_true_false():
    p = _spawn('import time; time.sleep(2)')
    try:
        assert procs.alive(p.pid) is True
    finally:
        p.kill(); p.wait()
    assert procs.alive(p.pid) is False
    assert procs.alive(0) is False


def test_wait_file_ready():
    out = Path('test_out_ready.tmp.txt')
    out.unlink(missing_ok=True)
    p = _spawn('import time; time.sleep(0.5); '
               'open(r"%s", "w").write("готово")' % out.name)
    try:
        r = procs.wait_file(p.pid, str(out), timeout_s=5)
        assert r['status'] == 'ready', r
    finally:
        p.kill(); p.wait(); out.unlink(missing_ok=True)


def test_wait_file_dead():
    out = Path('test_out_dead.tmp.txt')
    out.unlink(missing_ok=True)
    p = _spawn('pass')                      # умирает, файла не пишет
    p.wait()
    r = procs.wait_file(p.pid, str(out), timeout_s=2)
    assert r['status'] == 'dead', r
    out.unlink(missing_ok=True)


def test_wait_file_timeout():
    out = Path('test_out_to.tmp.txt')
    out.unlink(missing_ok=True)
    p = _spawn('import time; time.sleep(5)')  # жив, но файла нет
    try:
        r = procs.wait_file(p.pid, str(out), timeout_s=0.6)
        assert r['status'] == 'timeout', r
        assert procs.alive(p.pid) is True     # процесс при этом жив
    finally:
        p.kill(); p.wait(); out.unlink(missing_ok=True)


def test_wait_file_zero_timeout():
    p = _spawn('import time; time.sleep(2)')
    try:
        r = procs.wait_file(p.pid, 'no_such_file.tmp', timeout_s=0)
        assert r['status'] == 'timeout'
    finally:
        p.kill(); p.wait()
