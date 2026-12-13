# -*- coding: utf-8 -*-
"""Подключение к базе 1С по COM: сведения и серверные операции.

Работает через `comcntr.dll` выбранной платформы (V83.COMConnector) — регистрируем её
per-user ключом `regsvr32 /s /n /i:<bin>`. Через соединение
доступны: имя/версия конфигурации, режим совместимости, произвольные запросы (пользователи,
счётчики), т.е. всё, что читается языком запросов без правки конфигурации.

Ограничения (проверено): в COMConnection нет `ВыполнитьКод`/`ПолучитьСеансы`, поэтому
произвольный код BSL не выполняется и список сеансов берём из процессов (core/procs.py).
"""
import contextlib
import os
import subprocess
import threading
import re
from pathlib import Path

try:                                   # pywin32: нужен и для dispatch, и для IDispatch-вызовов
    import pythoncom
    import win32com.client.dynamic as _dyn
except Exception:                      # noqa: BLE001  (на машине без pywin32 модуль всё равно импортируется)
    pythoncom = None                   # type: ignore[assignment]
    _dyn = None                        # type: ignore[assignment]

_registered: dict[str, bool] = {}
# RLock: temp_comcntr держит его через yield на весь срок COM-блока (аудит neon)
_lock = threading.RLock()
PROGIDS = ('V83.COMConnector', 'V85.COMConnector')
ROOTS = (r'C:\Program Files\1cv8', r'C:\Program Files (x86)\1cv8',
         r'D:\storage1C\platforms')


def _bin_of(exe: str) -> str:
    return str(Path(exe).parent) if exe else ''


def _dispatching() -> str:
    """Какой ProgID уже отвечает в системе ('' — ни один)."""
    try:
        import win32com.client.dynamic as dyn
    except Exception:                              # noqa: BLE001
        return ''
    for prog in PROGIDS:
        try:
            dyn.Dispatch(prog)
            return prog
        except Exception:                          # noqa: BLE001
            continue
    return ''


def _version_key(v: str) -> list[int]:
    """'8.3.25.1336' → [8,3,25,1336] (пустые части = 0), для сравнения версий."""
    out = []
    for part in str(v or '').split('.'):
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    while len(out) < 4:
        out.append(0)
    return out


def _version_of(path: str) -> str:
    for part in reversed(Path(path).parts):
        if re.fullmatch(r'\d+(\.\d+)+', part):
            return part
    return ''


def has_connector(exe: str) -> bool:
    """comcntr.dll есть И РАБОЧИЙ. У 8.5.x comcntr.dll — заглушка без
    V83.COMConnector (CoCreateInstance → REGDB_E_CLASSNOTREG, проверено на
    8.5.1.1529/999 и отсутствием файла в 8.5.1.1070+/8.5.4) — считаем «нет».
    База 8.3-формата с закреплённым 8.5-клиентом от этого не страдает:
    pick_connector_exe уходит в 8.3-фолбэк, версия уточняется ретраем."""
    if exe and _version_of(exe).startswith('8.5'):
        return False
    return bool(exe) and (Path(_bin_of(exe)) / 'comcntr.dll').is_file()


def _available_connectors(roots) -> list[tuple[str, str]]:
    """[(версия, путь к 1cv8.exe)] всех платформ с РАБОЧИМ comcntr в корнях roots.

    8.5.x отсекается: у старых 8.5.1 comcntr.dll есть, но это заглушка без
    V83.COMConnector (см. has_connector), у новых файла нет вовсе.
    """
    cands = []
    for root in roots:
        base = Path(root)
        if not base.is_dir():
            continue
        for d in base.iterdir():
            if d.name.startswith('8.5'):
                continue
            if not (d / 'bin' / 'comcntr.dll').is_file():
                continue
            cands.append((d.name, str(d / 'bin' / '1cv8.exe')))
    return cands


