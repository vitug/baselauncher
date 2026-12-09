# -*- coding: utf-8 -*-
"""Живые сеансы 1С на этом хосте: что открыто, кто в каком режиме, активация окна.

Только stdlib + ctypes (внешних пакетов в ядре нет):
  * список процессов — CreateToolhelp32Snapshot;
  * командная строка — NtQueryInformationProcess(ProcessCommandLineInformation=60)
    (WMI/PowerShell не используем: медленно и ломает кириллицу);
  * вывод окна наверх — EnumWindows + ShowWindow/SetForegroundWindow с AttachThreadInput
    (без этого Windows не даёт чужому процессу украсть фокус).
"""
import ctypes
import ctypes.wintypes as wt
import re

k32 = ctypes.WinDLL('kernel32', use_last_error=True)
ntdll = ctypes.WinDLL('ntdll')
u32 = ctypes.WinDLL('user32', use_last_error=True)

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SW_RESTORE = 9
CLIENT_EXES = ('1cv8.exe', '1cv8c.exe', '1cv8s.exe')


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [('dwSize', wt.DWORD), ('cntUsage', wt.DWORD),
                ('th32ProcessID', wt.DWORD), ('th32DefaultHeapID', ctypes.c_void_p),
                ('th32ModuleID', wt.DWORD), ('cntThreads', wt.DWORD),
                ('th32ParentProcessID', wt.DWORD), ('pcPriClassBase', ctypes.c_long),
                ('dwFlags', wt.DWORD), ('szExeFile', wt.WCHAR * 260)]


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [('Length', wt.USHORT), ('MaximumLength', wt.USHORT),
                ('Buffer', ctypes.c_void_p)]


def _processes() -> list[tuple[int, str]]:
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return []
    out = []
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(pe)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            out.append((int(pe.th32ProcessID), pe.szExeFile))
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return out


def cmdline(pid: int) -> str:
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ''
    try:
        size = wt.ULONG(0)
        ntdll.NtQueryInformationProcess(wt.HANDLE(h), 60, None, 0, ctypes.byref(size))
        if not size.value:
            return ''
        buf = ctypes.create_string_buffer(size.value)
        if ntdll.NtQueryInformationProcess(wt.HANDLE(h), 60, buf, size.value,
                                           ctypes.byref(size)) != 0:
            return ''
        us = UNICODE_STRING.from_buffer(buf)
        if not us.Buffer or not us.Length:
            return ''
        return ctypes.wstring_at(us.Buffer, us.Length // 2)
    except Exception:
        return ''
    finally:
        k32.CloseHandle(h)


def _norm_path(p: str) -> str:
    return re.sub(r'/+', '/', (p or '').strip().strip('"').replace('\\', '/')).rstrip('/').lower()


def parse_session(cmd: str) -> dict:
    """Что за база и режим в командной строке сеанса.

    Учитываем два вида кавычек: обычные и CRT-экранированные (`File=""D:\\база""`),
    а также запуск через `/F"путь"` и `/IBName"имя из списка"`.
    """
    c = (cmd or '').replace('""', '"')
    mode = 'designer' if re.search(r'(?i)(^|\s)/?DESIGNER(\s|$)', c) else 'enterprise'
    out = {'mode': mode, 'path': '', 'server': '', 'ref': '', 'name': '', 'ws': ''}
    m = re.search(r'(?i)File\s*=\s*"([^"]+)"', c)
    if m:
        out['path'] = m.group(1)
    else:
        m = re.search(r'(?i)(?:^|\s)/F\s*"([^"]+)"', c)
        if m:
            out['path'] = m.group(1)
    m = re.search(r'(?i)Srvr\s*=\s*"([^"]*)"', c)
    if m:
        out['server'] = m.group(1)
    m = re.search(r'(?i)Ref\s*=\s*"([^"]*)"', c)
    if m:
        out['ref'] = m.group(1)
    m = re.search(r'(?i)/IBName\s*"?([^"/]+)"?', c)
    if m:
        out['name'] = m.group(1).strip()
    if not (out['path'] or out['server']):
        # веб-база: ws="URL" в строке подключения или URL позиционным аргументом
        m = re.search(r'(?i)(?:^|[\s"])ws="?(https?://[^"\s]+)', c)
        if not m:
            m = re.search(r'(?i)(?:^|\s)(https?://[^\s"]+)', c)
        if m:
            out['ws'] = m.group(1).rstrip('/')
    return out


def titled_windows() -> dict[int, str]:
    """pid → заголовок первого видимого окна с заголовком (одним проходом EnumWindows).

    У сеансов, запущенных из EDT (`/AgentMode`), видимого окна нет — их в словаре не будет.
    """
    out: dict[int, str] = {}
    CB = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, _):
        if not u32.IsWindowVisible(hwnd):
            return True
        n = u32.GetWindowTextLengthW(hwnd)
        if not n:
            return True
        p = wt.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value not in out:
            buf = ctypes.create_unicode_buffer(n + 1)
            u32.GetWindowTextW(hwnd, buf, n + 1)
            out[p.value] = buf.value
        return True
    u32.EnumWindows(CB(cb), 0)
    return out


