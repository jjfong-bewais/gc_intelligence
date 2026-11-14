#!/usr/bin/env python3
"""Atajo local de `python -m app.cli bench-recs` (mismas opciones). Ver docs/RENDIMIENTO.md.

    .venv/bin/python scripts/bench_recs.py -n 5 --explain
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(["bench-recs", *sys.argv[1:]]))
