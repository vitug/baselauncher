# -*- coding: utf-8 -*-
"""Проверка, что все фичи BaseLauncher доступны агентам (тикет-задача 20.12).

Запускается автоматически pre-commit'ом при каждом коммите:
  1) каждая CLI-команда репозитория проброшена в обёртку C:/agent_tools/bl.py
     (обёртка проксирует argv целиком — проверяем, что нет белого списка);
  2) каждая новая MCP-фича имеет CLI-команду (кроме фоновых/служебных);
  3) README обёртки упоминает каждую команду (документация не отстаёт).

Exit 1 = что-то не поддержано: чинить ДО коммита.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

AGENT_TOOLS = Path(r'C:/agent_tools')

# MCP-инструменты, осознанно не имеющие CLI-обёртки (фоновые/сервисные)
MCP_NO_CLI = {'job_status', 'job_list', 'launch_params', 'activate_session',
              'base_cache', 'open_web', 'support_config', 'lock_library',
              'maintenance', 'close_sessions', 'detect_platform', 'cominfo'}


def cli_commands() -> set:
    import cli
    sub = cli.build_parser()._subparsers._group_actions[0]
    return {a for a in sub.choices if not a.startswith('_')}


def main() -> int:
    errs = []

    cmds = cli_commands()

    # 1) bl.py проксирует всё argv (белого списка команд быть не должно)
    bl = AGENT_TOOLS / 'bl.py'
    if not bl.is_file():
        errs.append('нет обёртки %s' % bl)
    else:
        src = bl.read_text(encoding='utf-8')
        if 'sys.argv[1:]' not in src:
            errs.append('bl.py перестал проксировать sys.argv — новые команды не доступны')
        if re.search(r"choices\s*=\s*\[", src):
            errs.append('в bl.py появился белый список команд — убери, он ломает новые фичи')

    # 2) каждая MCP-фича поддержана CLI (все фичи поддерживаются)
    try:
        import app.mcp as m
        mcp_tools = set(m.TOOL_MAP)
    except Exception as e:                                  # noqa: BLE001
        mcp_tools, errs = set(), errs + ['app.mcp не импортировался: %s' % e]
    missing_cli = {t for t in mcp_tools - MCP_NO_CLI
                   if t.replace('_', '-') not in cmds}
    if missing_cli:
        errs.append('MCP-инструменты без CLI-команды: %s (add_parser в cli.py!)'
                    % ', '.join(sorted(missing_cli)))

    # 3) README обёртки упоминает каждую команду
    readme = AGENT_TOOLS / 'README.md'
    if readme.is_file():
        txt = readme.read_text(encoding='utf-8')
        not_doc = sorted(c for c in cmds if c not in txt)
        if not_doc:
            errs.append('в C:/agent_tools/README.md не описаны команды: %s'
                        % ', '.join(not_doc))
    else:
        errs.append('нет %s' % readme)

    if errs:
        print('check_agent_tools: НЕ ПРОШЁЛ')
        for e in errs:
            print('  -', e)
        return 1
    print('check_agent_tools: ок — %d CLI-команд, %d MCP-инструментов, bl.py проксирует всё'
          % (len(cmds), len(mcp_tools)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
