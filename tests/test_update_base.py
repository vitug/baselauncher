# -*- coding: utf-8 -*-
"""update_base + фиксы тикета #2: креды run_batch, версия COM-коннектора.

Запуск: env/Scripts/python -m unittest tests.test_update_base -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import com                                        # noqa: E402
from core import model                                      # noqa: E402


ERR_ACTIVE_SESS = ('Произошла ошибочная ситуация: активные сеансы используют другую '
                   'версию платформы. Используйте 8.3.27.1688')


def _txt(res: dict) -> str:
    return res['content'][0]['text']


class RegexTests(unittest.TestCase):
    def test_active_sessions_version(self):
        m = com._ACTIVE_SESS_RE.search(ERR_ACTIVE_SESS)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), '8.3.27.1688')

    def test_active_sessions_with_word(self):
        m = com._ACTIVE_SESS_RE.search('...используйте версию 8.5.1.1150 для работы')
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), '8.5.1.1150')

    def test_no_match(self):
        self.assertIsNone(com._ACTIVE_SESS_RE.search('Пользователь ИБ не идентифицирован'))


class FindByVersionTests(unittest.TestCase):
    CANDS = [('8.3.25.1305', r'C:\p\8.3.25.1305\bin\1cv8.exe'),
             ('8.3.27.1688', r'C:\p\8.3.27.1688\bin\1cv8.exe')]

    def test_exact(self):
        with mock.patch.object(com, '_available_connectors', return_value=self.CANDS):
            self.assertEqual(com._find_platform_by_version('8.3.27.1688'),
                             r'C:\p\8.3.27.1688\bin\1cv8.exe')
            self.assertEqual(com.pick_connector_exe(
                r'C:\p\8.3.25.1305\bin\1cv8s.exe', '8.3.27.1688',
                roots=['C:/nonexistent-root']),
                r'C:\p\8.3.27.1688\bin\1cv8.exe')

    def test_missing_version(self):
        with mock.patch.object(com, '_available_connectors', return_value=[]):
            self.assertEqual(com._find_platform_by_version('8.3.27.1688'), '')
            self.assertEqual(com._find_platform_by_version(''), '')


class ModelTests(unittest.TestCase):
    def test_baseentry_version(self):
        b = model.BaseEntry(guid='g', name='n', folder='/', connect='File="D:/x";',
                            path='', server='', ref='', ws='', app='Auto', order='')
        d = b.as_dict()
        self.assertIn('version', d)
        self.assertEqual(d['version'], '')


class UpdateBaseValidation(unittest.TestCase):
    """t_update_base: проверки входа без запуска чего-либо тяжёлого."""

    def _call(self, a):
        from app import mcp
        fake = {'name': 'Тест', 'guid': 'g-1', 'connect': 'File="D:/nope";',
                'path': '', 'exe': '', 'version': '', 'our': {}, 'storage': {},
                'running_pids': {}}
        with mock.patch.object(mcp, '_state', return_value={'bases': [fake]}):
            return mcp.t_update_base(a)

    def test_no_cf(self):
        self.assertIn('cf', _txt(self._call({'base': 'Тест'})))

    def test_bad_file(self):
        self.assertIn('файла нет', _txt(self._call({'base': 'Тест', 'cf': 'D:/no/such/file.cf'})))

    def test_bad_suffix(self):
        from app import mcp
        p = Path(mcp.__file__)                     # существующий не-.cf файл (.py)
        self.assertIn('cf', _txt(self._call({'base': 'Тест', 'cf': str(p)})))


if __name__ == '__main__':
    unittest.main()
