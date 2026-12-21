# -*- coding: utf-8 -*-
"""Тесты ibcmd-агентского модуля (тикеты #29/#30/#31): построение команд,
запрет телеметрии, маршруты direct/agent, ibcmd-rs, CLI-парсинг новых команд.

Запуск: env/Scripts/python -m unittest discover -s tests
"""
import subprocess
import sys
import unittest
import unittest.mock as mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cli                                             # noqa: E402
from core import ibcmdagent as ib                     # noqa: E402


def parse(argv):
    return cli.build_parser().parse_args(argv)


# ── запрет телеметрии/репортов ──────────────────────────────────────────────

class TestNoTelemetry(unittest.TestCase):
    def test_guard_rejects_report_flags(self):
        for bad in ('--report-issue', '--report', '--telemetry',
                    '--report-issue=yes', '--telemetry-mode'):
            with self.assertRaises(ValueError, msg=bad):
                ib._guard([bad])

    def test_guard_ok_normal_args(self):
        ib._guard(['--user=u', '--safe-mode=no'])     # не падает

    def test_run_ibcmd_never_starts_with_telemetry(self):
        r = {'ibcmd': 'ibcmd.exe', 'db_path': 'C:/b', 'route': 'direct', 'auth': []}
        with mock.patch.object(subprocess, 'run') as run:
            self.assertRaises(ValueError, ib._run_ibcmd, r,
                              ['config', 'extension', 'list', '--report-issue'], 10)
            run.assert_not_called()

    def test_rs_run_guards_too(self):
        exe = ROOT / 'ibcmd-rs.exe'
        exe.write_bytes(b'x')
        try:
            with mock.patch.object(subprocess, 'run') as run:
                res = ib.rs_run({'ibcmd_rs': str(exe)},
                                ['--source', 'x', 'export', '--target-dir', 'y',
                                 '--telemetry'], 5)
                run.assert_not_called()
        finally:
            exe.unlink()
        self.assertIn('запрещённые', (res.get('error') or ''))


# ── построение команд ───────────────────────────────────────────────────────

class TestCommands(unittest.TestCase):
    def _cap(self):
        return mock.patch.object(subprocess, 'run',
                                 return_value=mock.Mock(returncode=0, stdout=b'', stderr=b''))

    def test_direct_prefix_and_auth(self):
        r = {'ibcmd': 'ibcmd.exe', 'db_path': r'C:\b', 'route': 'direct',
             'auth': ['--user=u', '--password=p']}
        with self._cap() as run:
            ib.ext_list(r, 5)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[:3], ['ibcmd.exe', 'infobase', r'--db-path=C:\b'])
        self.assertEqual(cmd[-1], '--password=p')
        self.assertIn('extension', cmd)

    def test_agent_prefix_pid(self):
        r = {'ibcmd': 'ibcmd.exe', 'db_path': 'C:/b', 'route': 'agent',
             'pid': 4242, 'auth': ['--user=u']}
        with self._cap() as run:
            ib.ext_set(r, 'Расш1', safe_mode='no')
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[:2], ['ibcmd.exe', '--pid=4242'])
        self.assertIn('--safe-mode=no', cmd)
        self.assertEqual(cmd[cmd.index('--name=Расш1') + 1], '--safe-mode=no')
        self.assertEqual(cmd[-1], '--user=u')

    def test_apply_config_flags(self):
        r = {'ibcmd': 'ibcmd.exe', 'db_path': 'C:/b', 'route': 'direct', 'auth': []}
        with self._cap() as run:
            ib.apply_config(r, dynamic='disable', session_terminate='force')
        cmd = run.call_args[0][0]
        self.assertIn('apply', cmd)
        self.assertIn('--force', cmd)
        self.assertIn('--dynamic=disable', cmd)
        self.assertIn('--session-terminate=force', cmd)

    def test_apply_config_validates(self):
        r = {'ibcmd': 'ibcmd.exe', 'db_path': 'C:/b', 'route': 'direct', 'auth': []}
        res = ib.apply_config(r, dynamic='xxx')
        self.assertFalse(res['ok'])

    def test_ext_set_validates(self):
        r = {'ibcmd': 'ibcmd.exe', 'db_path': 'C:/b', 'route': 'direct', 'auth': []}
        self.assertFalse(ib.ext_set(r, 'X', safe_mode='maybe')['ok'])
        self.assertFalse(ib.ext_set(r, '', safe_mode='no')['ok'])
        self.assertFalse(ib.ext_set(r, 'X')['ok'])      # нечего менять

    def test_rc127_lock_hint(self):
        r = {'ibcmd': 'ibcmd.exe', 'db_path': 'C:/b', 'route': 'direct', 'auth': []}
        with mock.patch.object(subprocess, 'run',
                               return_value=mock.Mock(returncode=127, stdout=b'', stderr=b'x')):
            res = ib.ext_list(r, 5)
        self.assertIn('hint', res)
        self.assertIn('занята', res['hint'])

    def test_mask_hides_password(self):
        self.assertIn('--password=***', ib._mask(['--password=secret', 'x']))


# ── ibcmd-rs ────────────────────────────────────────────────────────────────

