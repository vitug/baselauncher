# -*- coding: utf-8 -*-
"""Свой формат конфигурации BaseLauncher — data/config.json.

Все настройки живут здесь (ibases.v8i по-прежнему читаем — это формат 1С,
его понимает и штатный стартер).

Пароли не хранятся открытым текстом: `seal()` — base64 + XOR с ключом от
SHA256(host|user|salt). Это не криптография, а «защита от дурака»: в файле нет
читаемых паролей, при копировании конфига на другую машину/пользователя
значения просто не расшифруются (вернётся '') и пароль надо ввести заново.

Формат:
{
  "version": 1,
  "updated": "2026-10-22T18:00:00",
  "crypto": {"alg": "xor-b64-v1"},
  "default_family": "8.3",
  "families": {"8.3": "", "8.5": ""},     // "" = авто (новейшая установленная)
  "bases": {
    "<guid>": {
      "name": "...", "descr": "...", "user": "...",
      "pwd": "bl1:...", "pwd_cfg": "bl1:...",   // ИБ: Предприятие / Конфигуратор
      "exe": "C:\\...\\1cv8.exe", "thin": false,
      "mode": "enterprise|designer", "fav": true, "extra_keys": ["/..."],
      "storage": {"dir": "...", "user": "...", "pwd": "bl1:..."}
    }
  }
}
"""
import base64
import datetime
import getpass
import hashlib
import json
import platform
from pathlib import Path

from . import parsers

from .paths import DATA_DIR
CONFIG_PATH = DATA_DIR / 'config.json'
LEGACY_OVERRIDES = DATA_DIR / 'overrides.json'

VERSION = 1
PREFIX = 'bl1:'
_SALT = b'baselauncher/2026/config'


# ── «защита от дурака» ───────────────────────────────────────────────────────

def _key(user_override: str = '') -> bytes:
    # getpass.getuser() читает env LOGNAME/USER/USERNAME — регистр зависит от того,
    # откуда запущен сервер (bash даёт 'user', Windows-автозапуск 'User').
    # Ключ делаем регистронезависимым; user_override — фолбэк на старые печати.
    who_user = user_override or getpass.getuser()
    who = '|'.join((platform.node().lower(), who_user.lower(), 'baselauncher')).encode('utf-8', 'replace')
    return hashlib.sha256(who + _SALT).digest()


def _stream(n: int, key: bytes) -> bytes:
    out = b''
    i = 0
    while len(out) < n:
        out += hashlib.sha256(key + i.to_bytes(4, 'little')).digest()
        i += 1
    return out[:n]


def seal(text: str) -> str:
    """Пароль -> 'bl1:<base64 xor>'. Пустая строка остаётся пустой."""
    if not text:
        return ''
    raw = text.encode('utf-8')
    key = _key()
    x = bytes(a ^ b for a, b in zip(raw, _stream(len(raw), key)))
    return PREFIX + base64.b64encode(x).decode('ascii')


def unseal(value: str) -> str:
    """'bl1:...' -> пароль; не расшифровалось (другая машина/юзер) — ''."""
    if not value:
        return ''
    if not value.startswith(PREFIX):
        return value          # значение не наше (старый файл/ручная правка) — как есть
    try:
        x = base64.b64decode(value[len(PREFIX):])
    except Exception:
        return ''
    key = _key()
    try:
        # strict: на чужой машине ключ другой -> мусор -> честно возвращаем ''
        return bytes(a ^ b for a, b in zip(x, _stream(len(x), key))).decode('utf-8')
    except UnicodeDecodeError:
        pass
    # фолбэк: печати, сделанные ДО нормализации регистра (старая формула:
    # node() и getuser() как есть) — пробуем старый ключ дословно
    try:
        who = '|'.join((platform.node(), getpass.getuser(), 'baselauncher')).encode('utf-8', 'replace')
        k2 = hashlib.sha256(who + _SALT).digest()
        return bytes(a ^ b for a, b in zip(x, _stream(len(x), k2))).decode('utf-8')
    except UnicodeDecodeError:
        return ''


