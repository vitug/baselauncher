# -*- coding: utf-8 -*-
"""ibcmd-операции без Конфигуратора + агентский режим (ibsrv) + ibcmd-rs.

Тикеты #29/#30/#31 + задача 20.12: управление расширениями (снятие безопасного
режима/активация), применение конфигурации БД, быстрый экспорт XML через
ibcmd-rs (опционально, путь в config.json: ibcmd_rs).

Маршруты:
  direct — ibcmd лезет в файловую базу сам (--db-path);
  agent  — поднимается ibsrv.exe (автономный сервер, direct-gate, свой --data),
           операции идут через --pid=<pid> (тикет #31), сервер глушится после.

ЗАПРЕТ: телеметрия и автоматические отчёты. Любые флаги --report-* / --telemetry*
отклоняются ДО запуска утилит (ibcmd-rs умеет их, нам нельзя — политика хоста).
Только stdlib: модуль живёт в core/ и используется конфигом/CLI без venv.
"""
import datetime
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from core import dbtools

# флаги, которые нельзя передавать утилитам НИКОГДА (телеметрия/репорты)
FORBIDDEN_FLAGS = ('--report-issue', '--report', '--telemetry', '--track')

DEFAULT_TIMEOUT = 15 * 60          # сек: ibcmd без --user может ждать ввода с консоли вечно

# живые агентские серверы: db_path → {'proc', 'data'}
_AGENTS: dict = {}


def _guard(args) -> None:
    """Отклонить телеметрию/репорты до запуска любой утилиты."""
    bad = [a for a in (args or []) if isinstance(a, str)
           and any(a == f or a.startswith(f + '=') or a.startswith(f + '-')
                   for f in FORBIDDEN_FLAGS)]
    if bad:
        raise ValueError('запрещённые флаги (телеметрия/репорты отключены политикой): %s'
                         % ', '.join(bad))


# ── маршрут и учётные данные ────────────────────────────────────────────────

def resolve(base: dict) -> dict:
    """Файловая база → {ok, ibcmd, db_path, cd} | {ok: False, error}."""
    info = dbtools.disk_base(base)
    if not info['ok']:
        return {'ok': False, 'error': 'нужна файловая база: %s' % info['why']}
    ibcmd = dbtools.find_tool(base.get('exe') or '', 'ibcmd.exe')
    if not ibcmd:
        return {'ok': False, 'error': 'не найден ibcmd.exe (нет платформы 8.3?)'}
    return {'ok': True, 'ibcmd': ibcmd, 'db_path': info['path'], 'cd': info['cd']}


def _auth(user: str, pwd: str) -> list:
    """--user/--password в конец команды (позиция по синтаксису ibcmd)."""
    out = []
    if user:
        out.append('--user=%s' % user)
        if pwd:
            out.append('--password=%s' % pwd)
    return out


def _prefix(r: dict, route: str) -> list:
    if route == 'agent':
        return ['--pid=%s' % r['pid']]
    return ['infobase', '--db-path=%s' % r['db_path']]


