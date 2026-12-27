#!/usr/bin/env python3
"""Another name for scripts/research/analyze_spa.py."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lib.storage import limit_research_memory
from scripts.research.analyze_spa import main


if __name__ == "__main__":
    limit_research_memory()
    raise SystemExit(main())
