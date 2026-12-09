# -*- coding: utf-8 -*-
"""Тикет #16: маскировка секретов в runtime (core.secretmask)."""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.secretmask import mask_secrets


def test_1c_launch_keys():
    cmd = '"C:\\\\1cv8.exe" ENTERPRISE /N "Админ" /P "секрет" /IBConnectionString "File=\\"C:\\\\b\\";"'
    out = mask_secrets(cmd)
    assert '/P "***"' in out
    assert 'секрет' not in out
    assert '/N "Админ"' in out          # пользователь не маскируется


def test_config_repository_password():
    out = mask_secrets('/ConfigurationRepositoryF "D:\\\\repo" /ConfigurationRepositoryP "psw"')
    assert 'psw' not in out
    assert '/ConfigurationRepositoryP "***"' in out


def test_pswd_variants():
    for key in ('/Pswd', '/CfgPswd'):
        out = mask_secrets(f'{key} "abc"')
        assert 'abc' not in out and '"***"' in out, key


def test_no_space_quoted():
    # 1С допускает /P"пароль" без пробела — lookahead по кавычке
    out = mask_secrets('/P"abc"')
    assert 'abc' not in out


def test_ibcmd_inline_password():
    out = mask_secrets('ibcmd infobase config export out --user=adm --password=SECRET')
    assert 'SECRET' not in out
    assert '--password=***' in out
    assert '--user=adm' in out


def test_connection_string_pwd():
    out = mask_secrets('Srvr="srv";Ref="db";Usr="adm";Pwd="tpwd";')
    assert 'tpwd' not in out
    assert 'Pwd=***' in out
    out2 = mask_secrets('Pwd=plain;')
    assert out2 == 'Pwd=***;'


def test_lookalike_keys_not_masked():
    # /P не должен съесть ключи с тем же префиксом
    out = mask_secrets('/ParametersProfile x /Out"log.txt"')
    assert out == '/ParametersProfile x /Out"log.txt"'
    # пустой ввод
    assert mask_secrets('') == ''
    assert mask_secrets('обычный текст без ключей') == 'обычный текст без ключей'


def test_launcher_log_launch_masks(tmp_path, monkeypatch):
    # log_launch пишет в launches.log — пароль не должен попасть в файл
    import core.launcher as L
    from core import paths
    monkeypatch.setattr(paths, 'DATA_DIR', Path(tmp_path))
    monkeypatch.setattr(L, 'LOG', Path(tmp_path) / 'launches.log')
    L.log_launch('база', 'enterprise', 123,
                 '"1cv8.exe" ENTERPRISE /N "u" /P "secret123"', guid='g1')
    text = (Path(tmp_path) / 'launches.log').read_text(encoding='utf-8')
    assert 'secret123' not in text
    rec = json.loads(text.splitlines()[-1])
    assert rec['cmd'].endswith('/P "***"')


def test_mcp_mask_delegates():
    from app import mcp
    out = mcp._mask('/P "x9" --password=z9 Pwd=q9;')
    assert 'x9' not in out and 'z9' not in out and 'q9' not in out
