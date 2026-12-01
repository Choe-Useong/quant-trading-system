#!/usr/bin/env python3
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


KIS_REAL_BASE_URL = "https://openapi.koreainvestment.com:9443"
KIS_PAPER_BASE_URL = "https://openapivts.koreainvestment.com:29443"
TOKEN_EXPIRY_SAFETY_SECONDS = 300
KIS_RETRYABLE_MSG_CODES = {"EGW00201", "EGW00215"}
KIS_RETRY_DELAYS_SECONDS = (1.5, 3.0, 5.0)


@dataclass(frozen=True)
class KISConfig:
    env: str
    app_key: str
    app_secret: str
    account_no: str
    account_product_code: str
    base_url: str


class KISError(RuntimeError):
    pass


class KISOutcomeUnknownError(KISError):
    """A POST that KIS may have processed although no usable reply arrived (LIVE-002).

    Raised when the connection fails or times out after the request was sent, when the reply
    is not readable JSON, or when a 5xx reply is not a definite rejection (a gateway timeout
    page, or a gateway EGW error other than a rate limit). For an order this means the order
    may exist at the broker.
    """


def redacted_account(config: KISConfig) -> str:
    return f"{config.account_no[:2]}******-{config.account_product_code}"


def _is_retryable_kis_payload(payload: dict[str, Any]) -> bool:
    msg_code = str(payload.get("msg_cd") or "").strip()
    return msg_code in KIS_RETRYABLE_MSG_CODES


def _is_retryable_kis_body(body: str) -> bool:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return any(code in body for code in KIS_RETRYABLE_MSG_CODES)
    return isinstance(payload, dict) and _is_retryable_kis_payload(payload)


def _is_definite_rejection_body(body: str) -> bool:
    """A 5xx body showing that KIS rejected the request: a rate limit or a business result.

    Other gateway (EGW) errors, such as "server error" or "routing error", come with rt_cd too
    but leave open whether the order reached the order system, so they are not definite.
    """
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False
    code = str(payload.get("msg_cd") or payload.get("error_code") or "").strip().upper()
    if code in KIS_RETRYABLE_MSG_CODES:
        return True  # throttled before processing
    if code.startswith("EGW"):
        return False
    return bool(str(payload.get("rt_cd") or "").strip())