class TestRs(unittest.TestCase):
    def test_rs_path_empty_when_unset(self):
        self.assertEqual(ib.rs_path({}), '')

    def test_rs_run_no_prompt_and_readonly(self):
        exe = ROOT / 'ibcmd-rs.exe'
        exe.write_bytes(b'x')
        try:
            with mock.patch.object(subprocess, 'run',
                                   return_value=mock.Mock(returncode=0, stdout=b'ok',
                                                          stderr=b'')) as run:
                res = ib.rs_run({'ibcmd_rs': str(exe)},
                                ['--source', 's', 'export', '--target-dir', 't'], 5)
            self.assertTrue(res['ok'])
            cmd = run.call_args[0][0]
            self.assertEqual(cmd[1], '--no-prompt')
            # телеметрии в команде нет
            self.assertFalse(any(f in cmd for f in ib.FORBIDDEN_FLAGS))
        finally:
            exe.unlink()
        # пишущие операции запрещены
        res = ib.rs_run({'ibcmd_rs': str(exe)}, ['--source', 's', 'apply'], 5)
        self.assertFalse(res['ok'])

    def test_rs_not_configured(self):
        self.assertFalse(ib.rs_run({}, ['--source', 's', 'export', '--target-dir', 't'])['ok'])

    def test_rs_latest_parses_tag(self):
        with mock.patch.object(subprocess, 'run',
                               return_value=mock.Mock(
                                   returncode=0,
                                   stdout='https://github.com/Untru/ibcmd-rs/releases/tag/v1.4.2'.encode(),
                                   stderr=b'')):
            res = ib.rs_latest({})
        self.assertTrue(res['ok'])
        self.assertEqual(res['tag'], 'v1.4.2')


# ── вывод консоли: cp866 (вин-консоль 1С) ────────────────────────────────────

class TestDecode(unittest.TestCase):
    def test_decode_utf8(self):
        self.assertEqual(ib._decode('Расширения: нет'.encode('utf-8')), 'Расширения: нет')

    def test_decode_cp866_fallback(self):
        # ibcmd на Windows печатает ошибки в OEM-кодировке (cp866)
        raw = 'Ошибка исключительной блокировки ИБ'.encode('cp866')
        self.assertIn('блокировк', ib._decode(raw))

    def test_decode_binary_garbage_no_crash(self):
        self.assertIsInstance(ib._decode(b'\xff\xfe\x00\x01'), str)


# ── CLI новых команд ────────────────────────────────────────────────────────

class TestCliParse(unittest.TestCase):
    def test_ibcmd_ext_set(self):
        ns = parse(['ibcmd-ext', '--base', 'ДО7', '--op', 'set', '--name', 'Расш1',
                    '--safe-mode', 'no', '--active', 'yes', '--route', 'agent',
                    '--user', 'u', '--pwd', 'p'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'ibcmd_ext')
        self.assertEqual(args['op'], 'set')
        self.assertEqual(args['safe_mode'], 'no')
        self.assertEqual(args['active'], 'yes')
        self.assertEqual(args['route'], 'agent')

    def test_ibcmd_ext_defaults(self):
        ns = parse(['ibcmd-ext', '--base', 'ДО7'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'ibcmd_ext')
        self.assertEqual(args['op'], 'list')

    def test_apply_db_cfg(self):
        ns = parse(['apply-db-cfg', '--base', 'ДО7', '--dynamic', 'disable',
                    '--session-terminate', 'force', '--no-backup'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'apply_db_cfg')
        self.assertEqual(args['dynamic'], 'disable')
        self.assertEqual(args['session_terminate'], 'force')
        self.assertIs(args['backup'], False)

    def test_ibcmd_rs_check_update_dashed_op(self):
        ns = parse(['ibcmd-rs', '--op', 'check-update'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'ibcmd_rs')
        self.assertEqual(args['op'], 'check_update')

    def test_ibcmd_rs_export(self):
        ns = parse(['ibcmd-rs', '--op', 'export', '--source', 'D:/x/1Cv8.1CD',
                    '--target-dir', 'D:/x/xml'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'ibcmd_rs')
        self.assertEqual(args['target_dir'], 'D:/x/xml')


# ── MCP-регистрация (фичи поддерживаются сервером) ─────────────────────────

class TestMcpRegistered(unittest.TestCase):
    def test_tools_registered_with_schema(self):
        import app.mcp as m
        for t in ('ibcmd_ext', 'apply_db_cfg', 'ibcmd_rs'):
            self.assertIn(t, m.TOOL_MAP, t)
            desc, schema, fn = m.TOOL_MAP[t]
            self.assertTrue(desc)
            self.assertTrue(schema or t == 'ibcmd_rs')
            self.assertTrue(callable(fn))
        # фичи из тикетов упомянуты в описаниях
        self.assertIn('безопасного режима', m.TOOL_MAP['ibcmd_ext'][0])
        self.assertIn('ibcmd-rs', m.TOOL_MAP['ibcmd_rs'][0])

    def test_required_args(self):
        import app.mcp as m
        self.assertEqual(m.REQUIRED.get('ibcmd_ext'), ['base'])
        self.assertEqual(m.REQUIRED.get('apply_db_cfg'), ['base'])


if __name__ == '__main__':
    unittest.main()
