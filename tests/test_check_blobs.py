"""Тесты tools/check_blobs.py: порог, --staged, --range, --warn.

Запускаем настоящий git во временном репозитории, чтобы не зависеть от
истории baselauncher. Порог задаём BLOB_LIMIT_MB=1 (файл 2 МБ ловится).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent.parent / 'tools'
SCRIPT = TOOLS / 'check_blobs.py'


def _run(cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / 'r'
    r.mkdir()
    for args in (['init', '-q'], ['config', 'user.email', 't@t'], ['config', 'user.name', 't']):
        assert _run(['git'] + args, r).returncode == 0
    (r / 'small.txt').write_text('hi')
    _run(['git', 'add', '.'], r)
    _run(['git', 'commit', '-q', '-m', 'init'], r)
    return r


def _check(repo, *args, limit='1'):
    env = dict(os.environ, BLOB_LIMIT_MB=limit)
    return subprocess.run([sys.executable, str(SCRIPT)] + list(args),
                          cwd=repo, capture_output=True, text=True, env=env)


def test_clean_repo_ok(repo):
    p = _check(repo, '--staged')
    assert p.returncode == 0 and p.stderr == ''


def test_staged_big_blob_blocks(repo):
    (repo / 'dump.bin').write_bytes(b'\0' * (2 * 1024 * 1024))
    _run(['git', 'add', 'dump.bin'], repo)
    p = _check(repo, '--staged')
    assert p.returncode == 1
    assert 'dump.bin' in p.stderr and '2.0 МБ' in p.stderr


def test_staged_big_blob_warn_only(repo):
    (repo / 'dump.bin').write_bytes(b'\0' * (2 * 1024 * 1024))
    _run(['git', 'add', 'dump.bin'], repo)
    p = _check(repo, '--staged', '--warn')
    assert p.returncode == 0
    assert 'ПРЕДУПРЕЖДЕНИЕ' in p.stderr and 'dump.bin' in p.stderr


def test_range_finds_blob_in_commit(repo):
    (repo / 'dump.bin').write_bytes(b'\0' * (2 * 1024 * 1024))
    _run(['git', 'add', 'dump.bin'], repo)
    _run(['git', 'commit', '-q', '-m', 'big'], repo)
    # staged уже пуст — но диапазон находит
    p = _check(repo, '--range', 'HEAD~1..HEAD')
    assert p.returncode == 1
    assert 'dump.bin' in p.stderr


def test_limit_env_respected(repo):
    (repo / 'two.bin').write_bytes(b'\0' * (2 * 1024 * 1024))
    _run(['git', 'add', 'two.bin'], repo)
    # порог 5 МБ — файл 2 МБ не ловится
    p = _check(repo, '--staged', limit='5')
    assert p.returncode == 0


def test_whole_tree(repo):
    (repo / 'dump.bin').write_bytes(b'\0' * (2 * 1024 * 1024))
    _run(['git', 'add', 'dump.bin'], repo)
    _run(['git', 'commit', '-q', '-m', 'big'], repo)
    p = _check(repo)
    assert p.returncode == 1 and 'dump.bin' in p.stderr