def _read_json_response(
    req: urllib.request.Request,
    timeout: int = 30,
    *,
    response_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Send one KIS request and return the JSON body.

    POST requests are never retried. A POST whose outcome is unknown raises
    KISOutcomeUnknownError; a definite rejection or a failure before the request was sent
    raises KISError. GET transport errors raised while reading the reply are re-raised as they
    are. ``response_headers`` receives the reply headers (lower-case names) when given.
    """
    method = req.get_method().upper()
    retry_get = method == "GET"
    is_post = method == "POST"
    for attempt in range(len(KIS_RETRY_DELAYS_SECONDS) + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
                if response_headers is not None:
                    response_headers.clear()
                    response_headers.update({key.lower(): value for key, value in response.headers.items()})
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except (OSError, http.client.HTTPException):
                body = ""
            if retry_get and attempt < len(KIS_RETRY_DELAYS_SECONDS) and _is_retryable_kis_body(body):
                time.sleep(KIS_RETRY_DELAYS_SECONDS[attempt])
                continue
            if is_post and exc.code >= 500 and not _is_definite_rejection_body(body):
                raise KISOutcomeUnknownError(f"KIS HTTP {exc.code} without a definite rejection: {body[:500]}") from exc
            raise KISError(f"KIS HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            # urlopen raises URLError while connecting or sending, so the request did not arrive whole.
            raise KISError(f"KIS request failed: {exc}") from exc
        except (OSError, http.client.HTTPException, UnicodeDecodeError) as exc:
            # Raised while waiting for or reading the reply: the request was sent and may have been processed.
            if is_post:
                raise KISOutcomeUnknownError(f"KIS reply lost after sending: {type(exc).__name__}: {exc}") from exc
            raise
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            if is_post:
                raise KISOutcomeUnknownError(f"KIS returned non-JSON response: {raw[:500]}") from exc
            raise KISError(f"KIS returned non-JSON response: {raw[:500]}") from exc
        if str(payload.get("rt_cd", "0")) not in {"0", ""}:
            if retry_get and attempt < len(KIS_RETRY_DELAYS_SECONDS) and _is_retryable_kis_payload(payload):
                time.sleep(KIS_RETRY_DELAYS_SECONDS[attempt])
                continue
            message = payload.get("msg1") or payload.get("msg_cd") or payload
            raise KISError(f"KIS API error: {message}")
        return payload
    raise KISError("KIS request failed after retries")


class KISBaseClient:
    def __init__(self, config: KISConfig):
        self.config = config
        self._access_token: str | None = None
        self._access_token_expires_at: float | None = None

    @property
    def is_live(self) -> bool:
        return self.config.env == "live"

    def _token_cache_path(self) -> Path:
        raise NotImplementedError("KISBaseClient subclasses must define _token_cache_path")

    def _load_cached_token(self) -> str | None:
        cache_path = self._token_cache_path()
        if not cache_path.exists():
            return None
        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        token = str(payload.get("access_token", "")).strip()
        expires_at = float(payload.get("expires_at", 0.0) or 0.0)
        if not token or expires_at <= time.time() + TOKEN_EXPIRY_SAFETY_SECONDS:
            return None
        self._access_token = token
        self._access_token_expires_at = expires_at
        return token

    def _write_cached_token(self, token: str, expires_at: float) -> None:
        cache_path = self._token_cache_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "env": self.config.env,
            "account": redacted_account(self.config),
            "access_token": token,
            "expires_at": expires_at,
            "saved_at": time.time(),
        }
        cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def issue_access_token(self, *, force_refresh: bool = False) -> str:
        if not force_refresh:
            cached = self._load_cached_token()
            if cached:
                return cached

        body = json.dumps(
            {
                "grant_type": "client_credentials",
                "appkey": self.config.app_key,
                "appsecret": self.config.app_secret,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.config.base_url}/oauth2/tokenP",
            data=body,
            headers={
                "content-type": "application/json; charset=utf-8",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            payload = _read_json_response(req)
        except KISOutcomeUnknownError as exc:
            # No order is involved; an unanswered token request is a plain failure.
            raise KISError(f"KIS token request failed: {exc}") from exc
        token = str(payload.get("access_token", "")).strip()
        if not token:
            raise KISError("KIS token response did not include access_token")
        self._access_token = token
        expires_in = float(payload.get("expires_in", 86400) or 86400)
        expires_at = time.time() + max(expires_in, 0.0)
        self._access_token_expires_at = expires_at
        self._write_cached_token(token, expires_at)
        return token

    def _token(self) -> str:
        if (
            not self._access_token
            or not self._access_token_expires_at
            or self._access_token_expires_at <= time.time() + TOKEN_EXPIRY_SAFETY_SECONDS
        ):
            return self.issue_access_token()
        return self._access_token

    def _headers(self, tr_id: str) -> dict[str, str]:
        return {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {self._token()}",
            "appkey": self.config.app_key,
            "appsecret": self.config.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }

    def get(
        self,
        path: str,
        tr_id: str,
        params: dict[str, Any],
        *,
        response_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        query = urllib.parse.urlencode({key: value for key, value in params.items() if value is not None})
        url = f"{self.config.base_url}{path}"
        if query:
            url = f"{url}?{query}"
        req = urllib.request.Request(url, headers=self._headers(tr_id), method="GET")
        return _read_json_response(req, response_headers=response_headers)

    def post(self, path: str, tr_id: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.config.base_url}{path}"
        data = json.dumps(
            {key: value for key, value in body.items() if value is not None},
            separators=(",", ":"),
        ).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self._headers(tr_id), method="POST")
        return _read_json_response(req)