def running_sessions() -> list[dict]:
    """Список живых клиентских сеансов 1С (с признаком «есть видимое окно»)."""
    wins = titled_windows()
    res = []
    for pid, exe in _processes():
        if exe.lower() not in CLIENT_EXES:
            continue
        cmd = cmdline(pid)
        if not cmd:
            continue
        s = parse_session(cmd)
        s.update({'pid': pid, 'exe': exe,
                  'title': wins.get(pid, ''), 'window': pid in wins})
        res.append(s)
    return res


def _top_windows(pid: int) -> list[int]:
    out = []
    CB = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, _):
        p = wt.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and u32.IsWindowVisible(hwnd):
            n = u32.GetWindowTextLengthW(hwnd)
            if n:                      # только окна с заголовком (не служебные V8Window)
                out.append(hwnd)
        return True
    u32.EnumWindows(CB(cb), 0)
    return out


def focus_window(pid: int) -> dict:
    """Вывести главное окно сеанса наверх. Возвращает {ok, title} или {ok:False, no_window}."""
    hwnds = _top_windows(pid)
    if not hwnds:
        return {'ok': False, 'no_window': True,
                'error': 'у сеанса нет видимого окна (так бывает при запуске из EDT) — '
                         'переключаться не на что'}
    hwnd = hwnds[0]
    title_len = u32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(title_len + 1)
    u32.GetWindowTextW(hwnd, buf, title_len + 1)
    def _activate() -> bool:
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, SW_RESTORE)
        fg = u32.GetForegroundWindow()
        tid_cur = k32.GetCurrentThreadId()
        tid_fg = u32.GetWindowThreadProcessId(fg, None)
        attached = False
        if tid_fg and tid_fg != tid_cur:
            attached = bool(u32.AttachThreadInput(tid_cur, tid_fg, True))
        u32.BringWindowToTop(hwnd)
        u32.SetForegroundWindow(hwnd)
        u32.SetActiveWindow(hwnd)
        if attached:
            u32.AttachThreadInput(tid_cur, tid_fg, False)
        return u32.GetForegroundWindow() == hwnd
    try:
        fg_ok = _activate()
        if not fg_ok:
            # второй заход: TOPMOST-трюк для окон, которые Windows не отдаёт фокусу
            u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0002 | 0x0001)   # TOPMOST
            u32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0002 | 0x0001)   # NOTOPMOST
            fg_ok = _activate()
    except Exception as e:
        return {'ok': False, 'error': f'не удалось активировать окно: {e}'}
    res = {'ok': True, 'title': buf.value, 'pid': pid, 'foreground': fg_ok}
    if not fg_ok:
        res['warning'] = ('окно найдено, но Windows не отдала ему фокус '
                          '(свёрнуто на другом виртуальном столе или перехвачено)')
    return res


