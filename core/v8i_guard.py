# -*- coding: utf-8 -*-
"""Сторож ibases.v8i: защита веб-баз от пересохранения файла платформой 1С.

Происшествие 2026-12-08: сеанс 1С, запущенный по /IBConnectionString на новой
файловой базе (agent-засев автоподписания), при закрытии зарегистрировал базу
в общий список и пересохранил ibases.v8i «по своей схеме» — у 14 веб-баз
пропали строки Connect=Ws=…, лончер перестал их показывать (секции-скелеты
с ID/Order без Connect).

Что делает сторож:
  * следит за mtime ibases.v8i; после изменения (писали платформа/стартер) —
    даёт файлу «устояться» и сверяет текущие секции с бэкапами ibases.v8i.bak-*;
  * если у секции сейчас нет Connect=, а в бэкапе был — возвращает строки
    Connect/WSA из самого свежего бэкапа, где они есть. Остальной текст файла
    не трогается; перед правкой — отдельный бэкап ibases.v8i.bak-guard-<ts>;
  * действия пишет в audit.log (action='v8i_guard') — тихо, если чинить
    нечего.

Ограничение по дизайну: сторож НЕ восстанавливает удалённые секции и НЕ
трогает секции, у которых Connect не было ни в одном бэкапе (легитимные
карточки без Connect он не замечает).
"""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from .paths import V8I_PATH as V8I

_HEADER = re.compile(r'^\[(.+)\][^\S\n]*(?:\r\n|\r|\n|$)', re.M)
_POLL_S = 5          # период опроса mtime
_SETTLE_S = 10       # ждать, пока файл перестанет меняться


def _read_text(p: Path) -> str:
    return p.read_bytes().decode('utf-8-sig', errors='replace')


def _sections(text: str) -> dict[str, list[str]]:
    """имя секции → строки тела (с окончаниями)."""
    out: dict[str, list[str]] = {}
    cur = None
    for ln in text.splitlines(True):
        m = re.match(r'^\[(.+)\]', ln)
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur is not None:
            out[cur].append(ln)
    return out


def _backups() -> list[Path]:
    return sorted(V8I.parent.glob('ibases.v8i.bak-*'),
                  key=lambda p: p.stat().st_mtime, reverse=True)


def check_and_restore() -> dict:
    """Разовый проход: вернуть потерянные Connect из бэкапов.

    Возвращает {'checked': N, 'restored': [имена], 'backup': имя_файла}.
    """
    if not V8I.exists():
        return {'checked': 0, 'restored': []}
    text = _read_text(V8I)
    cur = _sections(text)
    # кандидаты: секция есть, но Connect= в ней нет
    lost = {n for n, body in cur.items() if 'Connect=' not in ''.join(body)}
    if not lost:
        return {'checked': len(cur), 'restored': []}

    restore: dict[str, list[str]] = {}   # имя → строки Connect/WSA из бэкапа
    used_backup = None
    for bak in _backups():
        try:
            bak_secs = _sections(_read_text(bak))
        except OSError:
            continue
        for name in lost:
            if name in restore:
                continue
            bb = bak_secs.get(name, [])
            lines = [l for l in bb
                     if l.startswith(('Connect=', 'WSA='))]
            if lines:
                restore[name] = lines
                used_backup = bak.name
        if len(restore) == len(lost):
            break
    if not restore:
        return {'checked': len(cur), 'restored': []}

    # вставка: строки Connect/WSA — сразу после заголовка секции
    out: list[str] = []
    for ln in text.splitlines(True):
        m = re.match(r'^\[(.+)\]', ln)
        if m and m.group(1) in restore:
            out.append(ln)
            out.extend(restore[m.group(1)])
            continue
        out.append(ln)
    new_text = ''.join(out)

    raw = V8I.read_bytes()
    ts = datetime.now().strftime('%Y%m%d-%H%M%S')
    guard_bak = V8I.with_name(f'ibases.v8i.bak-guard-{ts}')
    guard_bak.write_bytes(raw)
    tmp = V8I.with_name('ibases.v8i.tmp-guard')
    bom = '\ufeff' if raw.startswith(b'\xef\xbb\xbf') else ''
    tmp.write_bytes((bom + new_text).encode('utf-8'))
    os.replace(tmp, V8I)

    try:
        from . import audit
        audit.log('v8i_guard', {'restored': sorted(restore),
                                'from_backup': used_backup})
    except Exception:                   # noqa: BLE001
        pass
    return {'checked': len(cur), 'restored': sorted(restore),
            'backup': used_backup}


def _watch():
    seen_mtime: float | None = None
    seen_size: int | None = None
    changed_at: float | None = None
    while True:
        try:
            if V8I.exists():
                st = V8I.stat()
                sig = (st.st_mtime, st.st_size)
                if sig != (seen_mtime, seen_size):
                    seen_mtime, seen_size = sig
                    changed_at = time.time()
                elif changed_at is not None and \
                        time.time() - changed_at >= _SETTLE_S:
                    changed_at = None
                    check_and_restore()
        except OSError:
            pass
        except Exception:               # noqa: BLE001
            pass
        time.sleep(_POLL_S)


def start():
    """Запустить поток-сторож (демон). Повторный вызов — no-op."""
    if not any(t.name == 'bl-v8i-guard' for t in threading.enumerate()):
        threading.Thread(target=_watch, daemon=True,
                         name='bl-v8i-guard').start()
