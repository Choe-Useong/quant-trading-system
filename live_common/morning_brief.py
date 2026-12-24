#!/usr/bin/env python3
"""Morning brief: the last 24 hours of every live system in one Telegram message and one mail.

Read-only: it reads run logs, run reports, auto states and the Windows task list, and writes
only its own copy of the brief (live/.cache/ops/). Trading code does not import this module.
Rule-based alerts stay with notify_live_result / notify_task_result; this brief collects
what happened, what failed, what runs today and what a person has to check.

Like the existing alerts it leaves out account value, cash, prices and quantities. An
optional Gemini summary is added on top when configured; when that call fails the brief is
sent without it.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_common.llm_client import generate, load_ops_config, prompt_text
from live_common.notify import send_email, send_notification
from live_common.notify_live_result import (
    _decode_line,
    _explain_error,
    _fill_states,
    _is_uncertain,
    _last_error,
    _read_json,
    _run_orders,
    _short_error,
)
from live_common.notify_task_result import KNOWN_ERRORS
from live_common.order_guard import review_warnings

MARKER_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})( UTC)?\]\s*(.*)$")
EXIT_RE = re.compile(r"^\[(?:(candle_update|cache_build|export)_)?exit_code=(-?\d+)\]")
EXCHANGE_SUMMARY_RE = re.compile(r"\borders=(\d+) filled=(\d+) failed=(\d+)")
OUTPUT_DIR_PARTS = ("live", ".cache", "ops")
TELEGRAM_LIMIT = 3900
MAX_ORDER_WARNINGS = 5  # per system

TASK_LABELS = {
    "CoinProject 4core V2 Live": "업비트 현물",
    "CoinProject Binance Futures Live Runner": "선물 실계좌·데모",
    "CoinProject Hyperliquid Snapshot Collector": "하이퍼리퀴드 수집",
    "CoinProject KR ETF ISA Cache Update": "국내 ETF 데이터 갱신",
    "CoinProject KR Stock Cache Update": "국내 주식 데이터 갱신",
    "CoinProject KR ETF ISA Live": "국내 ETF 매매",
    "CoinProject US Stock Cache Update": "미국 ETF 데이터 갱신",
    "CoinProject US Stock Live Daily": "미국 ETF 매매",
    "CoinProject Morning Brief": "운영 브리핑",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Send the morning operations brief (Telegram + mail).")
    parser.add_argument("--config", default="", help="Ops assistant config (default configs/live/ops_assistant_v2.json).")
    parser.add_argument("--now", default="", help="Local end of the window, yyyy-MM-dd HH:mm:ss (default: now).")
    parser.add_argument("--window-hours", type=float, default=None, help="Hours covered (default from config, 24).")
    parser.add_argument("--no-llm", action="store_true", help="Leave out the Gemini summary.")
    parser.add_argument("--dry-run", action="store_true", help="Print the brief; send nothing and call no LLM.")
    return parser


# --- reading logs ---------------------------------------------------------------------------


@dataclass
class RunRecord:
    when: datetime
    exit_code: int | None  # None: no exit line (still running or cut off)
    lines: list[str] = field(default_factory=list)
    orders: int = 0
    filled: int = 0
    unfilled: int = 0
    failed: int = 0
    uncertain: int = 0
    unchecked: int = 0


def read_log_tail(path: Path, since: datetime, *, chunk_bytes: int = 4 << 20, max_bytes: int = 64 << 20) -> list[str]:
    """Decoded lines from the end of a log, reading back until a run marker before since."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    read = min(size, chunk_bytes)
    while True:
        with path.open("rb") as handle:
            handle.seek(size - read)
            raw_lines = handle.read(read).splitlines()
        if read < size:
            raw_lines = raw_lines[1:]  # first line may be cut
        lines = [_decode_line(raw).rstrip() for raw in raw_lines]
        first = next((_marker_time(line) for line in lines if _marker_time(line)), None)
        if read >= size or read >= max_bytes or (first is not None and first <= since):
            return lines
        read = min(size, read * 2)


def _marker_time(line: str) -> datetime | None:
    match = MARKER_RE.match(line)
    if not match:
        return None
    moment = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
    if match.group(2):
        moment = moment.replace(tzinfo=UTC).astimezone().replace(tzinfo=None)
    return moment


