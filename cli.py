# -*- coding: utf-8 -*-
"""bl — консольная утилита BaseLauncher (тикет #24).

Обёртка над ТЕМИ ЖЕ инструментами, что и MCP-сервер (app/mcp.py: t_* + core/*):
без JSON-RPC, с живым выводом длинных операций и журналом каждой команды
в data/cli/cli.log. Логика не дублируется — CLI вызывает call_tool/t_job_*
из app.mcp и рендерит результат для человека (--json — машинный вывод).

Запуск: bl.cmd в корне репо (env/Scripts/python.exe cli.py), либо напрямую:
    env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV ./env/Scripts/python.exe cli.py …

Примеры:
    bl list-bases --query ДО7
    bl get-base --base <guid> --json
    bl launch-base --base "БЭД dev" --mode designer
    bl run-batch --base <guid> --key "/DumpCfgD:\\temp\\base.cf" --user Fedulov
    bl run-batch --base <guid> --key "/LoadConfigFromFiles<dir>" --files Module.bsl --async
    bl job-status cli-20261212_213000_ab12
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

MASKED = '***'

# ---------------------------------------------------------------- аргументы
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog='bl', description='BaseLauncher CLI: те же операции, что MCP-сервер '
                               '(человеческий вывод по умолчанию, --json — для агента)',
        epilog='журнал команд: data/cli/cli.log; фон-задачи: bl job-status <id>')
    p.add_argument('--json', action='store_true', help='машинный вывод (для агента)')
    p.add_argument('--verbose', action='store_true', help='промежуточные шаги в stderr')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--json', action='store_true', help='машинный вывод (для агента)')
    common.add_argument('--verbose', action='store_true', help='промежуточные шаги в stderr')
    sub = p.add_subparsers(dest='cmd', metavar='<команда>')

    def sp(name, help_):
        s = sub.add_parser(name, help=help_, parents=[common])
        return s

    # ---- состояние/справочники
    sp('launcher-status', 'состояние BaseLauncher: конфиг, базы/папки/платформы, сеансы')
    s = sp('list-bases', 'список баз 1С (фильтры: query, folder, family, running-only)')
    s.add_argument('--query')
    s.add_argument('--folder')
    s.add_argument('--family', help='8.3 / 8.5')
    s.add_argument('--running-only', action='store_true')
    s.add_argument('--limit', type=int)
    s = sp('get-base', 'подробно о базе (пути, платформа, хранилище, пароли — только флаги)')
    s.add_argument('--base', required=True, help='guid или имя (можно часть)')
    s = sp('list-sessions', 'открытые сеансы 1С (база, режим, PID, окно)')
    s = sp('activate-session', 'переключиться на окно открытого сеанса')
    s.add_argument('--base')
    s.add_argument('--pid', type=int)
    s.add_argument('--mode', choices=['enterprise', 'designer'])
    s = sp('list-platforms', 'установленные платформы 1С')
    s = sp('list-storages', 'базы, подключённые к хранилищу конфигурации')
    s = sp('recent-launches', 'история недавних запусков')
    s.add_argument('--limit', type=int)

    # ---- запуск
    s = sp('launch-base', 'запустить базу (по умолчанию Предприятие)')
    s.add_argument('--base', required=True)
    s.add_argument('--mode', choices=['enterprise', 'designer'])
    s.add_argument('--force', action='store_true')
    s.add_argument('--restart', action='store_true')
    s.add_argument('--platform', help='разово этой платформой (версия/семейство/путь)')
    s.add_argument('--key', action='append', dest='extra_keys', help='ключ запуска 1С (повторяемый)')
    s.add_argument('--user')
    s.add_argument('--pwd')
    s.add_argument('--empty-password', action='store_true')
    s = sp('run-processing', 'запустить базу сразу с внешней обработкой (/Execute)')
    s.add_argument('--base', required=True)
    s.add_argument('--processing', required=True, help='путь к .epf/.erf')
    s.add_argument('--params', help='строка для /C')
    s.add_argument('--mode', choices=['enterprise', 'designer'])
    s.add_argument('--force', action='store_true')
    s.add_argument('--user')
    s.add_argument('--pwd')

    # ---- пакетные операции конфигуратора
    s = sp('run-batch', 'пакетная команда Конфигуратора (по умолчанию --wait с live-выводом /Out)')
    s.add_argument('--base', required=True)
    s.add_argument('--key', action='append', dest='extra_keys',
                   help='ключ Конфигуратора, повторяемый: --key "/DumpCfgD:\\t\\b.cf"')
    s.add_argument('--object', action='append', dest='objects',
                   help='полное имя объекта хранилища (Catalog.X), повторяемый')
    s.add_argument('--objects-file')
    s.add_argument('--file', action='append', dest='files',
                   help='частичная загрузка: rel-путь или имя объекта, повторяемый')
    s.add_argument('--root', help='каталог XML-исходников (files/dump-changes)')
    s.add_argument('--out', help='путь для /Out')
    s.add_argument('--timeout', type=float, help='секунды, по умолчанию 1800')
    s.add_argument('--retries', type=int, default=0,
                   help='доп. попыток при неудаче (тикет #26): по умолчанию 0 — '
                        'одна попытка и ошибка наверх; >0 — только явным флагом')
    s.add_argument('--allow-running', action='store_true')
    s.add_argument('--allow-extra-files', action='store_true')
    s.add_argument('--skip-checkers', action='store_true')
    s.add_argument('--no-backup', dest='backup', action='store_false',
                   help='без авто-бэкапа 1Cv8.1CD перед пишущей операцией')
    s.add_argument('--platform')
    s.add_argument('--user')
    s.add_argument('--pwd')
    s.add_argument('--empty-password', action='store_true')
    s.add_argument('--async', dest='async_', action='store_true',
                   help='не ждать: сразу job-id, дальше bl job-status <id>')
    s.add_argument('--wait', dest='async_', action='store_false',
                   help='ждать завершения и live-вывод хвоста /Out (по умолчанию)')
    s = sp('update-base', 'обновление базы на поддержке типовым .cf/.cfu (+бэкап, +UpdateDBCfg)')
    s.add_argument('--base', required=True)
    s.add_argument('--cf', required=True, help='файл поставки .cf/.cfu')
    s.add_argument('--user')
    s.add_argument('--pwd')
    s.add_argument('--platform')
    s.add_argument('--dynamic', action='store_true')
    s.add_argument('--no-backup', dest='backup', action='store_false')
    s.add_argument('--no-check', dest='check', action='store_false',
                   help='не проверять версию после (COM)')
    s.add_argument('--out')
    s.add_argument('--timeout', type=float)
    s.add_argument('--allow-running', action='store_true')

    # ---- xml-выгрузка/хранилище
    s = sp('dump-changes', 'изменённые файлы XML-выгрузки с прошлой выгрузки (+git, +журнал загрузок)')
    s.add_argument('--base', required=True)
    s.add_argument('--root')
    s.add_argument('--limit', type=int)
    s.add_argument('--diff-file')
    s = sp('git-baseline', 'сделать XML-выгрузку git-репозиторием (ветка xml-state, коммит baseline)')
    s.add_argument('--base', required=True)
    s.add_argument('--root')

    # ---- дерево ibases.v8i
    s = sp('add-base', 'добавить базу в список 1С (файловая: path; серверная: server+ref)')
    s.add_argument('--name', required=True)
    s.add_argument('--path')
    s.add_argument('--server')
    s.add_argument('--ref')
    s.add_argument('--folder', help='куда в дереве, по умолчанию корень')
    s = sp('add-folder', 'создать папку в дереве ibases.v8i')
    s.add_argument('--name', required=True)
    s.add_argument('--parent', help='по умолчанию /')
    s = sp('delete-base', 'удалить базу/папку из ibases.v8i')
    s.add_argument('--base', required=True)

    # ---- фоновые задачи
    s = sp('job-status', 'статус фоновой задачи (run-batch --async и серверной)')
    s.add_argument('job_id')
    s = sp('job-list', 'список фоновых задач')

    # внутренняя: потомок detached-задачи (--async)
    s = sub.add_parser('_job-exec', help=argparse.SUPPRESS, parents=[common])
    s.add_argument('job_id')

    return p


_BOOL_TOOL_ARGS = ('force', 'restart', 'empty_password', 'allow_running', 'allow_extra_files',
                   'skip_checkers', 'dynamic', 'running_only')


def tool_name_and_args(ns) -> tuple:
    """Собранный namespace → (имя инструмента MCP, dict аргументов)."""
    name = (ns.cmd or '').replace('-', '_')     # launcher-status → launcher_status и т.п.
    args = {}
    for k, v in vars(ns).items():
        if k in ('cmd', 'json', 'verbose', 'async_', 'retries') or v is None:
            continue
        if k == 'job_id':                       # позиционный job-status/job-list
            if name == 'job_status':
                args['job_id'] = v
            continue
        if k == 'objects' and not v:
            continue
        if k in ('extra_keys', 'files', 'objects') and v == []:
            continue
        if isinstance(v, bool) and not v and k in _BOOL_TOOL_ARGS:
            continue                          # False у store_true — не передаём (дефолты инструмента)
        if k == 'backup':
            args['backup'] = v                # важно передавать и False (--no-backup)
            continue
        if k == 'check':
            args['check'] = v
            continue
        if k == 'pid':
            args['pid'] = int(v)
            continue
        if k == 'processing':
            args['processing'] = v
            continue
        if k == 'diff_file':
            args['diff_file'] = v
            continue
        if k in ('limit', 'timeout'):
            args[k] = v
            continue
        args[k] = v
    return name, args


# ---------------------------------------------------------------- вывод
def _unwrap(res: dict):
    """Результат call_tool → (obj_or_str, is_error). _text несёт JSON в text."""
    is_err = bool(res.get('isError'))
    try:
        txt = (res.get('content') or [{}])[0].get('text') or ''
    except (IndexError, AttributeError, TypeError):
        txt = ''
    try:
        return json.loads(txt), is_err
    except ValueError:
        return txt, is_err


def _table(rows: list, cols: list, widths=None):
    """Простая таблица с выравниванием. rows — list[dict]."""
    if not rows:
        print('(пусто)')
        return
    widths = widths or {}
    w = {c: widths.get(c) or max(len(c), *(len(str(r.get(c) or '')) for r in rows)) for c in cols}
    w = {c: min(v, 60) for c, v in w.items()}
    print('  '.join(c.ljust(w[c]) for c in cols))
    print('  '.join('-' * w[c] for c in cols))
    for r in rows:
        print('  '.join(str(r.get(c) or '')[:60].ljust(w[c]) for c in cols))


def _kv(d: dict, skip=()):
    for k, v in d.items():
        if k in skip or v in (None, '', [], {}):
            continue
        if isinstance(v, (list, dict)):
            continue
        print(f'{k:22} {v}')


def _list_items(v):
    for x in v[:100]:
        if isinstance(x, dict):
            print('  • ' + ', '.join(f'{k}={val}' for k, val in x.items()
                                     if val not in (None, '', [], {})))
        else:
            print('  • ' + str(x))
    if len(v) > 100:
        print(f'  … ещё {len(v) - 100}')


def _render_generic(obj, indent=0):
    pad = ' ' * indent
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, dict):
                print(f'{pad}{k}:')
                _render_generic(v, indent + 2)
            elif isinstance(v, list):
                if not v:
                    continue
                print(f'{pad}{k}:')
                _list_items(v)
            elif v not in (None, '', 0, False):
                print(f'{pad}{k:24} {v}')
    elif isinstance(obj, list):
        _list_items(obj)
    else:
        print(pad + str(obj))


def _full_out_log(out_file):
    """Полный /Out-лог (не хвост): переиспользуем декодер mcp._slice_log с большим лимитом."""
    try:
        from app import mcp
        return mcp._slice_log(Path(out_file), 5_000_000)
    except Exception:                                          # noqa: BLE001
        return ''


def _render_cmd(name: str, obj) -> None:
    """Человекочитаемый вывод по команде. obj — dict (или строка ошибки)."""
    if isinstance(obj, str):
        print(obj)
        return
    if name == 'list_bases':
        print(f'баз: {obj.get("count")} (показано {obj.get("shown")})')
        _table(obj.get('bases') or [],
               ['name', 'kind', 'folder', 'where', 'running', 'guid'])
        return
    if name == 'get_base':
        _kv(obj, skip=('guid',))
        print(f'{"guid":22} {obj.get("guid")}')
        for sect in ('storage',):
            if obj.get(sect):
                print(f'{sect}:')
                _render_generic(obj[sect], 2)
        for k, v in obj.items():
            if isinstance(v, list) and v and k in ('running_pids', 'extra_keys'):
                print(f'{k:22} {v}')
        return
    if name == 'list_platforms':
        print(f'платформ: {obj.get("count")}; по умолчанию: {obj.get("defaults") or {}}')
        _table(obj.get('platforms') or [],
               ['version', 'family', 'bitness', 'has_designer', 'default_for_family', 'exe'])
        return
    if name == 'list_storages':
        print(f'баз с хранилищем: {obj.get("count")}')
        _table(obj.get('storages') or [], ['name', 'dir', 'user', 'pwd_set', 'guid'])
        return
    if name == 'list_sessions':
        print(f'сеансов: {obj.get("count")}')
        _table(obj.get('sessions') or [], ['base', 'mode', 'pid', 'window'])
        return
    if name == 'recent_launches':
        _table(obj.get('recent') or [], ['ts', 'base', 'mode', 'pid'])
        return
    if name in ('run_batch', 'update_base'):
        ok = obj.get('ok')
        print(('OK ' if ok else 'FAIL ') + f'exit={obj.get("exit")} '
              f'seconds={obj.get("seconds")} timed_out={obj.get("timed_out")} '
              f'base={obj.get("base")} mode={obj.get("mode")}')
        if obj.get('cmd'):
            print(f'cmd:\n  {obj["cmd"]}')
        if obj.get('backup_dir'):
            print(f'backup_dir:\n  {obj["backup_dir"]}')
        if obj.get('backup_note'):
            print(f'backup_note: {obj["backup_note"]}')
        if obj.get('files_loaded') is not None:
            print(f'files_loaded: {obj.get("files_loaded")} '
                  f'(skipped_support={obj.get("skipped_support")}, list_file={obj.get("list_file")})')
        if obj.get('checker_warnings'):
            print(f'checker_warnings: {obj["checker_warnings"]}')
        if obj.get('out_file'):
            full = _full_out_log(obj['out_file'])
            if full and full != obj.get('log'):
                print(f'/Out (полный, {obj["out_file"]}):\n{full}')
            elif obj.get('log'):
                print(f'/Out:\n{obj["log"]}')
        elif obj.get('log'):
            print(f'/Out:\n{obj["log"]}')
        if name == 'update_base' and obj.get('version_after'):
            print(f'version_after: {obj["version_after"]}')
        if not ok and obj.get('message'):
            print(obj['message'])
        return
    if name == 'job_status':
        print(f'job {obj.get("job_id")}: {obj.get("state")} '
              f'elapsed={obj.get("elapsed_sec")}s tool={obj.get("tool")}')
        if obj.get('logs'):
            for lg in obj['logs']:
                print(f'--- хвост {lg.get("file")} ---')
                print(lg.get('tail') or '(пусто)')
        if obj.get('result') is not None:
            r, is_err = _unwrap(obj['result'])
            print('--- результат ---')
            _render_generic(r)
        return
    if name == 'job_list':
        print(f'задач: {obj.get("count")}')
        _table(obj.get('jobs') or [], ['id', 'tool', 'base', 'state', 'elapsed_sec'])
        return
    if name == 'launch_base' or name == 'run_processing':
        if obj.get('ok'):
            print(f'запущена {obj.get("base")} ({obj.get("mode")}), PID {obj.get("pid")}')
        else:
            _kv(obj)
        if obj.get('cmd'):
            print(f'cmd:\n  {obj["cmd"]}')
        if obj.get('killed'):
            print(f'killed: {obj["killed"]}')
        return
    if name == 'activate_session':
        _kv(obj)
        return
    # --- остальное: общий рендер
    _render_generic(obj)


# ---------------------------------------------------------------- журнал
def _mask_argv(argv: list) -> str:
    """argv для журнала: значения --pwd и ключей 1С — под ***."""
    from core.secretmask import mask_secrets
    out = []
    hide_next = False
    for a in argv:
        if hide_next:
            out.append(MASKED)
            hide_next = False
            continue
        out.append(a)
        if re.match(r'^--(pwd|p|password|db_password|cfgpswd)$', a, re.I):
            hide_next = True
    return mask_secrets(' '.join(out))


def cli_log(entry: dict, path: Path | None = None) -> Path:
    """Дописать JSONL-строку в журнал команд (data/cli/cli.log). Не бросает."""
    if path is None:
        from core.paths import DATA_DIR
        path = Path(DATA_DIR) / 'cli' / 'cli.log'
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + '\n')
    except OSError:
        pass
    return path


def _log_entry(argv, t0, ok, obj, ms):
    """Запись журнала: дата, argv, маскированная cmd, статус/exit, длительность."""
    obj = obj if isinstance(obj, dict) else {}
    return {
        'ts': time.strftime('%Y-%m-%d %H:%M:%S'),
        'argv': _mask_argv(list(argv)),
        'cmd': obj.get('cmd') or '',                     # уже маскирована инструментом
        'ok': bool(ok),
        'exit': obj.get('exit') if obj.get('exit') is not None else None,
        'seconds': round(ms / 1000, 1),
        'base': obj.get('base') or obj.get('name') or '',
    }


# ---------------------------------------------------------------- фоновые задачи
def _spawn_async(name: str, args: dict):
    """--async: detached-потомок cli.py _job-exec <id> — тот же формат data/jobs/<id>.json,
    что и сервер (job_status сервера и CLI читают один каталог)."""
    import subprocess
    from app import mcp
    jid = 'cli-%s_%s' % (time.strftime('%Y%m%d_%H%M%S'), os.urandom(2).hex())
    j = {'id': jid, 'tool': name, 'base': args.get('base'), 'state': 'running',
         'started': time.time(), 'result': None,
         'watch': mcp._job_watch(name, args),
         'args': {k: v for k, v in args.items() if k != 'db_password'}}
    mcp._job_file(jid).write_text(json.dumps(j, ensure_ascii=False, default=str),
                                   encoding='utf-8')
    subprocess.Popen(
        [sys.executable, str(REPO / 'cli.py'), '_job-exec', jid],
        cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        | getattr(subprocess, 'DETACHED_PROCESS', 0))
    return jid


def _job_exec_child(jid: str) -> int:
    """Потомок --async: грузит задачу с диска в _JOBS и гонит её через серверный _job_run."""
    from app import mcp
    f = mcp._job_file(jid)
    j = json.loads(f.read_text(encoding='utf-8'))
    mcp._JOBS[jid] = j
    mcp._job_run(jid, j['tool'], j['args'])
    return 0 if j.get('state') == 'done' else 1


def _run_wait_live(name: str, args: dict, verbose: bool):
    """--wait: задача в потоке (серверный _job_submit), живой хвост /Out, в конце — результат."""
    from app import mcp
    res = mcp._job_submit(name, args)
    obj, is_err = _unwrap(res)
    if is_err:
        return res
    jid = obj.get('job_id')
    printed = {}
    try:
        while True:
            st, _ = _unwrap(mcp.t_job_status({'job_id': jid}))
            if not isinstance(st, dict) or st.get('state') != 'running':
                return st.get('result')
            for lg in st.get('logs') or []:
                tail = lg.get('tail') or ''
                prev = printed.get(lg.get('file'), '')
                if tail and tail != prev:
                    new = tail[len(prev):] if tail.startswith(prev) else tail
                    print(new.rstrip(), flush=True)
                    printed[lg['file']] = tail
            time.sleep(2)
    except KeyboardInterrupt:
        print(f'\n[bl] прервано; задача {jid} живёт в этом процессе — '
              f'повторный запуск с --async переживёт Ctrl+C (bl job-status {jid})',
              file=sys.stderr)
        return {'content': [{'type': 'text', 'text': json.dumps(
            {'ok': False, 'interrupted': True, 'job_id': jid}, ensure_ascii=False)}],
            'isError': True}


# ---------------------------------------------------------------- main
def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    p = build_parser()
    ns = p.parse_args(argv)
    if not ns.cmd:
        p.print_help()
        return 2
    verbose = ns.verbose

    def vlog(msg):
        if verbose:
            print('[bl] ' + msg, file=sys.stderr, flush=True)

    os.chdir(REPO)                    # инструменты используют rel-пути data/… (как сервер)

    if ns.cmd == '_job-exec':
        return _job_exec_child(ns.job_id)

    name, args = tool_name_and_args(ns)
    vlog(f'инструмент: {name} args={_mask_argv(json.dumps(args, ensure_ascii=False).split())}'
         .replace('\\', ''))
    t0 = time.time()

    from app import mcp

    if name == 'run_batch' and getattr(ns, 'async_', False):
        jid = _spawn_async(name, args)
        out = {'ok': True, 'job_id': jid, 'tool': name, 'state': 'running',
               'hint': f'bl job-status {jid} — статус, хвост лога и результат'}
        if ns.json:
            print(json.dumps(out, ensure_ascii=False, indent=1))
        else:
            print(f'запущено в фоне: {jid}')
            print(f'статус: bl job-status {jid}')
        cli_log(_log_entry(argv, t0, True, out, (time.time() - t0) * 1000))
        return 0

    if name == 'run_batch':                       # --wait по умолчанию: live-вывод
        res = _run_wait_live(name, args, verbose)
        # тикет #26: ретраи ТОЛЬКО явным --retries N (default 0 — одна попытка
        # и ошибка наверх; никакой молчаливой пересборки цепочки заливки)
        retries = max(0, getattr(ns, 'retries', 0) or 0)
        for attempt in range(retries):
            obj, is_err = _unwrap(res)
            if not is_err and not (isinstance(obj, dict) and obj.get('ok') is False):
                break
            print('[bl] попытка %d/%d (ошибка: %s)' % (
                attempt + 2, retries + 1,
                (obj.get('error') or obj.get('exit') or '?') if isinstance(obj, dict) else obj),
                  file=sys.stderr, flush=True)
            res = _run_wait_live(name, args, verbose)
    else:
        res = mcp.call_tool(name, args)

    obj, is_err = _unwrap(res)
    ms = (time.time() - t0) * 1000
    vlog(f'готово за {ms:.0f} мс, isError={is_err}')

    if ns.json:
        print(json.dumps(obj if not isinstance(obj, str) else {'error': obj},
                         ensure_ascii=False, indent=1))
    elif is_err:
        print('ОШИБКА: ' + (obj if isinstance(obj, str) else json.dumps(
            obj, ensure_ascii=False, indent=1)), file=sys.stderr)
    else:
        try:
            _render_cmd(name, obj)
        except Exception as e:                    # noqa: BLE001 — рендер не должен ронять вывод
            print(f'[bl] (упал рендер: {e}; сырой JSON:)')
            print(json.dumps(obj, ensure_ascii=False, indent=1))

    cli_log(_log_entry(argv, t0, not is_err, obj if isinstance(obj, dict) else
                       {'error': str(obj)}, ms))
    if is_err:
        return 1
    if isinstance(obj, dict) and obj.get('ok') is False:
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
