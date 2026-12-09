# -*- coding: utf-8 -*-
"""Маскировка секретов в runtime-логах/ответах (тикет #16).

Паттерн — vanessa-runner ДвижокКонфигуратор.ЗамаскироватьПароли: владельцы вызовов
маскируют командную строку/тексты ДО того, как они попадут в лог или ответ API.
Применять ко всему, что может нести пароль: командные строки 1С/ibcmd,
строки подключения (Pwd=), вывод subprocess с эхом команды.

Покрывает:
  /P "x"  /Pswd x  /CfgPswd x  /ConfigurationRepositoryP "x"  (ключи запуска 1С)
  --password=x --pwd=x                                          (ключи ibcmd)
  Usr="x";Pwd="y"; / Pwd=y;                                     (строки подключения)
"""
import re

# ключи 1С с отдельным значением: longest-first, чтобы /Pswd не съелся /P
_RE_1C_KEY = re.compile(
    r'(/(?:ConfigurationRepositoryP|CfgPswd|Pswd|P)(?=[\s"]))\s*("[^"]*"|\S+)',
    re.IGNORECASE)
# inline-ключи ibcmd
_RE_IBCMD = re.compile(r'(--(?:password|pwd)=)\S+', re.IGNORECASE)
# строки подключения: Pwd=... до ; или кавычки/пробела
_RE_CONN = re.compile(r'(\bPwd\s*=\s*)("[^"]*"|[^;\s"]+)', re.IGNORECASE)


def mask_secrets(text: str) -> str:
    """Заменить значения парольных ключей на '***'. Неизвестное/пустое — как есть."""
    if not text:
        return text
    t = _RE_1C_KEY.sub(r'\1 "***"', text)
    t = _RE_IBCMD.sub(r'\1***', t)
    t = _RE_CONN.sub(r'\1***', t)
    return t