def split_runs(lines: list[str], marker_prefix: str, start: datetime, end: datetime) -> list[RunRecord]:
    """Runs whose marker text starts with marker_prefix and whose local time is in [start, end)."""
    runs: list[RunRecord] = []
    current: RunRecord | None = None
    for line in lines:
        match = MARKER_RE.match(line)
        if match:
            current = None
            moment = _marker_time(line)
            if moment and match.group(3).startswith(marker_prefix) and start <= moment < end:
                current = RunRecord(when=moment, exit_code=None)
                runs.append(current)
            continue
        if current is None:
            continue
        if line.startswith("=========="):
            current = None
            continue
        current.lines.append(line)
        exit_match = EXIT_RE.match(line)
        if exit_match:
            code = int(exit_match.group(2))
            if exit_match.group(1) is None or code != 0:
                current.exit_code = code
    return runs


def _run_error(run: RunRecord) -> str:
    """The run's own error: lines after "[exit_code=" belong to the snapshot/notify steps."""
    main_lines = []
    for line in run.lines:
        if line.startswith("[exit_code="):
            break
        main_lines.append(line)
    error = _last_error(main_lines)
    if error:
        return error
    # Optional export step after a successful update (kr_stock_live run_kr_stock_update_cache.cmd export-query).
    if "task=export_query_tables" in run.lines:
        export_lines = run.lines[run.lines.index("task=export_query_tables") + 1:]
        error = _last_error(export_lines[:next((i for i, line in enumerate(export_lines)
                                                if line.startswith("[export_exit_code=")), len(export_lines))])
        if error:
            return error
    return next(
        (line.strip() for line in reversed(main_lines) if line.startswith("abort:") or " failed: " in line),
        "",
    )


# --- systems --------------------------------------------------------------------------------


@dataclass
class SystemSummary:
    name: str
    runs: list[RunRecord]
    expected_runs: int  # in the window; 0 when not known
    hourly: bool = False
    known_issue_titles: list[str] = field(default_factory=list)
    errors: list[tuple[datetime, str, str]] = field(default_factory=list)  # (when, title, detail)
    checks: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    log_name: str = ""
    warn_codes: tuple[int, ...] = ()
    has_orders: bool = True

    @property
    def failures(self) -> list[RunRecord]:
        return [run for run in self.runs if run.exit_code not in (0, None, *self.warn_codes)]

    def counts(self) -> dict[str, int]:
        keys = ("orders", "filled", "unfilled", "failed", "uncertain", "unchecked")
        return {key: sum(getattr(run, key) for run in self.runs) for key in keys}


def _profile_run_dir(root: Path, base: str) -> Path | None:
    active = _read_json(root / base / "configs" / "active_profile.json") or {}
    profile = str(active.get("profile_json") or "").replace("\\", "/")
    if not profile:
        return None
    return root / base / ".cache" / "runs" / Path(profile).stem / "auto"


def _add_order_reviews(summary: SystemSummary, name: str, reviews: list[dict[str, Any] | None]) -> None:
    """Warnings of the check made just before orders were sent (live_common/order_guard.py)."""
    found = list(dict.fromkeys(line for review in reviews for line in review_warnings(review)))
    summary.checks += [f"{name}: {line}" for line in found[:MAX_ORDER_WARNINGS]]
    if len(found) > MAX_ORDER_WARNINGS:
        summary.checks.append(f"{name}: 주문 검사 경고 {len(found) - MAX_ORDER_WARNINGS}건 더 있음")