def foreground_pid() -> int:
    """PID процесса, которому принадлежит окно на переднем плане."""
    hwnd = u32.GetForegroundWindow()
    p = wt.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
    return int(p.value)


# ---------------- тикет #13: ожидание файла /Out при живом процессе ----------------
# Паттерн vanessa-runner СервисПроцессов.ОжидатьФайла: ждать появления файла
# (обычно /Out-лога), но параллельно проверять, жив ли процесс; результат различает
# «файл готов» / «процесс умер, лога не будет» / «всё ещё работает».

STILL_ACTIVE = 259


def alive(pid: int) -> bool:
    """Жив ли процесс с этим PID (exit code STILL_ACTIVE или есть в снапшоте).

    OpenProcess с QUERY_LIMITED может отказать защищённому процессу (0 != мёртв) —
    тогда сверяемся со снапшотом процессов.
    """
    if not pid or pid < 0:
        return False
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if h:
        try:
            code = wt.DWORD()
            if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(h)
    return any(p == pid for p, _ in _processes())


def wait_file(pid: int, path: str, timeout_s: float = 30.0, step_s: float = 0.2) -> dict:
    """Ждать появления непустого файла, пока процесс жив.

    Возвращает {status: ready|dead|timeout, path, waited}:
      ready   — файл появился (есть что читать);
      dead    — процесс завершился, файла нет (лога не будет — диагностика «умер»);
      timeout — процесс жив, но файла нет за timeout_s.
    Для синхронного run_batch это уже даёт subprocess.run (exit code vs
    TimeoutExpired); wait_file — для откреплённых процессов (launcher.launch)
    и будущих ibcmd/ibsrv-операций (#11).
    """
    import time
    from pathlib import Path
    p = Path(path)
    t0 = time.monotonic()
    end = t0 + max(0.0, timeout_s)
    while True:
        try:
            if p.exists() and p.stat().st_size > 0:
                return {'status': 'ready', 'path': str(p),
                        'waited': round(time.monotonic() - t0, 2)}
        except OSError:
            pass                       # файл пишется — размер недоступен на миг
        if not alive(pid):
            return {'status': 'dead', 'path': str(p),
                    'waited': round(time.monotonic() - t0, 2)}
        if time.monotonic() >= end:
            return {'status': 'timeout', 'path': str(p), 'pid': pid,
                    'waited': round(time.monotonic() - t0, 2)}
        time.sleep(max(0.02, step_s))



# заголовки «ещё грузится» — фокус им отдавать рано
SPLASH_TITLES = ('Загрузка конфигурационной информации', 'Запуск 1С:Предприятия')


def wait_and_focus(match, mode: str, timeout: float = 120.0, settle: int = 2) -> dict:
    """Дождаться настоящего окна запущенной базы и вынести его наверх.

    match(session) -> bool: сеанс принадлежит базе. Сплэш-загрузчик («Загрузка конфигурационной
    информации…») пропускаем — у веб-баз он перепоручает работу тонкому клиенту.
    settle: сколько раз добивать фокус (1С иногда перебивает его при инициализации окна).
    """
    import time
    end = time.time() + timeout
    target = None
    while time.time() < end and target is None:
        try:
            for s in running_sessions():
                if s['mode'] != mode or not s.get('window'):
                    continue
                t = (s.get('title') or '').strip()
                if any(t.startswith(x) for x in SPLASH_TITLES):
                    continue
                if match(s):
                    target = s
                    break
        except Exception:
            pass
        if target is None:
            time.sleep(1.0)
    if target is None:
        return {'ok': False, 'timeout': True}
    res = {}
    for i in range(max(1, settle)):
        res = focus_window(target['pid'])
        if res.get('ok') and res.get('foreground'):
            break
        time.sleep(2.0)
    return dict(res, waited=True)
