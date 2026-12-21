# -*- coding: utf-8 -*-
"""MCP-сервер внутри BaseLauncher (JSON-RPC 2.0 поверх POST /mcp).

Часть приложения: отдельного процесса не нужно, инструменты работают с тем же состоянием,
что и UI (ibases.v8i, data/config.json, живые сеансы 1С). Протокол — MCP `2025-06-18`
(совместим и с `2024-11-05`), транспорт — streamable HTTP без SSE: клиент делает POST,
получает application/json.

Для клиентов, которым нужен только stdio, в корне репозитория лежит `mcp_server.py` —
тонкий мост «stdio → http://127.0.0.1:8797/mcp».

Пароли наружу НЕ отдаются: в ответах только флаги `pwd_set`/`pwd_cfg_set`/`storage.pwd_set`.
"""
import re
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

from core import config, importer, launcher, loadxml, procs, v8i_writer
from core import ibcmdagent as ibagent

SERVER_NAME = 'baselauncher'
SERVER_VERSION = '1.0.0'
DEFAULT_PROTOCOL = '2025-06-18'
SUPPORTED_PROTOCOLS = ('2025-06-18', '2025-03-26', '2024-11-05')

# лимит ответа инструмента (символы текста content[0]): больше — обрезаем с пометкой
CHARACTER_LIMIT = 25000


# ---------------------------------------------------------------- утилиты
def _text(obj) -> dict:
    return {'content': [{'type': 'text',
                         'text': json.dumps(obj, ensure_ascii=False, indent=1)}]}


def _err(msg: str) -> dict:
    return {'content': [{'type': 'text', 'text': str(msg)}], 'isError': True}


def _state() -> dict:
    return importer.build_state()


def _where(b: dict) -> str:
    """Строка «где лежит» для компактного вывода."""
    return b.get('path') or b.get('ws') or (
        f"{b.get('server')}\\{b.get('ref')}" if b.get('server') else b.get('connect') or '')


def _resolve(state: dict, ref: str) -> dict:
    """guid | точное имя | уникальная подстрока имени. Ошибка — ValueError с подсказкой."""
    ref = (ref or '').strip()
    if not ref:
        raise ValueError('укажите базу: guid или имя')
    b = importer.find_base(state, ref)
    if b:
        return b
    low = ref.lower()
    hits = [x for x in state['bases'] if low in (x.get('name') or '').lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f'база не найдена: {ref}')
    names = '; '.join(f"{x['name']} ({x['guid']})" for x in hits[:10])
    raise ValueError(f'под «{ref}» подходит {len(hits)} баз — уточните: {names}')


def _brief(b: dict) -> dict:
    d = {
        'guid': b['guid'], 'name': b['name'], 'folder': b.get('folder') or '/',
        'where': _where(b),
        'kind': 'web' if b.get('ws') else ('file' if b.get('path') else 'server'),
        'family': b.get('family') or '', 'exe': b.get('exe') or '',
        'has_designer': bool(b.get('has_designer')),
        'default_mode': b.get('default_mode') or '',
        'running': b.get('running_modes') or [],
        'fav': bool(b.get('fav')),
        'last_launch': b.get('last_launch') or '', 'launches': b.get('launches') or 0,
    }
    if b.get('path_ok') is False:
        d['missing'] = b.get('path_info') or 'нет папки базы'
    if b.get('exe_ok') is False:
        d['exe_missing'] = True
    return d


def _full(b: dict) -> dict:
    d = _brief(b)
    d.update({
        'connect': b.get('connect') or '',
        'path_ok': b.get('path_ok'), 'path_info': b.get('path_info') or '',
        'exe_ok': b.get('exe_ok'), 'exe_src': b.get('exe_src') or '',
        'thin': bool(b.get('thin')),
        'user': b.get('user') or '',
        'user_cfg': b.get('user_cfg') or '',
        'pwd_set': bool(b.get('pwd')), 'pwd_cfg_set': bool(b.get('pwd_cfg')),
        'pwd_note': b.get('pwd_note') or '',
        'settled_in_config': bool(b.get('our')),
        'extra_keys': b.get('extra_keys') or [],
        'storage': {
            'dir': (b.get('storage') or {}).get('dir') or '',
            'user': (b.get('storage') or {}).get('user') or '',
            'pwd_set': bool((b.get('storage') or {}).get('pwd')),
        },
        'running_pids': b.get('running_pids') or {},
        'running_win': b.get('running_win') or {},
        'launch_day': b.get('launch_day') or '',
        'descr': b.get('descr') or '',
    })
    return d


def _mask(cmd: str) -> str:
    """Не отдавать пароли в командной строке/строке подключения (тикет #16, core.secretmask)."""
    from core.secretmask import mask_secrets
    return mask_secrets(cmd)


def t_launch_params(a: dict) -> dict:
    """Параметры запуска базы для всех случаев — чтобы не гадать, как её поднимать.

    Возвращает по режимам (enterprise/designer) точную командную строку (пароли замаскированы),
    тип подключения (file/server/web), нужен ли /N /P (или база без пароля — тогда ключей нет),
    строку для COM-коннектора и ключи конфигуратора с хранилищем.
    """
    st = _state()
    b = _resolve(st, a.get('base'))
    conn = (b.get('connect') or '').strip()
    kind = 'web' if b.get('ws') else ('server' if conn.lower().replace(' ', '').startswith(('srv=', 'srvr=')) or ';ref=' in conn.lower() else 'file')
    user = b.get('user') or ''
    has_pwd = bool(b.get('pwd') or b.get('pwd_cfg'))
    out = {'ok': True, 'base': b['name'], 'guid': b['guid'], 'connect_type': kind,
           'connect': _mask(conn), 'user': user, 'password': 'есть (не показываем)' if has_pwd
           else 'нет — база запускается БЕЗ /P (аутентификация ОС или пустой пароль)',
           'exe': b.get('exe') or '', 'platform_version': b.get('version') or '',
           'ws': b.get('ws') or '', 'running_pids': b.get('running_pids') or {}}
    modes = {}
    for mode in ('enterprise', 'designer'):
        try:
            cmd, _ = _build_cmd(dict(b), {'mode': mode})
            modes[mode] = {'cmd': _mask(cmd), 'available': True}
        except ValueError as e:
            modes[mode] = {'available': False, 'why': str(e)}
    out['modes'] = modes
    # COM-коннектор: строка подключения
    if kind == 'file':
        m = re.search(r'File="([^"]+)"', conn)
        out['com_connect'] = f'File="{m.group(1)}"' if m else conn
    elif kind == 'server':
        out['com_connect'] = conn        # Srvr=...;Ref=... подходит как есть
    else:
        out['com_connect'] = None
        out['com_note'] = 'веб-базы (ws=) через COM-коннектор не подключаются'
    stg = b.get('storage') or {}
    if stg.get('dir'):
        out['storage'] = {'dir': stg['dir'], 'user': stg.get('user') or '',
                          'password': 'есть (не показываем)' if stg.get('pwd') or stg.get('password') else 'нет',
                          'note': 'ключи конфигуратора: /ConfigurationRepositoryF /ConfigurationRepositoryN /P — '
                                  'launch сам их подставит для designer'}
    else:
        out['storage'] = {'dir': '', 'note': 'хранилище не подключено'}
    out['notes'] = [
        'запускать лучше инструментом launch_base — он сам собирает команду, ждёт фокус и логирует',
        'ключи /AppAutoCheckMode /AppAutoCheckVersion подставляются автоматически (автоподбор версии платформы для серверных баз)',
        'если пользователь не задан и пароля нет — 1С возьмёт пользователя ОС или откроет окно выбора',
        'пользователь без пароля: по умолчанию /N без /P (платформа подставляет пустой пароль); '
        'launch_base/run_batch с empty_password=true передадут явный /P "" — тоже корректный вариант',
    ]
    return _text(out)


# ---------------------------------------------------------------- инструменты
def t_status(_a: dict) -> dict:
    st = _state()
    return _text({
        'server': {'name': SERVER_NAME, 'version': SERVER_VERSION},
        'config_path': st.get('config_path'),
        'bases': len(st['bases']), 'folders': len(st['folders']),
        'platforms': len(st['platforms']),
        'sessions': len(st.get('sessions') or []),
        'defaults': st.get('defaults') or {},
        'generated_at': st.get('generated_at'),
    })


def t_list_bases(a: dict) -> dict:
    st = _state()
    q = (a.get('query') or '').strip().lower()
    folder = (a.get('folder') or '').strip().lower()
    fam = (a.get('family') or '').strip()
    running_only = bool(a.get('running_only'))
    limit = int(a.get('limit') or 100)
    out = []
    for b in st['bases']:
        if fam and (b.get('family') or '') != fam:
            continue
        if folder and not (b.get('folder') or '/').lower().startswith(folder.rstrip('/') or '/'):
            continue
        if running_only and not (b.get('running_modes') or []):
            continue
        if q:
            hay = ' '.join(str(b.get(k) or '') for k in
                           ('name', 'descr', 'path', 'ws', 'server', 'ref', 'folder')).lower()
            if q not in hay:
                continue
        out.append(_brief(b))
    has_more = len(out) > limit
    return _text({'count': len(out), 'shown': min(len(out), limit),
                  'has_more': has_more,
                  'truncated': has_more,
                  'truncation_message': ('показаны первые %d из %d — сузьте query/folder/family '
                                         'или увеличьте limit' % (limit, len(out))) if has_more else '',
                  'bases': out[:limit]})


def t_get_base(a: dict) -> dict:
    st = _state()
    b = _resolve(st, a.get('base'))
    return _text(_full(b))


def t_add_base(a: dict) -> dict:
    name = (a.get('name') or '').strip()
    folder = (a.get('folder') or '/').strip() or '/'
    path = (a.get('path') or '').strip()
    server = (a.get('server') or '').strip()
    ref = (a.get('ref') or '').strip()
    if not name:
        return _err('укажите имя базы')
    if path:
        connect = 'File="%s"' % path.rstrip('\\/')
    elif server and ref:
        connect = 'Srvr="%s";Ref="%s"' % (server, ref)
    else:
        return _err('нужен path (файловая база) либо server + ref (серверная)')
    try:
        guid = v8i_writer.add_base(name, connect, folder)
    except ValueError as e:
        return _err(e)
    st = _state()
    return _text({'ok': True, 'guid': guid, 'base': _brief(importer.find_base(st, guid) or {}),
                  'note': 'записано в ibases.v8i — 1С увидит базу в своём списке'})


def t_add_folder(a: dict) -> dict:
    name = (a.get('name') or '').strip()
    parent = (a.get('parent') or '/').strip() or '/'
    if not name:
        return _err('укажите имя папки')
    try:
        guid = v8i_writer.add_folder(name, parent)
    except ValueError as e:
        return _err(e)
    st = _state()
    return _text({'ok': True, 'guid': guid, 'folders': len(st['folders']),
                  'path': ('' if parent == '/' else parent) + '/' + name})


def t_base_cache(a: dict) -> dict:
    """Размеры либо очистка кэша базы: what=info|user|program|both."""
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    if not b:
        return _err('база не найдена: %s' % (a.get('base') or ''))
    what = str(a.get('what') or 'info').strip().lower()
    from core import cache as _cache
    if what in ('info', '', 'size'):
        info = _cache.base_info(b['guid'])
        return _text({'base': b['name'], 'guid': b['guid'], 'running': bool(b.get('running')), **info})
    try:
        res = _cache.clear_base(b['guid'], what)
    except ValueError as e:
        return _err(e)
    res['base'] = b['name']
    res['running'] = bool(b.get('running'))
    return _text(res)


def t_move_base(a: dict) -> dict:
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    if not b:
        return _err('база не найдена: %s' % (a.get('base') or ''))
    folder = str(a.get('folder') or '/').strip() or '/'
    try:
        r = v8i_writer.move(b['guid'], folder)
    except ValueError as e:
        return _err(e)
    importer._BASES_CACHE.clear()
    st = _state()
    path = [f for f in st['folders']
            if (('' if (f.get('folder') or '/') == '/' else f['folder']) + '/' + f['name']) == folder]
    return _text({'ok': True, 'name': r['name'], 'from': r['from'], 'to': r['to'],
                  'guid': b['guid'], 'folder_guid': (path[0]['guid'] if path else None),
                  'bases': len(st['bases'])})


def t_delete_base(a: dict) -> dict:
    st = _state()
    ref = (a.get('base') or '').strip()
    try:
        b = _resolve(st, ref)
    except ValueError:
        # не база — возможно, папка дерева (у неё тоже есть guid-секция в ibases.v8i)
        f = _find_folder(st, ref)
        if not f:
            raise
        b = f
    try:
        name = v8i_writer.delete(b['guid'])
    except ValueError as e:
        return _err(e)
    return _text({'ok': True, 'deleted': name, 'guid': b['guid'],
                  'kind': b.get('kind') or 'base'})


def _find_folder(state: dict, ref: str):
    """Папка дерева по полному пути, имени или уникальной подстроке пути."""
    ref = (ref or '').strip().strip('/')
    if not ref:
        return None
    low = ref.lower()
    rows = []
    for f in state.get('folders') or []:
        parent = f.get('folder') or '/'
        p = ('' if parent == '/' else parent) + '/' + f['name']
        rows.append((p, f))
    exact = [f for p, f in rows if p.lower() == '/' + low or f['name'].lower() == low]
    if len(exact) == 1:
        return _folder_dict(exact[0])
    hits = [_folder_dict(f) for p, f in rows if low in p.lower()]
    return hits[0] if len(hits) == 1 else None


def _folder_dict(f: dict) -> dict:
    parent = f.get('folder') or '/'
    return {'guid': f['guid'], 'name': f['name'],
            'path': ('' if parent == '/' else parent) + '/' + f['name'], 'kind': 'folder'}


def _build_cmd(b: dict, a: dict):
    """Собрать команду. Логика повторяет REST-слой (exe по режиму, пароль из конфига)."""
    mode = a.get('mode') or 'enterprise'
    extra = a.get('extra_keys') or []
    if a.get('platform') and not a.get('exe'):      # разовый запуск конкретной версией платформы
        a = dict(a)
        a['exe'] = _platform_exe(_state(), a['platform'], mode)
        if not a['exe']:
            raise ValueError('платформа %r не найдена' % a['platform'])
    storage = a.get('storage') if a.get('storage') is not None else (b.get('storage') or {})
    user = a.get('user') or b.get('user') or ''
    pwd = (a.get('pwd') or '').strip()
    if not pwd:
        pwd = (b.get('pwd_cfg') or b.get('pwd') or '') if mode == 'designer' \
            else (b.get('pwd') or b.get('pwd_cfg') or '')
    if mode == 'designer' and b.get('has_designer') is False:
        raise ValueError('веб-база: конфигуратора у сайта нет' if b.get('ws')
                         else 'у платформы только тонкий клиент — конфигуратора нет')
    exe = a.get('exe') or b.get('exe') or ''
    if b.get('ws') and not a.get('exe'):
        if mode == 'enterprise' and exe and not exe.lower().endswith('1cv8c.exe'):
            alt = Path(exe).with_name('1cv8c.exe')
            if alt.is_file():
                exe = str(alt)
        elif mode == 'designer' and exe and exe.lower().endswith('1cv8c.exe'):
            alt = Path(exe).with_name('1cv8.exe')
            if alt.is_file():
                exe = str(alt)
    if not exe or not Path(exe).is_file():
        raise ValueError(f'exe платформы не найден: {exe or "(не определён)"}')
    p = (b.get('path') or '').strip()
    if p and not Path(p).is_dir():
        raise ValueError(f'папки базы нет на диске: {p}')
    return launcher.build_cmd(exe, mode, b['connect'], extra, storage, user, pwd,
                              empty_pwd_explicit=bool(a.get('empty_password'))), mode


def _check_execute(extra) -> str | None:
    for k in extra or []:
        s = str(k).strip()
        if not s.lower().startswith('/execute'):
            continue
        p = s[len('/execute'):].strip().strip('"')
        if not p:
            return 'пустой путь в /Execute'
        if not Path(p).is_file():
            return f'файл обработки не найден: {p}'
        if Path(p).suffix.lower() not in ('.epf', '.erf'):
            return f'/Execute ждёт .epf или .erf, а не {Path(p).suffix or "(без расширения)"}'
    return None


def _slice_log(path: Path, limit: int = 6000) -> str:
    """Прочитать /Out-файл 1С: UTF-8 с BOM, иначе cp1251. Длинный — хвост."""
    if not path.is_file():
        return ''
    raw = path.read_bytes()
    for enc in ('utf-8-sig', 'utf-16', 'cp1251'):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        txt = raw.decode('utf-8', 'replace')
    txt = txt.replace('\r\n', '\n').strip()
    return txt if len(txt) <= limit else '…\n' + txt[-limit:]


def _journal_path(guid: str) -> Path:
    from core.paths import DATA_DIR
    return Path(DATA_DIR) / 'manifests' / (guid + '.changes.json')


def _journal_read(guid: str) -> dict:
    try:
        j = json.loads(_journal_path(guid).read_text(encoding='utf-8'))
        if isinstance(j, dict):
            j.setdefault('entries', [])
            return j
    except (OSError, ValueError):
        pass
    return {'entries': []}


def _journal_add(guid: str, entry: dict) -> None:
    """Дописать запись журнала загрузок базы (рядом с манифестом, <guid>.changes.json)."""
    j = _journal_read(guid)
    j['entries'].append(entry)
    j['entries'] = j['entries'][-200:]            # журнал не растёт бесконечно
    p = _journal_path(guid)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding='utf-8')
        tmp.replace(p)
    except OSError:
        pass                                     # журнал — не критично для команды


def _repo_version_from_log(log):
    """Ревизия хранилища из /Out-лога («Версия 5», «версии №12», «Версией 3») → int|null."""
    m = re.findall(r'[Вв]ерси\w*\s*№?\s*(\d+)', log or '')
    return int(m[-1]) if m else None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(65536), b''):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return ''


def _git(dirpath, *args, timeout: float = 30.0):
    """git -C <dir> … → (exit, вывод stdout+stderr)."""
    import subprocess
    try:
        r = subprocess.run(['git', '-C', str(dirpath), *args],
                           capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return r.returncode, ((r.stdout or '') + (r.stderr or '')).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)


def _git_status_names(dirpath) -> list:
    """Изменённые/новые/удалённые файлы рабочей копии (git status --porcelain).

    -uall — новые каталоги разворачиваются в файлы (иначе схлопываются в 'dir/');
    core.quotepath=false — кириллица в путях без октет-экранирования.
    """
    code, out = _git(dirpath, '-c', 'core.quotepath=false', 'status', '--porcelain', '-uall')
    if code != 0:
        return []
    names = []
    for line in out.splitlines():
        line = line.rstrip('\r')
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0] and not parts[0].startswith('##'):
            p = parts[1].strip('"')
            if ' -> ' in p:
                p = p.split(' -> ')[-1]
            names.append(p)
    return names


