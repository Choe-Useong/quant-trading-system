"""One Gemini request for operations notes (morning brief summary, unknown-error explanation).

The model only writes text for a person to read. Nothing here touches orders, targets or
state files, and generate() never raises: when the call is off, over the daily limit, slow,
rejected or answers oddly, it returns LlmResult(text=None, reason=...) and the caller sends
its rule-based message alone.

Prompts are redacted (live_common.redact) and refused when anything sensitive-looking is
left, because the free tier may use requests for training.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from live_common.env import ROOT_DIR, load_dotenv
from live_common.redact import find_leftovers, redact_text

CONFIG_PATH = ROOT_DIR / "configs" / "live" / "ops_assistant_v2.json"
USAGE_PATH = ROOT_DIR / "live" / ".cache" / "ops" / "llm_usage.json"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

DEFAULT_LLM: dict[str, Any] = {
    "provider": "gemini",
    "api_key_env": "GEMINI_API_KEY",
    "model": "gemini-3.5-flash-lite",
    "timeout_seconds": 20,
    "max_calls_per_day": 10,
    "max_input_chars": 6000,
    "max_output_tokens": 800,
    "temperature": 0.2,
    # gemini-2.5 models accept thinkingBudget 0; gemini-3.5-flash-lite rejects it (HTTP 400). None = not sent.
    "thinking_budget": None,
}


@dataclass(frozen=True)
class LlmResult:
    text: str | None
    reason: str


def load_ops_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def llm_settings(config: dict[str, Any] | None = None) -> dict[str, Any]:
    config = load_ops_config() if config is None else config
    return {**DEFAULT_LLM, **(config.get("llm") or {})}


def _provider(settings: dict[str, Any]) -> str:
    load_dotenv()
    # LLM_PROVIDER in the environment wins; an empty value turns every call off (tests set it).
    override = os.environ.get("LLM_PROVIDER")
    if override is not None:
        return override.strip().lower()
    return str(settings.get("provider") or "").strip().lower()


def _reserve_call(limit: int, usage_path: Path, today: str) -> bool:
    """Count one call for today; False when today's limit is used up."""
    try:
        usage = json.loads(usage_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        usage = {}
    calls = int(usage.get("calls") or 0) if isinstance(usage, dict) and usage.get("date") == today else 0
    if calls >= limit:
        return False
    try:
        usage_path.parent.mkdir(parents=True, exist_ok=True)
        temp = usage_path.with_suffix(".tmp")
        temp.write_text(json.dumps({"date": today, "calls": calls + 1}), encoding="utf-8")
        temp.replace(usage_path)
    except OSError:
        return False
    return True


def _answer_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    candidates = payload.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(str(part.get("text") or "") for part in parts if isinstance(part, dict)).strip()


def generate(
    prompt: str,
    *,
    config: dict[str, Any] | None = None,
    usage_path: Path = USAGE_PATH,
    today: str | None = None,
) -> LlmResult:
    settings = llm_settings(config)
    provider = _provider(settings)
    if not provider:
        return LlmResult(None, "llm_disabled")
    if provider != "gemini":
        return LlmResult(None, f"unsupported_provider:{provider}")
    key = os.getenv(str(settings["api_key_env"]), "").strip()
    if not key:
        return LlmResult(None, "api_key_missing")
    text = redact_text(prompt)[: int(settings["max_input_chars"])]
    leftovers = find_leftovers(text)
    if leftovers:
        return LlmResult(None, "redaction_leftover:" + ",".join(leftovers))
    if not _reserve_call(int(settings["max_calls_per_day"]), usage_path, today or date.today().isoformat()):
        return LlmResult(None, "daily_limit")

    generation: dict[str, Any] = {
        "temperature": float(settings["temperature"]),
        "maxOutputTokens": int(settings["max_output_tokens"]),
    }
    if settings.get("thinking_budget") is not None:
        generation["thinkingConfig"] = {"thinkingBudget": int(settings["thinking_budget"])}
    body = {"contents": [{"role": "user", "parts": [{"text": text}]}], "generationConfig": generation}
    request = urllib.request.Request(
        GEMINI_URL.format(model=settings["model"]),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=float(settings["timeout_seconds"])) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return LlmResult(None, f"http_{exc.code}")
    except Exception as exc:  # noqa: BLE001 - timeouts, connection and decode errors: the caller falls back
        return LlmResult(None, f"error:{type(exc).__name__}")
    answer = _answer_text(payload)
    if not answer:
        return LlmResult(None, "empty_response")
    return LlmResult(answer, "ok")


def prompt_text(value: Any, default: str) -> str:
    """A prompt from the config: a string or a list of lines joined by newlines.

    Missing or empty gives default. The result ends with one blank line so the data that
    follows (brief, error and log) starts on its own paragraph.
    """
    if isinstance(value, list):
        text = "\n".join(str(line) for line in value)
    elif isinstance(value, str):
        text = value
    else:
        text = ""
    text = text.strip()
    return text + "\n\n" if text else default


# Instructions only: {system} and {task} are filled in, then the error and the log follow.
# configs/live/ops_assistant_v2.json error_explain.prompt overrides it.
EXPLAIN_INSTRUCTIONS = (
    "너는 개인 자동매매 시스템의 운영 보조다. 아래는 '{system} · {task}' 실행이 실패했을 때의 오류와 로그 일부다.\n"
    "민감정보는 [NUM], [TOKEN], [ID] 같은 표시로 지워져 있다. 기존 규칙에 없는 오류라서 해석을 부탁한다.\n"
    "한국어 500자 이내로, 아래 형식만 써라.\n"
    "원인 후보\n1. ...\n2. ...\n확인할 것\n- ...\n"
    "확실하지 않은 내용은 추정이라고 밝혀라. 주문을 내거나 설정을 바꾸라는 지시는 하지 말고, "
    "로그·앱·설정 파일에서 확인할 방법을 제안하라.\n\n"
)


def explain_error_message(
    system: str,
    task: str,
    error: str,
    log_lines: list[str],
    *,
    config: dict[str, Any] | None = None,
) -> tuple[str | None, str]:
    """(Telegram message, reason) explaining an error no alert rule knows; message None when skipped."""
    config = load_ops_config() if config is None else config
    section = config.get("error_explain") or {}
    if not section.get("enabled"):
        return None, "explain_disabled"
    excerpt = [line for line in log_lines if line.strip()][-int(section.get("log_lines") or 40):]
    instructions = prompt_text(section.get("prompt"), EXPLAIN_INSTRUCTIONS)
    # replace(), not format(): an edited prompt with other braces must not break the call.
    instructions = instructions.replace("{system}", system).replace("{task}", task)
    log = "\n".join(excerpt)
    prompt = f"{instructions}오류: {error or '(오류 문장 없음)'}\n로그:\n{log}\n"
    result = generate(prompt, config=config)
    if result.text is None:
        return None, result.reason
    return f"🔎 {system} 오류 해석 (Gemini · 참고용)\n\n{result.text.strip()}"[:3900], "ok"