def is_sealed(value: str) -> bool:
    return bool(value) and value.startswith(PREFIX)


# ── файл ─────────────────────────────────────────────────────────────────────

def _empty() -> dict:
    return {'version': VERSION, 'updated': '', 'crypto': {'alg': 'xor-b64-v1'},
            'default_family': '8.3', 'families': {}, 'bases': {}}


def load() -> dict:
    """Прочитать config.json; при первом запуске — собрать из старых источников."""
    cfg = None
    if CONFIG_PATH.is_file():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        except json.JSONDecodeError:
            # битый конфиг не терять молча: копия рядом, миграция только как fallback
            try:
                CONFIG_PATH.replace(DATA_DIR / ('config.json.corrupt-%s' %
                    datetime.datetime.now().strftime('%Y%m%d-%H%M%S')))
            except Exception:
                pass
            cfg = None
    if not isinstance(cfg, dict) or 'bases' not in cfg:
        cfg = migrate()
    cfg.setdefault('version', VERSION)
    cfg.setdefault('crypto', {'alg': 'xor-b64-v1'})
    cfg.setdefault('default_family', '8.3')
    cfg.setdefault('families', {})
    cfg.setdefault('bases', {})
    cfg.setdefault('dump_paths', [])
    cfg.setdefault('checkers', [])
    cfg.setdefault('integrations', [])
    cfg.setdefault('toolkit', {})
    cfg.setdefault('ibcmd_rs', '')      # путь к ibcmd-rs.exe (опционально, тикет #29)
    cfg.setdefault('net_proxy', '')     # HTTP-прокси для проверки обновлений (curl)
    # первичное наполнение — наши сервисы и чекеры (только если пусто; юзер правит в настройках)
    if not cfg['checkers']:
        cfg['checkers'] = _default_checkers()
    if not cfg['integrations']:
        cfg['integrations'] = _default_integrations()
    return cfg


# ---------------- чекеры форм перед заливкой (по платформам) ----------------
# Формат записи: {id, name, platform, command, mode, enabled, descr}
#   platform: '8.3' | '8.5' | 'mobile' | 'any' — для какой платформы базы прогонять
#     (мобильное приложение ЭПД_МА — 'mobile'; десктоп 8.3/8.5 — своя запись на платформу).
#   command: команда с подстановками {file} {dir} {base} (guid базы — для --base дампа).
#   mode: 'block' — ошибки блокируют заливку; 'warn' — только предупреждение.
CHECKER_PLATFORMS = ('8.3', '8.5', 'mobile', 'any')


def _default_checkers() -> list:
    """Заводские чекеры: form-validate (десктоп-формы) + канон МП-форм (мобильная).

    Пути/команды юзер прописывает сам в «Настройках программы» — здесь только каркас
    с подробным описанием, КОГДА какой чекер применять.
    """
    return [
        {'id': 'chk-form-validate-83', 'name': 'form-validate (form-validate.ps1)', 'platform': '8.3',
         'command': 'powershell -NoProfile -ExecutionPolicy Bypass -File "<путь к form-validate.ps1>" {file}',
         'mode': 'block', 'enabled': False,
         'descr': 'Валидатор управляемых форм 8.3 (внешний валидатор form-validate.ps1): '
                  'дубли id элементов, ссылки на несуществующие обработчики, мёртвый код формы. '
                  'Прогонять ПЕРЕД каждой заливкой Form.xml в базу 8.3 — иначе реальные ошибки '
                  '(напр. дубли id) вылазят уже в базе и тест-клиент уходит в busy-loop на открытии '
                  'формы. Ошибки валидатора блокируют заливку.'},
        {'id': 'chk-form-validate-85', 'name': 'form-validate (form-validate.ps1)', 'platform': '8.5',
         'command': 'powershell -NoProfile -ExecutionPolicy Bypass -File "<путь к form-validate.ps1>" {file}',
         'mode': 'block', 'enabled': False,
         'descr': 'Тот же валидатор для форм платформы 8.5 (совместим по формату Form.xml). '
                  'Прогонять перед заливкой форм в базы на 8.5.'},
        {'id': 'chk-form-canon-mobile', 'name': 'form_canon_check (МП-формы)', 'platform': 'mobile',
         'command': '<путь к python.exe> "<путь к form_canon_check.py>" '
                    '--batch {batchfile} --root {root} --base "{dump}"',
         'dump': '', 'mode': 'warn', 'enabled': False,
         'descr': 'Канон мобильных МП-форм ЭПД_МА (epd-ma-wt-devwiki/tools/form_canon_check.py): '
                  'структура мобильной формы, дубли id (Attribute↔Command и др.). {batchfile}/{root} '
                  'подставляет лончер (список заливаемых Form.xml); --base — корень XML-дампа базы '
                  '(поле «путь к дампу» в настройках): вендорские дубли гасятся, ошибкой считается '
                  'только дубль с нашим изменённым элементом. Канон-расхождения — предупреждение '
                  '(mode=warn, не блокируют заливку); реальные ошибки — блокируют.'},
    ]


