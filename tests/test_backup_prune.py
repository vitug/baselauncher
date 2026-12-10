# -*- coding: utf-8 -*-
"""Ротация авто-бэкапов _snapshot_1cd: data/backups/<база>/<ts> — хранить последние N."""
import json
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


def test_prune_size_budget(tmp_path, monkeypatch):
    """max_gb: старые снимки удаляются и при keep большом — по бюджету места."""
    monkeypatch.chdir(tmp_path)
    root = tmp_path / 'data' / 'backups' / 'big'
    for i in range(1, 5):                     # 4 снимка по 1 МБ
        d = root / ('20260101_0%d0000' % i)
        d.mkdir(parents=True)
        (d / '1Cv8.1CD').write_bytes(b'y' * (1 << 20))
    removed = mcp._prune_backups('big', keep=4, max_gb=0.003)   # бюджет ~3 МБ
    left = sorted(d.name for d in root.iterdir())
    assert left == ['20260101_020000', '20260101_030000', '20260101_040000']
    assert len(removed) == 1


def test_backup_settings_config(tmp_path, monkeypatch):
    """backup_keep/backup_max_gb читаются из config.json (core.config.load)."""
    import core.config as cc
    monkeypatch.setattr(cc, 'CONFIG_PATH', tmp_path / 'config.json')
    (tmp_path / 'config.json').write_text(json.dumps(
        {'bases': {}, 'backup_keep': 2, 'backup_max_gb': 7}), encoding='utf-8')
    assert mcp._backup_settings() == (2, 7.0)
    assert mcp._backup_settings(keep=9) == (9, 7.0)          # явный аргумент сильнее


def test_snapshot_hardlink_dedup(tmp_path, monkeypatch):
    """Повторный снимок неизменённого 1Cv8.1CD — hardlink, не копия (тикет #22)."""
    monkeypatch.chdir(tmp_path)
    base = tmp_path / 'base'
    base.mkdir()
    one_cd = base / '1Cv8.1CD'
    one_cd.write_bytes(b'z' * 4096)
    os.utime(one_cd, ns=(1_000_000_000_000000000, 1_000_000_000_000000000))
    b = {'name': 'dedup_base', 'path': str(base), 'running_pids': {}}
    _n = [0]
    monkeypatch.setattr(mcp.time, 'strftime',
                        lambda fmt, tup=None: '20260101_0%d0000' % (_n.__setitem__(0, _n[0] + 1) or _n[0]))

    d1, note1 = mcp._snapshot_1cd(b, ['/UpdateDBCfg'], None)
    assert note1 == ''                                        # первый — обычная копия
    snap1 = Path(d1) / '1Cv8.1CD'
    assert snap1.read_bytes() == b'z' * 4096
    assert (Path(d1) / 'meta.json').is_file()

    d2, note2 = mcp._snapshot_1cd(b, ['/UpdateDBCfg'], None)
    snap2 = Path(d2) / '1Cv8.1CD'
    assert 'hardlink' in note2
    assert snap1.stat().st_ino == snap2.stat().st_ino         # один и тот же inode
    assert snap1.stat().st_nlink == 2

    # файл изменился -> снова честная копия, не hardlink
    one_cd.write_bytes(b'w' * 4096)
    os.utime(one_cd, ns=(1_000_000_000_000000000, 1_100_000_000_000000000))
    d3, note3 = mcp._snapshot_1cd(b, ['/UpdateDBCfg'], None)
    assert 'hardlink' not in note3
    assert (Path(d3) / '1Cv8.1CD').stat().st_ino != snap2.stat().st_ino


def test_prune_all_backups(tmp_path, monkeypatch):
    """Профилактическая ротация при старте: по всем базам в data/backups."""
    monkeypatch.chdir(tmp_path)
    for name in ('b1', 'b2'):
        root = tmp_path / 'data' / 'backups' / name
        for i in range(1, 9):                 # 8 снимков, default keep=5 -> 3 удалятся
            d = root / ('20260101_0%d0000' % i)
            d.mkdir(parents=True)
            (d / '1Cv8.1CD').write_bytes(b'x')
    removed = mcp.prune_all_backups()
    assert len(removed) == 6                                  # по 3 старых из каждой
    for name in ('b1', 'b2'):
        left = sorted(d.name for d in (tmp_path / 'data' / 'backups' / name).iterdir())
        assert len(left) == 5


def test_backup_fresh_min_skip(tmp_path, monkeypatch):
    """Свежий снимок (< backup_fresh_min) — повторный не делается (18085fb)."""
    monkeypatch.chdir(tmp_path)
    base = tmp_path / 'base'
    base.mkdir()
    one_cd = base / '1Cv8.1CD'
    one_cd.write_bytes(b'z' * 4096)
    b = {'name': 'fresh_base', 'path': str(base), 'running_pids': {}}
    _n = [0]
    monkeypatch.setattr(mcp.time, 'strftime',
                        lambda fmt, tup=None: '20260101_0%d0000' % (_n.__setitem__(0, _n[0] + 1) or _n[0]))
    # «сейчас» = чуть позже 01-го снимка (20260101_010000), свежесть 30 мин
    monkeypatch.setattr(mcp.time, 'time', lambda: 1767218460.0)   # снимок 01:00 + 1 мин

    d1, note1 = mcp._snapshot_1cd(b, ['/UpdateDBCfg'], None)
    assert note1 == ''
    d2, note2 = mcp._snapshot_1cd(b, ['/UpdateDBCfg'], None)
    assert d2 == d1                                          # вернулся тот же каталог
    assert 'повторный не делался' in note2
    assert len(list((tmp_path / 'data' / 'backups' / 'fresh_base').iterdir())) == 1


def test_backup_fresh_min_expired(tmp_path, monkeypatch):
    """Прошло больше backup_fresh_min — делается новый снимок, а не возврат старого."""
    monkeypatch.chdir(tmp_path)
    base = tmp_path / 'base'
    base.mkdir()
    (base / '1Cv8.1CD').write_bytes(b'z' * 4096)
    b = {'name': 'fresh2_base', 'path': str(base), 'running_pids': {}}
    _n = [0]
    monkeypatch.setattr(mcp.time, 'strftime',
                        lambda fmt, tup=None: '20260101_0%d0000' % (_n.__setitem__(0, _n[0] + 1) or _n[0]))
    monkeypatch.setattr(mcp.time, 'time', lambda: 1767220800.0)   # снимок 01:00 + 40 мин
    d1, _ = mcp._snapshot_1cd(b, ['/UpdateDBCfg'], None)
    d2, _ = mcp._snapshot_1cd(b, ['/UpdateDBCfg'], None)
    assert d1 != d2
    assert len(list((tmp_path / 'data' / 'backups' / 'fresh2_base').iterdir())) == 2


def test_backup_fresh_min_config_off(tmp_path, monkeypatch):
    """backup_fresh_min=0 в config — свежесть отключена, снимок делается всегда."""
    import core.config as cc
    monkeypatch.setattr(cc, 'CONFIG_PATH', tmp_path / 'config.json')
    (tmp_path / 'config.json').write_text(
        json.dumps({'bases': {}, 'backup_fresh_min': 0}), encoding='utf-8')
    assert mcp._backup_fresh_min() == 0