def _objects_xml(objs: list) -> str:
    """XML для -objects хранилища: <Objects><Object fullName="…"/>…</Objects>.

    «Конфигурация» — особый случай (тег <Configuration/>, без fullName). Имена —
    отсортированный уникальный список: платформа не принимает плоский -list
    («Ошибка разбора XML»), а дубли в XML ей тоже ни к чему.
    """
    lines = ['<Objects xmlns="http://v8.1c.ru/8.3/config/objects" version="1.0">']
    for n in sorted(set(objs)):
        if n.lower() in ('конфигурация', 'configuration'):
            lines.append('    <Configuration includeChildObjects="false"/>')
        else:
            lines.append(f'    <Object fullName="{n}" includeChildObjects="true"/>')
    lines.append('</Objects>')
    return '\n'.join(lines) + '\n'


def t_git_baseline(a: dict) -> dict:
    """Сделать каталог XML-выгрузки git-репозиторием: ветка xml-state, коммит baseline.

    Дальше контроль изменений — git status/diff: фантомные правки платформы (макеты/формы
    при загрузке поддерева) видны до помещения в хранилище.
    """
    st = _state()
    b = _resolve(st, a.get('base'))
    root = (a.get('root') or '').strip().strip('"')
    if not root:
        root = str(((b.get('our') or {}).get('dump_dir') or '')).strip()
    if not root:
        jr = _journal_read(b['guid'])
        if jr['entries']:
            root = str(jr['entries'][-1].get('src') or '')
    if not root:
        return _err('укажите root (каталог XML-выгрузки) или задайте базе dump_dir')
    src = Path(root)
    if not src.is_dir():
        return _err('каталога нет: %s' % src)
    if (src / '.git').is_dir():
        code, out = _git(src, 'log', '--oneline', '-1')
        code2, stat = _git(src, 'status', '--porcelain')
        dirty = [l for l in stat.splitlines() if l.strip()]
        return _text({'base': b['name'], 'src': str(src), 'already_repo': True,
                      'head': out, 'dirty_count': len(dirty)})
    code, out = _git(src, 'init', '-b', 'xml-state')
    if code != 0:
        return _err('git init: %s' % out)
    _git(src, 'add', '-A')
    msg = 'baseline %s — выгрузка XML базы «%s»' % (time.strftime('%Y-%m-%d %H:%M'), b['name'])
    code, out = _git(src, '-c', 'user.name=BaseLauncher', '-c', 'user.email=baselauncher@local',
                      'commit', '-m', msg)
    if code != 0 and 'nothing to commit' not in out:
        return _err('git commit: %s' % out)
    code, head = _git(src, 'log', '--oneline', '-1')
    return _text({'base': b['name'], 'src': str(src), 'ok': True, 'branch': 'xml-state',
                  'head': head, 'message': msg})


def _base_platform_tag(b: dict) -> str:
    """Платформа базы для чекеров: '8.3' / '8.5' / 'mobile' / 'any'.

    Версия из b['platform'] (напр. 8.3.24.1368 → '8.3'); мобильные базы помечаются
    флагом mobile в our-настройках базы (или версией с 'mobile' в строке).
    """
    our = b.get('our') or {}
    if our.get('mobile'):
        return 'mobile'
    ver = str(b.get('platform') or '') + str(our.get('platform') or '')
    if 'mobile' in ver.lower():
        return 'mobile'
    if ver.startswith('8.5'):
        return '8.5'
    if ver.startswith('8.3'):
        return '8.3'
    return 'any'


def _run_form_checkers(b: dict, root: Path, files: list, list_file: str, skip=None) -> tuple:
    """Чекеры форм из настроек программы, отобранные по платформе базы.

    files — rel-пути заливаемых файлов; прогоняются только Form.xml. Подстановки в команде:
      {file} — конкретный Form.xml (чекер запускается на каждый файл отдельно);
      {batchfile} {root} {dump} — пакетный запуск: список заливаемых форм, корень исходников,
      путь к XML-дампу базы (поле dump у чекера).
    Возвращает (ok, отчёт): ok=False — только для mode=block с ошибками (exit != 0).
    """
    import subprocess
    import shlex
    from core import config
    if skip:
        return True, ''
    forms = [f for f in files if str(f).endswith('Form.xml')]
    if not forms:
        return True, ''
    chks = config.checkers_list(platform=_base_platform_tag(b))
    if not chks:
        return True, ''
    # пакетный файл для {batchfile}: abs-пути заливаемых Form.xml, по одному в строке
    batch_file = ''
    try:
        batch_file = str(root / '.checker_batch.txt')
        Path(batch_file).write_text('\n'.join(str((root / f).resolve()) for f in forms) + '\n',
                                     encoding='utf-8')
    except OSError:
        batch_file = ''
    ok, parts = True, []
    for c in chks:
        tmpl = (c.get('command') or '').strip()
        if not tmpl or '<путь' in tmpl:
            parts.append(f"[{c.get('name')}] команда не прописана (настройки программы)")
            continue
        try:
            if '{file}' in tmpl:
                # пофайловый чекер: один запуск на каждый Form.xml
                outs = []
                for f in forms:
                    cmd = tmpl.replace('{file}', '"%s"' % (root / f))
                    p = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                       timeout=180, cwd=str(root))
                    if p.returncode != 0:
                        tail = (p.stdout or '')[-1500:] + (p.stderr or '')[-800:]
                        outs.append('%s → exit %s%s' % (f, p.returncode,
                                                        (':\n' + tail) if tail.strip() else ''))
                if outs:
                    parts.append('[%s] ОШИБКИ:\n%s' % (c.get('name'), '\n'.join(outs)))
                    if c.get('mode') == 'block':
                        ok = False
            else:
                cmd = (tmpl.replace('{batchfile}', '"%s"' % batch_file)
                           .replace('{root}', '"%s"' % root)
                           .replace('{dump}', '"%s"' % (c.get('dump') or '')))
                p = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                   timeout=300, cwd=str(root))
                out = (p.stdout or '') + (p.stderr or '')
                if p.returncode != 0:
                    parts.append('[%s] exit %s:\n%s' % (c.get('name'), p.returncode, out[-2500:]))
                    if c.get('mode') == 'block':
                        ok = False
                elif out.strip():
                    parts.append('[%s] предупреждение:\n%s' % (c.get('name'), out[-1500:]))
        except subprocess.TimeoutExpired:
            parts.append('[%s] таймаут' % c.get('name'))
            if c.get('mode') == 'block':
                ok = False
        except OSError as e:
            parts.append('[%s] не запустился: %s' % (c.get('name'), e))
    return ok, '\n'.join(parts)


def t_run_batch(a: dict) -> dict:
    """Пакетная команда Конфигуратора: запустить, дождаться выхода, вернуть код и /Out.

    Для DumpCfg / LoadConfigFromFiles / ConfigurationRepository* / UpdateDBCfg — того, что
    в интерактивном запуске не дождаться: launcher.launch() возвращает PID и отпускает окно,
    а здесь процесс ждётся и его результат (exit code + сообщения 1С) отдаётся вызывающему.
    """
    import subprocess
    st = _state()
    b = _resolve(st, a.get('base'))
    keys = [str(k) for k in (a.get('extra_keys') or []) if str(k).strip()]
    if not keys:
        return _err('extra_keys пуст: укажите ключи Конфигуратора, например '
                    '["/DumpCfgD:\\\\temp\\\\base.cf"] или '
                    '["/ConfigurationRepositoryUpdateCfg"]')
    # --- объекты хранилища: список полных имён (Catalog.X, ОбщийМодуль.X) ---
    # сервер сам собирает XML <Objects ...><Object fullName="..."/></Objects> (плоский список
    # платформа не принимает: "Ошибка разбора XML: Document is empty") и дописывает
    # -objects <файл> СРАЗУ за последним ключом extra_keys (обычно /ConfigurationRepositoryLock
    # или /ConfigurationRepositoryUnLock) — между командой и -objects не должно быть других ключей.
    # XML кладём в папку дампа базы (dump_dir), иначе во временный каталог.
    objs = [str(o).strip() for o in (a.get('objects') or []) if str(o).strip()]
    obj_file = (a.get('objects_file') or '').strip()
    if objs and not obj_file:
        dd = str(((b.get('our') or {}).get('dump_dir') or '')).strip()
        try:
            base_dir = Path(dd) if dd else Path(tempfile.gettempdir())
            base_dir.mkdir(parents=True, exist_ok=True)
            obj_file = str(base_dir / 'repository_objects.xml')
            lines = ['<Objects xmlns="http://v8.1c.ru/8.3/config/objects" version="1.0">']
            for n in sorted(set(objs)):
                if n.lower() in ('конфигурация', 'configuration'):
                    lines.append('    <Configuration includeChildObjects="false"/>')
                else:
                    lines.append(f'    <Object fullName="{n}" includeChildObjects="true"/>')
            lines.append('</Objects>')
            Path(obj_file).write_text('\n'.join(lines) + '\n', encoding='utf-8')
        except OSError:
            obj_file = ''
    if obj_file:
        keys.append(f'-objects "{obj_file}"')
    # --- частичная загрузка: files — rel-пути или имена объектов («Справочник.X») ---
    # разворачиваются в файлы (+поддерево) от root (по умолчанию dump_dir/git_dir базы).
    # Платформенный синтаксис частичной загрузки (проверен на 8.5.1, база под хранилищем):
    #   /LoadConfigFromFiles "<dir>" -listFile "<list.txt>" -partial -updateConfigDumpInfo -Format Hierarchical
    # НЕ «-files p1,p2» — такого ключа у конфигуратора нет. Служебные файлы состояния
    # поддержки (ConfigDumpInfo.xml, ParentConfigurations.bin) частично не грузятся —
    # исключаем, как db-load-xml.
    fls = [str(x).strip() for x in (a.get('files') or []) if str(x).strip()]
    if fls:
        from core import loadxml
        import re as _re
        # root: аргумент → каталог из ключа /LoadConfigFromFiles<dir> → dump_dir → git_dir
        froot = (a.get('root') or '').strip().strip('"')
        if not froot:
            for k in keys:
                m = _re.match(r'/LoadConfigFromFiles"?([^"]+?)"?\s*$', str(k))
                if m:
                    froot = m.group(1)
                    break
        if not froot:
            froot = str(((b.get('our') or {}).get('dump_dir') or '')).strip() \
                or str(((b.get('our') or {}).get('git_dir') or '')).strip()
        if not froot:
            return _err('для files укажите root (каталог XML-исходников) или задайте у базы '
                        'dump_dir/git_dir')
        fsrc = Path(froot)
        sub = fsrc / loadxml._safe_name(b['name'])
        fsrc = sub if sub.is_dir() else fsrc
        if not fsrc.is_dir():
            return _err('каталога нет: %s' % fsrc)
        exp = []
        for x in fls:
            if (fsrc / x).is_file():
                exp.append(x.replace('\\', '/'))
        if len(exp) < len(fls):
            exp += [p for p in loadxml.expand_objects(fsrc, fls) if p not in exp]
        if not exp:
            return _err('ни один из files не найден в %s (проверьте имена/типы объектов)' % fsrc)
        # служебные файлы состояния поддержки частично не грузятся — исключаем
        import re as _re2
        sup = _re2.compile(r'ParentConfigurations\.bin$|(^|[\\/])ConfigDumpInfo\.xml$')
        before = len(exp)
        exp = [p for p in exp if not sup.search(p)]
        if not exp:
            return _err('в списке только служебные файлы поддержки (ConfigDumpInfo.xml/'
                        'ParentConfigurations.bin) — они частично не грузятся; смена поддержки '
                        'только полной загрузкой')
        # список файлов для -listFile: utf-8-sig, rel-пути через /
        dd = str(((b.get('our') or {}).get('dump_dir') or '')).strip()
        try:
            base_dir = Path(dd) if dd else Path(tempfile.gettempdir())
            base_dir.mkdir(parents=True, exist_ok=True)
            list_file = str(base_dir / 'load_list.txt')
            Path(list_file).write_text('\n'.join(exp) + '\n', encoding='utf-8-sig')
        except OSError as e:
            return _err('не удалось записать список файлов: %s' % e)
        # --- чекеры форм из настроек программы (по платформе базы): 8.3 / 8.5 / mobile ---
        ok_ch, rep = _run_form_checkers(b, fsrc, exp, list_file, a.get('skip_checkers'))
        if not ok_ch:
            return _err('СТОП: чекеры форм нашли ошибки (mode=block). %s '
                        '(skip_checkers=true, чтобы проигнорировать)' % rep)
        if rep:
            keys_extra_note = rep   # предупреждения — в отчёт инструмента
        else:
            keys_extra_note = ''
        keys += [f'-listFile "{list_file}"', '-partial', '-updateConfigDumpInfo']
        if not any(k.lower().startswith('-format') for k in keys):
            keys.append('-Format')
            keys.append('Hierarchical')
        skipped_support = before - len(exp)
        loaded_src, loaded_files = fsrc, list(exp)   # для журнала загрузок
        # --- верификация перед загрузкой (git-режим): в рабочей копии не должно быть
        #     изменений ВНЕ разрешённого списка загрузки — фантомные правки платформы
        #     (макеты/формы при загрузке поддерева) ловятся ДО помещения в хранилище ---
        if (fsrc / '.git').is_dir() and not a.get('allow_extra_files'):
            extras = sorted(set(_git_status_names(fsrc)) - set(exp))
            if extras:
                return _err('СТОП: в git-рабочей копии %s изменены файлы вне списка -files '
                            '(фантомные правки?): %s. Уберите лишние правки, расширьте files '
                            'или передайте allow_extra_files=true' % (fsrc, extras[:20]))
    else:
        loaded_src, loaded_files, skipped_support, list_file = None, [], 0, ''
        keys_extra_note = ''
    out_path = (a.get('out') or '').strip()
    if not out_path:
        # папка дампа базы (v0.38.4): туда по умолчанию пишем /Out, чтобы сообщения 1С не терялись
        dd = str(((b.get('our') or {}).get('dump_dir') or '')).strip()
        if dd:
            try:
                Path(dd).mkdir(parents=True, exist_ok=True)
                out_path = str(Path(dd) / 'run_batch_out.txt')
            except OSError:
                out_path = ''
    if out_path:
        keys.append(f'/Out"{out_path}"')
    if a.get('disable_dialogs', True) and not any('/disablestartupdialogs' in k.lower() for k in keys):
        keys.append('/DisableStartupDialogs')
    pids = (b.get('running_pids') or {}).get('designer')
    if pids and not a.get('allow_running'):
        return _text({'ok': False, 'already_running': True, 'pid': pids, 'mode': 'designer',
                      'message': f'база открыта в Конфигураторе (PID {pids}); монопольные операции '
                                 f'упадут. Закройте сеанс или передайте allow_running=true'})
    timeout = max(30.0, min(float(a.get('timeout') or 1800), 7200.0))
    cmd, mode = _build_cmd(b, {'mode': 'designer', 'extra_keys': keys,
                               # креды ИБ: аргументы → сохранённые у базы (set_credentials).
                               # Без них база с пользователями ИБ падает:
                               # «Пользователь ИБ не идентифицирован» (exit 1, 3–6 с)
                               'user': a.get('user'), 'pwd': a.get('pwd'),
                               'platform': a.get('platform'),
                               'empty_password': a.get('empty_password')})
    # --- авто-бэкап перед ПИШУЩИМИ операциями (тикет #4): копия 1Cv8.1CD (+*.cfl) ---
    # Только для файловых баз и только когда ключи меняют конфигурацию/БД —
    # на /Dump* и прочие чтения бэкап не делаем (гигабайты копий ни к чему).
    try:
        backup_dir, backup_note = _snapshot_1cd(b, keys, a.get('backup'))
    except _StopRun as e:
        return _err(str(e))
    t0 = time.time()
    try:
        p = subprocess.run(cmd, timeout=timeout, capture_output=True)
        code = p.returncode
        timed_out = False
    except subprocess.TimeoutExpired:
        code, timed_out = -1, True
    log_txt = _slice_log(Path(out_path)) if out_path else ''
    # --- журнал загрузок: успешная загрузка через /LoadConfigFromFiles — что именно легло в базу ---
    if code == 0 and not timed_out and loaded_files and loaded_src:
        vers = _repo_version_from_log(log_txt)
        _journal_add(b['guid'], {
            'ts': time.strftime('%Y-%m-%d %H:%M:%S'),
            'base': b['name'],
            'cmd': _mask(cmd)[:400],
            'src': str(loaded_src),
            'files': {p: _sha256(loaded_src / p) for p in loaded_files[:500]},
            'repo_version': vers,
            'exit': code, 'seconds': int(time.time() - t0),
        })
    return _text({'ok': code == 0 and not timed_out, 'exit': code, 'timed_out': timed_out,
                  'seconds': int(time.time() - t0), 'base': b['name'], 'mode': mode,
                  'out_file': out_path, 'log': log_txt, 'cmd': _mask(cmd),
                  'backup_dir': backup_dir or None, 'backup_note': backup_note,
                  'checker_warnings': keys_extra_note or None,
                  **({'files_loaded': len(loaded_files), 'skipped_support': skipped_support,
                      'list_file': list_file} if loaded_files else {})})


# ---------------- тикет #4: бэкап, привязка хранилища, создание базы, пайплайн ----------------

_WRITE_KEYS = ('loadconfigfromfiles', 'updatedbcfg', 'updatecfg', 'configurationrepositorycommit',
               'configurationrepositorybindcfg')


_BACKUP_KEEP = 5     # сколько последних снимков на базу хранить (default, переопределяется config backup_keep)
_BACKUP_MAX_GB = 10  # бюджет места на снимки одной базы (default, config backup_max_gb; 0 = без лимита)
_BACKUP_FRESH_MIN = 30  # не делать новый снимок, если предыдущий моложе N минут (config backup_fresh_min; 0 = всегда делать)


def _backup_settings(keep=None, max_gb=None) -> tuple:
    """Настройки ротации: явные аргументы > config.json (backup_keep/backup_max_gb) > дефолты."""
    try:
        cfg = config.load()
    except Exception:
        cfg = {}
    if keep is None:
        keep = cfg.get('backup_keep', _BACKUP_KEEP)
    if max_gb is None:
        max_gb = cfg.get('backup_max_gb', _BACKUP_MAX_GB)
    try:
        keep = int(keep)
    except (TypeError, ValueError):
        keep = _BACKUP_KEEP
    try:
        max_gb = float(max_gb or 0)
    except (TypeError, ValueError):
        max_gb = 0.0
    return max(keep, 1), max_gb