# ---------------- MCP-интеграции 1С-инструментов ----------------
# Формат записи: {id, name, url, timeout, enabled, descr}
# url/timeout задаёт пользователь в настройках; в описаниях — только «когда использовать».
def _default_integrations() -> list:
    """Заводские MCP-сервисы этого хоста (url юзер может поменять в настройках)."""
    return [
        {'id': 'mcp-rlm-bsl', 'name': 'rlm-bsl', 'url': 'http://127.0.0.1:9000/mcp',
         'timeout': 60, 'enabled': True,
         'descr': 'Поиск по BSL-коду больших конфигураций 1С. Использовать, когда для правки '
                  'нужен контекст: кто вызывает процедуру, где используется объект, какие места '
                  'затронет изменение. Быстрее и точнее грепа по выгрузке, понимает русские '
                  'имена и структуру модулей.'},
        {'id': 'mcp-onec-buddy', 'name': 'onec-buddy (1С:Напарник)', 'url': 'http://127.0.0.1:6002/mcp',
         'timeout': 120, 'enabled': True,
         'descr': '1С:Напарник — вопросы по платформе 1С, встроенная справка, статьи ИТС, '
                  'проверка и генерация BSL-кода. Использовать, когда своих знаний/кода мало: '
                  'семантика методов платформы, типовые паттерны БСП, поведение конфигуратора, '
                  'доступность методов по версиям платформы.'},
        {'id': 'mcp-edt', 'name': 'edt-mcp', 'url': 'http://127.0.0.1:8765/mcp',
         'timeout': 120, 'enabled': True,
         'descr': 'Работа с проектами 1C:EDT: импорт/экспорт проектов, анализ структуры, '
                  'сравнение версий. Использовать, когда правки идут через EDT-проект, '
                  'а не через XML-выгрузку конфигуратора — синхронизация EDT-исходников '
                  'и выгрузки в базу.'},
    ]


def checkers_list(cfg: dict | None = None, platform: str = '') -> list:
    """Чекеры (только enabled, опционально — отобранные по платформе: точная + 'any')."""
    cfg = cfg or load()
    out = [c for c in (cfg.get('checkers') or []) if c.get('enabled')]
    if platform:
        p = str(platform).strip().lower()
        out = [c for c in out if str(c.get('platform', 'any')).strip().lower() in (p, 'any')]
    return out


def integrations_list(cfg: dict | None = None) -> list:
    """MCP-интеграции 1С-инструментов (только enabled, с url)."""
    cfg = cfg or load()
    return [i for i in (cfg.get('integrations') or [])
            if i.get('enabled') and (i.get('url') or '').strip()]


DUMP_PATHS_MAX = 3


def dump_paths(cfg: dict = None) -> list:
    """Запомненные каталоги выгрузки XML (свежие первыми, не больше DUMP_PATHS_MAX)."""
    if cfg is None:
        cfg = load()
    ps = [str(x) for x in (cfg.get('dump_paths') or []) if str(x).strip()]
    return ps[:DUMP_PATHS_MAX]


