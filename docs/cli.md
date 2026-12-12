# CLI-утилита `bl` (тикет #24)

`cli.py` + вход `bl.cmd` в корне репо — консольная обёртка над инструментами
MCP-сервера (`app/mcp.py`: функции `t_*` + `core/*`). Логика не дублируется:
CLI вызывает `mcp.call_tool` / `mcp._job_submit` / `mcp._job_run` и рендерит
результат. Прод-сервер (порт 8797) для работы CLI не нужен — CLI ходит в те же
`ibases.v8i`, `data/config.json` и процессы, что и сервер.

## Запуск

```bash
cmd /c bl.cmd list-bases                         # cmd / проводник
./bl.cmd list-bases                              # git-bash
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV ./env/Scripts/python.exe cli.py list-bases
```

`bl.cmd` чистит `PYTHONPATH/PYTHONHOME/VIRTUAL_ENV` и запускает
`env/Scripts/python.exe cli.py` — venv-независимо, из любого cwd.

## Команды

| CLI | MCP-инструмент | ключевое |
|---|---|---|
| `launcher-status` | `launcher_status` | конфиг, счётчики, сеансы |
| `list-bases` | `list_bases` | `--query --folder --family --running-only --limit` |
| `get-base` | `get_base` | `--base <guid\|имя\|часть>` |
| `launch-base` | `launch_base` | `--mode --force --restart --platform --key … --user --pwd` |
| `run-processing` | `run_processing` | `--processing x.epf [--params "..."]` |
| `run-batch` | `run_batch` | `--key` (повторяемый), `--object`, `--file`, `--root`, `--out`, `--timeout`, `--async/--wait` |
| `update-base` | `update_base` | `--cf 1cv8.cf [--dynamic] [--no-backup]` |
| `dump-changes` | `dump_changes` | `--root --limit --diff-file` |
| `git-baseline` | `git_baseline` | ветка xml-state, коммит baseline |
| `list-sessions` | `list_sessions` | сеансы 1С |
| `activate-session` | `activate_session` | `--base`/`--pid [--mode]` |
| `list-platforms` | `list_platforms` | установленные платформы |
| `list-storages` | `list_storages` | базы с хранилищем конфигурации |
| `recent-launches` | `recent_launches` | история запусков |
| `add-base` / `add-folder` / `delete-base` | `add_base`/`add_folder`/`delete_base` | дерево ibases.v8i |
| `job-status <id>` / `job-list` | `job_status`/`job_list` | фоновые задачи |

Глобальные флаги: `--json` (машинный вывод), `--verbose` (шаги в stderr).

## run-batch: --wait и --async

- По умолчанию `--wait`: задача выполняется через серверный механизм фоновых
  задач (`_job_submit`), CLI печатает живой хвост `/Out` и в конце — полный
  результат: `cmd` (пароли замаскированы), `exit`, `seconds`, полный `/Out`-лог
  (не хвост — перечитывается с диска через `mcp._slice_log`), `backup_dir`.
- `--async`: CLI пишет файл задачи в общий с сервером `data/jobs/<id>.json`
  и запускает detached-потомок `cli.py _job-exec <id>` (тот же `_job_run`).
  `bl job-status <id>` читает задачу с диска — работает и для CLI-задач, и для
  серверных (форматы совпадают).

## Журнал команд

Каждый вызов дописывает JSONL-строку в `data/cli/cli.log`:
`ts`, `argv` (значения `--pwd` и ключей 1С замаскированы), `cmd`
(маскированная команда инструмента), `ok`, `exit`, `seconds`, `base`.
Пароли наружу не отдаются — маскировка `core/secretmask.mask_secrets`.

## Тесты

`tests/test_cli_parse.py` (разбор аргументов), `tests/test_cli_log.py`
(журнал + маскирование). Прогон:
`env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV ./env/Scripts/python.exe -m unittest discover -s tests`.