def _stock_system(root: Path, *, name: str, base: str, log_name: str, start: datetime, end: datetime) -> SystemSummary:
    log_path = root / base / ".cache" / "logs" / log_name
    runs = split_runs(read_log_tail(log_path, start), "mode=live", start, end)
    summary = SystemSummary(name=name, runs=runs, expected_runs=1, log_name=log_name)
    run_dir = _profile_run_dir(root, base)
    for run in runs:
        if run_dir is None:
            break
        fill_states = _fill_states(run_dir, run.when)
        for order in _run_orders(run_dir, run.when):
            run.orders += 1
            state = fill_states.get(str(order.get("order_no") or "").strip())
            if _is_uncertain(order):
                run.uncertain += 1
            elif state == "filled":
                run.filled += 1
            elif state in {"closed_unfilled", "open", "not_found"}:
                run.unfilled += 1
            else:
                run.unchecked += 1
        if run.exit_code not in (0, None):
            error = _run_error(run)
            _, title, _, todo = _explain_error(error, "주문")
            if title == "실행 실패":
                summary.errors.append((run.when, "처음 보는 오류", _short_error(error) if error else "오류 문장을 찾지 못함"))
                summary.checks.append(f"{name}: 로그 확인 ({log_name})")
            else:
                summary.errors.append((run.when, title, ""))
                if todo not in ("없음", "다음 실행도 실패하면 확인"):
                    summary.checks.append(f"{name}: {todo}")
    if run_dir:
        _add_order_reviews(summary, name, [
            (_read_json(path) or {}).get("order_guard") for path in sorted(run_dir.glob("*_execution.json"))
            if f"{start:%Y%m%d_%H%M%S}" <= path.name <= f"{end:%Y%m%d_%H%M%S}"
        ])
    counts = summary.counts()
    if counts["uncertain"]:
        summary.checks.append(f"{name}: 접수 확인이 필요한 주문 {counts['uncertain']}건 (증권사 앱 확인)")
    state = _read_json(run_dir / "auto_state.json") if run_dir else None
    phase = str((state or {}).get("phase") or "")
    if phase and phase not in {"idle", "done"}:
        summary.notes.append(f"진행 중 단계 {phase} · 다음 실행에서 이어서 처리")
    if (state or {}).get("interrupted_submission"):
        summary.checks.append(f"{name}: 이전 실행이 주문 도중 멈춤 (증권사 주문 내역 확인)")
    return summary


def _upbit_system(root: Path, start: datetime, end: datetime, hours: float) -> SystemSummary:
    log_name = "run_live_job_v2_live.log"
    runs = split_runs(read_log_tail(root / "live" / "logs" / log_name, start), "mode=live", start, end)
    for run in runs:
        run.orders = sum('"submitted": true' in line for line in run.lines)
    summary = SystemSummary(name="업비트 현물", runs=runs, expected_runs=int(hours), hourly=True, log_name=log_name)
    _task_errors(summary, "업비트 현물")
    return summary


def _task_errors(summary: SystemSummary, name: str) -> None:
    for run in summary.failures:
        error = _run_error(run)
        known = next((item for item in KNOWN_ERRORS if item[0].lower() in error.lower()), None)
        if known:
            summary.errors.append((run.when, known[1], ""))
            if known[3] not in ("없음", "계속되면 확인", "다음 실행도 실패하면 확인"):
                summary.checks.append(f"{name}: {known[3]}")
        else:
            summary.errors.append((run.when, "처음 보는 오류", _short_error(error) if error else "오류 문장을 찾지 못함"))
            summary.checks.append(f"{name}: 로그 확인 ({summary.log_name})")


def _utc_days(start: datetime, end: datetime) -> list[str]:
    first = start.astimezone(UTC).date()
    last = end.astimezone(UTC).date()
    days = []
    while first <= last:
        days.append(first.isoformat())
        first += timedelta(days=1)
    return days


def _futures_exchange_system(log_dir: Path, environment: str, name: str, start: datetime, end: datetime,
                             hours: float, days: list[str]) -> SystemSummary:
    """Hourly runs of one exchange account, read from <environment>_YYYY-MM-DD.log."""
    runs: list[RunRecord] = []
    for day in days:
        runs += split_runs(read_log_tail(log_dir / f"{environment}_{day}.log", start), f"{environment} run", start, end)
    for run in runs:
        match = next((EXCHANGE_SUMMARY_RE.search(line) for line in run.lines if EXCHANGE_SUMMARY_RE.search(line)), None)
        if match:
            run.orders, run.filled, run.failed = (int(match.group(index)) for index in (1, 2, 3))
    summary = SystemSummary(name=name, runs=runs, expected_runs=int(hours), hourly=True,
                            log_name=f"{environment}_{days[-1]}.log", warn_codes=(2,))
    _task_errors(summary, name)
    if summary.counts()["failed"]:
        summary.notes.append("체결 실패 주문은 실행 시 별도 알림으로 보냈습니다")
    return summary


