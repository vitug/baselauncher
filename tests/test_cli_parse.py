# -*- coding: utf-8 -*-
"""Юнит-тесты CLI `bl` (тикет #24): разбор аргументов — без портов и 1С.

Запуск: env/Scripts/python -m unittest discover -s tests
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cli  # noqa: E402


def parse(argv):
    return cli.build_parser().parse_args(argv)


class TestParse(unittest.TestCase):
    def test_list_bases_filters(self):
        ns = parse(['list-bases', '--query', 'ДО7', '--folder', '/work', '--json'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'list_bases')
        self.assertEqual(args['query'], 'ДО7')
        self.assertEqual(args['folder'], '/work')
        self.assertTrue(ns.json)

    def test_list_bases_no_filters_no_junk(self):
        ns = parse(['list-bases'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'list_bases')
        self.assertNotIn('query', args)
        self.assertNotIn('running_only', args)     # False store_true не передаётся
        self.assertNotIn('limit', args)

    def test_get_base(self):
        ns = parse(['get-base', '--base', 'abc-123', '--json'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'get_base')
        self.assertEqual(args['base'], 'abc-123')

    def test_run_batch_keys_and_defaults_wait(self):
        ns = parse(['run-batch', '--base', 'g1',
                    '--key', '/DumpCfgD:\\t\\b.cf', '--key', '/CheckConfig',
                    '--user', 'X', '--timeout', '300'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'run_batch')
        self.assertEqual(args['extra_keys'], ['/DumpCfgD:\\t\\b.cf', '/CheckConfig'])
        self.assertEqual(args['user'], 'X')
        self.assertEqual(args['timeout'], 300.0)
        self.assertFalse(ns.async_)                # --wait по умолчанию
        self.assertNotIn('allow_running', args)

    def test_run_batch_async(self):
        ns = parse(['run-batch', '--base', 'g1', '--key', '/CheckConfig', '--async'])
        self.assertTrue(ns.async_)

    def test_run_batch_no_backup_passed_false(self):
        ns = parse(['run-batch', '--base', 'g1', '--key', '/UpdateDBCfg', '--no-backup'])
        _, args = cli.tool_name_and_args(ns)
        self.assertIs(args['backup'], False)       # --no-backup важен (дефолт true)

    def test_run_batch_files_objects(self):
        ns = parse(['run-batch', '--base', 'g1', '--key', '/LoadConfigFromFilesD:\\x',
                    '--file', 'CommonModules/X/Ext/Module.bsl',
                    '--object', 'Catalog.ВидыДокументов', '--skip-checkers'])
        _, args = cli.tool_name_and_args(ns)
        self.assertEqual(args['files'], ['CommonModules/X/Ext/Module.bsl'])
        self.assertEqual(args['objects'], ['Catalog.ВидыДокументов'])
        self.assertTrue(args['skip_checkers'])

    def test_launch_base(self):
        ns = parse(['launch-base', '--base', 'БЭД dev', '--mode', 'designer',
                    '--restart', '--key', '/Debug'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'launch_base')
        self.assertEqual(args['mode'], 'designer')
        self.assertTrue(args['restart'])
        self.assertEqual(args['extra_keys'], ['/Debug'])
        self.assertNotIn('force', args)

    def test_add_base_file_and_server(self):
        _, args = cli.tool_name_and_args(parse(
            ['add-base', '--name', 'тест', '--path', 'D:\\bases\\тест']))
        self.assertEqual(args['connect'] if 'connect' in args else None, None)
        self.assertEqual(args['name'], 'тест')
        self.assertEqual(args['path'], 'D:\\bases\\тест')
        _, args = cli.tool_name_and_args(parse(
            ['add-base', '--name', 's', '--server', 'srv', '--ref', 'db']))
        self.assertEqual(args['server'], 'srv')
        self.assertEqual(args['ref'], 'db')

    def test_update_base_flags(self):
        ns = parse(['update-base', '--base', 'g', '--cf', 'D:\\u\\1cv8.cf',
                    '--dynamic', '--no-backup', '--no-check', '--allow-running'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'update_base')
        self.assertEqual(args['cf'], 'D:\\u\\1cv8.cf')
        self.assertTrue(args['dynamic'])
        self.assertIs(args['backup'], False)
        self.assertIs(args['check'], False)
        self.assertTrue(args['allow_running'])

    def test_job_status_positional(self):
        ns = parse(['job-status', 'cli-20261212_101000_ab12'])
        name, args = cli.tool_name_and_args(ns)
        self.assertEqual(name, 'job_status')
        self.assertEqual(args['job_id'], 'cli-20261212_101000_ab12')

    def test_dashes_to_tool_names(self):
        cases = {'launcher-status': 'launcher_status', 'list-sessions': 'list_sessions',
                 'activate-session': 'activate_session', 'list-platforms': 'list_platforms',
                 'list-storages': 'list_storages', 'recent-launches': 'recent_launches',
                 'dump-changes': 'dump_changes', 'git-baseline': 'git_baseline',
                 'delete-base': 'delete_base', 'add-folder': 'add_folder'}
        for c, tool in cases.items():
            extra = (['--base', 'x'] if c in ('activate-session', 'dump-changes',
                                              'git-baseline', 'delete-base')
                     else ['--name', 'x'] if c == 'add-folder' else [])
            name, _ = cli.tool_name_and_args(parse([c] + extra))
            self.assertEqual(name, tool)

    def test_missing_base_required(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(['get-base'])

    def test_no_command_no_cmd(self):
        ns = cli.build_parser().parse_args([])
        self.assertIsNone(ns.cmd)                  # main() печатает help и выходит 2


class TestUnwrap(unittest.TestCase):
    def test_unwrap_text_json(self):
        obj, err = cli._unwrap({'content': [{'type': 'text', 'text': '{"ok": true}'}]})
        self.assertEqual(obj, {'ok': True})
        self.assertFalse(err)

    def test_unwrap_error(self):
        obj, err = cli._unwrap({'content': [{'type': 'text', 'text': 'база не найдена'}],
                                'isError': True})
        self.assertEqual(obj, 'база не найдена')
        self.assertTrue(err)


class TestRunBatchRetries(unittest.TestCase):
    """Тикет #26: --retries N, по умолчанию 0 — одна попытка, ошибка наверх."""

    def test_retries_default_zero(self):
        ns = parse(['run-batch', '--base', 'x', '--key', '/UpdateDBCfg'])
        self.assertEqual(ns.retries, 0)

    def test_retries_flag(self):
        ns = parse(['run-batch', '--base', 'x', '--key', '/UpdateDBCfg', '--retries', '3'])
        self.assertEqual(ns.retries, 3)

    def test_retries_not_passed_to_tool(self):
        name, args = cli.tool_name_and_args(
            parse(['run-batch', '--base', 'x', '--key', '/UpdateDBCfg', '--retries', '2']))
        self.assertEqual(name, 'run_batch')
        self.assertNotIn('retries', args)         # флаг чисто клиентский

    def test_retries_loop_breaks_on_success(self):
        """Успех с --retries>0 — повторов нет (один вызов _run_wait_live)."""
        import unittest.mock as mock
        ok = {'content': [{'type': 'text', 'text': '{"ok": true, "exit": 0}'}]}
        with mock.patch.object(cli, '_run_wait_live', return_value=ok) as rw:
            rc = cli.main(['run-batch', '--base', 'x', '--key', '/UpdateDBCfg',
                           '--retries', '3'])
        self.assertEqual(rc, 0)
        self.assertEqual(rw.call_count, 1)

    def test_retries_loop_repeats_on_error(self):
        """Ошибка с --retries 2 — ровно 3 попытки, потом exit 1."""
        import unittest.mock as mock
        err = {'content': [{'type': 'text', 'text': '{"ok": false, "exit": 1}'}]}
        with mock.patch.object(cli, '_run_wait_live', return_value=err) as rw:
            rc = cli.main(['run-batch', '--base', 'x', '--key', '/UpdateDBCfg',
                           '--retries', '2'])
        self.assertEqual(rc, 1)
        self.assertEqual(rw.call_count, 3)

    def test_no_retry_by_default(self):
        """Без флага ошибка — ровно 1 попытка (нет молчаливого retry-цикла #26)."""
        import unittest.mock as mock
        err = {'content': [{'type': 'text', 'text': '{"ok": false, "exit": 1}'}]}
        with mock.patch.object(cli, '_run_wait_live', return_value=err) as rw:
            rc = cli.main(['run-batch', '--base', 'x', '--key', '/UpdateDBCfg'])
        self.assertEqual(rc, 1)
        self.assertEqual(rw.call_count, 1)


if __name__ == '__main__':
    unittest.main()