def _agent_start(base: dict, r: dict) -> dict:
    """Поднять ibsrv на базе (уже unresolved r) и дополнить его pid-ом."""
    ibsrv = dbtools.find_tool(base.get('exe') or '', 'ibsrv.exe')
    if not ibsrv:
        return {'ok': False, 'error': 'не найден ibsrv.exe (автономный сервер) — '
                                      'нужна платформа 8.3.23+'}
    data = Path(tempfile.mkdtemp(prefix='bl-ibsrv-'))
    # имя публикации: alnum от каталога базы (проверенный рецепт agent_tools/ibsrv.py)
    name = ''.join(ch for ch in Path(r['db_path']).name if ch.isalnum()) or 'blagent'
    args = [ibsrv, '--database-path=%s' % r['db_path'], '--name=%s' % name,
            '--data=%s' % data, '--enable-direct-gate']
    # креды ИБ — на уровне сервера; операции через --pid идут БЕЗ --user
    if r.get('agent_user'):
        args.append('--database-user=%s' % r['agent_user'])
        if r.get('agent_pwd'):
            args.append('--database-password=%s' % r['agent_pwd'])
    try:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        shutil.rmtree(data, ignore_errors=True)
        return {'ok': False, 'error': 'ibsrv не запустился: %s' % e}
    # прямой гейт (порты 1560:1591) конфликтует с живым кластером; база может
    # грузиться минутами — ждём ограниченно, каждый пинг короткий
    import time
    for _ in range(12):
        if proc.poll() is not None:
            shutil.rmtree(data, ignore_errors=True)
            return {'ok': False, 'error': 'ibsrv упал сразу (rc=%s) — база занята или '
                                          'direct-gate конфликтует с кластером?' % proc.returncode}
        if _ping(r['ibcmd'], proc.pid):
            break
        time.sleep(3)
    else:
        _agent_stop(r['db_path'])
        return {'ok': False, 'error': 'ibsrv не ответил (direct-gate 1560:1591 не встал — '
                                      'живой кластер 1С?)'}
    r['pid'] = proc.pid
    _AGENTS[r['db_path']] = {'proc': proc, 'data': data}
    return {'ok': True}


def _ping(ibcmd: str, pid: int) -> bool:
    """Жив ли direct-gate сервера: session list без --user не зависнет (stdin=DEVNULL)."""
    try:
        p = subprocess.run([ibcmd, '--pid=%s' % pid, 'session', 'list'],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        return p.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _agent_stop(db_path: str) -> None:
    a = _AGENTS.pop(db_path, None)
    if not a:
        return
    try:
        a['proc'].terminate()
        a['proc'].wait(timeout=15)
    except Exception:                                       # noqa: BLE001
        try:
            a['proc'].kill()
        except Exception:                                   # noqa: BLE001
            pass
    shutil.rmtree(a['data'], ignore_errors=True)


def agent_stop_all() -> None:
    for db in list(_AGENTS):
        _agent_stop(db)


def _route_ctx(base: dict, route: str, user: str, pwd: str) -> dict:
    """resolve + (agent → поднять ibsrv). Возвращает r с prefix/auth или error."""
    r = resolve(base)
    if not r.get('ok'):
        return r
    r['route'] = route
    if route == 'agent':
        # креды — серверу (--database-user); операции через --pid без --user
        r['agent_user'], r['agent_pwd'] = user, pwd
        r['auth'] = []
    else:
        r['auth'] = _auth(user, pwd)
        return r
    if r['db_path'] in _AGENTS:                             # уже поднят
        r['pid'] = _AGENTS[r['db_path']]['proc'].pid
        return r
    st = _agent_start(base, r)
    if not st.get('ok'):
        return st
    return r


# ── запуск ibcmd ────────────────────────────────────────────────────────────

def _run_ibcmd(r: dict, args: list, timeout: float) -> dict:
    """ibcmd с префиксом маршрута; stdin=DEVNULL (без --user не ждёт консоли),
    rc=127 → подсказка про занятую базу."""
    cmd = [r['ibcmd']] + _prefix(r, r.get('route', 'direct')) + list(args) + r.get('auth', [])
    _guard(cmd)
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=timeout or DEFAULT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'ibcmd: таймаут %s с' % timeout, 'cmd': _mask(cmd)}
    except OSError as e:
        return {'ok': False, 'error': 'ibcmd не запустился: %s' % e}
    out = _decode(p.stdout + p.stderr).strip()
    res = {'ok': p.returncode == 0, 'rc': p.returncode, 'out': out[-4000:]}
    if p.returncode != 0:
        res['error'] = 'ibcmd rc=%s: %s' % (p.returncode, (out or 'нет вывода')[:400])
        if p.returncode == 127 or 'блокировк' in res['out'].lower():
            res['hint'] = ('база занята или осталась в незавершённой реструктуризации '
                           '(1Cv8tmp.1CD в каталоге — умерший Конфигуратор/агент): '
                           'bl list-sessions --base ... (кто держит), закрыть сеансы; '
                           'если процессов нет — chdbfl/ibsrv restore')
    return res