def _backup_fresh_min() -> int:
    """Сколько минут снимок считается «свежим» (повторный не делается)."""
    try:
        cfg = config.load()
    except Exception:
        cfg = {}
    try:
        v = int(cfg.get('backup_fresh_min', _BACKUP_FRESH_MIN))
    except (TypeError, ValueError):
        v = _BACKUP_FRESH_MIN
    return max(v, 0)


def _dir_size(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob('*') if f.is_file())


def _prune_backups(base_name: str, keep=None, max_gb=None) -> list[str]:
    """Удалить старые снимки data/backups/<база>/<ts>.

    Критерии: (1) последних `keep` всегда остаются; (2) сверх этого — пока
    суммарный размер не влезает в `max_gb` ГБ (0 = без лимита места).
    Снимок перед пишущей операцией может быть гигабайтным (1Cv8.1CD 4.9 ГБ у
    bed1916_autosign_edt), и без ротации data/backups распух до 29 ГБ за сутки
    регулярных заливок (тикет #22). Возвращает список удалённых каталогов.
    """
    import shutil
    safe = ''.join(ch if ch.isalnum() or ch in '._-' else '_' for ch in base_name)[:60]
    root = Path('data/backups') / safe
    if not root.is_dir():
        return []
    keep, max_gb = _backup_settings(keep, max_gb)
    snaps = sorted((d for d in root.iterdir() if d.is_dir()),
                   key=lambda d: d.name, reverse=True)   # имя = ts, лексикографично
    budget = int(max_gb * (1 << 30)) if max_gb > 0 else 0
    removed = []
    # 1) count-лимит: всё старше последних `keep` — в сторону
    kept, old = snaps[:keep], snaps[keep:]
    for d in old:
        shutil.rmtree(d, ignore_errors=True)
        removed.append(str(d))
    # 2) size-лимит: если оставшиеся не влезают в бюджет — жертвуем самыми старыми
    if budget and kept:
        sizes = {d: _dir_size(d) for d in kept}
        total = sum(sizes.values())
        for d in sorted(kept, key=lambda x: x.name):          # oldest first
            if total <= budget:
                break
            shutil.rmtree(d, ignore_errors=True)
            removed.append(str(d))
            total -= sizes[d]
    return removed


def prune_all_backups() -> list[str]:
    """Профилактическая ротация по всем базам (при старте сервера, тикет #22)."""
    out = []
    root = Path('data/backups')
    if not root.is_dir():
        return out
    for d in root.iterdir():
        if d.is_dir():
            out += _prune_backups(d.name)
    return out


def _snapshot_1cd(b: dict, keys: list, backup_arg) -> tuple[str, str]:
    """Копия 1Cv8.1CD (+*.cfl) в data/backups/<база>/<ts>/ перед пишущей операцией.

    Делается только для файловых баз и только если в keys есть пишущие ключи
    (/LoadConfigFromFiles, /UpdateDBCfg, /UpdateCfg, /ConfigurationRepositoryCommit...).
    backup=False отключает. Отказ, если база запущена (живой 1Cv8.1CD копировать нельзя).
    Возвращает (backup_dir, note).
    """
    import shutil
    kl = ' '.join(str(k) for k in keys or []).lower()
    if backup_arg is False:
        return '', 'бэкап отключён (backup=false)'
    if not any(w in kl for w in _WRITE_KEYS):
        return '', 'операция читающая — бэкап не делался'
    pids = (b.get('running_pids') or {})
    live = (pids.get('designer') or []) + (pids.get('enterprise') or [])
    if live:
        raise _StopRun('база запущена (PID %s) — копия живого 1Cv8.1CD некорректна; '
                       'завершите сеансы или backup=false' % live[:4])
    bpath = (b.get('path') or '').strip()
    one_cd = Path(bpath) / '1Cv8.1CD' if bpath else None
    if not one_cd or not one_cd.is_file():
        return '', 'база серверная/веб или 1Cv8.1CD не найден — бэкап не делался'
    ts = time.strftime('%Y%m%d_%H%M%S')
    safe = ''.join(ch if ch.isalnum() or ch in '._-' else '_' for ch in b['name'])[:60]
    root = Path('data/backups') / safe
    dst = root / ts
    # дедуп (тикет #22): если 1Cv8.1CD не менялся с прошлого снимка (size+mtime
    # из meta.json совпадают) — hardlink вместо 4.9-ГБ copy2: ноль IO на диск
    st_src = one_cd.stat()
    # root может ещё не существовать (первый снимок базы) — iterdir без каталога
    # падал FileNotFoundError (баг 18085fb: mkdir перенесли ПОСЛЕ этой проверки)
    prev_dirs = (sorted((d for d in root.iterdir() if d.is_dir() and d != dst),
                        key=lambda d: d.name, reverse=True)
                 if root.is_dir() else [])
    # «свежий» снимок (тикет #22): при серии пишущих операций подряд (воркеры
    # канбана льют конфиг каждые несколько минут) новый снимок не делается, пока
    # предыдущий моложе backup_fresh_min минут — один снимок на серию, а не 4.9 ГБ на каждый вызов
    fresh_min = _backup_fresh_min()
    if fresh_min and prev_dirs:
        try:
            prev_ts = time.mktime(time.strptime(prev_dirs[0].name, '%Y%m%d_%H%M%S'))
            age_min = (time.time() - prev_ts) / 60
            if age_min < fresh_min:
                return str(prev_dirs[0]), ('свежий снимок %s (%.0f мин назад) — '
                                           'повторный не делался' % (prev_dirs[0].name, age_min))
        except ValueError:
            pass
    dst.mkdir(parents=True, exist_ok=True)
    linked = False
    if prev_dirs:
        try:
            meta = json.loads((prev_dirs[0] / 'meta.json').read_text(encoding='utf-8'))
            if (meta.get('size') == st_src.st_size
                    and meta.get('mtime_ns') == st_src.st_mtime_ns):
                os.link(prev_dirs[0] / '1Cv8.1CD', dst / '1Cv8.1CD')
                linked = True
        except (OSError, ValueError, json.JSONDecodeError):
            linked = False
    if not linked:
        shutil.copy2(one_cd, dst / '1Cv8.1CD')
    (dst / 'meta.json').write_text(json.dumps(
        {'size': st_src.st_size, 'mtime_ns': st_src.st_mtime_ns, 'linked': linked}),
        encoding='utf-8')
    for cfl in Path(bpath).glob('1Cv8*.cfl'):
        shutil.copy2(cfl, dst / cfl.name)
    if (dst / '1Cv8.1CD').stat().st_size != one_cd.stat().st_size:
        raise _StopRun('бэкап не сошёлся по размеру — операция не запускалась: %s' % dst)
    # ротация: старые снимки сверх backup_keep/backup_max_gb — в сторону
    pruned = _prune_backups(b['name'])
    note = []
    if linked:
        note.append('1Cv8.1CD не менялся — снимок через hardlink (без копирования)')
    if pruned:
        note.append('ротация: удалено старых снимков %d' % len(pruned))
    return str(dst), '; '.join(note)


class _StopRun(Exception):
    """Сигнал «дальше не идём» для пайплайновых шагов."""


def t_repository_connect(a: dict) -> dict:
    """Привязать базу к хранилищу конфигурации (/ConfigurationRepositoryBindCfg).

    Обёртка с рабочей комбинацией флагов (-forceReplaceCfg -forceBindAlreadyBindedUser)
    и человеческими подсказками по типовым ошибкам привязки (тикет #4).
    """
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    s = b.get('storage') or {}
    if not s.get('dir'):
        return _err('у базы не задано хранилище (storage dir) — пропишите в карточке базы')
    keys = [f'/ConfigurationRepositoryBindCfg "{s["dir"]}"']
    if a.get('force_replace_cfg', True):
        keys.append('-forceReplaceCfg')
    if a.get('force_bind_already_binded_user', True):
        keys.append('-forceBindAlreadyBindedUser')
    r = t_run_batch({'base': b['guid'], 'extra_keys': keys, 'skip_checkers': True,
                     'user': a.get('user'), 'pwd': a.get('pwd'),
                     'backup': False})
    t = json.loads(r['content'][0]['text'])
    log = (t.get('log') or '')
    hints = []
    if 'Конфигурация не пустая' in log:
        hints.append('«Конфигурация не пустая!» — нужен -forceReplaceCfg (заменить конфигурацию '
                     'базы конфигурацией из хранилища; несохранённые правки базы будут потеряны)')
    if 'уже есть база' in log and 'связанн' in log:
        hints.append('«у пользователя уже есть база, связанная с данным хранилищем» — нужен '
                     '-forceBindAlreadyBindedUser (перепривязать пользователя к этой базе)')
    t['hints'] = hints
    t['bind_cfg'] = {'dir': s['dir'], 'user': s.get('user') or '', 'pwd_set': bool(s.get('pwd'))}
    return _text(t)


def t_create_base(a: dict) -> dict:
    """Создать пустую файловую базу (ibcmd infobase create) — тикет #4.

    Конфигуратор в батче базу сам не создаёт («Информационная база не обнаружена!»),
    поэтому после удаления/переноса 1Cv8.1CD её создаёт ibcmd.
    """
    import subprocess
    path = (a.get('path') or '').strip().strip('"')
    if not path:
        return _err('укажите path — каталог новой базы (родительский, без 1Cv8.1CD)')
    p = Path(path)
    if (p / '1Cv8.1CD').is_file():
        return _err('база уже существует: %s' % (p / '1Cv8.1CD'))
    st = _state()
    exe = (a.get('platform') or '').strip()
    if exe and not Path(exe).is_file():
        return _err('platform exe не найден: %s' % exe)
    if not exe:
        fam = (st.get('defaults') or {}).get('default_family') or '8.3'
        for pl in st['platforms']:
            if pl.get('family') == fam and pl.get('exe') and Path(pl['exe']).is_file():
                exe = pl['exe']
                break
    if not exe:
        return _err('не нашли exe платформы — укажите platform (путь к 1cv8.exe)')
    ibcmd = Path(exe).parent / 'ibcmd.exe'
    if not ibcmd.is_file():
        return _err('ibcmd.exe не найден рядом с платформой: %s' % ibcmd)
    locale = (a.get('locale') or 'ru_RU').strip()
    p.mkdir(parents=True, exist_ok=True)
    args = [str(ibcmd), 'infobase', 'create', f'--db-path={p}', f'--locale={locale}']
    r = subprocess.run(args, capture_output=True, timeout=600)
    out = (r.stdout or b'') + (r.stderr or b'')
    txt = out.decode('utf-8', 'replace') or ''
    created = (p / '1Cv8.1CD').is_file()
    return _text({'ok': r.returncode == 0 and created, 'exit': r.returncode,
                  'path': str(p), 'created': created, 'ibcmd': str(ibcmd),
                  'log': txt[-1500:], 'note': 'база создана; регистрируйте её в ланчере '
                          'обычным импортом (кнопка «Добавить»/ importer), если нужна в списке'})


def t_upload_files_pipeline(a: dict) -> dict:
    """Пайплайн заливки правок в базу под хранилищем (тикет #4, порт repo_upload_pipeline).

    Шаги (каждый упал => СТОП): бэкап 1Cv8.1CD → UUID-проверка (объект пересоздан = стоп)
    → захват объектов хранилища → частичные загрузки проходами (порядок важен: сначала
    зависимости — картинки/стили/шаблоны/общие модули, потом объекты с формами; иначе XDTO
    на ссылках ещё не залитых картинок) → контрольный /DumpConfigToFiles со сверкой
    залитых файлов с источником → (опция) коммит в хранилище.
    """
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    merge_root = (a.get('merge_root') or '').strip().strip('"')
    if not merge_root or not Path(merge_root).is_dir():
        return _err('укажите merge_root — каталог-источник правок (дерево XML-выгрузки)')
    passes = a.get('passes') or []
    if not passes or not any(p.get('files') for p in passes):
        return _err('укажите passes: [{"name":"deps","files":[...]},{"name":"forms","files":[...]}] '
                    '— порядок важен: сначала зависимости, потом объекты с формами')
    lock_objects = [str(o).strip() for o in (a.get('lock_objects') or []) if str(o).strip()]
    import xml.etree.ElementTree as _ET
    all_files = sorted({f for p in passes for f in p.get('files') or []})
    # --- 0. UUID-проверка: объект пересоздан (новый id в .xml) => стоп ДО всего ---
    uuid_bad = []
    for rel, expect in (a.get('uuid_map') or {}).items():
        f = Path(merge_root) / rel
        try:
            got = _ET.parse(f).getroot().attrib.get('id')
        except (_ET.ParseError, OSError) as e:
            uuid_bad.append(f'{rel}: не парсится ({e})')
            continue
        if got != expect:
            uuid_bad.append(f'{rel}: в merge id={got}, в хранилище {expect} — объект '
                            f'пересоздан, верни исходный UUID перед заливкой')
    if uuid_bad:
        return _text({'ok': False, 'stopped_at': 'uuid_check', 'uuid_problems': uuid_bad[:30]})
    steps = []
    # --- 1. захват (если заданы объекты; новые объекты верхнего уровня => Configuration) ---
    if lock_objects:
        r = t_run_batch({'base': b['guid'], 'extra_keys': ['/ConfigurationRepositoryLock'],
                         'objects': lock_objects, 'skip_checkers': True, 'backup': False,
                         'user': a.get('user'), 'pwd': a.get('pwd')})
        t = json.loads(r['content'][0]['text'])
        steps.append({'step': 'lock', 'ok': t.get('ok'), 'log': (t.get('log') or '')[-600:]})
        if not t.get('ok'):
            return _text({'ok': False, 'stopped_at': 'lock', 'steps': steps})
    # --- 2. проходы загрузки (первый проход делает бэкап: ключ /LoadConfigFromFiles пишущий) ---
    for p in passes:
        r = t_run_batch({'base': b['guid'],
                         'extra_keys': [f'/LoadConfigFromFiles "{merge_root}"'],
                         'root': merge_root, 'files': p.get('files') or [],
                         'skip_checkers': a.get('skip_checkers'),
                         'user': a.get('user'), 'pwd': a.get('pwd'),
                         'backup': a.get('backup')})
        t = json.loads(r['content'][0]['text'])
        steps.append({'step': 'load:%s' % p.get('name'), 'ok': t.get('ok'),
                      'files': len(p.get('files') or []), 'backup_dir': t.get('backup_dir'),
                      'log': (t.get('log') or '')[-600:]})
        if not t.get('ok'):
            return _text({'ok': False, 'stopped_at': 'load:%s' % p.get('name'), 'steps': steps})
    # --- 3. контрольный дамп + сверка ---
    if a.get('verify', True):
        vd = Path('data/backups') / 'verify_dump'
        import shutil as _sh
        _sh.rmtree(vd, ignore_errors=True)
        r = t_run_batch({'base': b['guid'],
                         'extra_keys': [f'/DumpConfigToFiles "{vd}"', '-Format', 'Hierarchical'],
                         'skip_checkers': True, 'backup': False,
                         'user': a.get('user'), 'pwd': a.get('pwd')})
        t = json.loads(r['content'][0]['text'])
        if not t.get('ok'):
            return _text({'ok': False, 'stopped_at': 'verify_dump', 'steps': steps})
        def _norm(x: bytes) -> bytes:
            return x.lstrip(b'\xef\xbb\xbf').replace(b'\r\n', b'\n')
        bad = []
        for rel in all_files:
            s, d = Path(merge_root) / rel, vd / rel
            if not d.is_file():
                bad.append('нет в базе: %s' % rel)
            elif _norm(s.read_bytes()) != _norm(d.read_bytes()):
                bad.append('расхождение: %s' % rel)
        steps.append({'step': 'verify', 'ok': not bad, 'files_checked': len(all_files),
                      'bad': bad[:30]})
        if bad:
            return _text({'ok': False, 'stopped_at': 'verify', 'steps': steps})
    # --- 4. коммит ---
    if a.get('commit') and lock_objects:
        r = t_run_batch({'base': b['guid'], 'extra_keys': ['/ConfigurationRepositoryCommit'],
                         'objects': lock_objects, 'skip_checkers': True, 'backup': False,
                         'user': a.get('user'), 'pwd': a.get('pwd')})
        t = json.loads(r['content'][0]['text'])
        steps.append({'step': 'commit', 'ok': t.get('ok'), 'log': (t.get('log') or '')[-600:]})
        if not t.get('ok'):
            return _text({'ok': False, 'stopped_at': 'commit', 'steps': steps})
    return _text({'ok': True, 'base': b['name'], 'files_total': len(all_files),
                  'steps': steps, 'committed': bool(a.get('commit'))})


