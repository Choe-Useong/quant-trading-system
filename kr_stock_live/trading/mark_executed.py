#!/usr/bin/env python3
"""Record the pending Korean stock rebalance as executed, by hand (live_common/completion.py)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from kr_stock_live.trading.state import state_path_for_profile
from live_common.completion import mark_executed_main
from live_common.target_weights import _resolve_path


if __name__ == "__main__":
    raise SystemExit(mark_executed_main(resolve_path=_resolve_path, state_path_for_profile=state_path_for_profile))
