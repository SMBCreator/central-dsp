#!/usr/bin/env python3
"""Пересчёт таблицы «Сводка» в docs/audit/pre_ssp_test_audit.md по таблицам разделов 0, A-P.

Строка критерия: | ID | Что проверяем | Ожидание | Как | P0/P1/P2 | статус |
Раздел «Сводка» ничем не заполняется вручную: скрипт печатает расхождения (--check, код 1)
или перезаписывает строки разделов и «Итого» (--write), сохраняя подпись в «Итого».
"""
import re
import sys
from pathlib import Path

DOC = Path(__file__).resolve().parents[2] / "docs" / "audit" / "pre_ssp_test_audit.md"
STATUSES = ["✅", "🟡", "❌", "⬜", "➖"]
ROW = re.compile(r"^\|\s*([A-Z]{2,4}-\d+[a-z]?)\s*\|.*\|\s*(P[0-3])[^|]*\|\s*(✅|🟡|❌|⬜|➖)\s*\|\s*$")
SECTION = re.compile(r"^## ((?:0|[A-P])\.\s.*)$")
SUMMARY_ROW = re.compile(r"^\| (?!\*\*Итого)(?!Раздел)(?!---)(.+?) \| (\d+) \|")


def count(lines):
    sections, current = {}, None
    for line in lines:
        m = SECTION.match(line)
        if m:
            current = m.group(1).strip()
            sections[current] = {"ids": set(), "st": {s: 0 for s in STATUSES}, "p0": 0, "p0_total": 0}
            continue
        if line.startswith("## "):
            current = None
            continue
        r = ROW.match(line)
        if current and r and r.group(1) not in sections[current]["ids"]:
            sections[current]["ids"].add(r.group(1))
            sections[current]["st"][r.group(3)] += 1
            if r.group(2) == "P0":
                sections[current]["p0_total"] += 1
                if r.group(3) in ("✅", "➖"):
                    sections[current]["p0"] += 1
    return sections


def render(sections, old_total_label):
    out, tot = [], {"n": 0, "p0": 0, "p0t": 0, **{s: 0 for s in STATUSES}}
    for name, d in sections.items():
        n = len(d["ids"])
        tot["n"] += n
        tot["p0"] += d["p0"]
        tot["p0t"] += d["p0_total"]
        for s in STATUSES:
            tot[s] += d["st"][s]
        out.append(f"| {name} | {n} | " + " | ".join(str(d["st"][s]) for s in STATUSES) + f" | {d['p0']} из {d['p0_total']} |")
    out.append(f"| **Итого** ({old_total_label}) | {tot['n']} | " + " | ".join(str(tot[s]) for s in STATUSES) + f" | {tot['p0']} из {tot['p0t']} |")
    return out


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "--check"
    lines = DOC.read_text(encoding="utf-8").split("\n")
    sections = count(lines)
    start = next(i for i, l in enumerate(lines) if l.startswith("| Раздел | Всего"))
    end = next(i for i, l in enumerate(lines) if l.startswith("| **Итого**"))
    label = re.match(r"\| \*\*Итого\*\* \((.*?)\) \|", lines[end]).group(1)
    new = render(sections, label)
    old = lines[start + 2 : end + 1]
    if mode == "--print" or new == old:
        print("\n".join(new))
        print("Сводка совпадает с таблицами" if new == old else "")
        return 0
    if mode == "--write":
        lines[start + 2 : end + 1] = new
        DOC.write_text("\n".join(lines), encoding="utf-8")
        print("\n".join(new))
        return 0
    print("РАСХОЖДЕНИЕ сводки с таблицами разделов:")
    for a, b in zip(old, new):
        if a != b:
            print("  в документе:", a)
            print("  по таблицам:", b)
    return 1


if __name__ == "__main__":
    sys.exit(main())
