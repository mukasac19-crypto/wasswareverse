"""Rewrite damaged recording files, keeping every complete line that can be read.

    python repair_data.py
    python repair_data.py --data data

Each damaged .csv.gz is copied to a .bak file first, then replaced with a
clean gzip of the recovered lines. Healthy files are left alone.
Stop record.py before running this.
"""
from __future__ import annotations

import argparse
import gzip
import shutil
from pathlib import Path

from pobot.tickstore import recover_lines


def repair_tree(root: Path) -> int:
    if not root.exists():
        raise SystemExit(f"{root}/ does not exist.")
    repaired = 0
    for path in sorted(root.rglob("*.csv.gz")):
        lines, damaged, _why = recover_lines(path)
        if not damaged:
            continue
        backup = path.with_name(path.name + ".bak")
        if not backup.exists():
            shutil.copy2(path, backup)
        tmp = path.with_name(path.name + ".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8", newline="") as out:
            for line in lines:
                out.write(line if line.endswith("\n") else line + "\n")
        tmp.replace(path)
        repaired += 1
        print(f"repaired {path}: kept {len(lines)} lines, backup {backup.name}")
    if repaired == 0:
        print(f"no damaged .csv.gz files in {root}/")
    else:
        print(f"repaired {repaired} file(s)")
    return repaired


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data")
    args = ap.parse_args()
    repair_tree(Path(args.data))


if __name__ == "__main__":
    main()