def pick_connector_exe(exe: str, base_version: str = '', roots=None) -> str:
    """Платформа с comcntr.dll под COM-подключение к базе («нужной версии»).

    Порядок выбора:
    1. сама платформа базы, если у неё есть comcntr.dll;
    2. точное совпадение версии с base_version (Version= из ibases.v8i);
    3. ближайшая СВЕРХУ версия того же семейства (8.3/8.5) — новый клиент открывает
       и старую базу, а наоборот нет;
    4. самая новая того же семейства.

    У «тонкого клиента» (8.5.4.x, 8.5.5.x в Program Files (x86)) comcntr.dll нет вообще,
    поэтому для COM берём ближайшую подходящую платформу семейства.
    """
    if has_connector(exe):
        return exe
    roots = roots if roots is not None else ROOTS
    fam = _version_of(exe)[:3] if exe else ''       # '8.5' / '8.3'
    want = (base_version or '').strip()
    cands = _available_connectors(roots)
    if not cands:
        return ''
    in_fam = [(v, p) for v, p in cands if not fam or v.startswith(fam)]
    if not in_fam:
        in_fam = cands                            # другое семейство лучше, чем ничего
    # 2) точная версия базы
    if want:
        for v, p in in_fam:
            if v == want:
                return p
        # 3) ближайшая сверху к версии базы
        above = sorted((kv for kv in in_fam if _version_key(kv[0]) >= _version_key(want)),
                       key=lambda kv: _version_key(kv[0]))
        if above:
            return above[0][1]
    # 4) самая новая семейства
    in_fam.sort(key=lambda kv: _version_key(kv[0]), reverse=True)
    return in_fam[0][1]


def _register_bin(bin_dir: str) -> str:
    """[устаревший путь] Зарегистрировать comcntr.dll ИЗ ЭТОГО каталога per-user.

    Оставлен для ручного восстановления; рабочие вызовы используют
    temp_comcntr() — временную HKCU-регистрацию с откатом (тикет #10).
    """
    dll = Path(bin_dir) / 'comcntr.dll'
    if not dll.is_file():
        return 'в %s нет comcntr.dll' % bin_dir
    with _lock:
        if _registered.get(bin_dir.lower()):
            return ''
        r = subprocess.run(['regsvr32', '/s', '/n', '/i:%s' % bin_dir, str(dll)],
                           capture_output=True, timeout=180)
        if r.returncode != 0:
            return ('не удалось зарегистрировать comcntr.dll из %s (rc=%s). Нужны права '
                    'администратора: запустите установку коннектора вручную '
                    'regsvr32 /n /i:"%s" "%s"' % (bin_dir, r.returncode, bin_dir, dll))
        _registered[bin_dir.lower()] = True
    return ''


_CLSID = '{181E893D-73A4-4722-B61D-D604B3D67D47}'


@contextlib.contextmanager
def temp_comcntr(bin_dir: str):
    """Временная HKCU-регистрация comcntr.dll из bin_dir на время блока (тикет #10).

    HKCU-ключ CLSID перекрывает HKLM в merge-view HKCR, поэтому Dispatch грузит
    именно эту DLL — глобальную регистрацию не трогаем и не отравляем:
    в finally ключ удаляется. Зависимости comcntr.dll резолвим из каталога
    платформы (SetDllDirectoryW + add_dll_directory).

    Грабли (проверены): пути реестра ТОЛЬКО с обратными слэшами; SetValueEx
    принимает ОТКРЫТЫЙ хэндл ключа. Поднимает RuntimeError, если comcntr.dll
    в каталоге нет или ключ не создался.
    """
    dll = Path(bin_dir) / 'comcntr.dll'
    if not dll.is_file():
        raise RuntimeError('в %s нет comcntr.dll' % bin_dir)
    sub_inproc = 'Software\\Classes\\CLSID\\%s\\InprocServer32' % _CLSID
    sub_clsid = 'Software\\Classes\\CLSID\\%s' % _CLSID
    import winreg
    # лок на ВЕСЬ срок блока (через yield): параллельные temp_comcntr успевали
    # удалить HKCU-ключ друг другу между регистрацией и Dispatch (аудит neon)
    with _lock:
        had_inproc = True
        try:
            winreg.QueryValue(winreg.HKEY_CURRENT_USER, sub_inproc)
        except OSError:
            had_inproc = False
        had_clsid = True
        try:
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub_clsid)
        except OSError:
            had_clsid = False
        k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, sub_inproc)
        try:
            winreg.SetValueEx(k, None, 0, winreg.REG_SZ, str(dll))
            winreg.SetValueEx(k, 'ThreadingModel', 0, winreg.REG_SZ, 'Both')
        finally:
            k.Close()
        dirs = []
        try:
            try:
                import ctypes
                ctypes.windll.kernel32.SetDllDirectoryW(str(bin_dir))
            except Exception:                      # noqa: BLE001
                pass
            if hasattr(os, 'add_dll_directory'):
                dirs.append(os.add_dll_directory(bin_dir))
            yield
        finally:
            for d in dirs:
                try:
                    d.close()
                except Exception:                  # noqa: BLE001
                    pass
            try:
                import ctypes
                ctypes.windll.kernel32.SetDllDirectoryW(None)
            except Exception:                      # noqa: BLE001
                pass
            if not had_inproc:
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub_inproc)
                except OSError:
                    pass
            if not had_clsid:
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub_clsid)
                except OSError:
                    pass