def _futures_reviews(state_dir: Path, start: datetime, end: datetime) -> list[dict[str, Any]]:
    path = state_dir / "order_guard.jsonl"
    if not path.exists():
        return []
    reviews = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            review = json.loads(line)
            when = datetime.fromisoformat(review["bar_open_utc"]).timestamp()
        except (ValueError, KeyError, TypeError):
            continue  # A half-written line must not stop the brief.
        if start.timestamp() <= when <= end.timestamp():
            reviews.append(review)
    return reviews


def _futures_system(root: Path, start: datetime, end: datetime, hours: float) -> list[SystemSummary]:
    log_dir = root / "data" / "futures" / "binance" / "live" / "logs"
    days = _utc_days(start, end)
    paper_runs: list[RunRecord] = []
    for day in days:
        paper_runs += split_runs(read_log_tail(log_dir / f"paper_{day}.log", start), "paper run", start, end)
    demo = _futures_exchange_system(log_dir, "demo", "선물 데모", start, end, hours, days)
    paper = SystemSummary(name="선물 페이퍼", runs=paper_runs, expected_runs=int(hours), hourly=True,
                          log_name=f"paper_{days[-1]}.log", has_orders=False)
    _task_errors(paper, "선물 페이퍼")
    systems = [demo, paper]
    # The real-money account runs from its own profile; it is listed once that profile exists.
    live = None
    if (root / "binance_futures_live" / "configs" / "live_profile.json").exists():
        live = _futures_exchange_system(log_dir, "live", "선물 실계좌", start, end, hours, days)
        systems.insert(0, live)
    exchange_dir = root / "data" / "futures" / "binance" / "live" / "exchange"
    for environment, summary in (("live", live), ("demo", demo)):
        if summary:
            _add_order_reviews(summary, summary.name, _futures_reviews(exchange_dir / environment, start, end))
    for state_dir in sorted(exchange_dir.glob("*")):
        if (state_dir / "STOP").exists():
            summary, label = (live, "선물 실계좌") if state_dir.name == "live" and live else (demo, "선물 데모")
            summary.checks.append(f"{label}: STOP 파일로 정지 중 ({state_dir.name}) · 의도한 정지인지 확인")
    return systems


def _cache_system(root: Path, *, name: str, base: str, log_name: str, start: datetime, end: datetime) -> SystemSummary:
    lines = read_log_tail(root / base / ".cache" / "logs" / log_name, start)
    runs = split_runs(lines, "task=update_cache", start, end)
    summary = SystemSummary(name=name, runs=runs, expected_runs=1, log_name=log_name, has_orders=False)
    _task_errors(summary, name)
    return summary


# --- scheduler ------------------------------------------------------------------------------

SCHEDULE_COMMAND = (
    "Get-ScheduledTask -TaskName 'CoinProject*' | ForEach-Object { $i = $_ | Get-ScheduledTaskInfo; "
    "[pscustomobject]@{ name = $_.TaskName; state = [string]$_.State; "
    "next = $(if ($i.NextRunTime) { $i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss') } else { '' }); "
    "interval = [string]$_.Triggers[0].Repetition.Interval } } | ConvertTo-Json -Compress"
)


def read_scheduled_tasks(timeout: float = 30.0) -> list[dict[str, Any]] | None:
    """CoinProject tasks from the Windows task list (read only); None when the query fails."""
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", SCHEDULE_COMMAND],
            capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    text = _decode_line(completed.stdout).strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    items = payload if isinstance(payload, list) else [payload]
    return [item for item in items if isinstance(item, dict)]


