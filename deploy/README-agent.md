# bl — утилита BaseLauncher для агентов

`bl.exe` (самостоятельный бинарник) / `bl.py` — единственный вход для ИИ-агентов
(и человека) к операциям BaseLauncher из консоли: те же команды, что у
MCP-сервера (`POST http://127.0.0.1:8797/mcp`), без MCP-клиента.

## Два варианта запуска

- **`bl.exe`** — один файл, Python не нужен (собран из `cli.py`, PyInstaller
  onefile). Данные (`config.json`, логи) ищутся рядом с exe: `data/`, иначе
  уровень выше (`dist_exe/bl.exe` → `<репо>/data`), либо по `BL_DATA=<каталог>`.
  Положить в любой каталог из PATH — и «из агента» работает сразу.
- **`bl.py`** — обёртка для установки из исходников: запускает `cli.py`
  питоном venv поставки. Нужен только если exe недоступен.

## Установка

1. Распакуйте поставку Baselauncher и выполните её `install.cmd` (создаст venv `env/`).
2. Положите `bl.exe` в любой каталог из PATH (или используйте по полному пути).
3. Если база кода лежит отдельно от `data/` — задайте `BL_DATA=<каталог данных>`
   (для `bl.py` также `BASELAUNCHER_REPO=<каталог поставки>`).

## Команды (36)

- `launcher-status` — версия, число баз/папок/платформ/сеансов
- `list-bases --query <подстрока> [--folder <п> --family 8.3|8.5 --running-only]`
- `get-base --base <guid|имя> [--json]` — путь, платформа, хранилище, флаги паролей
- `launch-base --base <...> [--mode enterprise|designer] [--force]`
- `run-processing --base <...> --processing X.epf [--params "/C ..."]`
- `run-batch --base <...> --key "/DumpCfg..." [--key ...] [--user ИБ] [--pwd ...]`
  ` [--object Catalog.X] [--file путь] [--out путь] [--timeout N] [--async|--wait]`
  ` [--no-backup] [--skip-checkers]` — пакетный Конфигуратор с ожиданием,
  полным /Out-логом, маскированной cmd, авто-бэкапом
- `update-base --base <...> --cf <cf|cfu>` — обновление базы на поддержке
- `dump-changes --base <...> [--diff-file путь]` — что поменялось с последней загрузки
- `git-baseline --base <...> [--root каталог]`
- `list-sessions` / `activate-session --pid <N>|--base <...>`
- `list-platforms`, `list-storages`, `recent-launches`
- `add-base --name ... --path D:/базы/... --folder /Разработка`
- `add-folder --name ... [--parent /Разработка]`, `delete-base --base <...>`
- `job-status <id>`, `job-list` — фоновые задачи (свои и серверные)
- `dryrun --base <...> [--mode enterprise|designer] [--key /...]` — команда запуска
- `create-base --path D:/базы/Новая [--platform ...]` — пустая файловая база
- `move-base --base <...> --folder /Разработка`
- `set-credentials --base <...> [--user ИБ] [--pwd ...] [--user-cfg ...] [--pwd-cfg ...]`
- `set-platform --base <...> [--platform вер|семейство|путь] [--auto]`
- `set-storage --base <...> [--dir каталог] [--user ...] [--pwd ...] [--clear]`
- `repository-connect --base <...> [--no-force-replace-cfg] [--no-force-bind]`
- `base-users --base <...>` — пользователи ИБ (COM)
- `base-cominfo --base <...> [--save]` — версия/режим/блокировки (COM)
- `com-credentials --base <...>` — какие COM-полномочия сохранены
- `base-maintenance --base <...> [--minutes N] [--kick-sessions] [--off]`
- `journal-reg-dump --base <...> [--date-from YYYY-MM-DD] [--date-to ...] [--limit N]`
- `list-subsystems --base <...> [--subsystem Имя] [--dump-dir ...]`
- `upload-files-pipeline --base <...> --merge-root D:/правки --passes '<JSON>'`
  ` [--object Catalog.X] [--uuid-map '<JSON>'] [--commit] [--no-verify]` — заливка
  правок в базу под хранилищем одним вызовом
- `ibcmd-ext --base <...> [--op list|info|set] [--name Расш] [--safe-mode yes|no]`
  ` [--active yes|no] [--route direct|agent] [--user ИБ]` — расширения через ibcmd
  без Конфигуратора; снятие безопасного режима: `--op set --name Расш --safe-mode no`
- `apply-db-cfg --base <...> [--dynamic disable|enable] [--session-terminate force|continue]`
  ` [--route direct|agent] [--no-backup]` — применить конфигурацию к БД

Глобально: `--json` (машинный вывод для агента), `--verbose`.

Пароли в ответах маскируются; запускать 1С-сеансы kill'ом из утилит нельзя —
только через close-sessions самого BaseLauncher.

Журнал вызовов: `data/cli/cli.log` в каталоге поставки (дата, argv,
маскированные cmd/пароли, результат, длительность).
Полная справка команд: `docs/cli.md`.