def ensure_connector(exe: str) -> str:
    """Гарантировать рабочий COM-коннектор. '' — ок, иначе текст ошибки."""
    if _dispatching():
        return ''
    bin_dir = _bin_of(pick_connector_exe(exe) or exe)
    if not bin_dir:
        return 'не задан exe платформы'
    err = _register_bin(bin_dir)
    if err:
        return err
    return '' if _dispatching() else 'comcntr.dll зарегистрирован, но V83.COMConnector не отвечает'


def _query(conn, text: str, aliases: list[str]) -> list[dict]:
    """Выполнить запрос; псевдонимы колонок передаём сами — у курсора свойства по ним."""
    q = conn.NewObject('Query')
    q.Text = text
    sel = q.Execute().Choose()
    rows = []
    while sel.Next():
        row = {}
        for a in aliases:
            try:
                v = getattr(sel, a)
            except Exception:                      # noqa: BLE001
                v = None
            if not isinstance(v, (int, float, bool, str)) and v is not None:
                v = str(v)                         # ссылки/даты → представление
            row[a] = v
        rows.append(row)
    return rows


def _conn_string(connect: str, user: str, pwd: str) -> str:
    c = (connect or '').strip().rstrip(';')
    if user:
        c += ';Usr="%s"' % user.replace('"', '""')
        if pwd:
            c += ';Pwd="%s"' % pwd.replace('"', '""')
    return c + ';'


_USERS_FALLBACK = ('Пользователи', 'ПользователиИБ', 'ПользователиБазы')


def _ole(obj):
    """Сырой IDispatch (для вызовов по именам — русские имена win32com.dynamic не умеет)."""
    return getattr(obj, '_oleobj_', obj)


def _disp(obj, name: str) -> int:
    return _ole(obj).GetIDsOfNames(name)


def _getprop(obj, name: str):
    o = _ole(obj)
    return o.Invoke(_disp(obj, name), 0, pythoncom.DISPATCH_PROPERTYGET, True)


def _callm(obj, name: str, *args):
    o = _ole(obj)
    return o.Invoke(_disp(obj, name), 0, pythoncom.DISPATCH_METHOD, True, *args)


