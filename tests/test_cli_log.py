# -*- coding: utf-8 -*-
"""Юнит-тесты CLI `bl` (тикет #24): журнал команд и маскирование — без портов и 1С."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cli  # noqa: E402


class TestMaskArgv(unittest.TestCase):
    def test_pwd_value_masked(self):
        out = cli._mask_argv(['run-batch', '--base', 'g1', '--pwd', 'Secret123'])
        self.assertNotIn('Secret123', out)
        self.assertIn(cli.MASKED, out)

    def test_pwd_inline_masked(self):
        out = cli._mask_argv(['x', '--pwd=Secret123'])
        self.assertNotIn('Secret123', out)

    def test_1c_pswd_key_masked(self):
        out = cli._mask_argv(['x', '/Pswd', 'Secret'])
        self.assertNotIn('Secret', out)

    def test_conn_pwd_masked(self):
        out = cli._mask_argv(['x', 'Srvr="s";Ref="r";Pwd="Secret";'])
        self.assertNotIn('Secret', out)

    def test_normal_argv_intact(self):
        out = cli._mask_argv(['list-bases', '--query', 'ДО7'])
        self.assertIn('ДО7', out)


class TestCliLog(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='bl_cli_tests_'))
        self.log = self.tmp / 'cli' / 'cli.log'

    def test_log_entry_fields(self):
        e = cli._log_entry(['bl', 'run-batch', '--base', 'g1', '--pwd', 'Sec'],
                           1700000000.0, True,
                           {'ok': True, 'exit': 0, 'seconds': 3, 'base': 'тест',
                            'cmd': '1cv8.exe /P "***"'}, 3250.0)
        for key in ('ts', 'argv', 'cmd', 'ok', 'exit', 'seconds', 'base'):
            self.assertIn(key, e)
        self.assertTrue(e['ok'])
        self.assertEqual(e['exit'], 0)
        self.assertIn('***', e['argv'])
        self.assertNotIn('Sec', e['argv'])          # пароль из argv не утёк
        self.assertNotIn('Sec', e['cmd'])

    def test_cli_log_writes_jsonl(self):
        e = cli._log_entry(['bl', 'list-bases'], 1.0, True, {'count': 5}, 42.0)
        p = cli.cli_log(e, path=self.log)
        self.assertTrue(p.is_file())
        lines = p.read_text(encoding='utf-8').strip().splitlines()
        self.assertEqual(len(lines), 1)
        back = json.loads(lines[0])
        self.assertEqual(back['argv'], 'bl list-bases')
        cli.cli_log(e, path=self.log)
        self.assertEqual(len(p.read_text(encoding='utf-8').strip().splitlines()), 2)

    def test_cli_log_bad_path_silent(self):
        # журнал не критичен для команды: недоступный путь не бросает
        cli.cli_log({'ts': 'x'}, path=Path('Z:/no/such/dir') / 'cli.log')


if __name__ == '__main__':
    unittest.main()