def add_dump_path(path: str) -> list:
    """Запомнить каталог выгрузки: наверх, без дублей, максимум DUMP_PATHS_MAX."""
    p = (path or '').strip()
    if not p:
        return dump_paths()
    cfg = load()
    ps = [x for x in dump_paths(cfg) if x.lower() != p.lower()]
    ps.insert(0, p)
    cfg['dump_paths'] = ps[:DUMP_PATHS_MAX]
    save(cfg)
    return cfg['dump_paths']


# ---------------- инструменты: папки и скрипты (закладка «Инструменты») ----------------
def tools_list(cfg: dict | None = None) -> list:
    """Заданные пользователем папки и скрипты: [{id, name, kind, target, args, note}]."""
    cfg = cfg or load()
    return cfg.setdefault('tools', []) if isinstance(cfg.get('tools'), list) else []


def tool_save(item: dict) -> list:
    """Добавить/обновить инструмент (по id); id генерируется при добавлении."""
    import uuid
    cfg = load()
    ts = cfg.setdefault('tools', [])
    tid = (item.get('id') or '').strip()
    if tid:
        for t in ts:
            if t.get('id') == tid:
                t.update(item)
                break
        else:
            tid = ''
    if not tid:
        item['id'] = uuid.uuid4().hex[:10]
        ts.append(item)
    save(cfg)
    return ts


def tool_del(tid: str) -> list:
    cfg = load()
    cfg['tools'] = [t for t in tools_list(cfg) if t.get('id') != tid]
    save(cfg)
    return cfg['tools']


def save(cfg: dict, touch: bool = True) -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if touch:
        cfg['updated'] = datetime.datetime.now().isoformat(timespec='seconds')
    cfg['version'] = VERSION
    # уникальный tmp на поток: одновременные save() не портят друг друга (гонка на
    # общем .tmp однажды дала битый config.json -> load() ушёл в migrate() и потерял fav)
    import os, threading
    tmp = CONFIG_PATH.with_suffix('.json.tmp-%d-%d' % (os.getpid(), threading.get_ident()))
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding='utf-8')
    # перед заменой — катящийся бэкап (5 последних), дешёвая страховка
    try:
        if CONFIG_PATH.is_file():
            baks = sorted(DATA_DIR.glob('config.json.bak-auto-*'))
            if len(baks) >= 5:
                baks[0].unlink()
            # копия, а не replace: между бэкапом и tmp.replace() конфиг ОБЯЗАН
            # существовать на диске — окно отсутствия config.json при параллельном
            # load() уводило его в migrate() с потерей всех настроек (аудит neon)
            import shutil
            shutil.copy2(CONFIG_PATH, DATA_DIR / ('config.json.bak-auto-%s' %
                datetime.datetime.now().strftime('%Y%m%d-%H%M%S')))
    except Exception:
        pass
    tmp.replace(CONFIG_PATH)
    return cfg


def get_base(cfg: dict, guid: str) -> dict:
    return (cfg.get('bases') or {}).get((guid or '').lower(), {})


_FIELDS = ('name', 'descr', 'user', 'user_cfg', 'exe', 'mode', 'extra_keys', 'family', 'learnt',
           'git_url', 'git_dir', 'dump_dir')