def users_ib(conn) -> dict:
    """Пользователи информационной базы штатным механизмом платформы.

    ПользователиИнформационнойБазы.ПолучитьПользователей() — список зарегистрированных
    пользователей ИБ. Не зависит от конфигурации (в базе может не быть справочника
    Пользователи вовсе) и не требует выборки данных; нужны права администрирования ИБ.

    Вызовы идут через IDispatch по русским именам: win32com.client.dynamic генерирует
    питоновский код из имени члена и на кириллице падает (SyntaxError «def (self, *args)»).
    """
    try:
        import win32com.client.dynamic as dyn
    except Exception as e:                             # noqa: BLE001
        return {'ok': False, 'error': 'нет pywin32: %s' % e}
    try:
        coll = _getprop(conn, 'ПользователиИнформационнойБазы')
        raw = _callm(coll, 'ПолучитьПользователей')
    except Exception as e:                             # noqa: BLE001
        return {'ok': False, 'error': str(e).splitlines()[0][:200]}
    out = []
    try:
        arr = dyn.Dispatch(raw)
        try:
            items = list(arr) if int(arr.Count()) else []
        except Exception:                              # noqa: BLE001
            items = list(arr)
    except Exception as e:                             # noqa: BLE001
        return {'ok': False, 'error': 'список получен, но не читается: %s' % str(e)[:150]}
    for u in items:
        def val(fld, dflt=None):
            try:
                return _getprop(u, fld)
            except Exception:                          # noqa: BLE001
                return dflt
        nm = str(val('Имя', '') or '').strip()
        if not nm:
            continue
        out.append({'Имя': nm,
                    'Полное': str(val('ПолноеИмя', '') or ''),
                    # АутентификацияСтандартная — вход по логину/паролю 1С (не «без пароля»!)
                    'Аутентификация1С': bool(val('АутентификацияСтандартная', True)),
                    'Заблокирован': bool(val('Заблокирован', False)),
                    'Удалён': bool(val('ПометкаУдаления', False))})
    return {'ok': True, 'users': out}


def _users_tables(conn) -> tuple:
    """Имена справочников-пользователей: сначала найденные в метаданных, затем типовые.

    В разных конфигурациях (и в пустых базах) справочник может называться иначе или отсутствовать,
    поэтому смотрим Metadata.Справочники и пробуем всё, что похоже на пользователей.
    """
    found = []
    try:
        for c in conn.Metadata.Справочники:
            nm = str(getattr(c, 'Name', '') or '')
            if 'пользовател' in nm.lower() and nm not in found:
                found.append(nm)
    except Exception:                                  # noqa: BLE001
        pass
    for nm in _USERS_FALLBACK:
        if nm not in found:
            found.append(nm)
    return tuple(found)


def extensions_supported(compat: str) -> bool:
    """Расширения конфигурации доступны при режиме совместимости >= 8.3.11.

    Пустой режим (конфигурация без совместимости, «актуальная») — тоже поддерживает.
    Оценка по данным метаданных (режим совместимости).
    """
    c = (compat or '').strip()
    if not c:
        return True
    return _version_key(c)[:3] >= [8, 3, 11]


_ACTIVE_SESS_RE = re.compile(r'используйте\s+(?:версию\s+)?([\d][\d.]{3,}[\d])', re.I)


def _find_platform_by_version(version: str, roots=None) -> str:
    """exe платформы точной версии (с comcntr.dll), ''. По каталогам установки."""
    roots = roots if roots is not None else ROOTS
    want = (version or '').strip()
    if not want:
        return ''
    for v, p in _available_connectors(roots):
        if v == want:
            return p
    return ''