def t_update_base(a: dict) -> dict:
    """Обновление базы на поддержке типовым файлом поставки (.cf/.cfu) одним шагом.

    Конфигуратор в пакетном режиме: /UpdateCfg <файл> (объединение с формами поставщика —
    как ручное «Обновить конфигурацию») + /UpdateDBCfg (реструктуризация). Перед этим —
    бэкап файловой базы (robocopy рядом, каталог <имя>_backup_<ts>). Возвращает exit,
    текст /Out и путь бэкапа; успех по строке «Обновление конфигурации успешно завершено».
    """
    import subprocess
    from core import com
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    cf = (a.get('cf') or '').strip().strip('"')
    if not cf:
        return _err('укажите cf: путь к файлу обновления поставщика (.cf полный файл '
                    'обновляет с любой версии; .cfu — цепочка, проверяйте FromVersions)')
    src = Path(cf)
    if not src.is_file():
        return _err('файла нет: %s' % src)
    if src.suffix.lower() not in ('.cf', '.cfu'):
        return _err('ожидался .cf или .cfu, получен %s' % src.suffix)
    pids = (b.get('running_pids') or {}).get('designer')
    if pids and not a.get('allow_running'):
        return _text({'ok': False, 'already_running': True, 'pid': pids, 'mode': 'designer',
                      'message': 'база открыта в Конфигураторе (PID %s); обновление '
                                 'монопольно. Закройте сеанс или передайте allow_running=true'
                                 % pids})
    # --- бэкап файловой базы (каталог целиком; сверка размера 1Cv8.1CD) ---
    backup_dir = ''
    backup_note = ''
    bpath = (b.get('path') or '').strip()
    if not a.get('backup', True):
        backup_note = 'бэкап отключён (backup=false)'
    elif not bpath or not Path(bpath).is_dir():
        backup_note = 'база серверная/веб или папки нет — бэкап не делался; снимите копию сами'
    else:
        ts = time.strftime('%Y%m%d_%H%M%S')
        backup_dir = '%s_backup_%s' % (bpath.rstrip('\\/'), ts)
        r = subprocess.run(['robocopy', bpath, backup_dir, '/E', '/COPY:DAT', '/NFL',
                            '/NDL', '/NJH', '/NJS', '/NP'],
                           capture_output=True, timeout=1800)
        # robocopy: 0-7 — успех (файлы скопированы/уже есть); 8+ — ошибка
        one_cd_src = Path(bpath) / '1Cv8.1CD'
        one_cd_dst = Path(backup_dir) / '1Cv8.1CD'
        size_ok = (one_cd_src.is_file() and one_cd_dst.is_file()
                   and one_cd_src.stat().st_size == one_cd_dst.stat().st_size)
        if r.returncode >= 8 or not size_ok:
            return _err('бэкап не удался (robocopy rc=%s, сверка 1Cv8.1CD %s) — обновление '
                        'не запускалось. Каталог-недоделка: %s'
                        % (r.returncode, 'ок' if size_ok else 'НЕ сошёлся', backup_dir))
    # --- запуск: /UpdateCfg <cf> + /UpdateDBCfg ---
    keys = [f'/UpdateCfg "{src}"', '/UpdateDBCfg']
    if a.get('dynamic'):
        keys[-1] = '/UpdateDBCfg -Dynamic-'
    out_path = (a.get('out') or '').strip()
    if not out_path:
        dd = str(((b.get('our') or {}).get('dump_dir') or '')).strip()
        try:
            Path(dd).mkdir(parents=True, exist_ok=True)
            out_path = str(Path(dd) / 'update_out.txt')
        except OSError:
            out_path = ''
    if out_path:
        keys.append(f'/Out"{out_path}"')
    keys.append('/DisableStartupDialogs')
    keys.append('/DisableStartupMessages')
    timeout = max(60.0, min(float(a.get('timeout') or 3600), 7200.0))
    cmd, mode = _build_cmd(b, {'mode': 'designer', 'extra_keys': keys,
                               'user': a.get('user'), 'pwd': a.get('pwd'),
                               'platform': a.get('platform')})
    t0 = time.time()
    try:
        p = subprocess.run(cmd, timeout=timeout, capture_output=True)
        code, timed_out = p.returncode, False
    except subprocess.TimeoutExpired:
        code, timed_out = -1, True
    log_txt = _slice_log(Path(out_path)) if out_path else ''
    ok = code == 0 and not timed_out
    version = ''
    if ok and a.get('check', True):
        # версия после обновления — COM, ненавязчиво (коннектор может не совпасть — не критично)
        try:
            res = com.probe_async(b.get('connect') or '',
                                  str(a.get('user') or b.get('user') or ''),
                                  str(a.get('pwd') or b.get('pwd') or ''),
                                  b.get('exe') or '', 45, want_users=False,
                                  base_version=b.get('version') or '')
            version = str(((res.get('config') or {}).get('version') or ''))
        except Exception:                             # noqa: BLE001
            version = ''
    return _text({'ok': ok, 'exit': code, 'timed_out': timed_out,
                  'seconds': int(time.time() - t0), 'base': b['name'], 'mode': mode,
                  'cf': str(src), 'out_file': out_path, 'log': log_txt, 'cmd': _mask(cmd),
                  'backup_dir': backup_dir, 'backup_note': backup_note,
                  'version_after': version,
                  'success_marker': 'Обновление конфигурации успешно завершено',
                  'hint': ('реструктуризация может идти десятки минут (большая база); '
                           'первый запуск клиента выполняет обработчики обновления БСП '
                           '(запустите базу вручную)')})


def _git_section(src: Path, a: dict) -> dict:
    """Git-режим dump_changes: если выгрузка — git-репозиторий, контроль через git.

    status --porcelain → список, diff --stat → сводка по строкам;
    diff_file → полный diff одного файла (до 8000 символов).
    """
    if not (src / '.git').is_dir():
        return {}
    names = _git_status_names(src)
    code, stat = _git(src, 'diff', '--stat')
    out = {'repo': True, 'changed_count': len(names), 'changed': names[:int(a.get('limit') or 200)]}
    if stat:
        out['diff_stat'] = stat[-3000:]
    f = (a.get('diff_file') or '').strip()
    if f:
        code, d = _git(src, 'diff', '--', f)
        out['diff_file'] = f
        out['diff'] = d[:8000] if d else '(нет отличий от baseline/HEAD)'
    return out


def t_dump_changes(a: dict) -> dict:
    """Изменённые файлы XML-выгрузки базы с прошлой выгрузки (по манифесту)."""
    from core import loadxml
    from core.paths import DATA_DIR
    st = _state()
    b = _resolve(st, a.get('base'))
    man = loadxml.read_manifest(b['guid'], str(DATA_DIR))
    root = (a.get('root') or '').strip().strip('"')
    if not root:
        root = str((man.get('root') or '')).strip() or str(((b.get('our') or {}).get('git_dir') or '')).strip()
    if not root:
        return _err('не указан root и не найдено ни манифеста выгрузки, ни git_dir базы')
    src = Path(root)
    sub = src / loadxml._safe_name(b['name'])
    src = sub if sub.is_dir() else src
    if not src.is_dir():
        return _err('каталога нет: %s' % src)
    if not man or not man.get('files'):
        jrn0 = _journal_read(b['guid'])
        if not jrn0['entries']:
            return _err('нет манифеста прошлой выгрузки базы — сначала выгрузите XML '
                        '(инструмент dumpxml / «Выгрузить конфигурации в XML…»)')
    cur = {}
    for f in src.rglob('*'):
        if f.is_file():
            try:
                stt = f.stat()
            except OSError:
                continue
            cur[f.relative_to(src).as_posix()] = (stt.st_mtime, stt.st_size)
    old = man.get('files') or {}
    if old:
        changed = sorted(p for p, v in cur.items() if p not in old or (old[p][0], old[p][1]) != v)
        deleted = sorted(p for p in old if p not in cur)
    else:
        changed, deleted = [], []                # манифеста нет — отвечаем только из журнала
    limit = int(a.get('limit') or 200)
    # --- журнал загрузок run_batch: что грузилось в базу и что в исходниках поменялось с той поры ---
    jrn = _journal_read(b['guid'])
    jout = {}
    if jrn['entries']:
        e = jrn['entries'][-1]
        jsrc = Path(e.get('src') or '')
        jfiles = e.get('files') or {}
        cur_h = {}
        for p in jfiles:
            f = jsrc / p
            cur_h[p] = _sha256(f) if f.is_file() else ''
        differs = sorted(p for p in jfiles if jfiles[p] and cur_h[p] != jfiles[p])
        vanished = sorted(p for p in jfiles if not cur_h[p])
        jout = {'last_load_ts': e.get('ts'), 'last_load_files': len(jfiles),
                'repo_version': e.get('repo_version'),
                'src': e.get('src'),
                'changed_since_load': differs[:limit], 'changed_since_load_count': len(differs),
                'vanished_since_load': vanished[:limit], 'vanished_since_load_count': len(vanished),
                'entries_total': len(jrn['entries'])}
    return _text({'base': b['name'], 'src': str(src), 'manifest_ts': man.get('ts'),
                  'changed_count': len(changed), 'deleted_count': len(deleted),
                  'changed': changed[:limit], 'deleted': deleted[:limit],
                  'journal': jout,
                  'git': _git_section(src, a),
                  'note': ('показаны первые %d' % limit) if len(changed) > limit else ''})


def t_dryrun(a: dict) -> dict:
    st = _state()
    b = _resolve(st, a.get('base'))
    err = _check_execute(a.get('extra_keys'))
    if err:
        return _err(err)
    cmd, mode = _build_cmd(b, a)
    return _text({'base': b['name'], 'mode': mode, 'cmd': _mask(cmd)})


def _wait_focus(b: dict, mode: str) -> None:
    def match(s):
        from app.main import _session_matches
        return _session_matches(s, b)
    procs.wait_and_focus(match, mode, timeout=120, settle=3)


def t_launch(a: dict) -> dict:
    st = _state()
    b = _resolve(st, a.get('base'))
    err = _check_execute(a.get('extra_keys'))
    if err:
        return _err(err)
    # restart=true: тихо завершить существующие сеансы этой базы (по CommandLine,
    # только её процессы) и запустить заново — already_running не срабатывает
    killed = []
    if a.get('restart'):
        from core import baselock
        r = baselock.close_sessions(b)
        killed = (r.get('soft_closed') or []) + (r.get('killed') or [])
    cmd, mode = _build_cmd(b, a)
    pids = (b.get('running_pids') or {}).get(mode)
    if pids and not a.get('force') and not a.get('restart'):
        return _text({'ok': False, 'already_running': True, 'pid': pids, 'mode': mode,
                      'message': f'база уже открыта в этом режиме (PID {pids}). '
                                 f'Передайте force=true, чтобы открыть ещё один сеанс, '
                                 f'или restart=true, чтобы перезапустить, '
                                 f'или mode="{"designer" if mode == "enterprise" else "enterprise"}"'})
    pid = launcher.launch(cmd)
    launcher.log_launch(b['name'], mode, pid, cmd, b['guid'])
    threading.Thread(target=_wait_focus, args=(b, mode), daemon=True).start()
    return _text({'ok': True, 'pid': pid, 'mode': mode, 'base': b['name'],
                  'cmd': _mask(cmd), 'focus': 'queued',
                  'restart': bool(a.get('restart')), 'killed': killed})


def t_run_processing(a: dict) -> dict:
    """Запуск базы сразу с внешней обработкой (/Execute [+ /C])."""
    proc_path = (a.get('processing') or '').strip().strip('"')
    if not proc_path:
        return _err('укажите processing — путь к .epf/.erf')
    extra = [f'/Execute "{proc_path}"']
    if (a.get('params') or '').strip():
        extra.append('/C ' + a['params'].strip())
    body = dict(a)
    body['extra_keys'] = extra + list(a.get('extra_keys') or [])
    out = t_launch(body)
    if not out.get('isError'):
        obj = json.loads(out['content'][0]['text'])
        obj['processing'] = proc_path
        obj['params'] = a.get('params') or ''
        return _text(obj)
    return out


def t_sessions(_a: dict) -> dict:
    st = _state()
    return _text({'count': len(st.get('sessions') or []),
                  'sessions': st.get('sessions') or []})


def t_activate(a: dict) -> dict:
    pid = a.get('pid')
    if not pid:
        st = _state()
        b = _resolve(st, a.get('base'))
        pids = b.get('running_pids') or {}
        mode = a.get('mode')
        if mode:
            pid = pids.get(mode)
        if not pid and pids:
            pid = next(iter(pids.values()))
        if not pid:
            return _err(f"«{b['name']}» не открыта — сначала launch")
    sess = [s for s in (_state().get('sessions') or []) if s['pid'] == int(pid)]
    if sess and not sess[0].get('window'):
        return _text({'ok': False, 'no_window': True, 'pid': int(pid),
                      'message': 'у сеанса нет видимого окна (например, конфигуратор из EDT/агент)'})
    res = procs.focus_window(int(pid))
    return _text({'ok': bool(res.get('ok', res.get('foreground', True))) if isinstance(res, dict) else True,
                  'pid': int(pid), 'result': res})


def _platform_exe(st: dict, spec: str, mode: str = 'enterprise') -> str:
    """Найти exe платформы по описанию: полный путь, версия (8.3.25.1336 / 8.3.25) или семейство."""
    spec = (spec or '').strip()
    if not spec:
        return ''
    if (':' in spec or spec.startswith('\\\\')) and Path(spec).is_file():
        return spec
    plats = st.get('platforms') or []
    want_designer = (mode or '').lower() in ('designer', 'config', 'configurator')
    cand = []
    for p in plats:
        if p.get('key') == spec or (p.get('key') or '').startswith(spec.rstrip('.') ):
            cand.append(p)
        elif spec in ('8.3', '8.5') and p.get('family') == spec:
            cand.append(p)
    for p in cand:                       # сначала те, где есть толстый клиент (конфигуратор)
        exe = p.get('exe') or ('' if want_designer else p.get('exe_thin')) or ''
        if exe and Path(exe).is_file():
            return exe
    return ''


def t_set_platform(a: dict) -> dict:
    """Закрепить платформу за базой (или вернуть «авто»)."""
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    spec = str(a.get('platform') or a.get('version') or a.get('exe') or '').strip()
    if bool(a.get('auto')) or spec.lower() in ('', 'auto', 'авто'):
        config.set_base(b['guid'], {'exe': '', 'family': '', 'learnt': ''})
        st = _state()
        b = importer.find_base(st, b['guid']) or b
        return _text({'ok': True, 'base': b['name'], 'exe': b.get('exe') or '',
                      'exe_src': b.get('exe_src'), 'note': 'платформа снова подбирается автоматически'})
    mode = a.get('mode') or b.get('mode') or 'enterprise'
    exe = _platform_exe(st, spec, mode)
    if not exe:
        have = sorted({p.get('key') or '' for p in (st.get('platforms') or [])})
        return _err('платформа %r не найдена. Установлены: %s' % (spec, ', '.join(have)))
    config.set_base(b['guid'], {'exe': exe, 'family': ''})
    st = _state()
    b = importer.find_base(st, b['guid']) or b
    return _text({'ok': True, 'base': b['name'], 'exe': exe, 'exe_src': 'our',
                  'has_designer': bool(b.get('has_designer')),
                  'note': 'закреплено за базой: дальше запускается этой платформой'})


def t_close_sessions(a: dict) -> dict:
    """Лёгкое завершение сеансов базы — без режима обслуживания и блокировок.

    Для сценария «перезапустить клиент перед прогоном» (TestPilot/автотесты,
    динамическое обновление). Отбор — по CommandLine этой базы (как
    base_maintenance kick_sessions), чужие базы не затрагиваются.
    mode ('designer'/'enterprise') — завершить только сеансы этого режима
    (например, прибить конфигуратор, не трогая предприятие).
    Нет сеансов → count: 0 (не ошибка)."""
    from core import baselock
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    mode = str(a.get('mode') or '').strip().lower()
    if mode not in ('designer', 'enterprise', ''):
        return _text({'error': 'mode должен быть designer, enterprise или пусто'})
    res = baselock.close_sessions(b, float(a.get('timeout') or 0), mode=mode)
    res['base'] = b['name']
    if mode:
        res['mode'] = mode
    return _text(res)


def t_maintenance(a: dict) -> dict:
    """Блокировка базы на обслуживание: запрет запуска из стартера + завершение сеансов."""
    from core import baselock
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    if a.get('off'):
        res = baselock.unlock(b['guid'])
    else:
        res = baselock.lock(b['guid'], float(a.get('minutes') or baselock.DEFAULT_TTL_MIN),
                            str(a.get('note') or ''), base=b,
                            kick_sessions=bool(a.get('kick_sessions')))
    res['maintenance'] = baselock.status(b)
    res['sessions_left'] = len(baselock.sessions_of(b))
    res['base'] = b['name']
    return _text(res)


def t_detect_platform(a: dict) -> dict:
    """Версия сервера 1С через COM + закрепление её платформы за базой."""
    from app.main import detect_platform
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    res = detect_platform(b, pin=bool(a.get('pin', True)))
    if res.get('server_version'):
        res['host'] = b.get('server') or b.get('where') or ''
    return _text({k: v for k, v in res.items() if k != 'base'} | {'base': b['name']})


def t_cominfo(a: dict) -> dict:
    """Сведения из базы по COM: конфигурация, режим совместимости, пользователи ИБ."""
    from core import com
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    user = str(a.get('user') or b.get('user') or '').strip()
    pwd = a.get('pwd')
    if pwd is None:
        pwd = b.get('pwd') or ''
    res = com.probe_async(b.get('connect') or '', user, str(pwd), b.get('exe') or '',
                          float(a.get('timeout') or 90),
                          base_version=b.get('version') or '')
    if a.get('save') and (a.get('user') is not None or a.get('pwd') is not None):
        patch = {}
        if a.get('user') is not None:
            patch['user'] = user
        if a.get('pwd') is not None:
            patch['pwd'] = str(a.get('pwd') or '')
        config.set_base(b['guid'], patch)
        res['saved'] = True
    res['base'] = b['name']
    return _text(res)


def t_journal(a: dict) -> dict:
    """Выгрузка журнала регистрации базы за период (через OneScript + COM)."""
    from core import journal
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    user = str(a.get('user') or b.get('user') or '').strip()
    pwd = a.get('pwd')
    if pwd is None:
        pwd = b.get('pwd') or ''
    res = journal.dump(b.get('connect') or '', b.get('exe') or '', user, str(pwd),
                       date_from=str(a.get('date_from') or ''),
                       date_to=str(a.get('date_to') or ''),
                       limit=int(a.get('limit') or 200),
                       tip=int(a.get('tip') or 1),
                       timeout=int(a.get('timeout') or 600),
                       base_version=b.get('version') or '')
    res['base'] = b['name']
    return _text(res)


def t_set_storage(a: dict) -> dict:
    """Задать/снять хранилище конфигурации у базы (ключи конфигуратора)."""
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    d = str(a.get('dir') or a.get('storage') or '').strip()
    cfg = config.load()
    cur = (config.get_base(cfg, b['guid']).get('storage') or {})
    if not d or bool(a.get('clear')):
        config.set_base(b['guid'], {'storage': {}})
        st = _state()
        b = importer.find_base(st, b['guid']) or b
        return _text({'ok': True, 'base': b['name'], 'storage': None,
                      'note': 'хранилище снято'})
    user = a['user'] if 'user' in a else cur.get('user', '')
    if 'pwd' in a or 'password' in a:
        pwd = str(a.get('pwd') or a.get('password') or '').strip()
    else:                                   # не передали — сохранить прежний пароль
        pwd = config.unseal(cur.get('pwd') or '') if cur.get('pwd') else ''
    config.set_base(b['guid'], {'storage': {'dir': d, 'user': user, 'pwd': pwd}})
    st = _state()
    b = importer.find_base(st, b['guid']) or b
    s = b.get('storage') or {}
    return _text({'ok': True, 'base': b['name'],
                  'storage': {'dir': s.get('dir'), 'user': s.get('user'),
                              'pwd_set': bool(s.get('pwd'))},
                  'note': 'подставляется в конфигуратор: /ConfigurationRepositoryF/-N/-P'})


def t_set_credentials(a: dict) -> dict:
    """Задать пользователя/пароль базы (для входа и для COM-подключения)."""
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    patch = {}
    if 'user' in a:
        patch['user'] = str(a.get('user') or '').strip()
    if 'user_cfg' in a:
        patch['user_cfg'] = str(a.get('user_cfg') or '').strip()
    for k, fld in (('pwd', 'pwd'), ('password', 'pwd'), ('pwd_cfg', 'pwd_cfg')):
        if k in a and fld not in patch:
            patch[fld] = str(a.get(k) or '')
    if not patch:
        return _err('передайте user и/или pwd (пустая строка — стереть)')
    config.set_base(b['guid'], patch)
    st = _state()
    b = importer.find_base(st, b['guid']) or b
    return _text({'ok': True, 'base': b['name'], 'user': b.get('user') or '',
                  'user_cfg': b.get('user_cfg') or '',
                  'pwd_set': bool(b.get('pwd_set')), 'pwd_cfg_set': bool(b.get('pwd_cfg_set'))})


