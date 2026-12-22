#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""bl — консольная утилита BaseLauncher для агентов (тикет #24; в поставке с v0.40).

Обёртка: запускает CLI BaseLauncher (cli.py) питоном его venv
(env/Scripts/python.exe) с чистым окружением (PYTHONPATH/PYTHONHOME/
VIRTUAL_ENV вычищаются — иначе venv-питон подхватывает чужие fastapi/pydantic
и падает).

Каталог BaseLauncher ищется так:
  1) переменная окружения BASELAUNCHER_REPO (полный путь к репозиторию/распакованной поставке);
  2) каталог, в котором лежит сам bl.py (распаковали поставку рядом с кодом);
  3) D:/git_repos/baselauncher (машина разработчика).

Запуск откуда угодно и из любого питона (даже системного без пакетов):
    python bl.py launcher-status
    python bl.py list-bases --query "ДО7"
    python bl.py get-base --base <guid> --json
    python bl.py run-batch --base <guid> --key "/DumpCfg..." --user X
    python bl.py ibcmd-ext --base <...> --op set --name Расш --safe-mode no
Полный список команд и флагов — docs/cli.md и README-agent.md рядом.
"""
import os
import subprocess
import sys


def find_repo() -> str:
    cand = os.environ.get('BASELAUNCHER_REPO', '')
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (cand, here, os.path.join(here, '..'), r'D:\git_repos\baselauncher'):
        if d and os.path.isfile(os.path.join(d, 'cli.py')):
            return os.path.abspath(d)
    return ''


def main() -> int:
    repo = find_repo()
    py = os.path.join(repo, 'env', 'Scripts', 'python.exe') if repo else ''
    cli = os.path.join(repo, 'cli.py') if repo else ''
    if not os.path.isfile(py):          # venv нет — попробуем текущий питон
        py = sys.executable
    if not os.path.isfile(cli):
        sys.stderr.write('bl: не найден BaseLauncher CLI (%s); задай BASELAUNCHER_REPO\n'
                         % (cli or '?'))
        return 2
    env = dict(os.environ)
    for k in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV', 'SSLKEYLOGFILE'):
        env.pop(k, None)
    env.setdefault('BASELAUNCHER_REPO', repo)
    # NB: CREATE_NO_WINDOW НЕ ставить — он глотает stdout ребёнка (проверено):
    # агентам нужен вывод в пайп, консоль от python-обёртки и так не мелькает
    p = subprocess.run([py, cli] + sys.argv[1:], env=env)
    return p.returncode


if __name__ == '__main__':
    sys.exit(main())