def probe(connect: str, user: str = '', pwd: str = '', exe: str = '',
          users_limit: int = 200, want_users: bool = True,
          base_version: str = '') -> dict:
    """Подключиться и собрать сведения о базе. Возвращает dict (ok/error/...).

    base_version — Version= из ibases.v8i: COM-коннектор подбирается под неё
    (файловая база с активными сеансами требует совпадения версий).
    """
    try:
        import pythoncom
        pythoncom.CoInitialize()                   # COM в рабочем потоке (не главном) надо поднять
    except Exception:                              # noqa: BLE001
        pythoncom = None                           # type: ignore[assignment]
    # 8.5.x: comcntr.dll — заглушка без V83.COMConnector (тикет #10).
    # Предотказ только для баз 8.5-формата; база 8.3-формата с закреплённым
    # 8.5-клиентом идёт в 8.3-фолбэк (has_connector(8.5)=False) + ретрай версии.
    if (base_version or '').startswith('8.5'):
        return {'ok': False, 'com_unavailable': True, 'stage': 'no_connector',
                'error': 'COM недоступен для баз 8.5-формата (comcntr.dll исключён из '
                         'состава 8.5). Используй TestPilot / веб-клиент.'}
    use_exe = pick_connector_exe(exe, base_version) or exe
    if not has_connector(use_exe):
        return {'ok': False, 'error': 'не найдена платформа с comcntr.dll '
                '(искали от %s)' % (use_exe or exe), 'stage': 'register'}
    try:
        import win32com.client.dynamic as dyn
    except Exception as e:                         # noqa: BLE001
        return {'ok': False, 'error': 'нет pywin32 (win32com): %s' % e, 'stage': 'import'}
    out: dict = {'ok': False, 'platform': exe, 'com_platform': use_exe, 'connect_user': user}
    cs = _conn_string(connect, user, pwd)
    conn = None
    try:
        with temp_comcntr(_bin_of(use_exe)):
            conn = dyn.Dispatch('V83.COMConnector').Connect(cs)
    except Exception as e:                         # noqa: BLE001
        msg = str(e)
        # файловая база с активными сеансами: «...используйте 8.3.27.1688» —
        # подключаемся comcntr.dll именно названной версии и пробуем снова
        m = _ACTIVE_SESS_RE.search(msg)
        if m:
            want_v = m.group(1)
            exe_fix = _find_platform_by_version(want_v)
            if exe_fix and _version_of(exe_fix) != _version_of(use_exe):
                try:
                    with temp_comcntr(_bin_of(exe_fix)):
                        conn = dyn.Dispatch('V83.COMConnector').Connect(cs)
                    use_exe = exe_fix
                    out['com_platform'] = use_exe
                    out['version_fixed'] = want_v
                except Exception as e2:            # noqa: BLE001
                    msg = str(e2)
        if conn is None:
            # коннектор требуется 8.5.x — там его нет (заглушка), честный отказ
            if m and m.group(1).startswith('8.5'):
                return {'ok': False, 'com_unavailable': True, 'stage': 'no_connector',
                        'error': 'COM недоступен: база 8.5-формата требует comcntr 8.5 '
                                 '(его нет в составе). Используй TestPilot / веб-клиент.'}
            hint = ''
            low = msg.lower()
            if 'идентификация' in low or 'пароль' in low or 'user' in low:
                hint = 'нужны логин/пароль пользователя ИБ (настройки базы)'
            elif 'различаются версии' in low or 'верси' in low:
                hint = 'версия платформы не совпадает с версией сервера'
            out.update({'error': msg[:600], 'hint': hint, 'stage': 'connect'})
            return out
    md = None
    try:
        md = conn.Metadata
        info: dict = {'name': str(md.Name or ''), 'synonym': str(md.Synonym or ''),
                      'version': str(md.Version or '')}
        try:                                      # разработчик конфигурации (поставщик)
            info['vendor'] = str(md.Vendor or '')
        except Exception:                          # noqa: BLE001
            try:
                info['vendor'] = str(_getprop(md, 'Поставщик') or '')
            except Exception:                      # noqa: BLE001
                info['vendor'] = ''
        try:
            compat = md.CompatibilityMode
            compat = compat if isinstance(compat, (int, str)) and str(compat) != '' else ''
            if compat and str(compat).startswith('<COM'):
                compat = ''                     # enum-объект без строкового вида
            info['compat'] = str(compat or '')
        except Exception:                          # noqa: BLE001
            info['compat'] = ''
        # расширения конфигурации: доступны с режима совместимости 8.3.11
        info['extensions_supported'] = extensions_supported(info.get('compat', ''))
    except Exception as e:                         # noqa: BLE001
        info = {'error': 'метаданные недоступны: %s' % str(e)[:200]}
    out['config'] = info
    out['ok'] = True

    if not want_users:
        return out
    # 1) пользователи ИБ штатным механизмом платформы (не зависит от конфигурации)
    out['users'] = []
    ib = users_ib(conn)
    if ib.get('ok'):
        rows_ib = ib['users']
        out['users'] = rows_ib[:users_limit]
        out['users_count'] = len(rows_ib)
        out['users_active'] = sum(1 for r in rows_ib if not r.get('Удалён'))
        out['users_source'] = 'ПользователиИнформационнойБазы'
        return out
    out['users_ib_error'] = ib.get('error') or ''
    # 2) справочник Пользователи (имя в разных конфигурациях может отличаться)
    last_err = ''
    out['users_tried'] = []
    for table in _users_tables(conn):
        out['users_tried'].append(table)
        try:
            rows = _query(conn, 'ВЫБРАТЬ Пользователи.Наименование КАК Имя, '
                                'Пользователи.ПометкаУдаления КАК Удалён, '
                                'Пользователи.НедействительныйПароль КАК БезПароля '
                                'ИЗ Справочник.%s КАК Пользователи '
                                'УПОРЯДОЧИТЬ ПО Имя' % table,
                          ['Имя', 'Удалён', 'БезПароля'])
            out['users'] = rows[:users_limit]
            out['users_count'] = len(rows)
            out['users_active'] = sum(1 for r in rows if not r.get('Удалён'))
            out['users_table'] = 'Справочник.' + table
            last_err = ''
            break
        except Exception as e:                     # noqa: BLE001
            last_err = str(e).splitlines()[0][:200]
            # нет такого справочника / нет полей (ПометкаУдаления, НедействительныйПароль) — пробуем проще
            try:
                rows = _query(conn, 'ВЫБРАТЬ Пользователи.Наименование КАК Имя '
                                    'ИЗ Справочник.%s КАК Пользователи УПОРЯДОЧИТЬ ПО Имя' % table,
                              ['Имя'])
                out['users'] = rows[:users_limit]
                out['users_count'] = len(rows)
                out['users_table'] = 'Справочник.' + table
                last_err = ''
                break
            except Exception as e2:                 # noqa: BLE001
                last_err = str(e2).splitlines()[0][:200]
    if last_err:
        out['users_error'] = last_err
    # общие счётчики (заодно проверка «живости» соединения)
    try:
        cnt = _query(conn, 'ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК Всего ИЗ Справочник.Пользователи', ['Всего'])
        out['users_count'] = int(cnt[0].get('Всего') or 0) if cnt else out.get('users_count')
    except Exception:                              # noqa: BLE001
        pass
    try:
        conn = None                                # отпускаем COM-объекты
    except Exception:                              # noqa: BLE001
        pass
    return out