def t_base_users(a: dict) -> dict:
    """Список пользователей ИБ через COM — чтобы выбрать логин для базы."""
    from core import com
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    timeout = float(a.get('timeout') or 90)
    # --- креды: аргумент → сохранённые у базы; иначе dev-фолбэк Администратор+пустой ---
    cand = []
    au, ap = str(a.get('user') or '').strip(), a.get('pwd')
    if au or (b.get('user') or '').strip():
        cand.append(('аргумент/сохранённые', au or str(b.get('user') or '').strip(),
                     str(ap if ap is not None else (b.get('pwd') or ''))))
    # dev-конвенция: пароли dev-баз пустые, типовой админ — «Администратор»
    if not au:
        cand.append(('dev-фолбэк: Администратор + пустой пароль', 'Администратор', ''))
    cand.append(('без пользователя (выбор ОС/окно)', '', ''))
    res, used = {}, ''
    for src, user, pwd in cand:
        res = com.probe_async(b.get('connect') or '', user, pwd, b.get('exe') or '',
                              timeout, want_users=True,
                              base_version=b.get('version') or '')
        res['cred_source'] = src
        res['user_used'] = user
        if res.get('ok'):
            used = src
            break
    names = [str(r.get('Имя') or '').strip() for r in (res.get('users') or [])]
    return _text({'ok': bool(res.get('ok')), 'base': b['name'], 'users': [n for n in names if n],
                  'users_count': res.get('users_count'), 'platform': res.get('com_platform') or '',
                  'users_table': res.get('users_table') or '',
                  'users_source': res.get('users_source') or '',
                  'user_used': res.get('user_used') or '',
                  'cred_source': res.get('cred_source') or '',
                  'tried_empty_password': 'пустой пароль' in (res.get('cred_source') or ''),
                  'error': res.get('error') or '', 'hint': res.get('hint') or '',
                  'users_error': res.get('users_error') or '',
                  'users_ib_error': res.get('users_ib_error') or '',
                  'note': ('подключились с кредами: %s' % used if used else
                           'подключение не удалось ни с одними кредами — см. error')})


def t_com_credentials(a: dict) -> dict:
    """Креды для COM-подключения к базе (для внешних скриптов засева и т.п.).

    Возвращает строку подключения, пользователя и пароль (сохранённые у базы).
    Если сохранённых нет — подсказка: dev-базы обычно «Администратор» + пустой пароль
    (проверяется base_users), пароль НЕ выдумываем.
    """
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    user = str(b.get('user') or '').strip()
    pwd = str(b.get('pwd') or '')
    from core import com
    return _text({'base': b['name'], 'connect': b.get('connect') or '',
                  'com_conn_string': com._conn_string(b.get('connect') or '', user, pwd),
                  'user': user, 'pwd': pwd if pwd else '',
                  'pwd_set': bool(pwd), 'exe': b.get('exe') or '',
                  'note': ('' if user else
                           'логин не сохранён: типовая dev-конвенция — Администратор с пустым '
                           'паролем; список пользователей ИБ даст base_users, там же видно, '
                           'какими кредами подключились')})


def t_platforms(_a: dict) -> dict:
    st = _state()
    fams = (st.get('defaults') or {}).get('families') or {}
    out = []
    for p in st['platforms']:
        exe = p.get('exe') or ''
        designer = bool(exe) and Path(exe).is_file()
        out.append({'version': p.get('key'), 'family': p.get('family'),
                    'bitness': p.get('bitness'), 'exe': exe,
                    'exe_thin': p.get('exe_thin') or '',
                    'has_designer': designer,
                    'default_for_family': fams.get(p.get('family') or '') == exe,
                    'source': p.get('source') or ''})
    return _text({'count': len(out), 'defaults': fams, 'platforms': out})


def t_storages(_a: dict) -> dict:
    st = _state()
    out = []
    for b in st['bases']:
        s = b.get('storage') or {}
        if not s.get('dir'):
            continue
        out.append({'guid': b['guid'], 'name': b['name'], 'folder': b.get('folder') or '/',
                    'dir': s['dir'], 'user': s.get('user') or '', 'pwd_set': bool(s.get('pwd'))})
    return _text({'count': len(out), 'storages': out})


def t_recent(a: dict) -> dict:
    st = _state()
    lim = int(a.get('limit') or 15)
    return _text({'count': len(st.get('recent') or []),
                  'recent': (st.get('recent') or [])[:lim]})


def t_open_web(a: dict) -> dict:
    st = _state()
    b = _resolve(st, a.get('base'))
    if not b.get('ws'):
        return _err(f"«{b['name']}» — не веб-база (нет ws=)")
    import os
    os.startfile(b['ws'])                                           # noqa: S606
    return _text({'ok': True, 'base': b['name'], 'url': b['ws']})


# =====================================================================
#  Хранилище по подсистемам (тулкит D:\update) + поддержка конфигурации
# =====================================================================

def _toolkit_cfg(a: dict | None = None) -> dict:
    """Настройки тулкита хранилища (настройки программы): dir/python/platform_dir/library_map."""
    from core import config
    tk = dict((config.load() or {}).get('toolkit') or {})
    if a:
        for k in ('toolkit_dir', 'python', 'platform_dir', 'library_map'):
            if a.get(k):
                tk[k if k != 'toolkit_dir' else 'dir'] = str(a.get(k)).strip()
    return tk


def _base_dump_dir(b: dict, a: dict) -> Path:
    """Каталог XML-выгрузки базы: аргумент dump_dir → our.dump_dir → <toolkit>/dumps/<имя>."""
    our = b.get('our') or {}
    d = (a.get('dump_dir') or our.get('dump_dir') or '').strip()
    if not d:
        tk = _toolkit_cfg(a)
        if tk.get('dir'):
            d = str(Path(tk['dir']) / 'dumps' / loadxml._safe_name(b['name']))
    if not d:
        raise ValueError('у базы нет каталога XML-выгрузки: задайте dump_dir у базы '
                         '(set-настройки) или передайте dump_dir в вызове')
    p = Path(d)
    if not p.is_dir():
        raise ValueError(f'каталога выгрузки нет на диске: {p} (сначала выгрузка конфигурации)')
    return p


_UUID_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
                      r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')


def _uuid_map(dump: Path) -> dict:
    """uuid → полное имя объекта (Catalog.X, Subsystem.X…) по XML-выгрузке.

    В некоторых форматах выгрузки (8.5) Content подсистем содержит uuid объектов,
    а не имена. Скан топ-папок дампа: в каждом <Name>.xml первый дочерний элемент
    несёт uuid=... и Properties/Name.
    """
    import re as _re
    out = {}
    if not dump.is_dir():
        return out
    heads = {'Catalogs': 'Catalog', 'Documents': 'Document', 'Journals': 'Journal',
             'Enums': 'Enum', 'Reports': 'Report', 'DataProcessors': 'DataProcessor',
             'ChartsOfCharacteristicTypes': 'ChartOfCharacteristicTypes',
             'ChartsOfAccounts': 'ChartOfAccounts', 'ChartsOfCalculationTypes': 'ChartOfCalculationTypes',
             'InformationRegisters': 'InformationRegister',
             'AccumulationRegisters': 'AccumulationRegister',
             'AccountingRegisters': 'AccountingRegister',
             'CalculationRegisters': 'CalculationRegister',
             'BusinessProcesses': 'BusinessProcess', 'Tasks': 'Task',
             'ExchangePlans': 'ExchangePlan', 'Sequences': 'Sequence',
             'CommonModules': 'CommonModule', 'CommonForms': 'CommonForm',
             'CommonCommands': 'CommonCommand', 'CommonPictures': 'CommonPicture',
             'CommonTemplates': 'CommonTemplate', 'Roles': 'Role', 'ScheduledJobs': 'ScheduledJob',
             'SettingsStorages': 'SettingsStorage', 'FunctionalOptions': 'FunctionalOption',
             'FunctionalOptionsParameters': 'FunctionalOptionParameter',
             'DefinedTypes': 'DefinedType', 'EventSubscriptions': 'EventSubscription',
             'SessionParameters': 'SessionParameter', 'WebServices': 'WebService',
             'HTTPServices': 'HTTPService', 'WSReferences': 'WSReference',
             'Constant': 'Constant', 'Constants': 'Constant'}
    uuid_re = _re.compile(r'uuid="([0-9a-fA-F-]{36})"')
    name_re = _re.compile(r'<Name>([^<]+)</Name>')
    for d, kind in heads.items():
        top = dump / d
        if not top.is_dir():
            continue
        files = list(top.glob('*.xml'))
        for sub in top.iterdir():
            if sub.is_dir():
                files += list(sub.glob('*.xml'))[:2]   # формы/макеты не нужны — только сам объект
        for f in files:
            try:
                head = f.open(encoding='utf-8', errors='ignore').read(4000)
            except OSError:
                continue
            mu = uuid_re.search(head)
            mn = name_re.search(head)
            if mu and mn:
                out[mu.group(1).lower()] = f'{kind}.{mn.group(1).strip()}'
    # карта uuid → имя из ConfigDumpInfo.xml (name ↔ id)
    cdi = dump / 'ConfigDumpInfo.xml'
    if cdi.is_file():
        try:
            txt = cdi.read_text(encoding='utf-8', errors='ignore')
            for name, uid in re.findall(r'<Metadata name="([^"]+)" id="([0-9a-f-]{36})"', txt):
                out.setdefault(uid.lower(), name)
        except OSError:
            pass
    return out


_EDT_KIND_RU = {'Catalog': 'Справочник', 'Document': 'Документ', 'Journal': 'ЖурналДокументов',
                'Enum': 'Перечисление', 'Report': 'Отчет', 'DataProcessor': 'Обработка',
                'InformationRegister': 'РегистрСведений', 'AccumulationRegister': 'РегистрНакопления',
                'AccountingRegister': 'РегистрБухгалтерии', 'CalculationRegister': 'РегистрРасчета',
                'ChartOfCharacteristicTypes': 'ПланВидовХарактеристик',
                'ChartOfAccounts': 'ПланСчетов', 'ChartOfCalculationTypes': 'ПланВидовРасчета',
                'BusinessProcess': 'БизнесПроцесс', 'Task': 'Задача', 'ExchangePlan': 'ПланОбмена',
                'Sequence': 'Последовательность', 'Constant': 'Константа',
                'CommonModule': 'ОбщийМодуль', 'CommonForm': 'ОбщаяФорма',
                'CommonCommand': 'ОбщаяКоманда', 'CommonPicture': 'ОбщаяКартинка',
                'CommonTemplate': 'ОбщийМакет', 'Role': 'Роль', 'ScheduledJob': 'РегламентноеЗадание',
                'SettingsStorage': 'ХранилищеНастроек', 'FunctionalOption': 'ФункциональнаяОпция',
                'DefinedType': 'ОпределяемыйТип', 'EventSubscription': 'ПодпискаНаСобытие',
                'SessionParameter': 'ПараметрСеанса', 'WebService': 'WebСервис',
                'HTTPService': 'HTTPСервис', 'WSReference': 'СсылкаWS',
                'Subsystem': 'Подсистема'}


def _edt_read_mdo(mdo: Path):
    """(name, synonym, content[], subsystems[]) из EDT .mdo подсистемы."""
    from xml.etree import ElementTree as ET
    try:
        root = ET.parse(mdo).getroot()
    except ET.ParseError:
        return None
    tag = lambda el: el.tag.split('}')[-1]                 # noqa: E731
    name, syn, content, subs = '', '', [], []
    for el in root:
        t = tag(el)
        if t == 'name' and (el.text or '').strip():
            name = el.text.strip()
        elif t == 'synonym':
            v = el.find('value') if not isinstance(el, str) else None
            if v is not None and (v.text or '').strip():
                syn = v.text.strip()
        elif t == 'content' and (el.text or '').strip():
            content.append(el.text.strip())
        elif t == 'subsystems' and (el.text or '').strip():
            subs.append(el.text.strip())
    return name or mdo.stem, syn, content, subs


def _edt_collect(subs_root: Path, name: str, seen: set | None = None) -> list:
    """Рекурсивный сбор объектов EDT-подсистемы (content всех уровней)."""
    seen = seen if seen is not None else set()
    if name in seen:
        return []
    seen.add(name)
    mdo = subs_root / name / f'{name}.mdo'
    if not mdo.is_file():
        mdo = subs_root / f'{name}.mdo'
    if not mdo.is_file():
        return [f'Subsystem.{name}']
    r = _edt_read_mdo(mdo)
    if not r:
        return []
    _, _, content, subs = r
    out = [f'Subsystem.{name}'] + content
    child_root = mdo.parent / 'Subsystems'
    for ch in subs:
        out += _edt_collect(child_root if child_root.is_dir() else subs_root, ch, seen)
    return out


def _find_subsystem(subs: Path, want: str, ext: str):
    """Поиск подсистемы по всему дереву: имя или путь 'Родитель/Дитя'.

    Возвращает (файл, каталог-корень для рекурсии) или None. В дереве между
    уровнями вставляется 'Subsystems': Subsystems/Родитель.xml и
    Subsystems/Родитель/Subsystems/Дитя.xml.
    """
    want = want.strip().strip('/')
    if not want:
        return None
    # индекс: ключ = posix-путь без расширения
    idx = {str(f.relative_to(subs).with_suffix('')).replace('\\', '/'): f
           for f in subs.rglob(f'*{ext}')}
    # 1) точное имя (без пути) — первая попавшаяся с таким basename
    if '/' not in want:
        for k, f in idx.items():
            if k.split('/')[-1] == want:
                return f
        return None
    # 2) путь: вставляем Subsystems между сегментами (все комбинации)
    segs = [s for s in want.split('/') if s]
    from itertools import combinations
    n = len(segs)
    for r in range(n - 1, -1, -1):          # максимум вставок → минимум
        for ins in combinations(range(1, n), r):
            key = ''
            for i, s in enumerate(segs):
                key += ('/' if i else '') + s
                if i + 1 in ins:
                    key += '/Subsystems'
            if key in idx:
                return idx[key]
            # EDT-форма: каталог подсистемы содержит <имя>/<имя>.mdo
            if f'{key}/{segs[-1]}' in idx:
                return idx[f'{key}/{segs[-1]}']
    return None


def t_list_subsystems(a: dict) -> dict:
    """Подсистемы из XML-выгрузки базы + объекты в них.

    Без subsystem — список всех подсистем верхнего уровня (имя, синоним, сколько объектов
    и вложенных подсистем). С subsystem — содержимое: объекты (Catalog.X, ОбщийМодуль.X…)
    и вложенные подсистемы (рекурсивно по include_subsystems=true). Парсинг — из тулкита
    хранилища (config_common.parse_subsystem_xml / collect_subsystem_objects).
    """
    import importlib.util
    st = _state()
    if a.get('dump_dir') and not a.get('base'):
        b = {'name': '(репозиторий без базы)', 'guid': ''}
    else:
        b = _resolve(st, str(a.get('base') or ''))
    dump = _base_dump_dir(b, a)
    subs = dump / 'Subsystems'
    if not subs.is_dir():
        return _err(f'в выгрузке нет папки Subsystems: {subs} (выгрузка оборвана?)')
    want = (a.get('subsystem') or '').strip()
    # ── EDT-репозиторий (.mdo): dump_dir может указывать на src EDT-проекта ──
    if list(subs.glob('*.mdo')) or list(subs.glob('*/*.mdo')):
        translate = a.get('translate', False)
        def _tr(o: str) -> str:
            if not translate or '.' not in o:
                return o
            k, n = o.split('.', 1)
            return f'{_EDT_KIND_RU.get(k, k)}.{n}'
        if want:
            f = _find_subsystem(subs, want, '.mdo')
            if not f:
                return _err(f'подсистемы {want!r} нет в {subs} (поиск по всему дереву, '
                            'поддерживается путь вида Родитель/Дитя)')
            r = _edt_read_mdo(f)
            if not r:
                return _err(f'не читается {f}')
            name, syn, objs, children = r
            if a.get('include_subsystems', True):
                objs = _edt_collect(f.parent, f.stem)
            return _text({'ok': True, 'base': b['name'], 'subsystem': name, 'synonym': syn,
                          'format': 'edt', 'objects': sorted({_tr(o) for o in objs}),
                          'count': len(set(objs)), 'child_subsystems': children,
                          'dump': str(dump)})
        out = []
        for m in sorted(subs.glob('*/*.mdo')) or sorted(subs.glob('*.mdo')):
            r = _edt_read_mdo(m)
            if not r:
                continue
            name, syn, objs, children = r
            out.append({'name': name, 'synonym': syn, 'objects': len(objs),
                        'child_subsystems': len(children)})
        out.sort(key=lambda x: -x['objects'])
        return _text({'ok': True, 'base': b['name'], 'format': 'edt', 'count': len(out),
                      'subsystems': out[:400], 'dump': str(dump)})
    tk = _toolkit_cfg(a)
    tdir = tk.get('dir')
    if not tdir or not (Path(tdir) / 'config_common.py').is_file():
        return _err('парсер подсистем — в тулките хранилища (настройки программы → '
                    '«Тулкит хранилища», каталог с config_common.py)')
    spec = importlib.util.spec_from_file_location('bl_toolkit_common',
                                                  str(Path(tdir) / 'config_common.py'))
    assert spec and spec.loader
    cc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cc)
    want = (a.get('subsystem') or '').strip()
    files = {f.stem: f for f in subs.rglob('*.xml')}
    if not files:
        return _err(f'в {subs} нет .xml подсистем')

    def _read(xml: Path):
        try:
            name, content, children, in_ci = cc.parse_subsystem_xml(xml)
        except Exception as e:                                 # noqa: BLE001
            return None
        syn = ''
        try:
            from xml.etree import ElementTree as ET
            root = cc.strip_namespaces(ET.parse(xml)).getroot()
            c = root.find('.//Properties/Synonym/Item/Content') \
                or root.find('.//Properties/Synonym/item/content')
            if c is not None and (c.text or '').strip():
                syn = c.text.strip()
        except Exception:                                      # noqa: BLE001
            pass
        return (name or xml.stem), syn, content, children, in_ci

    if want:
        f = _find_subsystem(subs, want, '.xml')
        if not f:
            return _err(f'подсистемы {want!r} нет в {subs} (поиск по всему дереву, '
                        'поддерживается путь вида Родитель/Дитя)')
        name, syn, objs, children, in_ci = _read(f) or (f.stem, '', [], [], False)
        if a.get('include_subsystems', True):
            try:
                objs = sorted(cc.collect_subsystem_objects(f.parent, f.stem,
                                                           translate_content=True))
            except Exception as e:                              # noqa: BLE001
                return _err(f'collect_subsystem_objects: {e}')
        else:
            objs = sorted(set(objs))
        # в 8.5-выгрузках Content содержит uuid объектов — резолвим в имена
        unresolved = 0
        if objs and _UUID_RE.match(objs[0]):
            umap = _uuid_map(dump)
            seen = set()
            fixed = []
            for o in objs:
                n = umap.get(o.lower(), o)
                if n == o and _UUID_RE.match(o):
                    unresolved += 1
                if n not in seen:
                    seen.add(n)
                    fixed.append(n)
            objs = sorted(fixed)
        return _text({'ok': True, 'base': b['name'], 'subsystem': name, 'synonym': syn,
                      'objects': objs, 'count': len(objs), 'child_subsystems': children,
                      'uuid_unresolved': unresolved,
                      'include_in_command_interface': in_ci, 'dump': str(dump)})
    out = []
    for stem, f in sorted(files.items()):
        r = _read(f)
        if not r:
            continue
        name, syn, objs, children, in_ci = r
        out.append({'name': name, 'synonym': syn, 'objects': len(objs),
                    'child_subsystems': len(children),
                    'include_in_command_interface': in_ci})
    out.sort(key=lambda x: -x['objects'])
    return _text({'ok': True, 'base': b['name'], 'count': len(out), 'subsystems': out[:400],
                  'dump': str(dump)})