def _decode(b: bytes) -> str:
    """Вывод утилит 1С на вин-консоли — cp866; пробуем utf-8, потом cp866."""
    try:
        return b.decode('utf-8')
    except UnicodeDecodeError:
        return b.decode('cp866', 'replace')


def _mask(cmd: list) -> str:
    return ' '.join(a if not a.startswith('--password') else '--password=***'
                    for a in cmd)


# ── операции расширений (тикет #31, снятие безопасного режима) ─────────────

def _ext_cmd(r: dict, sub: str, name: str, extra: list, timeout: float) -> dict:
    args = ['config', 'extension', sub]
    if name:
        args.append('--name=%s' % name)
    args += extra
    return _run_ibcmd(r, args, timeout)


def ext_list(r: dict, timeout: float = 120) -> dict:
    """Список расширений: таблица ibcmd + best-effort разбор в rows."""
    res = _ext_cmd(r, 'list', '', [], timeout)
    if not res.get('ok'):
        return res
    rows = []
    for ln in res['out'].splitlines():
        parts = ln.split()
        if len(parts) >= 4 and (parts[0].strip('-—') != '' and not ln.startswith('Имя')
                                and not ln.startswith('имя')):
            # формат: имя номер версия безопасный-режим активна (порядок как в выводе)
            rows.append({'raw': ln, 'name': parts[0]})
    res['extensions'] = rows
    res['hint'] = 'точные значения безопасного режима/активности: ext op=info по имени'
    return res


def ext_info(r: dict, name: str, timeout: float = 120) -> dict:
    if not name:
        return {'ok': False, 'error': 'нужно name расширения'}
    return _ext_cmd(r, 'info', name, [], timeout)


def ext_set(r: dict, name: str, safe_mode: str = '', active: str = '',
            timeout: float = 300) -> dict:
    """Изменить свойства расширения: safe_mode/active = 'yes'|'no'.
    Снятие безопасного режима (обработки расширения заработают): safe_mode='no'."""
    if not name:
        return {'ok': False, 'error': 'нужно name расширения'}
    if safe_mode not in ('', 'yes', 'no') or active not in ('', 'yes', 'no'):
        return {'ok': False, 'error': "safe_mode/active: 'yes' или 'no'"}
    if not safe_mode and not active:
        return {'ok': False, 'error': 'нечего менять: задай safe_mode и/или active'}
    extra = []
    if safe_mode:
        extra.append('--safe-mode=%s' % safe_mode)
    if active:
        extra.append('--active=%s' % active)
    return _ext_cmd(r, 'update', name, extra, timeout)


# ── применение конфигурации БД (тикет #30: update-db-cfg без Designer) ─────

def apply_config(r: dict, dynamic: str = '', session_terminate: str = '',
                 timeout: float = 1800) -> dict:
    """ibcmd infobase config apply: применить конфигурацию к БД.
    dynamic: 'disable'|'enable'|'' ; session_terminate: 'force'|'continue'|''."""
    if dynamic not in ('', 'disable', 'enable'):
        return {'ok': False, 'error': "dynamic: 'disable' или 'enable'"}
    if session_terminate not in ('', 'force', 'continue'):
        return {'ok': False, 'error': "session_terminate: 'force' или 'continue'"}
    args = ['config', 'apply', '--force']
    if dynamic:
        args.append('--dynamic=%s' % dynamic)
    if session_terminate:
        args.append('--session-terminate=%s' % session_terminate)
    return _run_ibcmd(r, args, timeout)


# ── бэкап 1Cv8.1CD перед пишущей операцией ─────────────────────────────────

