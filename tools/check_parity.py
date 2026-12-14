#!/usr/bin/env python3
"""Docs parity check: Russian is the source, English is the translation.

For every `X.ru.md` there must be an `X.md` (and vice versa), and the English
file must:
  1. start with  <!-- source: X.ru.md sha256:<12 hex> -->  where the hash is
     that of the CURRENT Russian file. If the Russian file changed after the
     translation was last confirmed, the check fails;
  2. have the same skeleton: heading levels in the same order, the same number
     of code blocks, table rows, list items, links and images;
  3. contain the same numbers in prose (outside code blocks), so a figure
     updated in one language and not the other cannot slip through.
     Write numbers without thousands separators in both languages.

Usage:
    python3 tools/check_parity.py            # check everything, exit 1 on drift
    python3 tools/check_parity.py --stamp docs/architecture.md
        # after updating the translation: record the current RU hash in its header

Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HEADER_RE = re.compile(r"^<!-- source: (\S+\.ru\.md) sha256:([0-9a-f]{12}) -->\s*$")
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv"}


def ru_hash(p: Path) -> str:
    text = p.read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def skeleton(text: str) -> dict:
    lines = text.replace("\r\n", "\n").split("\n")
    heads, code_blocks, table_rows, list_items = [], 0, 0, 0
    prose: list[str] = []
    in_code = False
    for ln in lines:
        if ln.lstrip().startswith("```"):
            if not in_code:
                code_blocks += 1
            in_code = not in_code
            continue
        if in_code or HEADER_RE.match(ln):
            continue
        m = re.match(r"^(#{1,6})\s", ln)
        if m:
            heads.append(len(m.group(1)))
        if re.match(r"^\s*\|.*\|\s*$", ln) and not re.match(r"^\s*\|[\s:|-]+\|\s*$", ln):
            table_rows += 1
        if re.match(r"^\s*(?:[-*+]|\d+\.)\s", ln):
            list_items += 1
        prose.append(ln)
    body = "\n".join(prose)
    # Strip link targets and inline code before collecting numbers: a URL or a
    # file name is not a "figure" and is identical in both languages anyway.
    body_no_links = re.sub(r"\]\([^)]*\)", "]", body)
    body_no_links = re.sub(r"`[^`]*`", "", body_no_links)
    # Decimal comma (RU) and decimal point (EN) are the same number. Convention:
    # no thousands separators in either language (write 4748, not 4 748 / 4,748).
    numbers = Counter(n.replace(",", ".") for n in
                      re.findall(r"(?<![\w.])\d+(?:[.,]\d+)?(?![\w])", body_no_links))
    return {
        "headings": heads,
        "code_blocks": code_blocks,
        "table_rows": table_rows,
        "list_items": list_items,
        "links": len(re.findall(r"(?<!!)\[[^\]]*\]\([^)]*\)", body)),
        "images": len(re.findall(r"!\[[^\]]*\]\([^)]*\)", body)),
        "numbers": numbers,
    }


def pairs() -> tuple[list[tuple[Path, Path]], list[str]]:
    errors, out = [], []
    for ru in sorted(ROOT.rglob("*.ru.md")):
        if SKIP_DIRS & set(ru.parts):
            continue
        en = ru.with_name(ru.name[: -len(".ru.md")] + ".md")
        if not en.exists():
            errors.append(f"{rel(ru)}: no English counterpart {rel(en)}")
            continue
        out.append((ru, en))
    for en in sorted(ROOT.rglob("*.md")):
        if SKIP_DIRS & set(en.parts) or en.name.endswith(".ru.md"):
            continue
        first = en.read_text(encoding="utf-8").split("\n", 1)[0]
        if HEADER_RE.match(first) and not en.with_name(en.stem + ".ru.md").exists():
            errors.append(f"{rel(en)}: has a source header but the Russian file is missing")
    return out, errors


def rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix()


def check() -> int:
    ps, errors = pairs()
    for ru, en in ps:
        en_text = en.read_text(encoding="utf-8")
        first = en_text.split("\n", 1)[0]
        m = HEADER_RE.match(first)
        if not m:
            errors.append(f"{rel(en)}: first line must be <!-- source: {ru.name} sha256:… -->")
            continue
        if m.group(1) != ru.name:
            errors.append(f"{rel(en)}: header names {m.group(1)}, expected {ru.name}")
        if m.group(2) != ru_hash(ru):
            errors.append(f"{rel(en)}: {ru.name} changed after the translation was confirmed "
                          f"(header {m.group(2)}, now {ru_hash(ru)}). Update the English text, "
                          f"then run --stamp {rel(en)}")
        a, b = skeleton(ru.read_text(encoding="utf-8")), skeleton(en_text)
        for key in ("headings", "code_blocks", "table_rows", "list_items", "links", "images"):
            if a[key] != b[key]:
                errors.append(f"{rel(en)}: {key} differ — RU {a[key]} vs EN {b[key]}")
        if a["numbers"] != b["numbers"]:
            only_ru = a["numbers"] - b["numbers"]
            only_en = b["numbers"] - a["numbers"]
            errors.append(f"{rel(en)}: numbers in prose differ — only RU {dict(only_ru)}, "
                          f"only EN {dict(only_en)}")
        ru_switch = f"[English]({en.name})"
        en_switch = f"[Русский]({ru.name})"
        if ru_switch not in ru.read_text(encoding="utf-8"):
            errors.append(f"{rel(ru)}: missing language switch link {ru_switch}")
        if en_switch not in en_text:
            errors.append(f"{rel(en)}: missing language switch link {en_switch}")
    if errors:
        print(f"PARITY FAILED: {len(errors)} problem(s)")
        for e in errors:
            print("  " + e)
        return 1
    print(f"PARITY OK: {len(ps)} document pair(s) in sync")
    return 0


def stamp(target: str) -> int:
    en = (ROOT / target).resolve()
    ru = en.with_name(en.stem + ".ru.md")
    if not ru.exists():
        print(f"no Russian source for {target}")
        return 1
    text = en.read_text(encoding="utf-8")
    header = f"<!-- source: {ru.name} sha256:{ru_hash(ru)} -->"
    lines = text.split("\n", 1)
    if HEADER_RE.match(lines[0]):
        text = header + "\n" + (lines[1] if len(lines) > 1 else "")
    else:
        text = header + "\n" + text
    en.write_text(text, encoding="utf-8")
    print(f"stamped {target}: {header}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="RU→EN docs parity check")
    ap.add_argument("--stamp", metavar="EN_FILE")
    args = ap.parse_args()
    sys.exit(stamp(args.stamp) if args.stamp else check())