def _parse_version_mismatch(msg: str) -> tuple[str, str]:
    """«Различаются версии клиента и сервера (клиент - сервер)» → (клиент, сервер)."""
    m = re.search(r'\(([\d.]+)\s*[-–]\s*([\d.]+)\)', msg or '')
    return (m.group(1), m.group(2)) if m else ('', '')


def candidate_platforms(exe: str = '', base_version: str = '', roots=None) -> list[str]:
    """Платформы с comcntr.dll в порядке перебора для поиска версии сервера.

    Сначала точная версия (base_version — Version= из ibases.v8i или
    уже выявленная версия сервера), затем остальные того же семейства по убыванию.
    """
    roots = roots if roots is not None else ROOTS
    cands = _available_connectors(roots)
    fam = _version_of(exe)[:3] if exe else ''
    if fam:
        same = [kv for kv in cands if kv[0].startswith(fam)]
        cands = same or cands
    cands.sort(key=lambda kv: _version_key(kv[0]), reverse=True)
    paths = [p for _, p in cands]
    want = (base_version or '').strip()
    if want:
        exact = [p for v, p in cands if v == want]
        if exact:
            paths = exact + [p for p in paths if p != exact[0]]
    return paths


def detect_server_version(connect: str, user: str = '', pwd: str = '', exe: str = '',
                          timeout: float = 60.0, base_version: str = '',
                          max_platforms: int = 3) -> dict:
    """Узнать версию сервера без окна 1С: перебор COM-коннекторов до совпадения (с таймаутом)."""
    box: dict = {}

    def run():
        try:
            box.update(_detect_server_version_sync(connect, user, pwd, exe, base_version,
                                                   max_platforms))
        except Exception as e:                     # noqa: BLE001
            box.update({'ok': False, 'error': str(e)[:400], 'stage': 'detect'})

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return {'ok': False, 'error': 'таймаут определения версии сервера (%.0f с)' % timeout,
                'stage': 'timeout'}
    return box or {'ok': False, 'error': 'нет ответа', 'stage': 'empty'}


