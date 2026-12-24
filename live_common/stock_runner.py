"""Scheduled rebalance run shared by the KR and US stock accounts.

One run: finish what an earlier run left pending, update the cache, sell, then buy with the cash
that is there, and record the signal change as executed once the holdings match the plan.
Each market's trading/run_auto_rebalance.py only fills in StockMarket; the plan, submission and
fill check run as that market's own scripts.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from live_common import live_folder
from live_common.order_submission import planned_orders
from live_common.completion import finish_without_buy_orders, record_completion
from live_common.state import UNCERTAIN_ORDER_STATUSES, read_json, write_json
from live_common.target_weights import _resolve_path

ROOT_DIR = Path(__file__).resolve().parents[1]
MAX_CLOSED_UNFILLED_REPLANS = 3


@dataclass(frozen=True)
class StockMarket:
    """What differs between the accounts."""

    folder: str  # kr_stock_live or us_stock_live
    type_prefix: str  # start of the "type" value in every saved file
    currency: str  # krw or usd: ending of option names and plan fields
    default_min_order: float
    default_profile_json: Path
    money: Callable[[float], str]
    resolve_profile_reference: Callable[[Path], tuple[Path, dict[str, Any] | None]]
    state_path_for_profile: Callable[[Path], Path]
    plan_buffer_flag: str
    order_style_option: bool = False
    clear_pending_switch: Callable[[Path], None] | None = None


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT_DIR))
    except ValueError:
        return str(path)


def _auto_state_path(run_dir: Path) -> Path:
    return run_dir / "auto_state.json"


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    payload = read_json(path)
    if not isinstance(payload, dict):
        raise ValueError(f"Auto state file must contain a JSON object: {path}")
    return payload


def _py_command(script: str, *args: str) -> list[str]:
    return [sys.executable, script, *args]


def _try_last_json(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if not text:
        return None
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            return json.loads(text[index:])
        except json.JSONDecodeError:
            continue
    return None


def _maybe_num_arg(command: list[str], flag: str, value: float | None) -> None:
    if value is not None:
        command.extend([flag, str(value)])


def _execution_order_date(execution_path: Path) -> str:
    """Local order date from the execution report name (<YYYYMMDD>_<HHMMSS>_<phase>_execution.json)."""
    prefix = execution_path.name[:8]
    try:
        datetime.strptime(prefix, "%Y%m%d")
    except ValueError:
        return ""
    return prefix


def _submitted_orders(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        order
        for order in report.get("submitted_orders", [])
        if str(order.get("status") or "").lower() == "submitted"
    ]


def _dry_or_submitted_orders(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        order
        for order in report.get("submitted_orders", [])
        if str(order.get("status") or "").lower() in {"submitted", "dry_run"}
    ]


def _uncertain_orders(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        order
        for order in report.get("submitted_orders", [])
        if str(order.get("status") or "").lower() in UNCERTAIN_ORDER_STATUSES
    ]


def _pending_execution_path(auto_state: dict[str, Any], phase: str) -> Path | None:
    key = f"{phase}_execution"
    value = auto_state.get(key)
    if not value:
        return None
    return _resolve_path(str(value))


class StockRunner:
    def __init__(self, market: StockMarket) -> None:
        self.market = market
        self.resolve_profile_reference = market.resolve_profile_reference

    def build_parser(self) -> argparse.ArgumentParser:
        unit = self.market.currency
        parser = argparse.ArgumentParser(description=f"Scheduler-safe rebalance runner ({self.market.folder}).")
        parser.add_argument(
            "--profile-json", default=str(self.market.default_profile_json), help="Live or active profile JSON path."
        )
        parser.add_argument("--state-json", default="", help="Optional rebalance state JSON path.")
        parser.add_argument(
            "--run-dir",
            default="",
            help=f"Optional output dir. Defaults to {self.market.folder}/.cache/runs/<profile>/auto with --execute "
            "and .../preview without it.",
        )
        parser.add_argument(f"--equity-{unit}", type=float, default=None, help="Equity override for plan generation.")
        parser.add_argument(f"--cash-{unit}", type=float, default=None, help="Cash override for plan generation.")
        parser.add_argument(f"--min-order-{unit}", type=float, default=self.market.default_min_order)
        parser.add_argument(
            "--bootstrap-policy",
            choices=["empty-account", "always", "never"],
            default="empty-account",
            help="Initial state handling. Use always only for an explicit profile switch or manual alignment.",
        )
        parser.add_argument("--execute", action="store_true", help="Submit real KIS orders. Omit for dry-run.")
        parser.add_argument("--confirm-live", action="store_true", help="Required for KIS_ENV=live execution.")
        parser.add_argument("--ignore-market-hours", action="store_true")
        if self.market.order_style_option:
            parser.add_argument("--order-style", choices=["limit", "market"], default="limit")
        parser.add_argument("--limit-buffer-pct", type=float, default=0.0)
        parser.add_argument("--sleep-seconds", type=float, default=1.2)
        parser.add_argument("--fill-lookback-days", type=int, default=3)
        parser.add_argument("--skip-cache-update", action="store_true")
        parser.add_argument(
            "--auto-finalize",
            action="store_true",
            help="After a submitted buy phase is fully filled, mark the signal change executed.",
        )
        parser.add_argument(
            "--reset-pending",
            action="store_true",
            help="Clear auto pending state before running. Use only after manual inspection.",
        )
        parser.add_argument(
            "--continue-after-sell",
            action="store_true",
            help="After submitting sells, wait for fills and continue to buy in the same run when fully filled.",
        )
        parser.add_argument(
            "--continue-after-buy",
            action="store_true",
            help="After submitting buys, wait for fills and auto-finalize in the same run when fully filled.",
        )
        parser.add_argument("--fill-wait-seconds", type=float, default=20.0)
        parser.add_argument("--fill-retry-count", type=int, default=5)
        return parser

    def _state_json(self, profile_json: Path, explicit: str) -> Path:
        return _resolve_path(explicit) if explicit else self.market.state_path_for_profile(profile_json)

    def _run_dir(self, profile_json: Path, explicit: str, *, execute: bool) -> Path:
        if explicit:
            return _resolve_path(explicit)
        # A preview keeps its own state and reports, so it never replaces a live run's pending state (LIVE-008).
        return ROOT_DIR / self.market.folder / ".cache" / "runs" / profile_json.stem / ("auto" if execute else "preview")

    def _write_auto_state(self, path: Path, payload: dict[str, Any]) -> None:
        payload.setdefault("type", f"{self.market.type_prefix}_auto_state_v1")
        payload["updated_at"] = datetime.now().isoformat(timespec="seconds")
        write_json(path, payload)

    def _run(self, command: list[str], *, allow_exit_2: bool = False) -> int:
        result = subprocess.run(command, cwd=ROOT_DIR, capture_output=True, text=True)
        if result.returncode == 2 and allow_exit_2:
            self._print_command_summary(result)
            return result.returncode
        if result.returncode == 0:
            self._print_command_summary(result)
        else:
            if result.stdout:
                print(result.stdout.strip())
            if result.stderr:
                print(result.stderr.strip(), file=sys.stderr)
        result.check_returncode()
        return result.returncode

    def _run_execution_command(self, command: list[str], *, report_path: Path, execute: bool) -> int:
        result = subprocess.run(command, cwd=ROOT_DIR, capture_output=True, text=True)
        if result.returncode in {0, 2}:
            self._print_command_summary(result)
            return result.returncode
        if result.returncode == 1 and report_path.exists():
            try:
                report = read_json(report_path)
            except (OSError, json.JSONDecodeError):
                report = {}
            submitted = _submitted_orders(report) if execute else _dry_or_submitted_orders(report)
            if submitted or (execute and _uncertain_orders(report)):
                self._print_command_summary(result)
                return result.returncode
        if result.stdout:
            print(result.stdout.strip())
        if result.stderr:
            print(result.stderr.strip(), file=sys.stderr)
        result.check_returncode()
        return result.returncode

    def _print_command_summary(self, result: subprocess.CompletedProcess[str]) -> None:
        payload = _try_last_json(result.stdout or "")
        if payload:
            print(self._summary_line(payload))
            return
        lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
        if lines:
            print(lines[-1])
        if result.stderr:
            err_lines = [line for line in result.stderr.splitlines() if line.strip()]
            if err_lines:
                print(err_lines[-1], file=sys.stderr)

    def _summary_line(self, payload: dict[str, Any]) -> str:
        payload_type = payload.get("type")
        unit, money = self.market.currency, self.market.money
        if payload_type == f"{self.market.type_prefix}_rebalance_plan_v1":
            return (
                "plan "
                f"phase={payload.get('phase')} "
                f"allowed={payload.get('rebalance_allowed')}({payload.get('rebalance_reason')}) "
                f"orders={len(planned_orders(payload))} "
                f"buy={money(float(payload.get(f'planned_buy_notional_{unit}') or 0))} "
                f"sell={money(float(payload.get(f'planned_sell_notional_{unit}') or 0))}"
            )
        if payload_type == f"{self.market.type_prefix}_execution_report_v1":
            return (
                "execution "
                f"phase={payload.get('phase')} "
                f"execute={payload.get('execute')} "
                f"orders={len(payload.get('orders', []))} "
                f"submitted={len(payload.get('submitted_orders', []))} "
                f"blocked={payload.get('blocked_reasons') or payload.get('blocked_reason')}"
            )
        if payload_type == f"{self.market.type_prefix}_fill_report_v1":
            return (
                "fills "
                f"execution={payload.get('execution_report_id')} "
                f"submitted={payload.get('submitted_order_count')} "
                f"full={payload.get('fully_filled_count')} "
                f"all_full={payload.get('all_submitted_orders_fully_filled')} "
                f"weak={payload.get('weak_match_used')}"
            )
        if payload_type == f"{self.market.type_prefix}_auto_report_v1":
            return f"auto action={payload.get('action')} reason={payload.get('reason')} phase={payload.get('phase')}"
        return json.dumps(payload, ensure_ascii=False)

    def _plan_command(
        self,
        *,
        phase: str,
        profile_json: Path,
        state_json: Path,
        plan_path: Path,
        args: argparse.Namespace,
    ) -> list[str]:
        unit = self.market.currency
        command = _py_command(
            f"{self.market.folder}/trading/rebalance_plan.py",
            "--profile-json",
            str(profile_json),
            "--state-json",
            str(state_json),
            "--phase",
            phase,
            f"--min-order-{unit}",
            str(getattr(args, f"min_order_{unit}")),
            "--bootstrap-policy",
            args.bootstrap_policy,
            "--sleep-seconds",
            str(args.sleep_seconds),
            *self._order_style_args(args),
            self.market.plan_buffer_flag,
            str(args.limit_buffer_pct),
            "--output-json",
            str(plan_path),
            "--format",
            "json",
        )
        if args.execute:
            command.extend(["--save-plan", str(plan_path)])
        _maybe_num_arg(command, f"--equity-{unit}", getattr(args, f"equity_{unit}"))
        _maybe_num_arg(command, f"--cash-{unit}", getattr(args, f"cash_{unit}"))
        return command

    def _order_style_args(self, args: argparse.Namespace) -> list[str]:
        return ["--order-style", args.order_style] if self.market.order_style_option else []

    def _execute_command(
        self,
        *,
        plan_path: Path,
        state_json: Path,
        report_path: Path,
        args: argparse.Namespace,
    ) -> list[str]:
        command = _py_command(
            f"{self.market.folder}/trading/execute_plan.py",
            "--plan-json",
            str(plan_path),
            "--state-json",
            str(state_json),
            "--output-json",
            str(report_path),
            *self._order_style_args(args),
            "--limit-buffer-pct",
            str(args.limit_buffer_pct),
            "--sleep-seconds",
            str(args.sleep_seconds),
        )
        if args.execute:
            command.append("--execute")
        if args.confirm_live:
            command.append("--confirm-live")
        if args.ignore_market_hours:
            command.append("--ignore-market-hours")
        return command

    def _fill_command(self, *, execution_path: Path, output_path: Path, args: argparse.Namespace) -> list[str]:
        # Query all order rows (not filled-only) so day-end expired or cancelled orders are
        # visible, and start at the order date so the order stays in the window on later days.
        command = _py_command(
            f"{self.market.folder}/trading/check_fills.py",
            "--execution-json",
            str(execution_path),
            "--fill-filter",
            "00",
            "--sleep-seconds",
            str(args.sleep_seconds),
            "--output-json",
            str(output_path),
        )
        order_date = _execution_order_date(execution_path)
        if order_date:
            command.extend(["--start-date", order_date, "--end-date", datetime.now().strftime("%Y%m%d")])
        else:
            command.extend(["--lookback-days", str(args.fill_lookback_days)])
        return command

    def _update_cache(self, profile_json: Path, *, skip: bool) -> None:
        if skip:
            print("skip_cache_update=True")
            return
        self._run(_py_command(f"{self.market.folder}/data/update_cache.py", "--profile-json", str(profile_json)))

    def _build_plan(self, phase: str, *, profile_json: Path, state_json: Path, run_dir: Path, args: argparse.Namespace) -> Path:
        path = run_dir / f"{_stamp()}_{phase}_plan.json"
        self._run(self._plan_command(phase=phase, profile_json=profile_json, state_json=state_json, plan_path=path, args=args))
        return path

    def _execute_plan(self, *, plan_path: Path, execution_path: Path, state_json: Path, args: argparse.Namespace) -> Path:
        self._run_execution_command(
            self._execute_command(plan_path=plan_path, state_json=state_json, report_path=execution_path, args=args),
            report_path=execution_path,
            execute=bool(args.execute),
        )
        return execution_path

    def _recover_interrupted_submission(self, *, phase: str, auto_state: dict[str, Any], auto_state_path: Path) -> str:
        """The previous run stopped while submitting orders (LIVE-002).

        Orders it sent are filled (and part of current holdings), ended, or still working at the
        broker. execute_plan.py reads the broker's order list before the first new order and
        orders nothing while any order works, so planning again from holdings cannot repeat one.
        """
        side = phase.split("_", 1)[0]
        execution = str(auto_state.get(f"{side}_execution") or "")
        try:
            entries = (_load_json(_resolve_path(execution)) if execution else {}).get("submitted_orders") or []
        except (OSError, ValueError):
            entries = None  # Unreadable: assume orders may have been sent.
        auto_state["phase"] = "idle"
        if entries == []:
            # The run stopped before its first order (for example at the token request or the check).
            auto_state["reason"] = f"{side}_submission_not_started"
        else:
            auto_state["interrupted_submission"] = {
                "phase": side,
                "execution": execution,
                "detected_at": datetime.now().isoformat(timespec="seconds"),
            }
            auto_state["reason"] = f"{side}_submission_interrupted"
        self._write_auto_state(auto_state_path, auto_state)
        return "idle"

    def _check_fills(self, phase: str, *, execution_path: Path, run_dir: Path, args: argparse.Namespace) -> Path:
        path = run_dir / f"{_stamp()}_{phase}_fills.json"
        self._run(self._fill_command(execution_path=execution_path, output_path=path, args=args), allow_exit_2=True)
        return path

    def _write_report(self, run_dir: Path, payload: dict[str, Any]) -> None:
        payload.setdefault("type", f"{self.market.type_prefix}_auto_report_v1")
        payload["created_at"] = datetime.now().isoformat(timespec="seconds")
        report_path = run_dir / "latest_auto_report.json"
        write_json(report_path, payload)
        print(self._summary_line(payload))
        print(f"report={_rel(report_path)}")

    def _handle_pending(
        self,
        *,
        phase: str,
        auto_state: dict[str, Any],
        auto_state_path: Path,
        run_dir: Path,
        state_json: Path,
        args: argparse.Namespace,
    ) -> str:
        execution_path = _pending_execution_path(auto_state, phase)
        if execution_path is None or not execution_path.exists():
            auto_state["phase"] = "idle"
            auto_state["reason"] = f"missing_{phase}_execution_report"
            self._write_auto_state(auto_state_path, auto_state)
            self._write_report(run_dir, {"action": "blocked", "phase": phase, "reason": auto_state["reason"]})
            return "stop"

        fills_path = self._check_fills(phase, execution_path=execution_path, run_dir=run_dir, args=args)
        fills = read_json(fills_path)
        auto_state[f"{phase}_fills"] = _rel(fills_path)
        if (
            not fills.get("all_submitted_orders_fully_filled")
            and fills.get("all_submitted_orders_closed")
            and not fills.get("weak_match_used")
        ):
            # Every submitted order has ended at the broker (day-end expiry, cancel or reject)
            # and at least one left quantity unfilled. Nothing is working, so a new plan from
            # current holdings and cash cannot duplicate an order.
            replans = int(auto_state.get(f"{phase}_closed_unfilled_replans") or 0) + 1
            if replans > MAX_CLOSED_UNFILLED_REPLANS:
                auto_state["reason"] = f"{phase}_orders_closed_unfilled_replan_limit"
                self._write_auto_state(auto_state_path, auto_state)
                raise RuntimeError(
                    f"{phase} orders ended unfilled after {MAX_CLOSED_UNFILLED_REPLANS} replans; "
                    "pending order state was preserved for manual review"
                )
            auto_state[f"{phase}_closed_unfilled_replans"] = replans
            auto_state["phase"] = "idle"
            auto_state["reason"] = f"{phase}_orders_closed_unfilled_replan"
            self._write_auto_state(auto_state_path, auto_state)
            self._write_report(
                run_dir,
                {
                    "action": "replan",
                    "phase": phase,
                    "reason": auto_state["reason"],
                    "fills": _rel(fills_path),
                    "closed_unfilled_count": fills.get("closed_unfilled_count"),
                    "replan_count": replans,
                },
            )
            return "replan"

        if not fills.get("all_submitted_orders_fully_filled") or fills.get("weak_match_used"):
            auto_state["reason"] = f"{phase}_orders_not_confirmed_filled"
            self._write_auto_state(auto_state_path, auto_state)
            self._write_report(
                run_dir,
                {
                    "action": "wait",
                    "phase": phase,
                    "reason": auto_state["reason"],
                    "fills": _rel(fills_path),
                },
            )
            return "stop"

        if str(auto_state.get(f"{phase}_submit_status") or "") == "partial_submitted":
            auto_state["phase"] = "idle"
            auto_state["reason"] = f"{phase}_partial_filled_replan_required"
            self._write_auto_state(auto_state_path, auto_state)
            self._write_report(
                run_dir,
                {
                    "action": "replan",
                    "phase": phase,
                    "reason": auto_state["reason"],
                    "fills": _rel(fills_path),
                },
            )
            return "stop"

        if phase == "sell":
            auto_state.pop("sell_closed_unfilled_replans", None)
            auto_state["unsettled_sell_plan"] = auto_state.get("sell_plan")
            auto_state["phase"] = "idle"
            auto_state["reason"] = "sell_filled"
            self._write_auto_state(auto_state_path, auto_state)
            return "continue_buy"

        if phase == "buy":
            if not args.auto_finalize:
                auto_state["reason"] = "buy_filled_waiting_auto_finalize_flag"
                self._write_auto_state(auto_state_path, auto_state)
                self._write_report(
                    run_dir,
                    {
                        "action": "wait",
                        "phase": phase,
                        "reason": auto_state["reason"],
                        "fills": _rel(fills_path),
                    },
                )
                return "stop"
            buy_plan = _resolve_path(str(auto_state.get("buy_plan") or ""))
            record_completion(buy_plan, state_json, note="auto_rebalance_filled")
            auto_state.pop("unsettled_sell_plan", None)
            auto_state.pop("sell_closed_unfilled_replans", None)
            auto_state.pop("buy_closed_unfilled_replans", None)
            auto_state["phase"] = "done"
            auto_state["reason"] = "buy_filled_marked_executed"
            self._write_auto_state(auto_state_path, auto_state)
            self._write_report(run_dir, {"action": "finalized", "phase": phase, "reason": auto_state["reason"]})
            return "stop"

        return "stop"

    def _handle_pending_with_retries(
        self,
        *,
        phase: str,
        auto_state: dict[str, Any],
        auto_state_path: Path,
        run_dir: Path,
        state_json: Path,
        args: argparse.Namespace,
        wait_before_first: bool,
    ) -> str:
        attempts = max(int(args.fill_retry_count), 1)
        for attempt in range(attempts):
            if args.fill_wait_seconds > 0 and (wait_before_first or attempt > 0):
                time.sleep(args.fill_wait_seconds)
            result = self._handle_pending(
                phase=phase,
                auto_state=auto_state,
                auto_state_path=auto_state_path,
                run_dir=run_dir,
                state_json=state_json,
                args=args,
            )
            if result != "stop":
                return result
            if str(auto_state.get("reason") or "") != f"{phase}_orders_not_confirmed_filled":
                return result
        raise RuntimeError(
            f"{phase} orders were not confirmed fully filled after {attempts} attempts; "
            "pending order state was preserved"
        )

    def _maybe_continue_buy_after_submission(
        self,
        *,
        auto_state: dict[str, Any],
        auto_state_path: Path,
        run_dir: Path,
        state_json: Path,
        args: argparse.Namespace,
    ) -> None:
        if args.execute and args.continue_after_buy and str(auto_state.get("phase") or "") == "buy_submitted":
            self._handle_pending_with_retries(
                phase="buy",
                auto_state=auto_state,
                auto_state_path=auto_state_path,
                run_dir=run_dir,
                state_json=state_json,
                args=args,
                wait_before_first=True,
            )

    def _run_new_phase(
        self,
        *,
        phase: str,
        profile_json: Path,
        state_json: Path,
        auto_state: dict[str, Any],
        auto_state_path: Path,
        run_dir: Path,
        args: argparse.Namespace,
    ) -> bool:
        plan_path = self._build_plan(phase, profile_json=profile_json, state_json=state_json, run_dir=run_dir, args=args)
        plan = read_json(plan_path)
        auto_state[f"{phase}_plan"] = _rel(plan_path)

        orders = planned_orders(plan)
        if not plan.get("rebalance_allowed"):
            auto_state["phase"] = "idle"
            auto_state["reason"] = str(plan.get("rebalance_reason"))
            self._write_auto_state(auto_state_path, auto_state)
            self._write_report(run_dir, {"action": "noop", "phase": phase, "reason": auto_state["reason"]})
            return True
        if not orders:
            auto_state["reason"] = f"no_{phase}_orders"
            self._write_auto_state(auto_state_path, auto_state)
            return False

        execution_path = run_dir / f"{_stamp()}_{phase}_execution.json"
        auto_state[f"{phase}_execution"] = _rel(execution_path)
        if args.execute:
            # Saved before any order leaves, so a run that stops during submission is seen by the next one.
            auto_state["phase"] = f"{phase}_submitting"
            auto_state["reason"] = f"{phase}_orders_submitting"
            self._write_auto_state(auto_state_path, auto_state)
        self._execute_plan(plan_path=plan_path, execution_path=execution_path, state_json=state_json, args=args)
        execution = read_json(execution_path)
        submitted = _submitted_orders(execution) if args.execute else _dry_or_submitted_orders(execution)
        errors = [
            order
            for order in execution.get("submitted_orders", [])
            if str(order.get("status") or "").lower() == "error"
        ]
        uncertain = _uncertain_orders(execution) if args.execute else []
        auto_state[f"{phase}_submitted_count"] = len(submitted)
        auto_state[f"{phase}_error_count"] = len(errors)
        auto_state[f"{phase}_uncertain_count"] = len(uncertain)
        if not submitted:
            auto_state["phase"] = "idle"
            if uncertain:
                # The next run reads the broker's order list before ordering again.
                auto_state["reason"] = f"{phase}_orders_uncertain"
                auto_state[f"{phase}_submit_status"] = "uncertain"
            else:
                auto_state["reason"] = execution.get("blocked_reason") or "no_orders_submitted"
                auto_state[f"{phase}_submit_status"] = "blocked"
            self._write_auto_state(auto_state_path, auto_state)
            self._write_report(
                run_dir,
                {
                    "action": "blocked",
                    "phase": phase,
                    "reason": auto_state["reason"],
                    "execution": _rel(execution_path),
                },
            )
            return True

        if args.execute:
            auto_state["phase"] = f"{phase}_submitted"
            if errors or uncertain:
                # Wait for the submitted orders, then plan again; never continue to the next phase.
                auto_state[f"{phase}_submit_status"] = "partial_submitted"
                auto_state["reason"] = f"{phase}_orders_uncertain" if uncertain else f"{phase}_orders_partial_submitted"
            else:
                auto_state[f"{phase}_submit_status"] = "submitted"
                auto_state["reason"] = f"{phase}_orders_submitted"
        else:
            auto_state["phase"] = "dry_run"
            auto_state[f"{phase}_submit_status"] = "dry_run"
            auto_state["reason"] = f"{phase}_orders_dry_run"
        self._write_auto_state(auto_state_path, auto_state)
        self._write_report(
            run_dir,
            {
                "action": "submitted" if args.execute else "dry_run",
                "phase": phase,
                "reason": auto_state["reason"],
                "execution": _rel(execution_path),
            },
        )
        return True

    def _apply_pending_switch(
        self, args: argparse.Namespace, *, profile_reference: Path, profile_json: Path, state_json: Path,
        active_profile: dict[str, Any] | None,
    ) -> None:
        """A requested profile switch starts from missing state; end the request once it was carried out."""
        pending_switch = (active_profile or {}).get("pending_switch") or {}
        pending_profile_json = str(pending_switch.get("profile_json") or "")
        if self.market.clear_pending_switch is None or not pending_profile_json:
            return
        if _resolve_path(pending_profile_json) != profile_json:
            return
        if _load_json(state_json).get("last_executed_change_timestamp"):
            self.market.clear_pending_switch(profile_reference)
        elif args.bootstrap_policy == "empty-account":
            args.bootstrap_policy = str(pending_switch.get("bootstrap_policy") or "always")

    def main(self) -> int:
        args = self.build_parser().parse_args()
        if args.execute:
            live_folder.require_live_folder()
        profile_reference = _resolve_path(args.profile_json)
        profile_json, active_profile = self.resolve_profile_reference(profile_reference)
        state_json = self._state_json(profile_json, args.state_json)
        self._apply_pending_switch(
            args, profile_reference=profile_reference, profile_json=profile_json, state_json=state_json,
            active_profile=active_profile,
        )
        run_dir = self._run_dir(profile_json, args.run_dir, execute=bool(args.execute))
        run_dir.mkdir(parents=True, exist_ok=True)
        auto_state_path = _auto_state_path(run_dir)
        auto_state = {} if args.reset_pending else _load_json(auto_state_path)
        auto_state.update(
            {
                "profile_json": _rel(profile_json),
                "profile_reference": _rel(profile_reference),
                "state_json": _rel(state_json),
                "run_dir": _rel(run_dir),
                "execute": bool(args.execute),
            }
        )
        run = {
            "auto_state": auto_state,
            "auto_state_path": auto_state_path,
            "run_dir": run_dir,
            "state_json": state_json,
            "args": args,
        }

        phase = str(auto_state.get("phase") or "idle")
        auto_state.pop("interrupted_submission", None)
        if args.execute and phase in {"sell_submitting", "buy_submitting"}:
            phase = self._recover_interrupted_submission(
                phase=phase, auto_state=auto_state, auto_state_path=auto_state_path
            )
        if args.execute and phase == "sell_submitted":
            pending_result = self._handle_pending_with_retries(phase="sell", wait_before_first=False, **run)
            if pending_result == "stop":
                return 0
            if pending_result == "continue_buy":
                self._update_cache(profile_json, skip=args.skip_cache_update)
                return self._buy(profile_json=profile_json, after_sell=True, **run)
            # "replan": the sell orders ended unfilled; plan again from current holdings below.
        elif args.execute and phase == "buy_submitted":
            if self._handle_pending_with_retries(phase="buy", wait_before_first=False, **run) != "replan":
                return 0
            # "replan": the buy orders ended unfilled; plan again from current holdings below.

        self._update_cache(profile_json, skip=args.skip_cache_update)

        # Sell first. If there is nothing to sell, the runner can immediately size buys
        # with current cash; if sells are submitted, the next scheduler tick waits for fills.
        if not self._run_new_phase(phase="sell", profile_json=profile_json, **run):
            return self._buy(profile_json=profile_json, after_sell=False, **run)
        if args.execute and args.continue_after_sell and str(auto_state.get("phase") or "") == "sell_submitted":
            # "replan" here means the just-submitted sells ended unfilled; the state is idle and
            # the next scheduled run plans again instead of looping in this run.
            if self._handle_pending_with_retries(phase="sell", wait_before_first=True, **run) == "continue_buy":
                self._update_cache(profile_json, skip=args.skip_cache_update)
                return self._buy(profile_json=profile_json, after_sell=True, **run)
        return 0

    def _buy(
        self,
        *,
        profile_json: Path,
        after_sell: bool,
        auto_state: dict[str, Any],
        auto_state_path: Path,
        run_dir: Path,
        state_json: Path,
        args: argparse.Namespace,
    ) -> int:
        """Run the buy phase; without orders, record the signal change if the target is already held."""
        run = {
            "auto_state": auto_state,
            "auto_state_path": auto_state_path,
            "run_dir": run_dir,
            "state_json": state_json,
            "args": args,
        }
        if self._run_new_phase(phase="buy", profile_json=profile_json, **run):
            self._maybe_continue_buy_after_submission(**run)
            return 0
        if not after_sell:
            # Holdings already match the target, so earlier unfilled-order replans are settled.
            auto_state.pop("sell_closed_unfilled_replans", None)
            auto_state.pop("buy_closed_unfilled_replans", None)
        report = finish_without_buy_orders(
            auto_state,
            after_sell=after_sell,
            record=bool(args.execute and args.auto_finalize),
            state_path=state_json,
            resolve_path=_resolve_path,
        )
        self._write_auto_state(auto_state_path, auto_state)
        self._write_report(run_dir, report)
        return 0
