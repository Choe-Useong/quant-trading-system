from __future__ import annotations

import contextlib
import os

# Tests must never reach the real Telegram bot: an empty NOTIFY_PROVIDER wins over .env
# (load_dotenv does not override set variables), so send_notification returns provider_disabled.
os.environ["NOTIFY_PROVIDER"] = ""
import http.client
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kr_stock_live.trading.run_auto_rebalance import RUNNER as kr_auto
from live_common import stock_runner
from live_common.state import load_state, read_json, write_json
from us_stock_live.trading.run_auto_rebalance import RUNNER as us_auto


def setUpModule():
    # These tests use fake brokers; the folder check itself is tested in test_live_folder_v2.py.
    allowed = patch("live_common.live_folder.require_live_folder")
    allowed.start()
    unittest.addModuleCleanup(allowed.stop)


class LiveStateSafetyV2Test(unittest.TestCase):
    def test_atomic_write_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            payload = {"version": 1, "events": {"event": {"status": "submitted"}}, "plans": {}}

            write_json(path, payload)

            self.assertEqual(read_json(path), payload)
            self.assertEqual(list(path.parent.glob(f".{path.name}.*.tmp")), [])

    def test_replace_failure_preserves_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            original = {"version": 1, "events": {"original": {}}, "plans": {}}
            path.write_text(json.dumps(original), encoding="utf-8")

            with patch("live_common.state.os.replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    write_json(path, {"version": 2})

            self.assertEqual(read_json(path), original)
            self.assertEqual(list(path.parent.glob(f".{path.name}.*.tmp")), [])

    def test_short_access_denial_is_retried(self) -> None:
        """LIVE-011: another process holding the state file must not stop a live run."""
        real_replace, denied = os.replace, []

        def replace(source: object, target: object) -> None:
            if len(denied) < 2:
                denied.append(target)
                raise PermissionError(13, "denied")
            real_replace(source, target)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            with patch("lib.storage.os.replace", side_effect=replace), patch("lib.storage.time.sleep"):
                write_json(path, {"version": 1})
            self.assertEqual((read_json(path), len(denied)), ({"version": 1}, 2))

    def test_missing_state_initializes_but_corrupt_state_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertEqual(load_state(path), {"version": 1, "events": {}, "plans": {}})

            path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(json.JSONDecodeError):
                load_state(path)

            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_state(path)

    def test_corrupt_auto_state_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auto_state.json"
            path.write_text("{broken", encoding="utf-8")

            for loader in (stock_runner._load_json,):
                with self.subTest(loader=loader.__module__):
                    with self.assertRaises(json.JSONDecodeError):
                        loader(path)


def _kis_row(odno: str, pdno: str, *, ord_qty: int, ccld_qty: int, nccs_qty: int, status: str, reject: str = "") -> dict:
    # Field names and values as returned by KIS inquire-ccnl (TTTS3035R) on 2026-11-19.
    return {
        "ord_dt": "20261113",
        "odno": odno,
        "orgn_odno": "",
        "pdno": pdno,
        "ft_ord_qty": str(ord_qty),
        "ft_ccld_qty": str(ccld_qty),
        "nccs_qty": str(nccs_qty),
        "prcs_stat_name": status,
        "rjct_rson_name": reject,
    }


def _order(order_no: str, symbol: str, qty: int) -> dict:
    return {"symbol": symbol, "side": "sell", "qty": qty, "order_no": order_no, "status": "submitted"}


class UsFillStateTest(unittest.TestCase):
    """LIVE-001: orders that ended unfilled at day end must not leave the runner waiting forever."""

    def test_order_states_from_kis_rows(self) -> None:
        from us_stock_live.trading import check_fills

        rows = [
            # 2026-11-13 real case: BIB filled, UYM expired at day end with nothing filled.
            _kis_row("0031136421", "BIB", ord_qty=2, ccld_qty=2, nccs_qty=0, status="완료"),
            _kis_row("0031136453", "UYM", ord_qty=9, ccld_qty=0, nccs_qty=0, status="완료", reject="DFD 주문종료 취소"),
            _kis_row("0000000003", "IYW", ord_qty=5, ccld_qty=2, nccs_qty=0, status="완료", reject="DFD 주문종료 취소"),
            _kis_row("0000000004", "ROM", ord_qty=4, ccld_qty=1, nccs_qty=3, status="접수"),
            # An earlier UYM order in the same window must not be counted for 0031136453.
            _kis_row("0031130000", "UYM", ord_qty=9, ccld_qty=9, nccs_qty=0, status="완료"),
        ]
        cases = {
            ("0031136421", "BIB", 2): ("filled", True),
            ("0031136453", "UYM", 9): ("closed_unfilled", False),
            ("0000000003", "IYW", 5): ("closed_unfilled", False),  # partial fill, then expired
            ("0000000004", "ROM", 4): ("open", False),
            ("0099999999", "UYM", 9): ("not_found", False),  # no symbol fallback with an order number
        }
        for (order_no, symbol, qty), (state, full) in cases.items():
            with self.subTest(order_no=order_no):
                status = check_fills._summarize_order_fill(rows, _order(order_no, symbol, qty), fill_filter="00")
                self.assertEqual(status["order_state"], state)
                self.assertEqual(status["fully_filled"], full)
                self.assertFalse(status["weak_symbol_match"])
        uym = check_fills._summarize_order_fill(rows, _order("0031136453", "UYM", 9), fill_filter="00")
        self.assertEqual(uym["filled_qty"], 0.0)
        self.assertEqual(uym["matched_rows"], 1)

    def test_rows_repeated_across_exchange_queries_count_once(self) -> None:
        from us_stock_live.trading import check_fills

        # 2026-11-20: the NASD query also returned the AMEX ERX order, so it appeared twice.
        # A 2-of-3 partial fill that then expired must stay closed_unfilled, not count as 4 filled.
        partial = _kis_row("0030000001", "ERX", ord_qty=3, ccld_qty=2, nccs_qty=0, status="완료", reject="DFD 주문종료 취소")
        rows = check_fills._dedupe_rows([partial, dict(partial)])
        self.assertEqual(len(rows), 1)
        status = check_fills._summarize_order_fill(rows, _order("0030000001", "ERX", 3), fill_filter="00")
        self.assertEqual(status["filled_qty"], 2.0)
        self.assertEqual(status["order_state"], "closed_unfilled")
        self.assertFalse(status["fully_filled"])

        # Distinct rows of the same order are kept.
        other = dict(partial, ft_ccld_qty="1")
        self.assertEqual(len(check_fills._dedupe_rows([partial, other])), 2)

    def test_unknown_status_with_zero_open_is_not_closed(self) -> None:
        from us_stock_live.trading import check_fills

        rows = [_kis_row("1", "UYM", ord_qty=9, ccld_qty=0, nccs_qty=0, status="")]
        status = check_fills._summarize_order_fill(rows, _order("1", "UYM", 9), fill_filter="00")
        self.assertEqual(status["order_state"], "open")

    def test_fill_query_starts_at_order_date(self) -> None:
        args = SimpleNamespace(sleep_seconds=1.2, fill_lookback_days=3)
        command = us_auto._fill_command(
            execution_path=Path("x/20261113_234125_sell_execution.json"),
            output_path=Path("x/out.json"),
            args=args,
        )
        self.assertEqual(command[command.index("--start-date") + 1], "20261113")
        self.assertEqual(command[command.index("--fill-filter") + 1], "00")
        self.assertNotIn("--lookback-days", command)

        fallback = us_auto._fill_command(execution_path=Path("x/exec.json"), output_path=Path("x/o.json"), args=args)
        self.assertEqual(fallback[fallback.index("--lookback-days") + 1], "3")

    def _run_pending(self, directory: str, fills: dict, auto_state: dict) -> tuple[str, dict]:
        run_dir = Path(directory)
        execution = run_dir / "20261113_234125_sell_execution.json"
        write_json(execution, {"submitted_orders": []})
        fills_path = run_dir / "fills.json"
        write_json(fills_path, fills)
        state_path = run_dir / "auto_state.json"
        auto_state = {"phase": "sell_submitted", "sell_execution": str(execution), **auto_state}
        with patch.object(us_auto, "_check_fills", return_value=fills_path):
            result = us_auto._handle_pending(
                phase="sell",
                auto_state=auto_state,
                auto_state_path=state_path,
                run_dir=run_dir,
                state_json=run_dir / "state.json",
                args=SimpleNamespace(auto_finalize=True),
            )
        return result, read_json(state_path)

    def test_closed_unfilled_orders_replan(self) -> None:
        fills = {
            "all_submitted_orders_fully_filled": False,
            "all_submitted_orders_closed": True,
            "weak_match_used": False,
            "closed_unfilled_count": 1,
        }
        with tempfile.TemporaryDirectory() as directory:
            result, state = self._run_pending(directory, fills, {})
        self.assertEqual(result, "replan")
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(state["sell_closed_unfilled_replans"], 1)

    def test_replan_limit_keeps_pending_state(self) -> None:
        fills = {
            "all_submitted_orders_fully_filled": False,
            "all_submitted_orders_closed": True,
            "weak_match_used": False,
        }
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(RuntimeError):
                self._run_pending(directory, fills, {"sell_closed_unfilled_replans": stock_runner.MAX_CLOSED_UNFILLED_REPLANS})
            state = read_json(Path(directory) / "auto_state.json")
        self.assertEqual(state["phase"], "sell_submitted")
        self.assertEqual(state["reason"], "sell_orders_closed_unfilled_replan_limit")

    def test_working_orders_still_wait(self) -> None:
        fills = {
            "all_submitted_orders_fully_filled": False,
            "all_submitted_orders_closed": False,
            "weak_match_used": False,
        }
        with tempfile.TemporaryDirectory() as directory:
            result, state = self._run_pending(directory, fills, {})
        self.assertEqual(result, "stop")
        self.assertEqual(state["phase"], "sell_submitted")
        self.assertEqual(state["reason"], "sell_orders_not_confirmed_filled")

    def test_filled_sells_clear_replan_count(self) -> None:
        fills = {"all_submitted_orders_fully_filled": True, "all_submitted_orders_closed": True, "weak_match_used": False}
        with tempfile.TemporaryDirectory() as directory:
            result, state = self._run_pending(directory, fills, {"sell_closed_unfilled_replans": 2})
        self.assertEqual(result, "continue_buy")
        self.assertNotIn("sell_closed_unfilled_replans", state)

    def test_main_replans_sell_then_buy_after_closed_sells(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            write_json(run_dir / "auto_state.json", {"phase": "sell_submitted"})
            phases: list[str] = []

            def fake_new_phase(*, phase: str, auto_state: dict, **_: object) -> bool:
                phases.append(phase)
                return False

            argv = ["run_auto_rebalance.py", "--execute", "--run-dir", str(run_dir), "--state-json", str(run_dir / "s.json")]
            with patch.object(sys, "argv", argv), patch.object(
                us_auto, "resolve_profile_reference", return_value=(run_dir / "profile.json", {})
            ), patch.object(us_auto, "_handle_pending_with_retries", return_value="replan"), patch.object(
                us_auto, "_update_cache"
            ), patch.object(us_auto, "_run_new_phase", side_effect=fake_new_phase), patch.object(us_auto, "_write_report"):
                self.assertEqual(us_auto.main(), 0)
        self.assertEqual(phases, ["sell", "buy"])

    def test_main_stops_while_orders_work(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            write_json(run_dir / "auto_state.json", {"phase": "buy_submitted"})
            argv = ["run_auto_rebalance.py", "--execute", "--run-dir", str(run_dir), "--state-json", str(run_dir / "s.json")]
            with patch.object(sys, "argv", argv), patch.object(
                us_auto, "resolve_profile_reference", return_value=(run_dir / "profile.json", {})
            ), patch.object(us_auto, "_handle_pending_with_retries", return_value="stop"), patch.object(
                us_auto, "_run_new_phase"
            ) as new_phase:
                self.assertEqual(us_auto.main(), 0)
        new_phase.assert_not_called()


def _kr_row(odno: str, pdno: str, *, ord_dt: str, ord_qty: int, ccld_qty: int, rmn_qty: int, cncl: int = 0, rjct: int = 0) -> dict:
    # Field names and values as returned by KIS inquire-daily-ccld (TTTC0081R) for 2026-08-04.
    return {
        "ord_dt": ord_dt,
        "odno": odno,
        "orgn_odno": "",
        "pdno": pdno,
        "ord_qty": str(ord_qty),
        "tot_ccld_qty": str(ccld_qty),
        "rmn_qty": str(rmn_qty),
        "cncl_cfrm_qty": str(cncl),
        "rjct_qty": str(rjct),
        "cncl_yn": "",
    }


class KrFillStateTest(unittest.TestCase):
    """LIVE-001 (domestic): ended day orders with unfilled quantity must lead to a replan."""

    def test_order_states(self) -> None:
        from kr_stock_live.trading import check_fills

        today = "20260805"
        rows = [
            _kr_row("0005482700", "395270", ord_dt="20260804", ord_qty=23, ccld_qty=23, rmn_qty=0),
            # Previous-day order left with remaining quantity: a regular-session day order has ended.
            _kr_row("0005484600", "446690", ord_dt="20260804", ord_qty=10, ccld_qty=4, rmn_qty=6),
            # Same-day order still working.
            _kr_row("0005490000", "069500", ord_dt=today, ord_qty=5, ccld_qty=0, rmn_qty=5),
            # Same-day order cancelled or rejected with nothing remaining.
            _kr_row("0005490001", "069500", ord_dt=today, ord_qty=5, ccld_qty=1, rmn_qty=0, cncl=4),
            _kr_row("0005490002", "069500", ord_dt=today, ord_qty=5, ccld_qty=0, rmn_qty=0, rjct=5),
            # Same-day, nothing remaining, no cancel/reject reported: not enough to call it ended.
            _kr_row("0005490003", "069500", ord_dt=today, ord_qty=5, ccld_qty=0, rmn_qty=0),
            # Earlier order of the same symbol that must not be counted for 0005499999.
            _kr_row("0005400000", "446690", ord_dt="20260803", ord_qty=10, ccld_qty=10, rmn_qty=0),
        ]
        cases = {
            ("0005482700", "395270", 23): "filled",
            ("0005484600", "446690", 10): "closed_unfilled",
            ("0005490000", "069500", 5): "open",
            ("0005490001", "069500", 5): "closed_unfilled",
            ("0005490002", "069500", 5): "closed_unfilled",
            ("0005490003", "069500", 5): "open",
            ("0005499999", "446690", 10): "not_found",
        }
        for (order_no, symbol, qty), state in cases.items():
            with self.subTest(order_no=order_no):
                status = check_fills._summarize_order_fill(rows, _order(order_no, symbol, qty), fill_filter="00", today=today)
                self.assertEqual(status["order_state"], state)
                self.assertEqual(status["fully_filled"], state == "filled")
                self.assertFalse(status["weak_symbol_match"])

    def test_fill_query_starts_at_order_date(self) -> None:
        args = SimpleNamespace(sleep_seconds=1.2, fill_lookback_days=3)
        command = kr_auto._fill_command(
            execution_path=Path("x/20260804_092426_sell_execution.json"), output_path=Path("x/o.json"), args=args
        )
        self.assertEqual(command[command.index("--start-date") + 1], "20260804")
        self.assertEqual(command[command.index("--fill-filter") + 1], "00")

    def _run_pending(self, directory: str, fills: dict, auto_state: dict) -> tuple[str, dict]:
        run_dir = Path(directory)
        execution = run_dir / "20260804_092426_sell_execution.json"
        write_json(execution, {"submitted_orders": []})
        fills_path = run_dir / "fills.json"
        write_json(fills_path, fills)
        state_path = run_dir / "auto_state.json"
        auto_state = {"phase": "sell_submitted", "sell_execution": str(execution), **auto_state}
        with patch.object(kr_auto, "_check_fills", return_value=fills_path):
            result = kr_auto._handle_pending(
                phase="sell",
                auto_state=auto_state,
                auto_state_path=state_path,
                run_dir=run_dir,
                state_json=run_dir / "state.json",
                args=SimpleNamespace(auto_finalize=True),
            )
        return result, read_json(state_path)

    def test_pending_outcomes(self) -> None:
        closed = {"all_submitted_orders_fully_filled": False, "all_submitted_orders_closed": True, "weak_match_used": False}
        working = {"all_submitted_orders_fully_filled": False, "all_submitted_orders_closed": False, "weak_match_used": False}
        with tempfile.TemporaryDirectory() as directory:
            result, state = self._run_pending(directory, closed, {})
        self.assertEqual((result, state["phase"], state["sell_closed_unfilled_replans"]), ("replan", "idle", 1))
        with tempfile.TemporaryDirectory() as directory:
            result, state = self._run_pending(directory, working, {})
        self.assertEqual((result, state["phase"]), ("stop", "sell_submitted"))
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(RuntimeError):
                self._run_pending(directory, closed, {"sell_closed_unfilled_replans": stock_runner.MAX_CLOSED_UNFILLED_REPLANS})
            self.assertEqual(read_json(Path(directory) / "auto_state.json")["phase"], "sell_submitted")

    def test_main_replans_after_closed_buys(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            write_json(run_dir / "auto_state.json", {"phase": "buy_submitted"})
            phases: list[str] = []

            def fake_new_phase(*, phase: str, **_: object) -> bool:
                phases.append(phase)
                return False

            argv = ["run_auto_rebalance.py", "--execute", "--run-dir", str(run_dir), "--state-json", str(run_dir / "s.json")]
            with patch.object(sys, "argv", argv), patch.object(
                kr_auto, "resolve_profile_reference", return_value=(run_dir / "profile.json", None)
            ), patch.object(kr_auto, "_handle_pending_with_retries", return_value="replan"), patch.object(
                kr_auto, "_update_cache"
            ), patch.object(kr_auto, "_run_new_phase", side_effect=fake_new_phase), patch.object(kr_auto, "_write_report"):
                self.assertEqual(kr_auto.main(), 0)
        self.assertEqual(phases, ["sell", "buy"])


class UsBuyLimitBufferSizingTest(unittest.TestCase):
    """Buys must fit in cash at the buffered, cent-rounded limit price the broker reserves."""

    @staticmethod
    def _buy_row(symbol: str, price: float, qty: int, target: float) -> dict:
        return {
            "symbol": symbol,
            "price_usd": price,
            "action": "buy",
            "raw_action": "buy",
            "order_qty": qty,
            "raw_order_qty": qty,
            "order_notional_usd": qty * price,
            "raw_order_notional_usd": qty * price,
            "target_value_usd": target,
        }

    def test_buffered_limit_notional_fits_cash(self) -> None:
        from us_stock_live.trading import execute_plan, rebalance_plan

        # 2026-11-09 case: $455.50 cash, BIB 2 and IBB 1 planned for $454.60 at last price.
        for buffer_pct in (0.0, 0.5, 2.0, 3.0):
            with self.subTest(buffer_pct=buffer_pct):
                rows = [self._buy_row("BIB", 120.00, 2, 227.75), self._buy_row("IBB", 214.60, 1, 227.75)]
                cash = 455.50
                capacity = rebalance_plan._buy_cash_capacity(rows, cash, buffer_pct)
                rebalance_plan._reduce_buy_orders_to_cash(rows, capacity)
                reserved = sum(
                    int(row["order_qty"]) * float(execute_plan._limit_price(row, buffer_pct=buffer_pct))
                    for row in rows
                    if row["action"] == "buy"
                )
                self.assertLessEqual(reserved, cash)
        # At 2% the full order ($454.60 x 1.02 = $463.69) does not fit, so one share is dropped.
        rows = [self._buy_row("BIB", 120.00, 2, 227.75), self._buy_row("IBB", 214.60, 1, 227.75)]
        rebalance_plan._reduce_buy_orders_to_cash(rows, rebalance_plan._buy_cash_capacity(rows, 455.50, 2.0))
        self.assertEqual(sum(int(row["order_qty"]) for row in rows), 2)

    def test_zero_buffer_keeps_previous_sizing(self) -> None:
        from us_stock_live.trading import rebalance_plan

        rows = [self._buy_row("UYM", 30.0, 9, 270.0)]
        self.assertAlmostEqual(rebalance_plan._buy_cash_capacity(rows, 300.0, 0.0), 300.0 - 0.045)

    def test_plan_command_passes_buy_buffer(self) -> None:
        args = SimpleNamespace(
            min_order_usd=50.0,
            bootstrap_policy="empty-account",
            sleep_seconds=1.2,
            limit_buffer_pct=2.0,
            execute=False,
            equity_usd=None,
            cash_usd=None,
        )
        command = us_auto._plan_command(
            phase="buy", profile_json=Path("p.json"), state_json=Path("s.json"), plan_path=Path("x.json"), args=args
        )
        self.assertEqual(command[command.index("--buy-limit-buffer-pct") + 1], "2.0")


class LiveNotificationMessageTest(unittest.TestCase):
    """Telegram messages: readable summary, no account value, cash, prices or weights."""

    RUN_TS = "2026-11-20 23:40:00"

    def _message(self, directory: str, *, runner: str = "us", exit_code: int = 0, snapshot_exit_code: int = 0,
                 report: dict | None = None, log_text: str = "", files: dict | None = None) -> str:
        from live_common import notify_live_result as notify

        root = Path(directory)
        run_dir = root / "run"
        run_dir.mkdir()
        if report is not None:
            write_json(run_dir / "latest_auto_report.json", report)
        for name, payload in (files or {}).items():
            write_json(run_dir / name, payload)
        snapshot_path = root / "snapshot.json"
        write_json(
            snapshot_path,
            {
                "estimated_total_usd": 578.5,
                "orderable_cash_usd": 86.93,
                "positions": [
                    {"symbol": "ERX", "qty": 3.0, "price_usd": 95.81, "value_usd": 287.43, "pnl_pct": -0.3, "weight": 0.495},
                    {"symbol": "IBB", "qty": 1.0, "price_usd": 204.96, "value_usd": 204.96, "pnl_pct": 0.2, "weight": 0.354},
                ],
            },
        )
        log_path = root / "run.log"
        log_path.write_bytes((f"[{self.RUN_TS}] mode=live\n" + log_text).encode("cp949"))
        args = notify.build_parser().parse_args(
            [
                "--system-label", "US Stock" if runner == "us" else "KR ETF",
                "--runner", runner,
                "--mode", "live",
                "--profile-json", str(root / "profile.json"),
                "--exit-code", str(exit_code),
                "--snapshot-exit-code", str(snapshot_exit_code),
                "--run-ts", self.RUN_TS,
                "--log-file", str(log_path),
            ]
        )
        with patch.object(notify, "_run_dir", return_value=run_dir), patch.object(
            notify, "_latest_snapshot_path", return_value=snapshot_path
        ):
            return notify.build_message(args)

    def assert_no_money(self, message: str) -> None:
        for token in ("578", "86.93", "95.81", "204.96", "287", "USD", "$", "%", "원", "KRW"):
            self.assertNotIn(token, message)

    def test_no_trade_day_is_one_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            message = self._message(directory, report={"action": "noop", "reason": "no_sell_or_buy_orders"})
        self.assertEqual(message, "✅ 해외 주식 · 매매 없음 (11/20 23:40)")

    def test_rebalance_lists_orders_and_holdings_without_money(self) -> None:
        files = {
            "20261120_234109_sell_execution.json": {
                "execution_report_id": "e1",
                "submitted_orders": [{"symbol": "UYM", "side": "sell", "qty": 9, "order_no": "1", "status": "submitted", "limit_price": "26.82"}],
            },
            "20261120_234135_sell_fills.json": {"execution_report_id": "e1", "order_fill_status": [{"order_no": "1", "order_state": "filled"}]},
            "20261120_234210_buy_execution.json": {
                "execution_report_id": "e2",
                "submitted_orders": [
                    {"symbol": "ERX", "side": "buy", "qty": 3, "order_no": "2", "status": "submitted", "limit_price": "97.97"},
                    {"symbol": "IBB", "side": "buy", "qty": 1, "order_no": "3", "status": "submitted", "limit_price": "208.72"},
                ],
            },
            "20261120_234240_buy_fills.json": {
                "execution_report_id": "e2",
                "order_fill_status": [{"order_no": "2", "order_state": "filled"}, {"order_no": "3", "order_state": "filled"}],
            },
            # A later run's report must not appear in this run's message.
            "20261121_234109_sell_execution.json": {
                "submitted_orders": [{"symbol": "ROM", "side": "sell", "qty": 2, "order_no": "9", "status": "submitted"}],
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            message = self._message(directory, report={"action": "finalized", "reason": "buy_filled_marked_executed"}, files=files)
        self.assertEqual(
            message,
            "✅ 해외 주식 · 리밸런싱 완료\n11/20 23:40\n\n매도  UYM 9주\n매수  ERX 3주 · IBB 1주\n\n보유  ERX · IBB\n할 일  없음",
        )
        self.assert_no_money(message)

    def test_fill_wait_is_explained(self) -> None:
        log = "auto action=wait reason=sell_orders_not_confirmed_filled phase=sell\nTraceback (most recent call last):\n    raise RuntimeError(\nRuntimeError: sell orders were not confirmed fully filled after 5 attempts; pending order state was preserved\n[exit_code=1]\n"
        files = {
            "20261120_234109_sell_execution.json": {
                "submitted_orders": [{"symbol": "UYM", "side": "sell", "qty": 9, "order_no": "1", "status": "submitted"}],
            },
            "20261120_234135_sell_fills.json": {"order_fill_status": [{"order_no": "1", "order_state": "open"}]},
        }
        with tempfile.TemporaryDirectory() as directory:
            message = self._message(directory, exit_code=1, report={"action": "wait"}, log_text=log, files=files)
        self.assertTrue(message.startswith("⚠️ 해외 주식 · 매도 체결 대기"))
        self.assertIn("매도  UYM 9주 (체결 대기)", message)
        self.assertIn("할 일  없음", message)
        self.assertNotIn("Traceback", message)
        self.assert_no_money(message)

    def test_kis_error_in_cp949_log_beats_wrapper_error(self) -> None:
        log = (
            'live_common.kis_base.KISError: KIS HTTP 403: {"error_description":"서버 에러가 발생했습니다.","error_code":"EGW00002"}\n'
            "Traceback (most recent call last):\n"
            "subprocess.CalledProcessError: Command '['python.exe', 'rebalance_plan.py']' returned non-zero exit status 1.\n"
            "[exit_code=1]\n"
            "live_common.kis_base.KISError: KIS API error: 상품이 없습니다\n"  # snapshot error after the run
        )
        with tempfile.TemporaryDirectory() as directory:
            message = self._message(directory, runner="kr", exit_code=1, snapshot_exit_code=1, report={"action": "noop"}, log_text=log)
        self.assertTrue(message.startswith("❌ 국내 ETF · 한투 서버 응답 오류"))
        self.assertIn("계좌 조회도 실패", message)
        self.assertNotIn("CalledProcessError", message)

    def test_unknown_error_shows_one_line_and_log(self) -> None:
        log = "ValueError: Profile data.tickers must not be empty\n[exit_code=1]\n"
        with tempfile.TemporaryDirectory() as directory:
            message = self._message(directory, exit_code=1, report={"action": "noop"}, log_text=log)
        self.assertTrue(message.startswith("❌ 해외 주식 · 실행 실패"))
        self.assertIn("Profile data.tickers must not be empty", message)
        self.assertIn("로그  run.log", message)

    def test_kr_codes_show_etf_names(self) -> None:
        from live_common import notify_live_result as notify

        with patch.object(notify, "_KR_NAMES", {"395270": "HANARO Fn K-반도체"}):
            self.assertEqual(notify._display_symbol("kr", "395270"), "HANARO Fn K-반도체")
            self.assertEqual(notify._display_symbol("kr", "999999"), "999999")
            self.assertEqual(notify._display_symbol("us", "ERX"), "ERX")


class FuturesNotificationTest(unittest.TestCase):
    """Futures demo alerts only on problems; a failure repeated every hour alerts once."""

    PAPER_RUN = "2026-11-21 05:00:12"

    def _args(self, directory: str, exit_code: int, log_text: str, *, extra: list[str] | None = None):
        from live_common import notify_task_result as task

        root = Path(directory)
        log_path = root / "demo.log"
        log_path.write_text(
            "[2026-11-21 04:00:10 UTC] demo run (paper exit_code=0)\nRuntimeError: an older run's error\n[exit_code=1]\n"
            f"[{self.PAPER_RUN} UTC] demo run (paper exit_code=0)\n{log_text}[exit_code={exit_code}]\n",
            encoding="utf-8",
        )
        return task.build_parser().parse_args(
            [
                "--system-label", "Binance Futures Demo",
                "--task-label", "futures_demo",
                "--exit-code", str(exit_code),
                "--run-ts", self.PAPER_RUN,
                "--utc",
                "--log-file", str(log_path),
                "--log-marker", f"[{self.PAPER_RUN} UTC] demo run",
                "--only-on-failure",
                "--ignore-exit-codes", "2",
                "--dedupe-state", str(root / "state.json"),
                *(extra or []),
            ]
        )

    def test_success_and_handled_exit_are_silent(self) -> None:
        from live_common import notify_task_result as task

        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(task.build_message(self._args(directory, 0, "")))
            self.assertIsNone(task.build_message(self._args(directory, 2, "")))

    def test_known_error_once_then_recovery(self) -> None:
        from live_common import notify_task_result as task

        stale = "StaleCacheError: Live cache pending bar 2026-11-21 05:00:00+00:00 is not the current bar\n"
        with tempfile.TemporaryDirectory() as directory:
            first = task.build_message(self._args(directory, 1, stale))
            self.assertEqual(
                first,
                "❌ 선물 데모 · 데이터가 최신이 아님\n11/21 14:00\n\n"
                "라이브 캐시가 현재 시각 봉까지 갱신되지 않아 주문하지 않았습니다.\n"
                "페이퍼 실행(데이터 갱신)이 실패했거나 늦었을 수 있습니다.\n\n할 일  계속되면 페이퍼 로그 확인",
            )
            # Same failure an hour later (different bar timestamp): no second alert.
            later = stale.replace("05:00:00", "06:00:00")
            self.assertIsNone(task.build_message(self._args(directory, 1, later)))
            # A different failure alerts again.
            other = task.build_message(self._args(directory, 1, "RuntimeError: Account is in hedge position mode; switch to one-way mode\n"))
            self.assertTrue(other.startswith("❌ 선물 데모 · 계좌 모드 오류"))
            # First success afterwards: one recovery line, then silence.
            recovered = task.build_message(self._args(directory, 0, ""))
            self.assertEqual(recovered, "✅ 선물 데모 · 데모 주문 정상 복구 (11/21 14:00, 11/21 14:00부터 실패)")
            self.assertIsNone(task.build_message(self._args(directory, 0, "")))

    def test_unknown_error_uses_this_run_only(self) -> None:
        from live_common import notify_task_result as task

        with tempfile.TemporaryDirectory() as directory:
            message = task.build_message(self._args(directory, 1, "KeyError: 'marginBalance'\n"))
        self.assertIn("'marginBalance'", message)
        self.assertNotIn("older run", message)
        self.assertIn("로그  demo.log", message)


class CacheUpdateNotificationTest(unittest.TestCase):
    """LIVE-012: an update that leaves a day out still exits 0, so the message has to say it."""

    RUN = "2026-12-23 20:00:02"
    OLDER = (
        "[2026-12-16 20:00:01] task=update_cache\n"
        "signal_completeness_check=drop date=2026-12-15 missing_count=33 missing=BIB-KRW,EEM-KRW\n"
        "signal_completeness_check=updated dropped=1 rows=5270 latest=2026-12-14\n[exit_code=0]\n"
    )

    def _message(self, body: str, *, run: str = RUN) -> str:
        from live_common import notify_task_result as task

        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "update.log"
            log_path.write_text(f"{self.OLDER}[{self.RUN}] task=update_cache\n{body}[exit_code=0]\n", encoding="utf-8")
            return task.build_message(task.build_parser().parse_args(
                ["--system-label", "US Stock", "--task-label", "cache_update", "--exit-code", "0",
                 "--run-ts", run, "--log-file", str(log_path)]))

    def test_missing_latest_day_is_a_warning(self) -> None:
        message = self._message(
            "signal_completeness_check=drop date=2026-12-22 missing_count=33 missing=BIB-KRW,EEM-KRW\n"
            "signal_completeness_check=updated dropped=1 rows=5275 latest=2026-12-21\n")
        self.assertIn("⚠️", message)
        self.assertIn("12/22 자료 빠짐", message)
        self.assertIn("12/21까지의 자료로", message)
        self.assertNotIn("12/15", message)

    def test_missing_earlier_day_keeps_the_latest_signal_day(self) -> None:
        message = self._message(
            "signal_completeness_check=drop date=2026-08-28 missing_count=31 missing=BIB-KRW\n"
            "signal_completeness_check=updated dropped=1 rows=5196 latest=2026-08-31\n")
        self.assertIn("08/28 자료 빠짐", message)
        self.assertNotIn("까지의 자료로", message)

    def test_complete_run_keeps_the_plain_message(self) -> None:
        ok = "signal_completeness_check=ok latest=2026-12-22 columns=33 recent_rows=10\n"
        for message in (self._message(ok), self._message(ok, run="2026-12-24 20:00:02")):
            self.assertTrue(message.startswith("✅"))
            self.assertNotIn("빠짐", message)


# --- LIVE-002: submission records, unknown order outcomes and the broker open-order check -------------

# Order reply as KIS returned it in the 2026 live runs (order-cash and overseas order share the shape).
KIS_ORDER_OK = {
    "rt_cd": "0",
    "msg_cd": "APBK0013",
    "msg1": "주문 전송 완료 되었습니다.",
    "output": {"KRX_FWDG_ORD_ORGNO": "91252", "ODNO": "0006469700", "ORD_TMD": "091218"},
}
# HTTP 200 rejection; the message text is from a 2026-07 live rejection.
KIS_ORDER_REJECTED = {"rt_cd": "1", "msg1": "주문가능금액을 초과 했습니다"}


class _FakeHTTPResponse:
    def __init__(self, payload: dict | bytes, headers: dict | None = None) -> None:
        self._body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://kis.invalid/uapi", code, "error", Message(), io.BytesIO(body))


class KisOrderOutcomeTest(unittest.TestCase):
    """LIVE-002: an order POST whose reply was lost is 'outcome unknown', never a plain failure."""

    def _call(self, effect: object, *, method: str = "POST", headers: dict | None = None) -> dict:
        from live_common import kis_base

        request = urllib.request.Request("https://kis.invalid/uapi", data=b"{}" if method == "POST" else None, method=method)
        with patch.object(kis_base.urllib.request, "urlopen", side_effect=effect), patch.object(kis_base.time, "sleep"):
            return kis_base._read_json_response(request, response_headers=headers)

    def test_post_outcomes(self) -> None:
        from live_common.kis_base import KISError, KISOutcomeUnknownError

        rate_limit = json.dumps({"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}).encode()
        # Gateway error bodies as logged in 2026-11 (the first with HTTP 403, the second with HTTP 500 on a
        # balance query): gateway errors carry rt_cd too, but do not show whether an order was processed.
        gateway_error = json.dumps({"error_description": "서버 에러가 발생했습니다.", "error_code": "EGW00002"}).encode()
        gateway_routing = json.dumps({"rt_cd": "1", "msg_cd": "EGW00300", "msg1": "Gateway 라우팅 오류가 발생했습니다."}).encode()
        unknown = {
            "read timeout": TimeoutError("The read operation timed out"),
            "closed without reply": http.client.RemoteDisconnected("Remote end closed connection without response"),
            "reset after send": ConnectionResetError(10054, "connection reset"),
            "gateway 500 server error": _http_error(500, gateway_error),
            "gateway 500 routing error": _http_error(500, gateway_routing),
            "gateway timeout page": _http_error(504, b"<html>Gateway Time-out</html>"),
            "unreadable 200": [_FakeHTTPResponse(b"<html>maintenance</html>")],
        }
        for name, effect in unknown.items():
            with self.subTest(name):
                with self.assertRaises(KISOutcomeUnknownError):
                    self._call(effect)
        definite = {
            "connection refused": urllib.error.URLError(ConnectionRefusedError(10061, "refused")),
            "rate limit 500": _http_error(500, rate_limit),
            "gateway 403": _http_error(403, gateway_error),
            "rejected 200": [_FakeHTTPResponse(KIS_ORDER_REJECTED)],
        }
        for name, effect in definite.items():
            with self.subTest(name):
                with self.assertRaises(KISError) as caught:
                    self._call(effect)
                self.assertNotIsInstance(caught.exception, KISOutcomeUnknownError)
        self.assertEqual(self._call([_FakeHTTPResponse(KIS_ORDER_OK)])["output"]["ODNO"], "0006469700")

    def test_get_keeps_transport_errors_and_returns_headers(self) -> None:
        with self.assertRaises(TimeoutError):
            self._call(TimeoutError("timed out"), method="GET")
        headers: dict = {}
        payload = self._call([_FakeHTTPResponse({"rt_cd": "0", "output1": []}, {"tr_cont": "M"})], method="GET", headers=headers)
        self.assertEqual((payload["rt_cd"], headers["tr_cont"]), ("0", "M"))

    def test_unanswered_token_request_is_a_plain_failure(self) -> None:
        from live_common import kis_base

        with tempfile.TemporaryDirectory() as directory:

            class Client(kis_base.KISBaseClient):
                def _token_cache_path(self) -> Path:
                    return Path(directory) / "token.json"

            client = Client(kis_base.KISConfig("live", "key", "secret", "12345678", "01", "https://kis.invalid"))
            with patch.object(kis_base.urllib.request, "urlopen", side_effect=TimeoutError("timed out")):
                with self.assertRaises(kis_base.KISError) as caught:
                    client.issue_access_token(force_refresh=True)
        self.assertNotIsInstance(caught.exception, kis_base.KISOutcomeUnknownError)


class OpenOrderCheckTest(unittest.TestCase):
    """LIVE-002: orders still working at the broker, read from the real order-list fields."""

    def test_kr_working_orders(self) -> None:
        from kr_stock_live.trading import check_fills

        today = "20261202"
        unreadable = {
            key: value
            for key, value in _kr_row("0006500005", "069500", ord_dt=today, ord_qty=5, ccld_qty=0, rmn_qty=5).items()
            if key != "rmn_qty"
        }
        rows = [
            dict(_kr_row("0006500001", "069500", ord_dt=today, ord_qty=5, ccld_qty=2, rmn_qty=3), sll_buy_dvsn_cd="02"),
            _kr_row("0006500002", "069500", ord_dt=today, ord_qty=5, ccld_qty=5, rmn_qty=0),
            _kr_row("0006500003", "069500", ord_dt=today, ord_qty=5, ccld_qty=1, rmn_qty=0, cncl=4),
            # Yesterday's regular-session order with quantity left has ended.
            _kr_row("0006400000", "446690", ord_dt="20261201", ord_qty=10, ccld_qty=4, rmn_qty=6),
            unreadable,
        ]
        working = check_fills.working_orders(rows, today=today)
        self.assertEqual([order["order_no"] for order in working], ["0006500001", "0006500005"])
        self.assertEqual((working[0]["symbol"], working[0]["side"], working[0]["open_qty"]), ("069500", "buy", 3.0))
        self.assertIsNone(working[1]["open_qty"])

    def test_us_working_orders(self) -> None:
        from us_stock_live.trading import check_fills

        rows = [
            dict(_kis_row("0030200001", "ERX", ord_qty=3, ccld_qty=0, nccs_qty=3, status="전송"), sll_buy_dvsn_cd="01"),
            _kis_row("0030200002", "IBB", ord_qty=1, ccld_qty=1, nccs_qty=0, status="완료"),
            _kis_row("0030200003", "UYM", ord_qty=9, ccld_qty=0, nccs_qty=0, status="완료", reject="DFD 주문종료 취소"),
            _kis_row("0030200004", "ROM", ord_qty=4, ccld_qty=1, nccs_qty=3, status="접수"),
        ]
        working = check_fills.working_orders(rows)
        self.assertEqual([order["order_no"] for order in working], ["0030200001", "0030200004"])
        self.assertEqual((working[0]["side"], working[0]["open_qty"], working[0]["status_name"]), ("sell", 3.0, "전송"))

    def test_kr_query_reads_today_and_more_pages(self) -> None:
        from kr_stock_live.trading import check_fills

        calls: list[dict] = []

        class Client:
            def domestic_order_history(self, **kwargs: object) -> dict:
                calls.append(kwargs)
                kwargs["response_headers"]["tr_cont"] = "M"
                row = _kr_row("1", "069500", ord_dt="20261202", ord_qty=5, ccld_qty=5, rmn_qty=0)
                return {"rt_cd": "0", "output1": [row], "output2": {}}

        check = check_fills.query_open_orders(Client(), today="20261202")
        self.assertEqual((calls[0]["start_date"], calls[0]["end_date"], calls[0]["fill_filter"]), ("20261202", "20261202", "00"))
        self.assertTrue(check["more_pages"])
        self.assertEqual(check["working_orders"], [])

    def test_us_query_covers_local_and_us_dates_on_every_exchange(self) -> None:
        from us_stock_live.trading import check_fills

        row = _kis_row("0030200001", "ERX", ord_qty=3, ccld_qty=0, nccs_qty=3, status="전송")
        calls: list[dict] = []

        class Client:
            def overseas_order_history(self, **kwargs: object) -> dict:
                calls.append(kwargs)
                kwargs["response_headers"]["tr_cont"] = "D"
                return {"rt_cd": "0", "output": [dict(row)]}  # the NASD query also returns AMEX orders

        with patch.object(check_fills.time, "sleep"):
            check = check_fills.query_open_orders(Client(), exchange_codes=["AMEX", "amex", ""], now=datetime(2026, 12, 2, 0, 10))
        self.assertEqual(sorted(call["exchange_code"] for call in calls), ["AMEX", "NASD"])
        self.assertEqual({(call["start_date"], call["end_date"]) for call in calls}, {("20261201", "20261202")})
        self.assertFalse(check["more_pages"])
        self.assertEqual([order["order_no"] for order in check["working_orders"]], ["0030200001"])


def _kr_sell_plan(root: Path) -> Path:
    profile = root / "profile.json"
    write_json(profile, {"kis": {"account_profile": "default"}})
    plan = root / "20261202_091010_sell_plan.json"
    rows = [
        {"symbol": symbol, "action": "sell", "order_qty": qty, "price_krw": 10000.0, "price_tick_unit": 5}
        for symbol, qty in (("069500", 3), ("446690", 2), ("395270", 4))
    ]
    write_json(
        plan,
        {
            "plan_id": "plan_test",
            "plan_hash": "hash",
            "profile_json": str(profile),
            "phase": "sell",
            "rebalance_allowed": True,
            "last_change_timestamp": "2026-11-28",
            "rows": rows,
        },
    )
    return plan


class KrExecutePlanSafetyTest(unittest.TestCase):
    """LIVE-002 (domestic): the report is on disk around every order; unknown outcomes stop the run."""

    def _run(self, directory: str, *, outcomes: list, history_rows: tuple = (), history_error: BaseException | None = None,
             tr_cont: str = "D", execute: bool = True) -> dict:
        from kr_stock_live.trading import execute_plan

        root = Path(directory)
        plan = _kr_sell_plan(root)
        report_path = root / "20261202_091012_sell_execution.json"
        seen: list[list[str]] = []
        orders: list[dict] = []

        class Client:
            def __init__(self, config: object) -> None:
                pass

            def issue_access_token(self) -> str:
                return "token"

            def domestic_order_history(self, **kwargs: object) -> dict:
                if history_error is not None:
                    raise history_error
                kwargs["response_headers"]["tr_cont"] = tr_cont
                return {"rt_cd": "0", "output1": list(history_rows), "output2": {}}

            def domestic_order(self, **kwargs: object) -> dict:
                seen.append([order["status"] for order in read_json(report_path)["submitted_orders"]])
                orders.append(kwargs)
                outcome = outcomes[len(orders) - 1]
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

        argv = ["execute_plan.py", "--plan-json", str(plan), "--state-json", str(root / "state.json"),
                "--output-json", str(report_path), "--order-style", "market"]
        if execute:
            argv += ["--execute", "--confirm-live", "--ignore-market-hours"]
        with patch.object(sys, "argv", argv), patch.object(execute_plan, "KRKISClient", Client), patch.object(
            execute_plan, "load_kr_kis_config", return_value=SimpleNamespace(env="live")
        ), patch("live_common.order_submission.time.sleep"), contextlib.redirect_stdout(io.StringIO()):
            try:
                code: object = execute_plan.main()
            except KeyboardInterrupt:
                code = "interrupted"
        state_path = root / "state.json"
        return {
            "code": code,
            "report": read_json(report_path),
            "seen": seen,
            "orders": orders,
            "state": read_json(state_path) if state_path.exists() else None,
        }

    def test_lost_reply_stops_sending_and_each_step_is_on_disk(self) -> None:
        from live_common.kis_base import KISOutcomeUnknownError

        lost = KISOutcomeUnknownError("KIS reply lost after sending: TimeoutError: The read operation timed out")
        with tempfile.TemporaryDirectory() as directory:
            result = self._run(directory, outcomes=[dict(KIS_ORDER_OK), lost, dict(KIS_ORDER_OK)])
        report = result["report"]
        self.assertEqual(result["code"], 1)
        # Before each order left, the report on disk already named it.
        self.assertEqual(result["seen"], [["sending"], ["submitted", "sending"]])
        self.assertEqual(len(result["orders"]), 2)  # the third order was not sent
        self.assertEqual([order["status"] for order in report["submitted_orders"]], ["submitted", "uncertain"])
        self.assertEqual(report["submitted_orders"][0]["order_no"], "0006469700")
        self.assertEqual((report["submission_status"], report["stopped_reason"], report["unsent_order_count"]),
                         ("stopped", "order_outcome_unknown", 1))
        self.assertEqual(report["open_order_check"]["status"], "clear")
        self.assertEqual(result["state"]["plans"]["plan_test"]["status"], "submitted")

    def test_hard_stop_leaves_the_order_marked_sending(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = self._run(directory, outcomes=[dict(KIS_ORDER_OK), KeyboardInterrupt()])
        self.assertEqual(result["code"], "interrupted")
        self.assertEqual([order["status"] for order in result["report"]["submitted_orders"]], ["submitted", "sending"])
        self.assertEqual(result["report"]["submission_status"], "submitting")

    def test_working_order_at_broker_blocks_every_order(self) -> None:
        today = datetime.now().strftime("%Y%m%d")
        working = _kr_row("0006500001", "069500", ord_dt=today, ord_qty=3, ccld_qty=0, rmn_qty=3)
        with tempfile.TemporaryDirectory() as directory:
            result = self._run(directory, outcomes=[], history_rows=(working,))
        report = result["report"]
        self.assertEqual((result["code"], result["orders"], report["submitted_orders"]), (2, [], []))
        self.assertEqual(report["blocked_reasons"], ["open_orders_at_broker"])
        self.assertEqual(report["open_order_check"]["working_orders"][0]["order_no"], "0006500001")
        self.assertIsNone(result["state"])

    def test_unreadable_or_incomplete_order_list_blocks(self) -> None:
        cases = (({"history_error": TimeoutError("timed out")}, "open_order_check_failed"),
                 ({"tr_cont": "M"}, "open_order_check_incomplete"))
        for kwargs, reason in cases:
            with self.subTest(reason), tempfile.TemporaryDirectory() as directory:
                result = self._run(directory, outcomes=[], **kwargs)
            self.assertEqual((result["code"], result["orders"], result["report"]["blocked_reason"]), (2, [], reason))

    def test_dry_run_sends_nothing_and_skips_the_check(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = self._run(directory, outcomes=[], history_error=AssertionError("must not query"), execute=False)
        self.assertEqual(result["code"], 0)
        self.assertEqual([order["status"] for order in result["report"]["submitted_orders"]], ["dry_run"] * 3)
        self.assertNotIn("open_order_check", result["report"])
        self.assertIsNone(result["state"])


class UsExecutePlanSafetyTest(unittest.TestCase):
    """LIVE-002 (overseas): same records and checks with the overseas order list."""

    def _run(self, directory: str, *, outcomes: list, history_rows: tuple = ()) -> dict:
        from us_stock_live.trading import execute_plan

        root = Path(directory)
        profile = root / "profile.json"
        write_json(profile, {"kis": {"default_balance_exchange": "AMEX", "symbols": {"QQQ": {"balance_exchange": "NASD"}}}})
        plan = root / "20261202_234110_buy_plan.json"
        write_json(
            plan,
            {
                "plan_id": "plan_us",
                "profile_json": str(profile),
                "phase": "buy",
                "rebalance_allowed": True,
                "last_change_timestamp": "2026-11-28",
                "rows": [
                    {"symbol": "ERX", "action": "buy", "order_qty": 3, "price_usd": 95.0},
                    {"symbol": "QQQ", "action": "buy", "order_qty": 1, "price_usd": 500.0},
                ],
            },
        )
        report_path = root / "20261202_234112_buy_execution.json"
        exchanges: list[str] = []
        orders: list[dict] = []

        class Client:
            def __init__(self, config: object) -> None:
                pass

            def issue_access_token(self) -> str:
                return "token"

            def overseas_order_history(self, **kwargs: object) -> dict:
                exchanges.append(str(kwargs["exchange_code"]))
                kwargs["response_headers"]["tr_cont"] = "D"
                return {"rt_cd": "0", "output": list(history_rows)}

            def overseas_order(self, **kwargs: object) -> dict:
                orders.append(kwargs)
                outcome = outcomes[len(orders) - 1]
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

        argv = ["execute_plan.py", "--plan-json", str(plan), "--state-json", str(root / "state.json"),
                "--output-json", str(report_path), "--execute", "--confirm-live", "--ignore-market-hours"]
        with patch.object(sys, "argv", argv), patch.object(execute_plan, "KISClient", Client), patch.object(
            execute_plan, "load_kis_config", return_value=SimpleNamespace(env="live")
        ), patch("live_common.order_submission.time.sleep"), contextlib.redirect_stdout(io.StringIO()):
            code = execute_plan.main()
        return {"code": code, "report": read_json(report_path), "exchanges": exchanges, "orders": orders}

    def test_unexpected_failure_after_send_counts_as_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = self._run(directory, outcomes=[RuntimeError("failed after the request left")])
        self.assertEqual(result["code"], 1)
        self.assertEqual(len(result["orders"]), 1)
        self.assertEqual([order["status"] for order in result["report"]["submitted_orders"]], ["uncertain"])
        # This plan has no equity, so the order guard itself failed: that is recorded and the order was still sent.
        self.assertEqual(result["report"]["order_guard"]["status"], "error")
        self.assertEqual(sorted(set(result["exchanges"])), ["AMEX", "NASD"])

    def test_working_order_at_broker_blocks_every_order(self) -> None:
        working = _kis_row("0030200001", "ERX", ord_qty=3, ccld_qty=0, nccs_qty=3, status="전송")
        with tempfile.TemporaryDirectory() as directory:
            result = self._run(directory, outcomes=[], history_rows=(working,))
        self.assertEqual((result["code"], result["orders"]), (2, []))
        self.assertEqual(result["report"]["blocked_reasons"], ["open_orders_at_broker"])


class AutoRunnerSubmissionRecordTest(unittest.TestCase):
    """LIVE-002: the runner records a submission before it starts and recovers when it was cut off."""

    ARGS = SimpleNamespace(execute=True, confirm_live=True, ignore_market_hours=False, order_style="limit",
                           limit_buffer_pct=0.0, sleep_seconds=0.0)

    def _new_phase(self, auto: object, directory: str, statuses: list[str]) -> tuple[bool, list[str], dict, list]:
        run_dir = Path(directory)
        plan = run_dir / "plan.json"
        write_json(plan, {"rebalance_allowed": True, "rows": [{"symbol": "069500", "action": "sell", "order_qty": 3}]})
        state_path = run_dir / "auto_state.json"
        phases_on_disk: list[str] = []

        def fake_execution(command: list[str], *, report_path: Path, execute: bool) -> int:
            phases_on_disk.append(read_json(state_path)["phase"])
            entries = [{"symbol": "069500", "side": "sell", "qty": 3, "status": status} for status in statuses]
            write_json(report_path, {"submitted_orders": entries})
            return 1

        auto_state: dict = {"phase": "idle"}
        with patch.object(auto, "_build_plan", return_value=plan), patch.object(
            auto, "_run_execution_command", side_effect=fake_execution
        ), patch.object(auto, "_write_report") as write_report:
            stopped = auto._run_new_phase(
                phase="sell",
                profile_json=run_dir / "profile.json",
                state_json=run_dir / "state.json",
                auto_state=auto_state,
                auto_state_path=state_path,
                run_dir=run_dir,
                args=self.ARGS,
            )
        return stopped, phases_on_disk, read_json(state_path), [call.args[1] for call in write_report.call_args_list]

    def test_submission_is_marked_before_orders_and_unknown_outcomes_stop(self) -> None:
        for auto in (kr_auto, us_auto):
            with self.subTest(runner=auto.market.folder), tempfile.TemporaryDirectory() as directory:
                stopped, on_disk, state, reports = self._new_phase(auto, directory, ["submitted", "uncertain"])
                self.assertTrue(stopped)
                self.assertEqual(on_disk, ["sell_submitting"])
                self.assertEqual((state["phase"], state["sell_submit_status"], state["reason"]),
                                 ("sell_submitted", "partial_submitted", "sell_orders_uncertain"))
            with self.subTest(runner=auto.market.folder, only_unknown=True), tempfile.TemporaryDirectory() as directory:
                stopped, _, state, reports = self._new_phase(auto, directory, ["uncertain"])
                self.assertEqual((state["phase"], state["sell_submit_status"], state["reason"]),
                                 ("idle", "uncertain", "sell_orders_uncertain"))
                self.assertEqual((reports[-1]["action"], reports[-1]["reason"]), ("blocked", "sell_orders_uncertain"))

    def test_report_with_only_unknown_outcomes_does_not_crash_the_runner(self) -> None:
        done = subprocess.CompletedProcess(["execute_plan.py"], 1, stdout="{}", stderr="")
        for auto in (kr_auto, us_auto):
            with self.subTest(runner=auto.market.folder), tempfile.TemporaryDirectory() as directory:
                report = Path(directory) / "execution.json"
                write_json(report, {"submitted_orders": [{"status": "uncertain"}]})
                with patch.object(stock_runner.subprocess, "run", return_value=done), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(auto._run_execution_command(["x"], report_path=report, execute=True), 1)
                # Definite failures only still stop the runner as before.
                write_json(report, {"submitted_orders": [{"status": "error"}]})
                with patch.object(stock_runner.subprocess, "run", return_value=done), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(subprocess.CalledProcessError):
                        auto._run_execution_command(["x"], report_path=report, execute=True)

    def _resume(self, auto: object, directory: str, entries: list[dict] | None) -> tuple[list[str], dict]:
        """main() after a run that stopped in sell_submitting; entries=None leaves no execution report."""
        run_dir = Path(directory)
        execution = run_dir / "20261202_091012_sell_execution.json"
        if entries is not None:
            write_json(execution, {"submission_status": "submitting", "submitted_orders": entries})
        write_json(run_dir / "auto_state.json", {"phase": "sell_submitting", "sell_execution": str(execution)})
        phases: list[str] = []

        def fake_new_phase(*, phase: str, **_: object) -> bool:
            phases.append(phase)
            return False

        argv = ["run_auto_rebalance.py", "--execute", "--run-dir", str(run_dir), "--state-json", str(run_dir / "s.json")]
        with patch.object(sys, "argv", argv), patch.object(
            auto, "resolve_profile_reference", return_value=(run_dir / "profile.json", None)
        ), patch.object(auto, "_update_cache"), patch.object(auto, "_run_new_phase", side_effect=fake_new_phase), patch.object(
            auto, "_write_report"
        ), patch.object(auto, "_handle_pending_with_retries") as pending, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(auto.main(), 0)
        pending.assert_not_called()
        return phases, read_json(run_dir / "auto_state.json")

    def test_interrupted_submission_is_recorded_then_planned_again(self) -> None:
        for auto in (kr_auto, us_auto):
            with self.subTest(runner=auto.market.folder), tempfile.TemporaryDirectory() as directory:
                phases, state = self._resume(auto, directory, [{"symbol": "069500", "side": "sell", "qty": 3, "status": "sending"}])
                self.assertEqual(phases, ["sell", "buy"])
                self.assertEqual(state["interrupted_submission"]["phase"], "sell")
                self.assertTrue(state["interrupted_submission"]["execution"].endswith("20261202_091012_sell_execution.json"))

    def test_run_stopped_before_its_first_order_is_not_flagged(self) -> None:
        for auto in (kr_auto, us_auto):
            for entries in (None, []):
                with self.subTest(runner=auto.market.folder, report=entries), tempfile.TemporaryDirectory() as directory:
                    phases, state = self._resume(auto, directory, entries)
                    self.assertEqual(phases, ["sell", "buy"])
                    self.assertNotIn("interrupted_submission", state)


class PreviewRunDirTest(unittest.TestCase):
    """LIVE-008: a preview must not replace the pending state of the live run folder."""

    def test_preview_leaves_the_live_pending_state_alone(self) -> None:
        for auto, market in ((kr_auto, "kr_stock_live"), (us_auto, "us_stock_live")):
            with self.subTest(runner=auto.market.folder), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                live_dir = root / market / ".cache" / "runs" / "profile" / "auto"
                pending = {"phase": "sell_submitted", "sell_execution": "x_sell_execution.json", "sell_submit_status": "submitted"}
                write_json(live_dir / "auto_state.json", pending)
                plan = root / "plan.json"
                write_json(plan, {"rebalance_allowed": True, "rows": [{"symbol": "069500", "action": "sell", "order_qty": 3}]})

                def fake_execution(command: list[str], *, report_path: Path, execute: bool) -> int:
                    write_json(report_path, {"submitted_orders": [{"symbol": "069500", "side": "sell", "qty": 3, "status": "dry_run"}]})
                    return 0

                argv = ["run_auto_rebalance.py", "--state-json", str(root / "state.json"), "--skip-cache-update"]
                with patch.object(sys, "argv", argv), patch.object(stock_runner, "ROOT_DIR", root), patch.object(
                    auto, "resolve_profile_reference", return_value=(root / "profile.json", None)
                ), patch.object(auto, "_build_plan", return_value=plan), patch.object(
                    auto, "_run_execution_command", side_effect=fake_execution
                ), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(auto.main(), 0)
                self.assertEqual(read_json(live_dir / "auto_state.json"), pending)
                self.assertEqual(sorted(path.name for path in live_dir.iterdir()), ["auto_state.json"])
                preview_state = read_json(live_dir.parent / "preview" / "auto_state.json")
                self.assertEqual((preview_state["phase"], preview_state["execute"]), ("dry_run", False))

    def test_run_folders(self) -> None:
        from live_common import notify_live_result as notify

        profile = Path("configs/profile.json")
        for auto in (kr_auto, us_auto):
            with self.subTest(runner=auto.market.folder):
                self.assertEqual(auto._run_dir(profile, "", execute=True).name, "auto")
                self.assertEqual(auto._run_dir(profile, "", execute=False).name, "preview")
                self.assertEqual(auto._run_dir(profile, str(Path.cwd() / "chosen"), execute=False).name, "chosen")
        self.assertEqual(notify._run_dir("kr", profile, "preview").name, "preview")
        self.assertEqual(notify._run_dir("us", profile, "live").name, "auto")
        self.assertEqual(notify._run_dir("us", profile).name, "auto")


class LiveNotificationSubmissionSafetyTest(unittest.TestCase):
    """LIVE-002 messages: blocked by working orders, unknown outcomes, interrupted runs."""

    RUN_TS = LiveNotificationMessageTest.RUN_TS
    _message = LiveNotificationMessageTest._message
    assert_no_money = LiveNotificationMessageTest.assert_no_money

    def test_open_orders_at_broker_are_listed(self) -> None:
        name = "20261120_234109_buy_execution.json"
        files = {
            name: {
                "submitted_orders": [],
                "blocked_reason": "open_orders_at_broker",
                "open_order_check": {"working_orders": [{"symbol": "ERX", "side": "sell", "open_qty": 3.0, "order_no": "1"}]},
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            report = {"action": "blocked", "phase": "buy", "reason": "open_orders_at_broker",
                      "execution": str(Path(directory) / "run" / name)}
            message = self._message(directory, report=report, files=files)
        self.assertTrue(message.startswith("⚠️ 해외 주식 · 미체결 주문 있음 · 주문 보류"))
        self.assertIn("미체결  ERX 매도 3주", message)
        self.assertIn("할 일  한투 앱에서 미체결 주문 확인", message)
        self.assert_no_money(message)

    def test_unknown_outcome_is_flagged(self) -> None:
        files = {
            "20261120_234109_sell_execution.json": {
                "submitted_orders": [
                    {"symbol": "UYM", "side": "sell", "qty": 9, "order_no": "1", "status": "submitted"},
                    {"symbol": "ERX", "side": "sell", "qty": 3, "status": "uncertain", "error": "KIS reply lost after sending"},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            blocked = self._message(directory, report={"action": "blocked", "reason": "sell_orders_uncertain"}, files=files)
        with tempfile.TemporaryDirectory() as directory:
            submitted = self._message(directory, report={"action": "submitted", "reason": "sell_orders_uncertain"}, files=files)
        self.assertTrue(blocked.startswith("⚠️ 해외 주식 · 주문 접수 확인 필요"))
        self.assertTrue(submitted.startswith("⚠️ 해외 주식 · 주문 제출"))
        for message in (blocked, submitted):
            self.assertIn("매도  UYM 9주 · ERX 3주 (접수 확인 필요)", message)
            self.assertIn("다음 실행은 증권사 주문 내역을 먼저 확인합니다", message)
            self.assertIn("할 일  한투 앱에서 주문 확인", message)
            self.assert_no_money(message)

    def test_interrupted_run_is_mentioned(self) -> None:
        files = {"auto_state.json": {"phase": "idle", "interrupted_submission": {"phase": "sell"}}}
        with tempfile.TemporaryDirectory() as directory:
            message = self._message(directory, report={"action": "noop", "reason": "no_sell_or_buy_orders"}, files=files)
        self.assertTrue(message.startswith("⚠️ 해외 주식 · 매매 없음"))
        self.assertIn("이전 실행이 주문 도중 멈췄습니다", message)
        self.assertIn("할 일  한투 앱에서 주문 확인", message)


if __name__ == "__main__":
    unittest.main()