def schedule_lines(tasks: list[dict[str, Any]] | None, now: datetime) -> tuple[list[str], list[str]]:
    """(today's runs, checks) from the task list."""
    if tasks is None:
        return ["작업 스케줄러 조회 실패"], []
    hourly, daily, checks = [], [], []
    for task in sorted(tasks, key=lambda item: str(item.get("next") or "")):
        name = TASK_LABELS.get(str(task.get("name")), str(task.get("name") or "").replace("CoinProject ", ""))
        state = str(task.get("state") or "")
        if state.lower() == "disabled":
            checks.append(f"작업 스케줄러: '{name}' 꺼짐")
            continue
        if task.get("interval"):
            hourly.append(name)
            continue
        try:
            next_run = datetime.strptime(str(task.get("next") or ""), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            checks.append(f"작업 스케줄러: '{name}' 다음 실행 시각 없음")
            continue
        if next_run < now + timedelta(hours=24):
            daily.append(f"{next_run:%H:%M} {name}")
    lines = daily[:]
    if hourly:
        lines.append("매시 " + " · ".join(hourly))
    return lines, checks


# --- message --------------------------------------------------------------------------------


def _status_icon(summary: SystemSummary) -> str:
    if summary.failures or any("로그 확인" in check or "꺼짐" in check for check in summary.checks):
        return "❌"
    if summary.checks or (summary.expected_runs and len(summary.runs) < summary.expected_runs):
        return "⚠️"
    return "✅"


def _system_line(summary: SystemSummary) -> str:
    runs = len(summary.runs)
    parts = [f"{runs}회 실행" if summary.hourly else ("실행" if runs == 1 else f"{runs}회 실행")]
    if summary.hourly and summary.expected_runs and runs < summary.expected_runs:
        parts.append(f"누락 {summary.expected_runs - runs}회")
    if summary.failures:
        parts.append(f"실패 {len(summary.failures)}")
    counts = summary.counts()
    if counts["orders"]:
        detail = []
        if counts["filled"]:
            detail.append(f"체결 {counts['filled']}")
        if counts["unfilled"]:
            detail.append(f"미체결 {counts['unfilled']}")
        if counts["failed"]:
            detail.append(f"실패 {counts['failed']}")
        if counts["uncertain"]:
            detail.append(f"확인 필요 {counts['uncertain']}")
        parts.append(f"주문 {counts['orders']}건" + (f"({', '.join(detail)})" if detail else ""))
    elif runs and summary.has_orders:
        parts.append("주문 없음")
    if not runs:
        parts = ["실행 기록 없음"]
    return f"{_status_icon(summary)} {summary.name}  " + " · ".join(parts)


def _error_lines(systems: list[SystemSummary]) -> list[str]:
    """One line per system and error kind: first time, last time and count."""
    lines = []
    for summary in systems:
        groups: dict[tuple[str, str], list[datetime]] = {}
        for when, title, detail in summary.errors:
            groups.setdefault((title, detail), []).append(when)
        for (title, detail), times in groups.items():
            span = f"{times[0]:%m/%d %H:%M}" + (f"~{times[-1]:%H:%M} {len(times)}회" if len(times) > 1 else "")
            lines.append(f"- {summary.name} {span} {title}" + (f": {detail}" if detail else ""))
    return lines


def build_brief(
    root: Path,
    now: datetime,
    hours: float,
    *,
    tasks: list[dict[str, Any]] | None,
) -> tuple[str, int]:
    """(brief text, number of checks for a person)."""
    start = now - timedelta(hours=hours)
    systems = [
        _upbit_system(root, start, now, hours),
        _stock_system(root, name="국내 ETF", base="kr_stock_live", log_name="run_kr_stock_live_auto_live.log",
                      start=start, end=now),
        _stock_system(root, name="미국 ETF", base="us_stock_live", log_name="run_us_stock_live_auto_live.log",
                      start=start, end=now),
        *_futures_system(root, start, now, hours),
        _cache_system(root, name="국내 데이터 갱신", base="kr_stock_live", log_name="run_kr_stock_update_cache.log",
                      start=start, end=now),
        _cache_system(root, name="국내 주식 데이터 갱신", base="kr_stock_live",
                      log_name="run_kr_stock_update_cache_KR_Stock.log", start=start, end=now),
        _cache_system(root, name="미국 데이터 갱신", base="us_stock_live", log_name="run_us_stock_update_cache.log",
                      start=start, end=now),
    ]
    today_lines, schedule_checks = schedule_lines(tasks, now)
    checks = [check for summary in systems for check in summary.checks] + schedule_checks
    for summary in systems:
        if not summary.runs and summary.expected_runs:
            checks.append(f"{summary.name}: 지난 {hours:g}시간 실행 기록 없음 (작업 스케줄러 확인)")
    checks = list(dict.fromkeys(checks))

    lines = [f"☀️ 운영 브리핑 {now:%m/%d %H:%M}", f"범위  {start:%m/%d %H:%M} ~ {now:%m/%d %H:%M}", ""]
    lines += [_system_line(summary) for summary in systems]
    notes = [f"- {summary.name}: {note}" for summary in systems for note in summary.notes]
    errors = _error_lines(systems)
    if errors:
        lines += ["", "오류"] + errors[:15] + ([f"- 외 {len(errors) - 15}건"] if len(errors) > 15 else [])
    if notes:
        lines += ["", "참고"] + notes
    lines += ["", "오늘 실행 예정"] + ([f"- {line}" for line in today_lines] or ["- 없음"])
    lines += ["리밸런싱 여부는 실행 시점의 신호로 정해집니다."]
    lines += ["", "확인할 일"] + ([f"- {check}" for check in checks] or ["- 없음"])
    return "\n".join(lines), len(checks)


# configs/live/ops_assistant_v2.json morning_brief.summary_prompt overrides it; the brief follows it.
SUMMARY_PROMPT = (
    "다음은 개인 자동매매 시스템의 아침 운영 브리핑이다. 민감정보는 [NUM], [TOKEN] 같은 표시로 지워져 있다.\n"
    "사람이 오늘 먼저 봐야 할 것을 중심으로 한국어 세 문장 이내로 요약하라. 문제가 없으면 '특이사항 없음'이라고만 써라.\n"
    "브리핑에 없는 사실을 지어내지 말고, 주문을 내거나 설정을 바꾸라는 지시는 하지 마라.\n\n"
)


def add_llm_summary(brief: str, config: dict[str, Any]) -> tuple[str, str]:
    prompt = prompt_text((config.get("morning_brief") or {}).get("summary_prompt"), SUMMARY_PROMPT)
    result = generate(prompt + brief, config=config)
    if result.text is None:
        return brief, result.reason
    head, _, rest = brief.partition("\n\n")
    return f"{head}\n\n요약 (Gemini)\n{result.text.strip()}\n\n{rest}", "ok"


def _subject(now: datetime, checks: int) -> str:
    status = "✅ 이상 없음" if checks == 0 else f"⚠️ 확인할 일 {checks}건"
    return f"[운영 브리핑] {now:%m/%d} {status}"


def _save_copy(root: Path, now: datetime, text: str) -> None:
    folder = root.joinpath(*OUTPUT_DIR_PARTS)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"brief_{now:%Y%m%d_%H%M}.txt").write_text(text, encoding="utf-8")


