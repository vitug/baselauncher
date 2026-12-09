"""Выгрузка журнала регистрации (ЖР) базы через OneScript + V83.COMConnector.

Тикет #9: pywin32 спотыкается на marshaling дат («Несоответствие типов параметр 1»)
и русских именах методов; OneScript делает COM нативно (GetIDsOfNames → Invoke,
без кодогенерации по ITypeInfo). Даты передаём в .os как нативные Дата (VT_DATE).

Схема (проверено живьём на bed1916_autosign_edt, 2026-12-09):
1. python поднимает временную HKCU-регистрацию comcntr.dll версии платформы базы
   (core/com.temp_comcntr, тикет #10) — subprocess oscript наследует HKCU;
2. oscript.exe tools/os/journal_dump.os <cfg.json> — Connect +
   ВыгрузитьЖурналРегистрации(файл, начало, конец, null, null, tip);
3. python разбирает XML (v8e:EventLog) потоково (iterparse) с лимитом записей.

Грабли (все пойманы живьём):
- АргументыКоманднойСтроки в OneScript — СВОЙСТВО-массив, не функция (без скобок).
- .os-файл обязан быть UTF-8 с BOM, иначе «недопустимый символ» на русских строках.
- Массив OneScript маршалится в COM как IDispatch → «Несоответствие типов
  (параметр номер '5')»; COMSafeArray в OneScript нет → колонки передаём null
  (стандартный набор колонок выгрузки).
- oscript пишет stdout в cp866 → обмен только JSON-файлами, stdout не парсим.
- tip: 1 = ВыгрузкаПредставленийСобытий (читаемые тексты), 0 = ВыгрузкаСобытий
  (сырые данные). Формат XML: v8e:EventLog, элементы v8e:Event.
- Активные сеансы другой версии: «Существуют активные сеансы... используйте
  8.3.x.y» → перезапуск под comcntr.dll названной версии (до 2 попыток).
"""
import json
import re
import subprocess
import threading
import time
from pathlib import Path

DATA = Path(__file__).parent.parent / 'data' / 'journal'
OSCRIPT = r'C:\Program Files\OneScript\bin\oscript.exe'
SCRIPT = Path(__file__).parent.parent / 'tools' / 'os' / 'journal_dump.os'
_LOCK = threading.Lock()                       # разбор/выгрузка — по очереди

_V_RE = re.compile(r'8\.\d+\.\d+\.\d+')


def _norm_date(s: str, end: bool = False) -> str:
    """'2026-12-08', '2026-12-08T10:00', '20261208' → 'ГГГГММДДЧЧММСС'."""
    s = str(s or '').strip().replace('-', '').replace(':', '').replace('T', '')
    s = re.sub(r'\D', '', s)
    if not s:
        return ''
    s = (s + '000000')[:14]
    if end and s[8:] == '000000':
        s = s[:8] + '235959'
    return s


def _parse_events(xml_path: Path, limit: int) -> tuple[list[dict], bool]:
    """Потоковый разбор v8e:EventLog → список записей (dict поле→текст)."""
    import xml.etree.ElementTree as ET
    records: list[dict] = []
    truncated = False
    for _, el in ET.iterparse(str(xml_path), events=('end',)):
        tag = el.tag.rsplit('}', 1)[-1]
        if tag != 'Event':
            continue
        if not len(el):
            # <v8e:Event> — ещё и ИМЯ ПОЛЯ внутри записи (текст без детей):
            # не запись, а значение поля
            continue
        rec = {}
        for ch in list(el):                   # снимок: clear() во время итерации рвёт обход
            name = ch.tag.rsplit('}', 1)[-1]
            rec[name] = (ch.text or '').strip()
        el.clear()                            # не копим дерево в памяти
        records.append(rec)
        if limit and len(records) >= limit:
            truncated = True
            break
    return records, truncated


def dump(connect: str, exe: str = '', user: str = '', pwd: str = '',
         date_from: str = '', date_to: str = '', limit: int = 200,
         tip: int = 1, timeout: int = 600, base_version: str = '') -> dict:
    """Выгрузить ЖР за период. Возвращает записи (первые limit, по возрастанию даты)."""
    from core import com
    # 8.5-формат базы — честный отказ; база 8.3-формата с 8.5-клиентом
    # (EDT закрепил 1cv8c 8.5) идёт в 8.3-фолбэк + ретрай версии
    if (base_version or '').startswith('8.5'):
        return {'ok': False, 'com_unavailable': True,
                'error': 'COM недоступен для баз 8.5-формата (comcntr.dll исключён из '
                         'состава 8.5). Используй TestPilot / веб-клиент.'}
    use_exe = com.pick_connector_exe(exe, base_version) or exe
    if not use_exe or not com.has_connector(use_exe):
        return {'ok': False, 'error': 'не найдена платформа с comcntr.dll '
                '(искали от %s)' % (use_exe or exe)}
    df, dt = _norm_date(date_from), _norm_date(date_to, end=True)
    if not df or not dt:
        return {'ok': False, 'error': 'нужны date_from и date_to '
                '(YYYY-MM-DD или YYYYMMDDHHMMSS)'}

    with _LOCK:
        ts = time.strftime('%Y%m%d-%H%M%S')
        out_dir = DATA / ts
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg = {'connect': com._conn_string(connect, user, pwd) if user else (connect or ''),
               'out': str(out_dir / 'jr.xml'), 'date_from': df, 'date_to': dt,
               'columns': [], 'tip': tip}
        cfgp = out_dir / 'cfg.json'
        cfgp.write_text(json.dumps(cfg), encoding='utf-8')

        status = None
        last_err = ''
        for attempt in (1, 2):
            try:
                with com.temp_comcntr(com._bin_of(use_exe)):
                    subprocess.run([OSCRIPT, str(SCRIPT), str(cfgp)],
                                   capture_output=True, timeout=timeout)
            except FileNotFoundError:
                return {'ok': False, 'error': 'oscript.exe не найден: %s' % OSCRIPT}
            except subprocess.TimeoutExpired:
                return {'ok': False, 'error': 'oscript превысил таймаут %s с' % timeout}
            try:
                status = json.loads((out_dir / 'cfg.json.status.json').read_text('utf-8'))
            except Exception:                  # noqa: BLE001
                status = None
            if status and status.get('ok'):
                break
            last_err = (status or {}).get('error') or 'нет status-файла oscript'
            m = _V_RE.search(last_err)
            if m and 'активные сеансы' in last_err.lower():
                if m.group(0).startswith('8.5'):
                    return {'ok': False, 'com_unavailable': True,
                            'error': 'COM недоступен: база 8.5-формата требует comcntr '
                                     '8.5 (его нет в составе). Используй TestPilot.'}
                exe_fix = com._find_platform_by_version(m.group(0))
                if exe_fix and com._version_of(exe_fix) != com._version_of(use_exe):
                    use_exe = exe_fix
                    continue
            break

    if not (status and status.get('ok')):
        return {'ok': False, 'error': last_err[:600], 'com_platform': use_exe}
    xml_path = out_dir / 'jr.xml'
    if not xml_path.exists():
        return {'ok': False, 'error': 'oscript отчитался ok, но XML ЖР не создан',
                'com_platform': use_exe}
    records, truncated = _parse_events(xml_path, int(limit or 200))
    return {'ok': True, 'base_version': base_version, 'com_platform': use_exe,
            'records': records, 'count': len(records), 'truncated': truncated,
            'file': str(xml_path),
            'hint': 'записи по возрастанию даты; truncated=true — показаны первые '
                    'limit, полный файл в file. tip: 1=представления, 0=сырые данные.'}
