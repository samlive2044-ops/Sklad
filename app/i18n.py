"""Russian / Uzbek for the bot. Same dictionary and rules as webapp/i18n.js."""
from __future__ import annotations

import json
import re
from pathlib import Path

LANGS = ("ru", "uz")
CYR = re.compile("[А-Яа-яЁё]")
DICT: dict[str, str] = json.loads((Path(__file__).resolve().parent.parent / "webapp" / "uz.json")
                                  .read_text(encoding="utf-8"))
PATTERNS = [(re.compile("(.*?)".join(map(re.escape, key.split("{}")))), value)
            for key, value in sorted(DICT.items(), key=lambda kv: -len(kv[0].replace("{}", ""))) if "{}" in key]


def _one(text: str) -> str:
    core = text.strip()
    if not core or not CYR.search(core):
        return text

    def put(value: str) -> str:
        return text.replace(core, value, 1)

    if core in DICT:
        return put(DICT[core])
    for sep in ("\n", " · "):
        if sep in core:
            return put(sep.join(_one(part) for part in core.split(sep)))
    for pattern, to in PATTERNS:
        found = pattern.fullmatch(core)
        if found:
            groups = iter(found.groups())
            return put(re.sub(r"\{\}", lambda _: _one(next(groups, "")), to))
    return text


def tr(text: str, lang: str = "ru") -> str:
    return _one(text) if lang == "uz" else text
