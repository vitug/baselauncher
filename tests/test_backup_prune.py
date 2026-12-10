# -*- coding: utf-8 -*-
"""Ротация авто-бэкапов _snapshot_1cd: data/backups/<база>/<ts> — хранить последние N."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app import mcp


@pytest.fixture()
def backups_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / 'data' / 'backups' / 'test_base'
    for i in range(1, 9):                     # 8 снимков 20260101_0{i}0000
        d = root / ('20260101_0%d0000' % i)
        d.mkdir(parents=True)
        (d / '1Cv8.1CD').write_bytes(b'x' * 16)
    return root


def test_prune_keeps_last_five(backups_root):
    removed = mcp._prune_backups('test_base')
    left = sorted(d.name for d in backups_root.iterdir())
    assert left == ['20260101_040000', '20260101_050000', '20260101_060000',
                    '20260101_070000', '20260101_080000']
    assert len(removed) == 3
    assert all('20260101_010000' in r or '20260101_020000' in r or '20260101_030000' in r
               for r in removed)


def test_prune_keep_arg(backups_root):
    mcp._prune_backups('test_base', keep=2)
    left = sorted(d.name for d in backups_root.iterdir())
    assert left == ['20260101_070000', '20260101_080000']


def test_prune_no_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert mcp._prune_backups('нет_такой_базы') == []


def test_prune_safe_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / 'data' / 'backups' / '___3'      # 'б 3' -> '___3'? проверим маппинг
    # имя базы с пробелами/кириллицей -> safe-имя как в _snapshot_1cd
    safe = ''.join(ch if ch.isalnum() or ch in '._-' else '_' for ch in 'база 3')[:60]
    d = root.parent / safe / '20260101_010000'
    d.mkdir(parents=True)
    (d / '1Cv8.1CD').write_bytes(b'x')
    removed = mcp._prune_backups('база 3', keep=5)
    assert removed == []                      # 1 снимок <= keep — ничего не удалено