def run(
    args: argparse.Namespace,
    *,
    root: Path = ROOT_DIR,
    task_reader: Callable[[], list[dict[str, Any]] | None] = read_scheduled_tasks,
) -> int:
    config = load_ops_config(Path(args.config)) if args.config else load_ops_config()
    section = config.get("morning_brief") or {}
    now = datetime.strptime(args.now, "%Y-%m-%d %H:%M:%S") if args.now else datetime.now().replace(microsecond=0)
    hours = float(args.window_hours or section.get("window_hours") or 24)
    brief, checks = build_brief(root, now, hours, tasks=task_reader())
    llm_reason = "skipped"
    if section.get("llm_summary") and not args.no_llm and not args.dry_run:
        brief, llm_reason = add_llm_summary(brief, config)
    if args.dry_run:
        print(brief)
        return 0
    _save_copy(root, now, brief)
    channels = section.get("channels") or ["telegram"]
    sent_any = False
    if "email" in channels:
        try:
            result = send_email(_subject(now, checks), brief)
            sent_any = sent_any or result.sent
            print(f"mail_sent={result.sent} reason={result.reason}")
        except Exception as exc:  # noqa: BLE001 - fall back to Telegram below
            print(f"mail_error={type(exc).__name__}", file=sys.stderr)
    if "telegram" in channels or not sent_any:
        text = brief if len(brief) <= TELEGRAM_LIMIT else brief[: TELEGRAM_LIMIT - 20] + "\n… (전체는 메일 참고)"
        try:
            result = send_notification(text)
            print(f"telegram_sent={result.sent} reason={result.reason}")
        except Exception as exc:  # noqa: BLE001 - the brief never raises on a channel error
            print(f"telegram_error={type(exc).__name__}", file=sys.stderr)
    print(f"llm_summary={llm_reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except Exception as exc:  # noqa: BLE001 - report the brief's own failure once, then let the task show it
        print(f"brief_error={type(exc).__name__}: {exc}", file=sys.stderr)
        if not args.dry_run:
            try:
                send_notification(f"⚠️ 운영 브리핑 생성 실패 ({type(exc).__name__})\n로그  morning_brief.log")
            except Exception as notify_exc:  # noqa: BLE001 - nothing else to report to
                print(f"telegram_error={type(notify_exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
