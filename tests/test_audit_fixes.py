# -*- coding: utf-8 -*-
"""Реджекты аудита neon 13.12 (D:/hermes/temp/bl_audit_result.md), покрытые тестами:

- P0 parsers: NameError _CTRL_LETTER (краш sanitize_path на управляющих символах)
- P0 config: окно отсутствия config.json при save() (replace на бэкап) + потеря настроек
- P0 main: CSRF → 415/403 на POST без application/json / с чужим Origin
- P1 mcp: опечатка в _WRITE_KEYS (configurerepositorycommit) — бэкап 1CD не делался
- P1 baselock: close_sessions игнорировал mode при мягком закрытии
- P1 com: _lock отпускался до yield в temp_comcntr (race на HKCU-ключе)
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class ParsersCtrlLetterTests(unittest.TestCase):
    def test_ctrl_letter_defined(self):
        from core import parsers
        self.assertTrue(hasattr(parsers, '_CTRL_LETTER'))
        for ch in '\a\b\f\n\r\t\v':
            self.assertIn(ch, parsers._CTRL_LETTER)

    def test_sanitize_path_control_chars_no_crash(self):
        from core import parsers
        # битый Connect= с управляющими символами больше не валит парсер
        self.assertEqual(parsers.sanitize_path('D:\x08x'), 'D:bx')
        self.assertEqual(parsers.sanitize_path('a\tb\x0cn'), 'atbfn')

    def test_sanitize_path_unc_and_slashes(self):
        from core import parsers
        r = parsers.sanitize_path('C:\\\\a\\\\b')
        self.assertEqual(r, 'C:\\a\\b')          # удвоенные схлопнуты
        u = parsers.sanitize_path('\\\\\\\\srv\\\\sh\\\\b')
        self.assertTrue(u.startswith('\\\\'))   # UNC-префикс сохранён
        self.assertNotIn('\\\\', u[2:])         # внутри удвоенных нет


class ConfigSaveTests(unittest.TestCase):
    """save() обязан оставлять config.json на диске непрерывно (copy вместо replace
    на бэкап) и писать катящийся бэкап."""

    def test_save_keeps_config_and_writes_backup(self):
        from core import config
        old_path, old_dir = config.CONFIG_PATH, config.DATA_DIR
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            config.DATA_DIR = d
            config.CONFIG_PATH = d / 'config.json'
            try:
                config.CONFIG_PATH.write_text(
                    json.dumps({'bases': {'old': {'title': 'Старая'}}}),
                    encoding='utf-8')
                cfg = config.save({'bases': {'new': {'title': 'Новая'}}})
                self.assertTrue(cfg)
                # новый конфиг на диске сразу после save — окна без файла нет
                on_disk = json.loads(config.CONFIG_PATH.read_text(encoding='utf-8'))
                self.assertEqual(on_disk['bases']['new']['title'], 'Новая')
                # бэкап старого содержимого реально записан (copy, не replace)
                baks = sorted(d.glob('config.json.bak-auto-*'))
                self.assertEqual(len(baks), 1)
                self.assertIn('old', baks[0].read_text(encoding='utf-8'))
            finally:
                config.DATA_DIR = old_dir
                config.CONFIG_PATH = old_path


class WriteKeysTests(unittest.TestCase):
    def test_repository_keys_no_typo(self):
        from app import mcp
        self.assertIn('configurationrepositorycommit', mcp._WRITE_KEYS)
        self.assertIn('configurationrepositorybindcfg', mcp._WRITE_KEYS)
        self.assertNotIn('configurerepositorycommit', mcp._WRITE_KEYS)
        self.assertNotIn('configurerepositorybindcfg', mcp._WRITE_KEYS)


class BaselockModeTests(unittest.TestCase):
    def test_close_sessions_passes_mode(self):
        from core import baselock
        seen = []

        def fake_sessions(base, mode=''):
            seen.append(mode)
            return []            # сеансов нет — ветки taskkill не выполнятся

        orig = baselock.sessions_of
        baselock.sessions_of = fake_sessions
        try:
            baselock.close_sessions({'path': 'X:\\nope'}, timeout=0.01,
                                    mode='designer')
        finally:
            baselock.sessions_of = orig
        self.assertTrue(seen)
        self.assertTrue(all(m == 'designer' for m in seen),
                        'close_sessions звал sessions_of без mode: %r' % seen)


class ComLockTests(unittest.TestCase):
    def test_lock_is_reentrant(self):
        # temp_comcntr держит лок через yield: вложенные блоки не должны deadlock'ить
        from core import com
        with com._lock:
            with com._lock:
                pass


try:
    from fastapi.testclient import TestClient          # noqa: E402
    _HAS_TC = True
except Exception:                                       # noqa: BLE001
    _HAS_TC = False


@unittest.skipUnless(_HAS_TC, 'нет fastapi/httpx в окружении')
class CsrfGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import main as bl_main
        cls.client = TestClient(bl_main.app)

    def test_cross_origin_403(self):
        r = self.client.post('/api/nonexistent', json={},
                             headers={'Origin': 'http://evil.example'})
        self.assertEqual(r.status_code, 403)

    def test_sec_fetch_cross_site_403(self):
        r = self.client.post('/api/nonexistent', json={},
                             headers={'Sec-Fetch-Site': 'cross-site'})
        self.assertEqual(r.status_code, 403)

    def test_text_plain_415(self):
        r = self.client.post('/api/nonexistent', content='x',
                             headers={'Content-Type': 'text/plain'})
        self.assertEqual(r.status_code, 415)

    def test_json_passes_guard(self):
        r = self.client.post('/api/nonexistent', json={})
        self.assertNotIn(r.status_code, (403, 415))    # 404 — гард пройден

    def test_shutdown_exempt_from_content_type(self):
        # boot.py зовёт пустым POST без Content-Type — гард его пропускает.
        # ВАЖНО: настоящий shutdown ставит threading.Timer(os._exit) — гасим
        # Timer, иначе тест убьёт весь unittest-процесс.
        import threading

        class _NoTimer:
            def __init__(self, *a, **k):
                pass

            def start(self):
                pass

        with unittest.mock.patch.object(threading, 'Timer', _NoTimer):
            r = self.client.post('/api/shutdown')
        self.assertEqual(r.status_code, 200)


if __name__ == '__main__':
    unittest.main()