def _detect_server_version_sync(connect: str, user: str = '', pwd: str = '', exe: str = '',
                                base_version: str = '', max_platforms: int = 3) -> dict:
    """Узнать версию сервера без окна 1С: перебор COM-коннекторов до совпадения.

    Если версии не совпали, 1С отдаёт текст «Различаются версии клиента и сервера
    (клиент - сервер)». Берём из него версию сервера, регистрируем comcntr.dll именно
    этой версии платформы и подключаемся снова — получается рабочее соединение
    (плюс подтверждённая версия сервера). Перебор ограничен max_platforms.
    """
    try:
        import pythoncom
        pythoncom.CoInitialize()
    except Exception:                              # noqa: BLE001
        pass
    try:
        import win32com.client.dynamic as dyn
    except Exception as e:                         # noqa: BLE001
        return {'ok': False, 'error': 'нет pywin32 (win32com): %s' % e, 'stage': 'import'}

    out = {'ok': False, 'client_version': '', 'server_version': '', 'platform': '',
           'tried': [], 'error': '', 'pinned_version': ''}
    cs = _conn_string(connect, user, pwd)
    platforms = candidate_platforms(exe, base_version)
    idx = 0
    while idx < len(platforms) and idx < max_platforms:
        exe_cand = platforms[idx]
        idx += 1
        bin_dir = _bin_of(exe_cand)
        try:
            with temp_comcntr(bin_dir):
                conn = dyn.Dispatch('V83.COMConnector').Connect(cs)
            out.update({'ok': True, 'client_version': _version_of(exe_cand),
                        'server_version': _version_of(exe_cand), 'platform': exe_cand})
            return out
        except RuntimeError as e:                  # нет comcntr.dll / ключ не создался
            out['tried'].append({'platform': exe_cand, 'error': str(e)[:200]})
            continue
        except Exception as e:                     # noqa: BLE001
            msg = str(e)
            cl, srv = _parse_version_mismatch(msg)
            out['tried'].append({'platform': exe_cand, 'client': cl, 'server': srv,
                                 'error': msg.splitlines()[0][:200] if msg else ''})
            if srv:
                out.update({'client_version': cl, 'server_version': srv})
                # выяснили версию сервера: следующим кандидатом делаем её точную платформу
                exact = [p for p in candidate_platforms(exe, srv) if _version_of(p) == srv]
                if exact and exact[0] not in [t.get('platform') for t in out['tried']]:
                    platforms.insert(idx, exact[0])   # idx указывает на следующего кандидата
            elif 'идентификация' in msg.lower() or 'пароль' in msg.lower():
                out.update({'error': msg[:600],
                            'hint': 'нужны логин/пароль пользователя ИБ (настройки базы)'})
                return out
    if out.get('server_version') and not out['ok']:
        out['error'] = out.get('error') or ('версия сервера %s определена по несовпадению, '
                                            'но подходящей платформы не нашлось'
                                            % out['server_version'])
    elif not out.get('error'):
        out['error'] = 'подключение не удалось ни одной платформой'
    return out


def probe_async(connect: str, user: str = '', pwd: str = '', exe: str = '',
                timeout: float = 90.0, want_users: bool = True,
                base_version: str = '') -> dict:
    """probe() с жёстким таймаутом: COM может висеть на недоступном сервере."""
    box: dict = {}

    def run():
        try:
            box.update(probe(connect, user, pwd, exe, want_users=want_users,
                             base_version=base_version))
        except Exception as e:                     # noqa: BLE001
            box.update({'ok': False, 'error': str(e)[:400], 'stage': 'probe'})

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return {'ok': False, 'error': 'таймаут подключения (%.0f с)' % timeout, 'stage': 'timeout'}
    return box or {'ok': False, 'error': 'нет ответа', 'stage': 'empty'}