def backup_cd(cd: str, keep: int = 5) -> dict:
    """Копия 1Cv8.1CD рядом (backup_bl/), ротация keep последних."""
    d = Path(cd).parent / 'backup_bl'
    d.mkdir(exist_ok=True)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    dst = d / ('1Cv8.1CD.%s.bak' % stamp)
    shutil.copy2(cd, dst)
    baks = sorted(d.glob('1Cv8.1CD.*.bak'))
    for old in baks[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass
    return {'ok': True, 'backup': str(dst)}


# ── ibcmd-rs (опционально; путь в config.json: ibcmd_rs) ───────────────────

GITHUB_RELEASES_LATEST = 'https://github.com/Untru/ibcmd-rs/releases/latest'


def rs_path(cfg: dict) -> str:
    p = (cfg.get('ibcmd_rs') or '').strip()
    return p if p and Path(p).is_file() else ''


def rs_run(cfg: dict, args: list, timeout: float = 600) -> dict:
    """>=8.3.27: быстрый экспорт CF/1CD→XML. --no-prompt всегда (скрипт без человека).
    Записывающие операции (apply) НЕ даём: только чтение источника."""
    exe = rs_path(cfg)
    if not exe:
        return {'ok': False, 'error': 'ibcmd-rs не настроен: config.json → "ibcmd_rs": '
                                      '"<путь к ibcmd-rs.exe>" (см. навык ibcmd-rs)'}
    verbs = [a for a in args if a in ('export', 'unpack', 'convert')]
    write_ops = [a for a in args if a in ('apply',)]
    if write_ops or not verbs:
        return {'ok': False, 'error': 'поддерживаются только читающие операции: '
                                      'export/unpack/convert (запись — нативным ibcmd)'}
    cmd = [exe, '--no-prompt'] + list(args)
    try:
        _guard(cmd)
    except ValueError as e:
        return {'ok': False, 'error': str(e)}
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'ibcmd-rs: таймаут %s с' % timeout}
    except OSError as e:
        return {'ok': False, 'error': 'ibcmd-rs не запустился: %s' % e}
    out = _decode(p.stdout + p.stderr).strip()
    return {'ok': p.returncode == 0, 'rc': p.returncode, 'out': out[-4000:],
            'error': None if p.returncode == 0 else 'rc=%s: %s' % (p.returncode, out[:400])}


def rs_version(cfg: dict) -> str:
    exe = rs_path(cfg)
    if not exe:
        return ''
    try:
        p = subprocess.run([exe, '--version'], capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return ''
    return (p.stdout + p.stderr).decode('utf-8', 'replace').strip().splitlines()[-1] \
        if (p.stdout or p.stderr) else ''


def rs_latest(cfg: dict, timeout: float = 30) -> dict:
    """Последний релиз на GitHub. Прокси: config net_proxy или env HTTPS_PROXY.
    Качаем/обновляем только вручную моими методами (curl через MITM-прокси) —
    утилита ничего не отправляет и не качает сама."""
    proxy = (cfg.get('net_proxy') or os.environ.get('HTTPS_PROXY') or '').strip()
    cmd = ['curl.exe', '-skL', '-o', 'NUL', '-w', '%{url_effective}', GITHUB_RELEASES_LATEST]
    if proxy:
        cmd[1:1] = ['-x', proxy]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        return {'ok': False, 'error': 'curl не смог: %s' % e}
    url = p.stdout.decode('utf-8', 'replace').strip()
    if '/tag/' not in url:
        # у проекта нет релизов, только теги: парсим страницу /tags (первый = свежий)
        cmd2 = ['curl.exe', '-skL', GITHUB_RELEASES_LATEST.rsplit('/releases/', 1)[0] + '/tags']
        if proxy:
            cmd2[1:1] = ['-x', proxy]
        try:
            p2 = subprocess.run(cmd2, capture_output=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as e:
            return {'ok': False, 'error': 'curl (tags) не смог: %s' % e}
        import re as _re
        m = _re.search(r'/tag/([^"\'<>/]+)', p2.stdout.decode('utf-8', 'replace'))
        if not m:
            return {'ok': False, 'error': 'не получили тег (нет ни релизов, ни тегов): %s'
                    % (url or p2.stderr.decode('utf-8', 'replace')[:200])}
        tag = m.group(1).strip()
        return {'ok': True, 'tag': tag,
                'url': '%s/archive/refs/tags/%s.zip' % (GITHUB_RELEASES_LATEST.rsplit('/releases/', 1)[0], tag)}
    tag = url.rsplit('/tag/', 1)[-1].strip('/')
    return {'ok': True, 'tag': tag, 'url': url}