def t_lock_library(a: dict) -> dict:
    """Захват/освобождение объектов библиотеки (набора подсистем) в хранилище конфигурации.

    Обёртка над тулкитом D:\\update (настройки программы → тулкит): список объектов
    библиотеки собирается по XML-выгрузке базы (рекурсивный обход подсистем),
    общие объекты (макросы из library_map) исключаются. mode:
      lock — захват (перед ним update из хранилища, после — UpdateDBCfg);
      unlock — отмена захвата (-force: правки в незахваченных объектах теряются!);
      list — пробный список объектов БЕЗ захвата (обязательный шаг перед lock);
      libraries — что есть в карте библиотек (library_map.json).
    """
    import subprocess
    tk = _toolkit_cfg(a)
    tdir, py = tk.get('dir'), tk.get('python')
    lmap = tk.get('library_map') or str(Path(tdir) / 'library_map.json') if tdir else ''
    mode = str(a.get('mode') or 'lock').strip().lower()
    if mode == 'libraries':
        if not tdir or not Path(lmap).is_file():
            return _err('тулкит хранилища не настроен: настройки программы → '
                        '«Тулкит хранилища» (dir с lock_unlock.py и library_map.json)')
        try:
            data = json.loads(Path(lmap).read_text(encoding='utf-8-sig'))
        except OSError as e:
            return _err(f'не читается карта библиотек {lmap}: {e}')
        libs = {k: v.get('top_subsystems') or [] for k, v in (data.get('libraries') or {}).items()}
        return _text({'ok': True, 'library_map': lmap, 'libraries': libs,
                      'shared_objects_macros': data.get('shared_objects_macros') or []})
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    if not tdir or not Path(tdir).is_dir():
        return _err('тулкит хранилища не настроен: настройки программы → '
                    '«Тулкит хранилища» (dir с lock_unlock.py)')
    if mode not in ('lock', 'unlock', 'list'):
        return _err("mode должен быть lock | unlock | list | libraries")
    library = str(a.get('library') or '').strip()
    if not library:
        return _err('укажите library (имя из карты библиотек; mode=libraries — список)')
    storage = b.get('storage') or {}
    if not storage.get('dir'):
        return _err('у базы не задано хранилище (set_storage), а lock/unlock без него бессмыслен')
    our = b.get('our') or {}
    dump_dir = _base_dump_dir(b, a)
    cmd = [py or sys.executable, str(Path(tdir) / 'lock_unlock.py'), mode,
           '--connection', str(b.get('connect') or ''),
           '--repo-url', storage.get('dir') or '',
           '--repo-user', storage.get('user') or '',
           '--repo-password', storage.get('password') or '',
           '--db-user', str(a.get('db_user') or b.get('user_cfg') or b.get('user') or ''),
           '--db-password', str(a.get('db_password') or b.get('pwd') or ''),
           '--library', library,
           '--library-map', lmap,
           '--subsystems-folder', str(dump_dir / 'Subsystems'),
           '--dump-folder', str(dump_dir)]
    if tk.get('platform_dir'):
        cmd += ['--platform-dir', tk['platform_dir']]
    if a.get('auto_dump', mode in ('lock', 'unlock')):
        cmd.append('--auto-dump')
    if a.get('include_shared'):
        cmd.append('--include-shared')
    if a.get('no_filter_redundant'):
        cmd.append('--no-filter-redundant')
    if mode == 'lock' and a.get('no_update_before'):
        cmd.append('--no-update-before')
    timeout = max(60.0, min(float(a.get('timeout') or 1800), 7200.0))
    env = {k: v for k, v in os.environ.items()
           if not k.lower().startswith(('http_proxy', 'https_proxy', 'no_proxy', 'path'))}
    env['PATH'] = r'C:\Windows\System32;C:\Windows'
    env['PYTHONIOENCODING'] = 'utf-8'
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           cwd=str(tdir), env=env)
    except subprocess.TimeoutExpired:
        return _err(f'тулкит не завершился за {timeout:.0f} с (выгрузка больших конфигураций '
                    'долго — увеличьте timeout)')
    out = (p.stdout or '')[-6000:] + '\n' + (p.stderr or '')[-1500:]
    # проверка по логам платформы: код возврата у 1cv8 малоинформативен
    logs_dir = Path(tdir) / '1c_logs'
    repo_ok = 'успешно завершен' in out or 'успешно завершена' in out
    return _text({'ok': p.returncode == 0 and repo_ok, 'exit': p.returncode,
                  'mode': mode, 'library': library, 'base': b['name'],
                  'output': out.strip(), 'platform_logs': str(logs_dir),
                  'objects_file': str(logs_dir / 'objects_list.xml'),
                  'note': 'финальная проверка — логи в 1c_logs (Объект захвачен/Отмена захвата), '
                          'затем окно «Хранилище конфигурации» в Конфигураторе'})


def t_support_config(a: dict) -> dict:
    """Поддержка конфигурации (ParentConfigurations.bin — платформа выгружает только в бинарном виде).

    Конвертация bin ↔ JSON тулкитом D:\\update (convert.py): action:
      status — bin → JSON и сводка: какие конфигурации-поставщики, версии, сколько объектов
               и с каким вариантом поддержки (0=NOT_EDITABLE, 1=WITH_SUPPORT, 2=REMOVED);
      fix    — то же + исправление конфликтов NOT_EDITABLE (5 волн тулкита: конфликты,
               чужие объекты, наследование от предков, принудительно, общие объекты);
      apply  — правленный JSON → bin (бэкап старого bin рядом) и загрузка в базу
               (/LoadConfigFromFiles -Files "Ext\\ParentConfigurations.bin").
    Работает по XML-выгрузке базы (dump_dir): bin берётся <dump>/Ext/ParentConfigurations.bin.
    """
    import subprocess
    import shutil
    st = _state()
    b = _resolve(st, str(a.get('base') or ''))
    tk = _toolkit_cfg(a)
    tdir, py = tk.get('dir'), tk.get('python')
    if not tdir or not Path(tdir).is_dir():
        return _err('тулкит хранилища не настроен: настройки программы → «Тулкит хранилища»')
    action = str(a.get('action') or 'status').strip().lower()
    if action not in ('status', 'fix', 'apply'):
        return _err("action должен быть status | fix | apply")
    dump = _base_dump_dir(b, a)
    bin_f = dump / 'Ext' / 'ParentConfigurations.bin'
    if not bin_f.is_file() and action != 'apply':
        return _err(f'нет {bin_f} — сначала выгрузка конфигурации (run_batch /DumpConfigToFiles '
                    'или lock_library с auto_dump)')
    json_f = dump / 'ParentConfigurations.json'
    lmap = tk.get('library_map') or str(Path(tdir) / 'library_map.json')

    def _run_conv(args: list) -> tuple:
        env = {k: v for k, v in os.environ.items() if not k.lower().startswith('http')}
        env['PYTHONIOENCODING'] = 'utf-8'
        p = subprocess.run([py or sys.executable, str(Path(tdir) / 'convert.py')] + args,
                           capture_output=True, text=True, timeout=300, cwd=str(tdir), env=env)
        return p.returncode, ((p.stdout or '') + (p.stderr or ''))[-3000:]

    if action in ('status', 'fix'):
        args = ['to-json', str(bin_f), str(json_f),
                '--config-dump', str(dump / 'ConfigDumpInfo.xml'),
                '--subsystems-folder', str(dump / 'Subsystems'),
                '--library-map', lmap, '--config-root', str(dump)]
        if action == 'fix':
            args.append('--fix-conflicts')
        code, out = _run_conv(args)
        if code != 0:
            return _err(f'convert.py exit {code}:\n{out}')
        try:
            data = json.loads(json_f.read_text(encoding='utf-8'))
        except (OSError, ValueError) as e:
            return _err(f'JSON не читается ({json_f}): {e}')
        cfgs = []
        for c in (data.get('configurations') or data if isinstance(data, list) else []):
            if not isinstance(c, dict):
                continue
            objs = c.get('objects') or {}
            variants = {}
            for v in (objs.values() if isinstance(objs, dict) else []):
                s = str(v.get('support', v) if isinstance(v, dict) else v)
                variants[s] = variants.get(s, 0) + 1
            cfgs.append({'name': c.get('name'), 'version': c.get('version'),
                         'provider': c.get('provider'), 'objects': len(objs), 'variants': variants})
        return _text({'ok': True, 'base': b['name'], 'action': action,
                      'json_file': str(json_f), 'configurations': cfgs,
                      'output': out.strip()[-1500:]})
    # apply: JSON → bin → загрузка в базу
    src_json = Path(a.get('json') or json_f)
    if not src_json.is_file():
        return _err(f'нет JSON поддержки {src_json} (сначала status/fix)')
    if bin_f.is_file():                       # бэкап старого bin
        bak = bin_f.with_name(bin_f.name + '.bak_' + time.strftime('%Y%m%d_%H%M%S'))
        shutil.copy2(bin_f, bak)
    code, out = _run_conv(['to-bin', str(src_json), str(bin_f)])
    if code != 0:
        return _err(f'convert.py to-bin exit {code}:\n{out}')
    # загрузка bin в базу: частичная загрузка только этого файла (как load_support_bin.cmd)
    res = t_run_batch({'base': b['guid'], 'skip_checkers': True,
                       'extra_keys': [f'/LoadConfigFromFiles"{dump}"'],
                       'files': ['Ext/ParentConfigurations.bin'],
                       'root': str(dump), 'timeout': a.get('timeout') or 1800})
    try:
        load_res = json.loads(res['content'][0]['text']) if isinstance(res, dict) else {}
    except (KeyError, IndexError, ValueError):
        load_res = {'raw': str(res)[:500]}
    return _text({'ok': True, 'convert': out.strip()[-800:], 'bin': str(bin_f),
                  'load': load_res})


# ── ibcmd без Конфигуратора: расширения, apply, ibcmd-rs (тикетs #29/#30/#31) ──

def _ibcmd_ctx(a: dict) -> dict:
    """База+маршрут для ibcmd-операций; error → уже готовый ответ."""
    st = _state()
    try:
        b = _resolve(st, str(a.get('base') or ''))
    except Exception as e:                                   # noqa: BLE001
        return {'error': 'база не найдена: %s' % e}
    # креды: аргумент → сохранённые у базы (конвенция base_users/COM)
    user = str(a.get('user') or '').strip() or str(b.get('user') or b.get('user_cfg') or '').strip()
    pwd = a.get('pwd')
    if pwd is None:
        pwd = str(b.get('pwd') or '') if b.get('pwd_set') else ''
    r = ibagent._route_ctx(b, str(a.get('route') or 'direct'), user, str(pwd))
    return r


def t_ibcmd_ext(a: dict) -> dict:
    """Расширения через ibcmd: list / info / set (safe_mode, active) — тикет #31."""
    r = _ibcmd_ctx(a)
    if not r.get('ok'):
        return _err(r.get('error') or 'база/маршрут не подошли')
    op = str(a.get('op') or 'list')
    tmo = float(a.get('timeout') or 0)
    if op == 'list':
        res = ibagent.ext_list(r, tmo)
    elif op == 'info':
        res = ibagent.ext_info(r, str(a.get('name') or ''), tmo)
    else:
        res = ibagent.ext_set(r, str(a.get('name') or ''),
                              str(a.get('safe_mode') or ''), str(a.get('active') or ''), tmo)
    return _text(res)


def t_apply_db_cfg(a: dict) -> dict:
    """ibcmd config apply --force: применить конфигурацию к БД без Designer (#30)."""
    r = _ibcmd_ctx(a)
    if not r.get('ok'):
        return _err(r.get('error') or 'база/маршрут не подошли')
    bkp = {}
    if a.get('backup', True):
        try:
            bkp = ibagent.backup_cd(r.get('cd') or '')
        except OSError as e:
            return _err('бэкап не удался (база открыта?): %s' % e)
    res = ibagent.apply_config(r, str(a.get('dynamic') or ''),
                               str(a.get('session_terminate') or ''),
                               float(a.get('timeout') or 0))
    if bkp.get('backup'):
        res['backup'] = bkp['backup']
    return _text(res)


def t_ibcmd_rs(a: dict) -> dict:
    """ibcmd-rs: version / export / check_update (телеметрия запрещена)."""
    cfg = config.load()
    op = str(a.get('op') or 'version')
    if op == 'version':
        v = ibagent.rs_version(cfg)
        return _text({'ok': bool(v), 'version': v,
                      'path': ibagent.rs_path(cfg) or 'не настроен (config.json: ibcmd_rs)'})
    if op == 'check_update':
        res = ibagent.rs_latest(cfg)
        if res.get('ok'):
            res['local'] = ibagent.rs_version(cfg)
            res['hint'] = ('обновление качаем вручную моими методами: curl -skL -x '
                           '<MITM-прокси> <url> — утилита ничего не качает/не шлёт сама')
        return _text(res)
    if op == 'export':
        src = str(a.get('source') or '')
        dst = str(a.get('target_dir') or '')
        if not src or not dst:
            return _err('нужны source (.cf/1Cv8.1CD) и target_dir')
        return _text(ibagent.rs_run(cfg, ['--source', src, 'export', '--target-dir', dst],
                                    float(a.get('timeout') or 0)))
    return _err("op: 'version' | 'export' | 'check_update'")


# ── Фоновые задачи (async: true у любого инструмента) ──────────────────
_JOBS: dict = {}
_JOB_SEQ = 0
_JOB_LOCK = threading.Lock()


def _job_watch(tool: str, a: dict) -> list:
    """Файлы, хвост которых job_status показывает во время выполнения."""
    try:
        st = _state()
        b = _resolve(st, str(a.get('base') or ''))
        out = [str(_base_dump_dir(b, a))]
        if tool == 'run_batch':
            out.append(str(_base_dump_dir(b, a) / 'run_batch_out.txt'))
        if a.get('out'):
            out.append(a['out'])
        if tool == 'lock_library':
            tk = _toolkit_cfg(a)
            if tk.get('dir'):
                out.append(str(Path(tk['dir']) / '1c_logs'))
        return out
    except Exception:                                         # noqa: BLE001
        return []


def _job_file(jid: str) -> Path:
    from core.paths import DATA_DIR
    d = Path(DATA_DIR) / 'jobs'
    d.mkdir(parents=True, exist_ok=True)
    return d / f'{jid}.json'


def _job_run(jid: str, name: str, args: dict):
    j = _JOBS[jid]
    try:
        j['result'] = call_tool(name, {**args, 'async': None})
        j['state'] = 'done' if not j['result'].get('isError') else 'error'
    except Exception as e:                                    # noqa: BLE001
        j['result'] = _err(f'{type(e).__name__}: {e}')
        j['state'] = 'error'
    finally:
        j['finished'] = time.time()
        try:                                                  # переживает рестарт сервера
            res = dict(j)
            res['result'] = j['result']
            _job_file(jid).write_text(json.dumps(res, ensure_ascii=False, default=str),
                                      encoding='utf-8')
        except Exception:                                     # noqa: BLE001
            pass


def _job_submit(name: str, args: dict) -> dict:
    global _JOB_SEQ
    with _JOB_LOCK:
        _JOB_SEQ += 1
        jid = f'job{_JOB_SEQ:04d}'
    _JOBS[jid] = {'id': jid, 'tool': name, 'base': args.get('base'), 'state': 'running',
                  'started': time.time(), 'result': None,
                  'watch': _job_watch(name, args), 'args': {k: v for k, v in args.items()
                                                            if k != 'db_password'}}
    threading.Thread(target=_job_run, args=(jid, name, args), daemon=True).start()
    return _text({'ok': True, 'job_id': jid, 'tool': name, 'state': 'running',
                  'hint': "поллинг: job_status(job_id) — статус, хвост лога 1С и вывод; "
                          'по завершении result целиком'})


