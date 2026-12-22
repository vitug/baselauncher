#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Проверка на большие бинарные блобы (защита репозитория от раздувания).

История: один случайный дамп ToFiles на 1068 МБ попал в коммит и годами
лежал в .git, пока не стал причиной гигабайтного пуша. Хук ловит такие
файлы ДО коммита/пуша.

Запускается хуками (и звать руками):
  python tools/check_blobs.py --staged          # индекс (pre-commit, блокирует)
  python tools/check_blobs.py --range A..B      # коммиты диапазона (pre-push)
  python tools/check_blobs.py --warn            # то же, но только предупреждает
  python tools/check_blobs.py                   # всё дерево HEAD

Порог: BLOB_LIMIT_MB (по умолчанию 5 МБ) — можно переопределить окружением.
Обход осознанно: git commit --no-verify / push --no-verify.
"""
import argparse
import os
import subprocess
import sys

LIMIT_MB = float(os.environ.get('BLOB_LIMIT_MB', '5') or 5)
LIMIT_B = int(LIMIT_MB * 1024 * 1024)


def _git(*args: str) -> bytes:
    p = subprocess.run(['git'] + list(args), capture_output=True)
    if p.returncode != 0:
        sys.stderr.write('git %s: %s\n' % (' '.join(args), p.stderr.decode('utf-8', 'replace')))
    return p.stdout


def _sizes(shas: list[str]) -> dict[str, int]:
    """Размеры объектов пакетно (один cat-file --batch-check на все sha)."""
    if not shas:
        return {}
    p = subprocess.run(['git', 'cat-file', '--batch-check'], input='\n'.join(shas) + '\n',
                       capture_output=True, text=True)
    out: dict[str, int] = {}
    for ln in p.stdout.splitlines():
        parts = ln.split()
        if len(parts) >= 3 and parts[1] == 'blob':
            out[parts[0]] = int(parts[2])
    return out


def check_staged() -> list[str]:
    """Файлы индекса, чей блоб больше порога."""
    raw = _git('ls-files', '-s', '-z')
    entries = []  # (sha, path)
    for rec in raw.split(b'\0'):
        if not rec.strip():
            continue
        parts = rec.split(b'\t', 1)
        if len(parts) != 2:
            continue
        meta = parts[0].decode().split()
        if len(meta) < 2:
            continue
        sha, path = meta[1], parts[1].decode('utf-8', 'replace')
        entries.append((sha, path))
    sizes = _sizes(list({s for s, _ in entries}))
    out = []
    for sha, path in entries:
        sz = sizes.get(sha, 0)
        if sz > LIMIT_B:
            out.append('%s (%s, %.1f МБ)' % (path, sha[:10], sz / 1048576))
    return out


def check_range(rev_range: str | None) -> list[str]:
    """Блобы, попавшие/изменённые в коммитах диапазона (или во всём HEAD-дереве)."""
    revs = ['--all'] if not rev_range else [rev_range]
    raw = _git('rev-list', '--objects', *revs)
    shas: list[str] = []
    names: dict[str, str] = {}
    for ln in raw.decode('utf-8', 'replace').splitlines():
        parts = ln.split(' ', 1)
        sha = parts[0]
        path = parts[1] if len(parts) > 1 else ''
        shas.append(sha)
        if path:
            names[sha] = path
    sizes = _sizes(shas)
    out = []
    for sha, sz in sizes.items():
        if sz > LIMIT_B:
            out.append('%s (%s, %.1f МБ)' % (names.get(sha, '?'), sha[:10], sz / 1048576))
    return sorted(out, key=lambda x: -float(x.rsplit(', ', 1)[1].split(' ')[0]))


def report(findings: list[str], warn_only: bool) -> int:
    if not findings:
        return 0
    mode = 'ПРЕДУПРЕЖДЕНИЕ' if warn_only else 'ПРОВАЛ'
    print('%s: большие блобы (>%g МБ):' % (mode, LIMIT_MB), file=sys.stderr)
    for f in findings:
        print('  ' + f, file=sys.stderr)
    print('Совет: не коммить дампы/архивы; добавь в .gitignore. Уже в коммите — '
          'git filter-repo --force --strip-blobs-bigger-than 20M затем gc и force-push. '
          'Обход: --no-verify.', file=sys.stderr)
    return 0 if warn_only else 1


def main() -> int:
    ap = argparse.ArgumentParser(description='проверка на большие блобы')
    ap.add_argument('--staged', action='store_true', help='только индекс (pre-commit)')
    ap.add_argument('--range', dest='rev_range', help='диапазон ревизий (pre-push)')
    ap.add_argument('--warn', action='store_true', help='только предупредить (exit 0)')
    a = ap.parse_args()
    findings = check_staged() if a.staged else (check_range(a.rev_range) if a.rev_range else check_range(None))
    return report(findings, a.warn)


if __name__ == '__main__':
    sys.exit(main())