def set_base(guid: str, patch: dict) -> dict:
    """Точечно обновить настройки базы. Пароли принимаются открытым текстом, кладутся sealed.

    None/'' в полях — удалить ключ (вернуться к авто). {'clear': true} — удалить базу.
    """
    cfg = load()
    bases = cfg.setdefault('bases', {})
    guid = (guid or '').lower()
    if patch.get('clear'):
        bases.pop(guid, None)
        save(cfg)
        return cfg
    cur = bases.setdefault(guid, {})
    for fld in _FIELDS:
        if fld in patch:
            v = patch[fld]
            if fld == 'mode':
                if v in ('enterprise', 'designer'):
                    cur['mode'] = v
                else:
                    cur.pop('mode', None)
            elif fld == 'extra_keys':
                ks = [k for k in (v or []) if k]
                if ks:
                    cur['extra_keys'] = ks
                else:
                    cur.pop('extra_keys', None)
            elif v:
                cur[fld] = v
            else:
                cur.pop(fld, None)
    for fld in ('thin', 'fav'):
        if fld in patch:
            if patch[fld]:
                cur[fld] = True
            else:
                cur.pop(fld, None)
    for fld in ('pwd', 'pwd_cfg'):        # пароли ИБ: Предприятие / Конфигуратор
        if fld in patch:
            v = (patch[fld] or '').strip()
            if v:
                cur[fld] = seal(v)
            else:
                cur.pop(fld, None)
    if 'storage' in patch:
        s = patch['storage'] or {}
        if s.get('dir'):
            st = {'dir': s.get('dir', ''), 'user': s.get('user', '')}
            pwd = (s.get('pwd') or s.get('password') or '').strip()
            if pwd:
                st['pwd'] = seal(pwd)
            elif s.get('keep_pwd'):
                # UI не показывает сохранённый пароль хранилища: не трогаем его,
                # пока пользователь не ввёл новый (иначе каждое сохранение настроек стирало бы его)
                old = (cur.get('storage') or {}).get('pwd')
                if old:
                    st['pwd'] = old
            cur['storage'] = st
        else:
            cur.pop('storage', None)
    if not cur:
        bases.pop(guid, None)
    save(cfg)
    return cfg


def family_exe(cfg: dict, family: str) -> str:
    """Закреплённый пользователем exe семейства ('' = авто)."""
    return ((cfg.get('families') or {}).get(family) or '') if family else ''


def set_family_exe(family: str, exe: str) -> dict:
    cfg = load()
    fams = cfg.setdefault('families', {})
    if exe:
        fams[family] = exe
    else:
        fams.pop(family, None)
    return save(cfg)


def migrate() -> dict:
    """Собрать стартовый config.json (первый запуск).

    Если остался старый overrides.json — перенести из него настройки баз.
    """
    cfg = _empty()
    legacy = {}
    if LEGACY_OVERRIDES.is_file():
        try:
            legacy = json.loads(LEGACY_OVERRIDES.read_text(encoding='utf-8'))
        except json.JSONDecodeError:
            legacy = {}
    cfg['default_family'] = legacy.get('default_family') or '8.3'

    old_bases = legacy.get('bases') or {}
    for guid, our in old_bases.items():
        our = our or {}
        ent = {}
        for fld in ('name', 'descr', 'user', 'exe'):
            if our.get(fld):
                ent[fld] = our[fld]
        if our.get('mode') in ('enterprise', 'designer'):
            ent['mode'] = our['mode']
        if our.get('thin'):
            ent['thin'] = True
        # fav: пишем и False, иначе после миграции «избранное» потеряется
        if 'fav' in our:
            ent['fav'] = bool(our['fav'])
        if our.get('extra_keys'):
            ent['extra_keys'] = [k for k in our['extra_keys'] if k]
        pwd = (our.get('pwd') or '').strip()
        pwd_cfg = (our.get('pwd_cfg') or '').strip()
        if pwd:
            ent['pwd'] = seal(pwd)
        if pwd_cfg:
            ent['pwd_cfg'] = seal(pwd_cfg)
        st = dict(our.get('storage') or {})
        if st.get('dir'):
            st_out = {'dir': st['dir'], 'user': st.get('user', '')}
            spwd = (st.get('pwd') or st.get('password') or '').strip()
            if spwd:
                st_out['pwd'] = seal(spwd)
            ent['storage'] = st_out
        if ent:
            cfg['bases'][(guid or '').lower()] = ent

    save(cfg)
    if LEGACY_OVERRIDES.is_file():
        try:
            LEGACY_OVERRIDES.replace(DATA_DIR / 'overrides.migrated.json')
        except OSError:
            pass
    return cfg


if __name__ == '__main__':
    c = load()
    print('конфиг:', CONFIG_PATH)
    print('баз в конфиге:', len(c['bases']), '| семейства:', c['families'])
    for g, v in list(c['bases'].items())[:5]:
        print(' ', g, {k: ('***' if k in ('pwd', 'pwd_cfg') else v2) for k, v2 in v.items()})