def t_job_status(a: dict) -> dict:
    """Статус фоновой задачи: state/elapsed, во время выполнения — хвост логов
    (out-файл 1cv8, 1c_logs тулкита), после завершения — полный результат."""
    jid = str(a.get('job_id') or '')
    j = _JOBS.get(jid)
    if not j:                                                 # рестарт сервера — читаем с диска
        f = _job_file(jid)
        if f.is_file():
            try:
                j = json.loads(f.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                j = None
    if not j:
        return _err(f'задачи {jid!r} нет (job_list — список; живут до рестарта сервера)')
    run = j['state'] == 'running'
    out = {'ok': True, 'job_id': jid, 'tool': j['tool'], 'state': j['state'],
           'elapsed_sec': round((j.get('finished') or time.time()) - j['started'])}
    if run:
        out['logs'] = []
        for w in j.get('watch') or []:
            p = Path(w)
            if p.is_file():
                out['logs'].append({'file': str(p), 'tail': _slice_log(p, 2500)})
            elif p.is_dir():
                newest = max(p.glob('*.log'), key=lambda f: f.stat().st_mtime, default=None) \
                    if p.exists() else None
                if newest:
                    out['logs'].append({'file': str(newest), 'tail': _slice_log(newest, 2500)})
    else:
        out['result'] = j['result']
    return _text(out)


def t_job_list(a: dict) -> dict:
    """Список фоновых задач (id, инструмент, состояние, длительность)."""
    out = [{'id': j['id'], 'tool': j['tool'], 'base': j.get('base'), 'state': j['state'],
            'elapsed_sec': round((j.get('finished') or time.time()) - j['started'])}
           for j in _JOBS.values()]
    out.sort(key=lambda x: x['id'], reverse=True)
    return _text({'ok': True, 'count': len(out), 'jobs': out[:50]})



TOOLS = [
    ('launcher_status', 'Состояние BaseLauncher: версия, путь конфига, сколько баз/папок/платформ, '
     'число открытых сеансов, платформы по умолчанию.', {}, t_status),
    ('list_bases', 'Список баз 1С: guid, имя, папка, путь/URL, семейство, режим по умолчанию, '
     'открыта ли. Фильтры: query (подстрока по имени/пути/описанию), folder, family, running_only.',
     {'query': {'type': 'string'}, 'folder': {'type': 'string'},
      'family': {'type': 'string', 'description': '8.3 / 8.5'},
      'running_only': {'type': 'boolean'},
      'limit': {'type': 'integer', 'description': 'по умолчанию 100'}}, t_list_bases),
    ('get_base', 'Подробно о базе: где лежит, exe платформы, есть ли конфигуратор, хранилище '
     'конфигурации (каталог/пользователь/есть ли пароль), флаги паролей ИБ (сами пароли не отдаются), '
     'открытые режимы и PID, история запусков.',
     {'base': {'type': 'string', 'description': 'guid или имя (можно часть имени)'}},
     t_get_base),
    ('add_base', 'Добавить базу в список 1С (ibases.v8i). Файловая — path, серверная — server+ref; '
     'folder — куда в дереве (по умолчанию корень).',
     {'name': {'type': 'string'}, 'path': {'type': 'string'}, 'server': {'type': 'string'},
      'ref': {'type': 'string'}, 'folder': {'type': 'string'}}, t_add_base),
    ('add_folder', 'Создать папку (в т.ч. подпапку) в дереве ibases.v8i.',
     {'name': {'type': 'string'}, 'parent': {'type': 'string', 'description': 'по умолчанию /'}},
     t_add_folder),
    ('delete_base', 'Удалить базу или пустую папку из ibases.v8i (непустую папку 1С не даст удалить).',
     {'base': {'type': 'string'}}, t_delete_base),
    ('dryrun', 'Показать команду запуска, ничего не запуская (пароли в выводе скрыты).',
     {'base': {'type': 'string'}, 'mode': {'type': 'string', 'enum': ['enterprise', 'designer']},
      'platform': {'type': 'string', 'description': 'разово: версия/семейство/путь к exe'},
      'extra_keys': {'type': 'array', 'items': {'type': 'string'}}}, t_dryrun),
    ('launch_base', 'Запустить базу 1С (по умолчанию Предприятие). Если этот режим уже открыт — '
     'вернёт already_running с PID; force=true откроет второй сеанс. Через ~3 с окно базы '
     'выводится на передний план.',
     {'base': {'type': 'string'},
      'mode': {'type': 'string', 'enum': ['enterprise', 'designer']},
      'force': {'type': 'boolean'},
      'platform': {'type': 'string', 'description': 'разово запустить этой платформой (версия или путь)'},
      'extra_keys': {'type': 'array', 'items': {'type': 'string'},
                     'description': 'разовые ключи: /Debug, /C ..., /Execute "..."'},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'restart': {'type': 'boolean', 'description': 'перезапуск: сначала тихо завершить '
                   'существующие сеансы этой базы, затем запустить (в ответе killed: [pid])'},
      'empty_password': {'type': 'boolean',
                         'description': 'пользователь задан, пароля нет — передать явный /P "" '
                                        '(тоже корректный вариант; по умолчанию /N идёт без /P, '
                                        'платформа сама подставляет пустой пароль)'}}, t_launch),
    ('run_processing', 'Открыть базу сразу с внешней обработкой/отчётом: /Execute "файл.epf|erf" '
     'и при необходимости /C "параметры".',
     {'base': {'type': 'string'}, 'processing': {'type': 'string'},
      'params': {'type': 'string'},
      'mode': {'type': 'string', 'enum': ['enterprise', 'designer']},
      'force': {'type': 'boolean'},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'}}, t_run_processing),
    ('run_batch', 'Пакетная команда Конфигуратора: запустить и ДОЖДАТЬСЯ выхода, вернув exit code '
     'и хвост лога. ВАЖНО: для длинных операций (полный дамп ~5 мин и дольше) передавай '
     'async: true — ответ придёт сразу с job_id (дальше job_status), иначе HTTP-мост может '
     'обрубить соединение (WinError 10054) при живом 1cv8 и результат потеряется. '
     'Поддерживаемые операции: DumpCfg, DumpConfigToFiles, LoadConfigFromFiles, '
     '/ConfigurationRepository* (захват/помещение/обновление), /CheckConfig. Ключи 1С — '
     'extra_keys (например ["/DumpCfgD:\\\\temp\\\\base.cf"]); out — путь для /Out, его содержимое '
     'вернётся в log. Хранилище: objects — список полных имён объектов '
     '(Catalog.ВидыДокументовЭДО, CommonModule.X) — сервер сам соберёт XML и допишет '
     '-objects к последнему ключу: extra_keys=["/ConfigurationRepositoryLock"] — захват, '
     '["/ConfigurationRepositoryUnLock","-force"] — освобождение; objects_file — готовый XML. '
     'Если база открыта в Конфигураторе, вернёт already_running (allow_running=true '
     '— запускать всё равно). timeout — секунды, по умолчанию 1800. '
     'Перед частичной загрузкой files с Form.xml автоматически прогоняются ЧЕКЕРЫ ФОРМ '
     'из настроек программы, отобранные по платформе базы (8.3 / 8.5 / mobile): '
     'form-validate (дубли id, битые обработчики) и канон МП-форм form_canon_check '
     '(мобильное приложение). mode=block у чекера блокирует заливку при ошибках, '
     'mode=warn — предупреждение в checker_warnings. skip_checkers=true — пропустить.',
     {'base': {'type': 'string'},
      'extra_keys': {'type': 'array', 'items': {'type': 'string'}},
      'objects': {'type': 'array', 'items': {'type': 'string'},
                  'description': 'полные имена объектов для -objects (захват/освобождение в хранилище)'},
      'objects_file': {'type': 'string', 'description': 'готовый XML-файл списка объектов'},
      'files': {'type': 'array', 'items': {'type': 'string'},
                'description': 'частичная загрузка XML в базу: rel-пути (CommonModules/X/Ext/Module.bsl) '
                               'или имена объектов (ОбщийМодуль.X → файл+поддерево). Сервер пишет '
                               'load_list.txt и дописывает платформенные ключи -listFile/-partial/'
                               '-updateConfigInfo/-Format Hierarchical (синтаксис проверен на 8.5.1, '
                               'база под хранилищем); служебные файлы поддержки (ConfigDumpInfo.xml, '
                               'ParentConfigurations.bin) исключаются. Form.xml перед загрузкой '
                               'прогоняются через чекеры форм (настройки программы). Успешная '
                               'загрузка пишется в журнал базы (changes.json: файлы+sha256). '
                               'Требует extra_keys ["/LoadConfigFromFiles<каталог>"]'},
      'root': {'type': 'string', 'description': 'каталог XML-исходников для files/dump_changes '
                                                '(по умолчанию dump_dir/git_dir базы)'},
      'out': {'type': 'string', 'description': 'путь для /Out (текст вернётся в log)'},
      'timeout': {'type': 'number'},
      'allow_running': {'type': 'boolean'},
      'disable_dialogs': {'type': 'boolean', 'description': 'по умолчанию true'},
      'allow_extra_files': {'type': 'boolean', 'description': 'разрешить загрузку, даже если в git-рабочей копии выгрузки есть изменения вне списка files (по умолчанию — стоп)'},
      'skip_checkers': {'type': 'boolean', 'description': 'не прогонять чекеры форм перед загрузкой (по умолчанию false)'},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'empty_password': {'type': 'boolean',
                         'description': 'пользователь задан, пароля нет — передать явный /P "" '
                                        '(тоже корректный вариант; по умолчанию /N идёт без /P, '
                                        'платформа сама подставляет пустой пароль)'},
      'backup': {'type': 'boolean', 'description': 'авто-бэкап 1Cv8.1CD перед пишущей операцией '
                   '(LoadConfigFromFiles/UpdateDBCfg/RepositoryCommit...) в data/backups/<база>/<ts>/; '
                   'по умолчанию true, на читающих операциях (/Dump*) не делается'},
      'platform': {'type': 'string'}}, t_run_batch),
    ('update_base', 'Обновление базы на поддержке типовым файлом поставщика: бэкап файловой '
     'базы (robocopy, сверка 1Cv8.1CD) → Конфигуратор /UpdateCfg <cf|cfu> + /UpdateDBCfg '
     '→ COM-проверка версии. cf — путь к файлу обновления (полный 1cv8.cf обновляет с любой '
     'версии; cfu — проверяйте FromVersions цепочки). Успех: exit 0 и строка лога '
     '«Обновление конфигурации успешно завершено». Первый запуск клиента выполнит '
     'обработчики обновления БСП — запустить базу вручную. dynamic=true — реструктуризация '
     'в динамическом режиме; backup=false — без бэкапа; check=false — не проверять версию; '
     'timeout — секунды, по умолчанию 3600.',
     {'base': {'type': 'string'}, 'cf': {'type': 'string'},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'platform': {'type': 'string'},
      'dynamic': {'type': 'boolean'}, 'backup': {'type': 'boolean', 'description': 'по умолчанию true'},
      'check': {'type': 'boolean', 'description': 'проверить версию после (COM), по умолчанию true'},
      'out': {'type': 'string'}, 'timeout': {'type': 'number'},
      'allow_running': {'type': 'boolean'}}, t_update_base),
    ('repository_connect', 'Привязать базу к хранилищу конфигурации (/ConfigurationRepositoryBindCfg) '
     'с рабочей комбинацией флагов -forceReplaceCfg -forceBindAlreadyBindedUser (по умолчанию оба '
     'включены). При типовых ошибках («Конфигурация не пустая!», «у пользователя уже есть база, '
     'связанная с данным хранилищем») возвращает hints, какой флаг нужен. Хранилище должно быть '
     'прописано у базы (storage dir).',
     {'base': {'type': 'string'},
      'force_replace_cfg': {'type': 'boolean', 'description': 'по умолчанию true'},
      'force_bind_already_binded_user': {'type': 'boolean', 'description': 'по умолчанию true'},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'}}, t_repository_connect),
    ('create_base', 'Создать пустую файловую базу ibcmd infobase create (конфигуратор в батче '
     'сам базу не создаёт — «Информационная база не обнаружена!»). path — каталог базы '
     '(родительский, без 1Cv8.1CD); platform — путь к 1cv8.exe (по умолчанию платформа '
     'семейства по умолчанию); locale — по умолчанию ru_RU.',
     {'path': {'type': 'string'}, 'platform': {'type': 'string'},
      'locale': {'type': 'string'}}, t_create_base),
    ('upload_files_pipeline', 'Пайплайн заливки правок в базу под хранилищем одним вызовом: '
     'UUID-проверка (объект пересоздан = стоп ДО всего) → захват объектов → частичные загрузки '
     'проходами (порядок важен: сначала зависимости — картинки/стили/шаблоны, потом объекты с '
     'формами; иначе XDTO) с авто-бэкапом 1Cv8.1CD перед первой загрузкой → контрольный '
     '/DumpConfigToFiles со сверкой файлов с источником → (commit=true) помещение в хранилище. '
     'merge_root — каталог-источник правок; passes=[{name, files[]}]; lock_objects — полные '
     'имена (новые объекты верхнего уровня => добавить Configuration); uuid_map={rel: uuid} — '
     'карта эталонных UUID. Каждый шаг падает => СТОП, в ответе stopped_at и шаги в steps. '
     'Для длинных заливок async: true.',
     {'base': {'type': 'string'}, 'merge_root': {'type': 'string'},
      'passes': {'type': 'array', 'items': {'type': 'object'}},
      'lock_objects': {'type': 'array', 'items': {'type': 'string'}},
      'uuid_map': {'type': 'object'},
      'commit': {'type': 'boolean'}, 'verify': {'type': 'boolean', 'description': 'по умолчанию true'},
      'skip_checkers': {'type': 'boolean'}, 'backup': {'type': 'boolean', 'description': 'по умолчанию true'},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'}}, t_upload_files_pipeline),
    ('git_baseline', 'Сделать каталог XML-выгрузки базы git-репозиторием: ветка xml-state, '
     'автокоммит baseline (после первичной выгрузки XML). Дальше контроль изменений — git: '
     'dump_changes показывает git status/diff, а run_batch с files блокирует загрузку, если '
     'в рабочей копии есть изменения вне списка -files (фантомные правки платформы).',
     {'base': {'type': 'string'},
      'root': {'type': 'string', 'description': 'каталог XML-выгрузки (по умолчанию dump_dir базы)'}},
     t_git_baseline),
    ('dump_changes', 'Изменённые файлы XML-выгрузки базы с момента прошлой выгрузки '
     '(сравнение с манифестом: новые/изменённые по mtime+size, удалённые). Каталог — root, '
     'иначе корень из манифеста прошлой выгрузки, иначе git_dir базы. Плюс журнал загрузок '
     'run_batch (changes.json): что грузилось в базу последний раз (файлы+sha256, ревизия '
     'хранилища) и что в исходниках поменялось/пропало с той загрузки. годится, чтобы понять, '
     'что нести в хранилище (список для run_batch -files / -objects).',
     {'base': {'type': 'string'},
      'root': {'type': 'string', 'description': 'каталог XML-исходников (по умолчанию — из манифеста/git_dir)'},
      'limit': {'type': 'number', 'description': 'макс. файлов в ответе, по умолчанию 200'},
      'diff_file': {'type': 'string', 'description': 'git-режим: полный diff одного файла (git diff -- <file>)'}},
     t_dump_changes),
    ('list_sessions', 'Открытые сеансы 1С: база, режим, PID, заголовок окна, есть ли видимое окно.',
     {}, t_sessions),
    ('activate_session', 'Переключиться на окно открытого сеанса: по base (guid/имя) или pid; '
     'mode — если база открыта в двух режимах.',
     {'base': {'type': 'string'}, 'pid': {'type': 'integer'},
      'mode': {'type': 'string', 'enum': ['enterprise', 'designer']}}, t_activate),
    ('set_platform', 'Закрепить платформу за базой: '
     'platform = версия ("8.3.25.1336", "8.3.25"), семейство ("8.5") или полный путь к exe; '
     'auto=true — вернуть автоматический подбор. Дальше база всегда запускается этой платформой.',
     {'base': {'type': 'string'},
      'platform': {'type': 'string', 'description': 'версия, семейство или путь к 1cv8.exe'},
      'auto': {'type': 'boolean'},
      'mode': {'type': 'string', 'enum': ['enterprise', 'designer'],
               'description': 'для какого режима важнее (designer требует толстый клиент)'}},
     t_set_platform),
    ('detect_platform', 'Узнать версию сервера 1С по COM-подключению (без окна 1С), перебором '
     'платформ до совпадения, и закрепить за базой платформу этой версии. Работает и когда '
     'версии не совпали: 1С в тексте ошибки отдаёт версию сервера, дальше подключение идёт '
     'платформой ровно этой версии. pin=false — только показать, не закреплять.',
     {'base': {'type': 'string'}, 'pin': {'type': 'boolean'}}, t_detect_platform),
    ('base_maintenance', 'Закрыть базу на обслуживание: запуск из стартера запрещается '
     '(с таймаутом авто-снятия, по умолчанию 12 ч), опционально принудительно завершаются '
     'живые сеансы этой базы (kick_sessions=true, только сеансы этой базы по её пути в '
     'командной строке). off=true — снять блокировку.',
     {'base': {'type': 'string'}, 'minutes': {'type': 'number'},
      'note': {'type': 'string'}, 'kick_sessions': {'type': 'boolean'},
      'off': {'type': 'boolean'}}, t_maintenance),
    ('close_sessions', 'Лёгкое завершение живых сеансов базы БЕЗ режима обслуживания и '
     'блокировки запуска — для перезапуска клиента перед прогонами (TestPilot/автотесты) '
     'и динамического обновления. Отбор сеансов — по пути/Srvr+Ref этой базы в командной '
     'строке (как base_maintenance kick_sessions), чужие базы не затрагиваются. '
     'timeout (сек) — мягкое закрытие (WM_CLOSE), затем принудительное; 0 — сразу /F. '
     'mode (designer|enterprise) — завершить только сеансы этого режима '
     '(например, прибить конфигуратор, не трогая предприятие). '
     'Нет сеансов → count: 0 (не ошибка).',
     {'base': {'type': 'string'}, 'timeout': {'type': 'number'},
      'mode': {'type': 'string', 'enum': ['designer', 'enterprise']}}, t_close_sessions),
    ('base_cominfo', 'Подключиться к базе по COM (comcntr.dll) и получить: имя, версию и '
     'разработчика конфигурации, режим совместимости, поддержку расширений, пользователей ИБ '
     '(всего/активных, список), текст ошибки подключения. Нужны логин/пароль пользователя ИБ '
     '(можно save=true — сохранить).',
     {'base': {'type': 'string'}, 'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'save': {'type': 'boolean'}, 'timeout': {'type': 'number'}}, t_cominfo),
    ('journal_reg_dump', 'Выгрузка журнала регистрации базы за период без открытия клиента: '
     'OneScript (.os) + V83.COMConnector (COM-движок без багов pywin32 на датах и русских '
     'методах), comcntr.dll подбирается под платформу базы (временная HKCU-регистрация). '
     'Возвращает records (дата, уровень, имя приложения, представление события...) '
     'первые limit записей по возрастанию даты, полный XML — в file. tip=1 представления, '
     '0 — сырые данные. Активные сеансы другой версии платформы — авто-переподключение под '
     'названную версию. Рекомендуется async: true на длинных периодах.',
     {'base': {'type': 'string'}, 'date_from': {'type': 'string', 'description': 'YYYY-MM-DD или YYYYMMDDHHMMSS'},
      'date_to': {'type': 'string'}, 'limit': {'type': 'number'},
      'tip': {'type': 'number'}, 'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'timeout': {'type': 'number'}}, t_journal),
    ('set_storage', 'Задать хранилище конфигурации у базы (ключи конфигуратора '
     '/ConfigurationRepositoryF/-N/-P): dir вида tcp://host:2543/имя_хранилища или \\\\сервер\\папка, '
     'user, pwd (пустая строка — без пароля). clear=true — снять хранилище. '
     'Если pwd не передан, сохраняется прежний.',
     {'base': {'type': 'string'}, 'dir': {'type': 'string'},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'clear': {'type': 'boolean'}}, t_set_storage),
    ('set_credentials', 'Задать пользователя и пароль базы 1С (/N /P и COM-подключение). '
     'Пустая строка стирает сохранённое значение. Для Конфигуратора можно задать свой логин '
     '(user_cfg) и пароль (pwd_cfg); пустой user_cfg = как для Предприятия.',
     {'base': {'type': 'string'}, 'user': {'type': 'string'},
      'user_cfg': {'type': 'string', 'description': 'пользователь Конфигуратора (необязательно)'},
      'pwd': {'type': 'string', 'description': 'пароль Предприятия'},
      'pwd_cfg': {'type': 'string', 'description': 'пароль Конфигуратора (если отличается)'}},
     t_set_credentials),
    ('base_users', 'Пользователи информационной базы через COM: штатный '
     'ПользователиИнформационнойБазы.ПолучитьПользователей() (список зарегистрированных '
     'пользователей ИБ, не зависит от наличия справочника Пользователи), с откатом на справочник '
     'Пользователи/ПользователиИБ конфигурации. В ответе users (имена), users_source (откуда взят), '
     'users_count, users_ib_error. Пустой список — в базе нет зарегистрированных пользователей, '
     'это не ошибка. Креды: аргумент user/pwd → сохранённые у базы; если логин не сохранён — '
     'dev-фолбэк «Администратор + пустой пароль» (в ответе cred_source видно, чем подключились, '
     'tried_empty_password=true — пробовали пустой пароль). Найденный логин затем пишется '
     'через set_credentials.',
     {'base': {'type': 'string'}, 'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'timeout': {'type': 'number'}}, t_base_users),
    ('com_credentials', 'Креды для COM-подключения к базе (строка подключения, пользователь, '
     'пароль) — для внешних скриптов засева/COM-автоматизации, чтобы не хардкодить учётки. '
     'Отдаёт только сохранённое у базы; пароль НЕ выдумывает — если логина нет, подсказка '
     'dev-конвенции (Администратор + пустой, проверить base_users).',
     {'base': {'type': 'string'}}, t_com_credentials),
    ('base_cache', 'Кэш клиента 1С для одной базы: what=info (размеры), config (кэш программы/конфигурации: '
     '%LOCALAPPDATA%/1C/1cv8/<guid> — Config, ConfigSave, SICache, cgf-cache, cfgrepo), '
     'user (настройки пользователя: %APPDATA%/1C/1cv8/<guid> — 1cv8.pfl, def.usr), '
     'program (общий для всех пользователей ПК: %PROGRAMDATA%/1C/1cv8/<guid>), both. '
     'Данные базы не затрагиваются; очищать только при закрытых сеансах.',
     {'base': {'type': 'string'},
      'what': {'type': 'string', 'enum': ['info', 'config', 'user', 'program', 'both']}}, t_base_cache),
    ('move_base', 'Перенести базу в папку дерева (пишется Folder= в ibases.v8i, как перетаскивание '
     'в интерфейсе). base — имя или guid базы; folder — полный путь папки ("/Разработка/Проекты") '
     'или "/", чтобы убрать из папок («Без папки»). Папка должна существовать (add_folder).',
     {'base': {'type': 'string'}, 'folder': {'type': 'string'}}, t_move_base),
    ('list_platforms', 'Установленные платформы 1С: версия, семейство 8.3/8.5, разрядность, '
     'exe и exe тонкого клиента, есть ли конфигуратор, какая платформа по умолчанию для семейства.',
     {}, t_platforms),
    ('list_storages', 'Базы, подключённые к хранилищу конфигурации: каталог хранилища, пользователь, '
     'есть ли сохранённый пароль (сам пароль не отдаётся).', {}, t_storages),
    ('recent_launches', 'История недавних запусков (что запускали, когда, сколько раз).',
     {'limit': {'type': 'integer', 'description': 'по умолчанию 15'}}, t_recent),
    ('open_web', 'Открыть веб-базу (ws=) в браузере по умолчанию.',
     {'base': {'type': 'string'}}, t_open_web),
    ('launch_params', 'Как запускается база 1С — параметры для всех случаев, если непонятно '
     'как её поднимать (например, без пароля). Возвращает: тип подключения (file/server/web), '
     'пользователя, есть ли пароль (значение не показываем; без пароля — БЕЗ /P, '
     'аутентификация ОС), точные командные строки enterprise/designer (пароли замаскированы), '
     'строку для COM-коннектора, подключение хранилища (ключи /ConfigurationRepository*), '
     'exe и версию платформы. Команду руками не собирай — launch_base/run_batch делают это сами.',
     {'base': {'type': 'string'}}, t_launch_params),
    ('list_subsystems', 'Подсистемы конфигурации и объекты в них. Два формата-источника: '
     'XML-выгрузка базы (dump_dir базы или аргумент) и **EDT-репозиторий** — dump_dir '
     'указывает на src EDT-проекта (Subsystems/*.mdo), base тогда можно не задавать. '
     'Без subsystem — все подсистемы (имя, синоним, счётчики объектов/дочерних); '
     'с subsystem — список объектов (EDT: DataProcessor.X; translate=true → Обработка.X) '
     'с рекурсивным обходом вложенных подсистем. Для XML-выгрузок 8.5 uuid объектов '
     'резолвится по дампу и ConfigDumpInfo.xml (неразрешённые — объекты поставщиков, '
     'поле uuid_unresolved).',
     {'base': {'type': 'string'}, 'subsystem': {'type': 'string',
                  'description': 'имя подсистемы — тогда вернуть её объекты'},
      'dump_dir': {'type': 'string', 'description': 'каталог XML-выгрузки (по умолчанию — у базы)'},
      'include_subsystems': {'type': 'boolean', 'description': 'вложить объекты дочерних подсистем (по умолчанию true)'}},
     t_list_subsystems),
    ('lock_library', 'Захват/освобождение объектов библиотеки (набора подсистем) в хранилище '
     'конфигурации — обёртка тулкита обновлений (настройки программы → «Тулкит хранилища»: '
     'dir с lock_unlock.py, python, platform_dir, library_map). Список объектов собирается '
     'по XML-выгрузке базы, общие объекты (макросы library_map) исключаются. mode=lock — '
     'захват (update из хранилища до, UpdateDBCfg после); unlock — отмена захвата (-force: '
     'локальные правки незахваченных объектов теряются!); list — пробный список объектов '
     'без захвата (обязателен перед lock: десятки тысяч объектов = захват всей конфигурации); '
     'libraries — карта библиотек из library_map.json. У базы должно быть задано хранилище '
     '(set_storage). Логи 1cv8 — <тулкит>/1c_logs, финал «успешно завершен(а)».',
     {'base': {'type': 'string'}, 'library': {'type': 'string'}, 'mode': {'type': 'string',
                  'description': 'lock | unlock | list | libraries (по умолчанию lock)'},
      'auto_dump': {'type': 'boolean', 'description': 'свежая выгрузка конфигурации перед операцией (по умолчанию true для lock/unlock)'},
      'dump_dir': {'type': 'string'}, 'include_shared': {'type': 'boolean'},
      'no_filter_redundant': {'type': 'boolean'}, 'no_update_before': {'type': 'boolean'},
      'db_user': {'type': 'string'}, 'db_password': {'type': 'string'},
      'toolkit_dir': {'type': 'string'}, 'python': {'type': 'string'},
      'platform_dir': {'type': 'string'}, 'library_map': {'type': 'string'},
      'timeout': {'type': 'number'}}, t_lock_library),
    ('support_config', 'Поддержка конфигурации (ParentConfigurations.bin — платформа выгружает '
     'только в бинарном виде, текстового вида нет). Конвертация bin ↔ JSON тулкитом '
     'обновлений (convert.py). action=status — bin → JSON и сводка по конфигурациям-'
     'поставщикам (имя, версия, объекты, варианты поддержки 0=NOT_EDITABLE/1=WITH_SUPPORT/'
     '2=REMOVED); fix — то же + исправление конфликтов NOT_EDITABLE (5 волн тулкита); '
     'apply — правленный JSON → bin (бэкап старого bin рядом) + загрузка в базу через '
     '/LoadConfigFromFiles -Files "Ext\\ParentConfigurations.bin". Работает по XML-выгрузке '
     'базы (dump_dir): bin — <dump>/Ext/ParentConfigurations.bin.',
     {'base': {'type': 'string'}, 'action': {'type': 'string',
                  'description': 'status | fix | apply (по умолчанию status)'},
      'dump_dir': {'type': 'string'}, 'json': {'type': 'string',
                  'description': 'свой JSON для apply (по умолчанию <dump>/ParentConfigurations.json)'},
      'toolkit_dir': {'type': 'string'}, 'python': {'type': 'string'},
      'library_map': {'type': 'string'}, 'timeout': {'type': 'number'}}, t_support_config),
    ('job_status', 'Статус фоновой задачи (async: true у любого инструмента — ответ сразу с '
     'job_id, дальше поллинг этим инструментом). Во время выполнения: state=running, '
     'elapsed и хвост живых логов (out-файл 1cv8 run_batch_out.txt, 1c_logs тулкита). '
     'После: state=done/error и полный результат инструмента (вывод консоли, exit code, '
     'захваченные объекты). Результаты персистентны: переживают рестарт сервера '
     '(data/jobs/<id>.json).',
     {'job_id': {'type': 'string'}}, t_job_status),
    ('job_list', 'Список фоновых задач: id, инструмент, база, состояние, длительность.',
     {}, t_job_list),
    # ── ibcmd без Конфигуратора + агентский режим + ibcmd-rs (тикетs #29/#30/#31) ──
    ('ibcmd_ext', 'Управление расширениями конфигурации через ibcmd (без Конфигуратора, '
     'тикет #31): op=list — список расширений; op=info — свойства по имени (включая '
     'безопасный режим); op=set — изменить: safe_mode/active = "yes"/"no" (снятие '
     'безопасного режима расширения = safe_mode:"no" — обработки расширения заработают). '
     'route=direct (по умолчанию, файловая база через --db-path) или agent — поднимает '
     'ibsrv.exe (автономный сервер, direct-gate) и работает через --pid; база должна быть '
     'закрыта. user/pwd — пользователь ИБ (ibcmd без --user может ждать ввода). '
     'Телеметрия/репорты утилит запрещены и блокируются.',
     {'base': {'type': 'string'}, 'op': {'type': 'string', 'enum': ['list', 'info', 'set']},
      'name': {'type': 'string'},
      'safe_mode': {'type': 'string', 'enum': ['yes', 'no']},
      'active': {'type': 'string', 'enum': ['yes', 'no']},
      'route': {'type': 'string', 'enum': ['direct', 'agent']},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'timeout': {'type': 'number'}}, t_ibcmd_ext),
    ('apply_db_cfg', 'Применить конфигурацию к базе без Конфигуратора (тикет #30): '
     'ibcmd infobase config apply --force. Перед применением — авто-бэкап 1Cv8.1CD '
     '(backup=false отключает; база должна быть закрыта). dynamic="disable"|"enable"; '
     'session_terminate="force"|"continue". route=direct|agent — как в ibcmd_ext.',
     {'base': {'type': 'string'},
      'dynamic': {'type': 'string', 'enum': ['disable', 'enable']},
      'session_terminate': {'type': 'string', 'enum': ['force', 'continue']},
      'route': {'type': 'string', 'enum': ['direct', 'agent']},
      'backup': {'type': 'boolean', 'description': 'авто-бэкап 1Cv8.1CD, по умолчанию true'},
      'user': {'type': 'string'}, 'pwd': {'type': 'string'},
      'timeout': {'type': 'number'}}, t_apply_db_cfg),
    ('ibcmd_rs', 'ibcmd-rs (Rust-реализация, опционально; путь в config.json: ibcmd_rs): '
     'op=version — локальная версия; op=export — быстрый экспорт CF/1CD→XML '
     '(source — .cf или 1Cv8.1CD, target_dir — куда; в разы быстрее платформенного '
     'ibcmd на >=8.3.27); op=check_update — последний релиз на GitHub (тег/URL; качаем '
     'вручную, утилита сама ничего не отправляет). Только читающие операции; запись — '
     'нативным ibcmd. Телеметрия/репорты запрещены и блокируются.',
     {'op': {'type': 'string', 'enum': ['version', 'export', 'check_update']},
      'source': {'type': 'string'}, 'target_dir': {'type': 'string'},
      'timeout': {'type': 'number'}}, t_ibcmd_rs),
]

TOOL_MAP = {name: (desc, schema, fn) for name, desc, schema, fn in TOOLS}

# ── аннотации инструментов (MCP ToolAnnotations: подсказки клиентам о побочных
#    эффектах). Read-only — ничего не меняют; состояние меняют остальные. ──
READ_ONLY_TOOLS = {
    'launcher_status', 'list_bases', 'get_base', 'dryrun', 'list_sessions',
    'activate_session', 'list_platforms', 'list_storages', 'recent_launches',
    'launch_params', 'list_subsystems', 'dump_changes', 'base_cominfo',
    'base_users', 'com_credentials', 'job_status', 'job_list', 'detect_platform',
}
# деструктивные: удаление баз/папок, разблокировка с потерей правок, чистка кэша
DESTRUCTIVE_TOOLS = {'delete_base', 'base_cache'}
# идемпотентные записи: повтор с теми же аргументами — тот же эффект
IDEMPOTENT_TOOLS = {'set_storage', 'set_credentials', 'set_platform', 'move_base',
                    'add_folder', 'git_baseline'}


def _tool_annotations(name: str) -> dict:
    read_only = name in READ_ONLY_TOOLS
    return {
        'readOnlyHint': read_only,
        'destructiveHint': (not read_only) and name in DESTRUCTIVE_TOOLS,
        'idempotentHint': read_only or name in IDEMPOTENT_TOOLS,
        'openWorldHint': False,      # всё локально: ibases.v8i, процессы, хранилища 1С
    }

REQUIRED = {
    'get_base': ['base'], 'launch_base': ['base'], 'run_processing': ['base', 'processing'],
    'run_batch': ['base', 'extra_keys'], 'update_base': ['base', 'cf'], 'dump_changes': ['base'], 'git_baseline': ['base'],
    'delete_base': ['base'], 'dryrun': ['base'], 'open_web': ['base'],
    'close_sessions': ['base'],
    'add_base': ['name'], 'add_folder': ['name'], 'move_base': ['base', 'folder'],
    'lock_library': ['base', 'library'], 'support_config': ['base'],
    'launch_params': ['base'],
    'ibcmd_ext': ['base'], 'apply_db_cfg': ['base'],
}


def tools_list() -> list:
    out = []
    for name, desc, schema, _ in TOOLS:
        out.append({'name': name, 'description': desc,
                    'inputSchema': {'type': 'object', 'properties': schema,
                                    'additionalProperties': False,
                                    'required': REQUIRED.get(name, [])},
                    'annotations': _tool_annotations(name)})
    return out


def _truncate_result(res: dict) -> dict:
    """Обрезка огромного текста результата с ясной пометкой (best practice MCP:
    CHARACTER_LIMIT + truncation metadata). Внутренние цепочки (t_run_batch →
    t_repository_connect и т.п.) читают результат ДО этой обрезки — не задето."""
    try:
        c = res['content'][0]
        if c.get('type') == 'text' and len(c['text']) > CHARACTER_LIMIT:
            cut = len(c['text']) - CHARACTER_LIMIT
            c['text'] = (c['text'][:CHARACTER_LIMIT]
                         + f'\n… [ответ обрезан: убрано ещё {cut} символов сверх '
                           f'CHARACTER_LIMIT={CHARACTER_LIMIT}; сузьте запрос — '
                           f'limit/фильтры/период]')
    except (KeyError, IndexError, TypeError):
        pass
    return res


def call_tool(name: str, args: dict) -> dict:
    item = TOOL_MAP.get(name)
    if not item:
        res = _err(f'неизвестный инструмент: {name}')
        res['meta'] = {'tool': name, 'ms': 0}
        return res
    if args.get('async') and name not in ('job_status', 'job_list'):
        return _job_submit(name, args)
    _, _, fn = item
    t0 = time.time()
    try:
        res = fn(args or {})
    except ValueError as e:                       # осмысленные ошибки (не найдено/уже открыто)
        res = _err(e)
    except Exception as e:                        # noqa: BLE001  — наружу текстом, не 500
        res = _err(f'{type(e).__name__}: {e}')
    res['meta'] = {'tool': name, 'ms': int((time.time() - t0) * 1000)}
    # аудит: если сервер умрёт на чужом вызове, в audit.log останется ВИНОВНИК
    # (последний tools/call перед смертью) — иначе POST /mcp в логах анонимен.
    try:
        from core.paths import DATA_DIR as _d
        with open(os.path.join(_d, 'audit.log'), 'a', encoding='utf-8') as _af:
            _af.write(json.dumps({
                'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
                'action': 'tools/call',
                'detail': {'tool': name,
                           'base': args.get('base') if isinstance(args, dict) else None,
                           'ok': not res.get('isError'), 'ms': res['meta']['ms']},
            }, ensure_ascii=False) + '\n')
    except Exception:                                         # noqa: BLE001
        pass
    return _truncate_result(res)


# ---------------------------------------------------------------- JSON-RPC
def handle(req: dict) -> dict | None:
    """Обработать одно JSON-RPC сообщение. None — для уведомлений (ответ не нужен)."""
    if not isinstance(req, dict) or req.get('jsonrpc') != '2.0':
        return {'jsonrpc': '2.0', 'id': (req or {}).get('id'),
                'error': {'code': -32600, 'message': 'Invalid Request'}}
    method = req.get('method') or ''
    rid = req.get('id')
    if rid is None and method.startswith('notifications/'):
        return None
    if method == 'initialize':
        want = ((req.get('params') or {}).get('protocolVersion') or '').strip()
        return {'jsonrpc': '2.0', 'id': rid, 'result': {
            'protocolVersion': want if want in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL,
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': {'name': SERVER_NAME, 'version': SERVER_VERSION},
            'instructions': 'BaseLauncher: список баз 1С, запуск в Предприятии/Конфигураторе, '
                            'запуск с внешней обработкой (/Execute), открытые сеансы и '
                            'переключение окон, добавление баз/папок в ibases.v8i, '
                            'хранилища конфигурации, установленные платформы.'}}
    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': rid, 'result': {}}
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': rid, 'result': {'tools': tools_list()}}
    if method == 'tools/call':
        p = req.get('params') or {}
        return {'jsonrpc': '2.0', 'id': rid,
                'result': call_tool(p.get('name') or '', p.get('arguments') or {})}
    if method in ('resources/list', 'prompts/list'):
        key = method.split('/')[0]
        return {'jsonrpc': '2.0', 'id': rid, 'result': {key: []}}
    return {'jsonrpc': '2.0', 'id': rid,
            'error': {'code': -32601, 'message': f'Method not found: {method}'}}


def handle_http(body):
    """Тело HTTP-запроса → тело ответа (dict / list / None=202)."""
    if isinstance(body, list):
        out = [r for r in (handle(x) for x in body) if r is not None]
        return out or None
    return handle(body)
