#!/usr/bin/env python3
"""Local Gemini Quota Guard Proxy (stdlib-only, Python 3.10+).

Exposes an OpenAI-compatible HTTP endpoint on localhost that:
1. Reads Google Cloud credits / prepaid balance written by the Edge Gemini
   balance extension (`state.json` from `opencode-gemini-balance`).
2. Triggers background refreshes atomically via `request-<uuid>.json`.
3. Tracks local real-time token spend in `ledger.json` as a dual-layer guard
   against Google Cloud billing lag (including hidden reasoning tokens).
4. Blocks requests with HTTP 402 before contacting Google when:
   - Edge heartbeat is stale (when fail_closed_when_edge_offline is true)
   - Balance snapshot is unavailable
   - Effective promo balance <= stop_threshold_jpy
   - Today's estimated spend >= daily_cap_jpy (when configured > 0)
5. Reads the real Gemini API key at runtime from OpenCode config (or
   `GEMINI_API_KEY` env var) and never prints or logs secrets or bodies.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_env_base = os.environ.get("GEMINI_QUOTA_GUARD_DIR")
BASE_DIR = Path(os.path.expandvars(os.path.expanduser(_env_base))) if _env_base else Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LEDGER_PATH = BASE_DIR / "ledger.json"
LOG_PATH = BASE_DIR / "guard.log"

_DEFAULT_OPENCODE_CONFIG = str(Path.home() / ".config" / "opencode" / "opencode.jsonc")
_DEFAULT_BALANCE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")),
    "OpenCode",
    "GeminiBalance",
)

_log_lock = threading.Lock()
_ledger_lock = threading.Lock()
_config_lock = threading.Lock()
_refresh_lock = threading.Lock()

_cached_config: dict[str, Any] | None = None
_cached_config_mtime: float = -1.0
_last_refresh_trigger_ts: float = 0.0

_ISO_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$"
)
_MAX_RETENTION_SEC = 7 * 24 * 3600


def expand_path(raw: str | None, fallback: str) -> Path:
    value = raw.strip() if isinstance(raw, str) and raw.strip() else fallback
    return Path(os.path.expandvars(os.path.expanduser(value)))


def log_line(msg: str) -> None:
    now_local = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{now_local}] {msg}\n"
    with _log_lock:
        try:
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass
        if sys.stdout is not None:
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except (OSError, AttributeError):
                pass


def strip_jsonc_comments(text: str) -> str:
    """Strip // and /* */ comments and trailing commas while preserving strings."""
    text = text.lstrip("\ufeff")
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    escaped = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] not in ("\n", "\r"):
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
                continue

        out.append(ch)
        i += 1

    cleaned = "".join(out)
    result: list[str] = []
    i = 0
    n = len(cleaned)
    in_string = False
    escaped = False
    while i < n:
        ch = cleaned[i]
        if in_string:
            result.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and cleaned[j] in (" ", "\t", "\r", "\n"):
                j += 1
            if j < n and cleaned[j] in ("}", "]"):
                i += 1
                continue
        result.append(ch)
        i += 1
    return "".join(result)


def parse_iso_utc(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    m = _ISO_RE.match(raw.strip())
    if not m:
        return None
    base, frac, tz = m.groups()
    if frac:
        frac6 = (frac + "000000")[:6]
        iso = f"{base}.{frac6}{'+00:00' if tz == 'Z' else tz}"
    else:
        iso = f"{base}{'+00:00' if tz == 'Z' else tz}"
    try:
        parsed = dt.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def load_config() -> dict[str, Any]:
    global _cached_config, _cached_config_mtime
    with _config_lock:
        try:
            if not CONFIG_PATH.exists():
                raise FileNotFoundError(
                    f"Missing {CONFIG_PATH}. Copy config.example.json to config.json first."
                )
            st = CONFIG_PATH.stat()
            if _cached_config is not None and st.st_mtime == _cached_config_mtime:
                return _cached_config
            raw = CONFIG_PATH.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                _cached_config = parsed
                _cached_config_mtime = st.st_mtime
                return _cached_config
        except Exception as exc:
            if _cached_config is not None:
                return _cached_config
            raise RuntimeError(f"Failed to load {CONFIG_PATH}: {exc}") from exc
    return _cached_config or {}


def load_google_api_key(cfg: dict[str, Any]) -> str | None:
    env_key = os.environ.get("GEMINI_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    p = expand_path(cfg.get("opencode_config_path"), _DEFAULT_OPENCODE_CONFIG)
    if p.exists():
        try:
            text = p.read_text(encoding="utf-8-sig")
            data = json.loads(strip_jsonc_comments(text))
            key = (
                data.get("providers", {})
                .get("google", {})
                .get("settings", {})
                .get("apiKey")
            )
            if isinstance(key, str) and key.strip():
                return key.strip()
        except Exception as exc:
            log_line(f"WARN failed reading OpenCode config key: {type(exc).__name__}")
    return None


def read_balance_state(balance_dir: Path) -> dict[str, Any]:
    state_path = balance_dir / "state.json"
    result: dict[str, Any] = {"snapshot": None, "attempt": None, "heartbeat": None}
    try:
        raw = state_path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return result

    snap = data.get("snapshot")
    if isinstance(snap, dict):
        checked_dt = parse_iso_utc(snap.get("checkedAt"))
        promo = snap.get("promo")
        prepaid = snap.get("prepaid")
        if (
            checked_dt is not None
            and isinstance(promo, (int, float))
            and not isinstance(promo, bool)
            and isinstance(prepaid, (int, float))
            and not isinstance(prepaid, bool)
        ):
            result["snapshot"] = {
                "promo": float(promo),
                "prepaid": float(prepaid),
                "checkedAt": checked_dt.isoformat().replace("+00:00", "Z"),
                "checkedAt_dt": checked_dt,
            }

    att = data.get("attempt")
    if isinstance(att, dict):
        at_dt = parse_iso_utc(att.get("at"))
        if at_dt is not None and isinstance(att.get("status"), str):
            result["attempt"] = {
                "id": str(att.get("id") or ""),
                "status": att.get("status"),
                "error": att.get("error"),
                "at": at_dt.isoformat().replace("+00:00", "Z"),
                "at_dt": at_dt,
            }

    hb_dt = parse_iso_utc(data.get("heartbeat"))
    if hb_dt is not None:
        result["heartbeat"] = hb_dt
    return result


def trigger_refresh(cfg: dict[str, Any], force: bool = False) -> tuple[bool, str | None, str]:
    global _last_refresh_trigger_ts
    balance_dir = expand_path(cfg.get("balance_dir"), _DEFAULT_BALANCE_DIR)
    cooldown = float(cfg.get("refresh_cooldown_sec", 75))
    now = utc_now()
    now_ts = time.time()

    with _refresh_lock:
        if not force and (now_ts - _last_refresh_trigger_ts) < cooldown:
            return False, None, "cooldown"

        state = read_balance_state(balance_dir)
        att = state.get("attempt")
        if not force and att and att.get("status") == "running":
            age = (now - att["at_dt"]).total_seconds()
            if age < 75:
                return False, None, "already_running"

        try:
            balance_dir.mkdir(parents=True, exist_ok=True)
            req_id = str(uuid.uuid4())
            target = balance_dir / f"request-{req_id}.json"
            tmp = balance_dir / f"request-{req_id}.json.tmp"
            payload = {
                "id": req_id,
                "createdAt": now.isoformat().replace("+00:00", "Z"),
            }
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, target)
            _last_refresh_trigger_ts = now_ts
            log_line(f"REFRESH triggered id={req_id} force={force}")
            return True, req_id, "sent"
        except OSError as exc:
            log_line(f"WARN refresh trigger failed: {exc}")
            return False, None, f"error:{exc}"


def _empty_ledger() -> dict[str, Any]:
    return {"daily": {}, "entries": [], "snapshot_history": []}


def _load_ledger_unlocked() -> dict[str, Any]:
    if not LEDGER_PATH.exists():
        return _empty_ledger()
    try:
        data = json.loads(LEDGER_PATH.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return _empty_ledger()
        data.setdefault("daily", {})
        data.setdefault("entries", [])
        data.setdefault("snapshot_history", [])
        return data
    except (json.JSONDecodeError, OSError):
        return _empty_ledger()


def _save_ledger_unlocked(data: dict[str, Any]) -> None:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, tmp.with_name(LEDGER_PATH.name))


def _prune_ledger_unlocked(data: dict[str, Any], now: dt.datetime) -> None:
    cutoff = now - dt.timedelta(seconds=_MAX_RETENTION_SEC)
    kept_entries = []
    for e in data.get("entries", []):
        ts = parse_iso_utc(e.get("ts_iso"))
        if ts is not None and ts >= cutoff:
            kept_entries.append(e)
    data["entries"] = kept_entries

    kept_snaps = []
    for s in data.get("snapshot_history", []):
        ts = parse_iso_utc(s.get("checked_at"))
        if ts is not None and ts >= cutoff:
            kept_snaps.append(s)
    data["snapshot_history"] = kept_snaps[-200:]


def record_snapshot_history(snapshot: dict[str, Any] | None, now: dt.datetime) -> None:
    if not snapshot:
        return
    checked_at = snapshot["checkedAt"]
    promo = snapshot["promo"]
    with _ledger_lock:
        data = _load_ledger_unlocked()
        hist = data["snapshot_history"]
        if not hist or hist[-1].get("checked_at") != checked_at or hist[-1].get("promo") != promo:
            hist.append({
                "checked_at": checked_at,
                "promo": promo,
                "observed_at": now.isoformat().replace("+00:00", "Z"),
            })
            _prune_ledger_unlocked(data, now)
            _save_ledger_unlocked(data)


def normalize_model_name(model: str) -> str:
    m = (model or "").strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    return m


def compute_cost_jpy(cfg: dict[str, Any], model: str, usage: dict[str, Any]) -> dict[str, Any]:
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    ptd = usage.get("prompt_tokens_details") or {}
    cached_tokens = int(ptd.get("cached_tokens") or 0) if isinstance(ptd, dict) else 0
    cached_tokens = max(0, min(cached_tokens, prompt_tokens))
    non_cached_input = max(0, prompt_tokens - cached_tokens)

    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or 0)
    ctd = usage.get("completion_tokens_details") or {}
    reasoning_tokens = int(ctd.get("reasoning_tokens") or 0) if isinstance(ctd, dict) else 0
    # Gemini OpenAI-compat may omit hidden reasoning tokens from completion_tokens
    # while still including them in total_tokens.
    implied_output = max(0, total_tokens - prompt_tokens) if total_tokens > prompt_tokens else 0
    output_tokens = max(completion_tokens, reasoning_tokens, implied_output)
    if reasoning_tokens == 0 and implied_output > completion_tokens:
        reasoning_tokens = implied_output - completion_tokens

    pricing_map = cfg.get("pricing_usd_per_1m") or {}
    norm = normalize_model_name(model)
    price = pricing_map.get(norm) or pricing_map.get(model) or pricing_map.get("default") or {
        "input": 1.50,
        "cached_input": 0.075,
        "output": 7.50,
    }
    usd_to_jpy = float(cfg.get("usd_to_jpy", 160.0))

    cost_usd = (
        non_cached_input * float(price.get("input", 1.50))
        + cached_tokens * float(price.get("cached_input", 0.075))
        + output_tokens * float(price.get("output", 7.50))
    ) / 1_000_000.0
    cost_jpy = cost_usd * usd_to_jpy

    return {
        "input_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": round(cost_usd, 8),
        "cost_jpy": round(cost_jpy, 6),
    }


def record_usage(cfg: dict[str, Any], model: str, usage: dict[str, Any]) -> dict[str, Any]:
    now = utc_now()
    today_key = dt.datetime.now().strftime("%Y-%m-%d")
    calc = compute_cost_jpy(cfg, model, usage)
    entry = {
        "ts_iso": now.isoformat().replace("+00:00", "Z"),
        "model": normalize_model_name(model),
        "input_tokens": calc["input_tokens"],
        "cached_tokens": calc["cached_tokens"],
        "output_tokens": calc["output_tokens"],
        "reasoning_tokens": calc["reasoning_tokens"],
        "cost_jpy": calc["cost_jpy"],
    }
    with _ledger_lock:
        data = _load_ledger_unlocked()
        day = data["daily"].setdefault(today_key, {
            "spend_jpy": 0.0,
            "requests": 0,
            "input_tokens": 0,
            "cached_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
        })
        day["spend_jpy"] = round(float(day.get("spend_jpy", 0.0)) + calc["cost_jpy"], 6)
        day["requests"] = int(day.get("requests", 0)) + 1
        day["input_tokens"] = int(day.get("input_tokens", 0)) + calc["input_tokens"]
        day["cached_tokens"] = int(day.get("cached_tokens", 0)) + calc["cached_tokens"]
        day["output_tokens"] = int(day.get("output_tokens", 0)) + calc["output_tokens"]
        day["reasoning_tokens"] = int(day.get("reasoning_tokens", 0)) + calc["reasoning_tokens"]
        data["entries"].append(entry)
        _prune_ledger_unlocked(data, now)
        _save_ledger_unlocked(data)
    return calc


def evaluate_gate(
    cfg: dict[str, Any],
    *,
    balance_dir_override: Path | None = None,
    allow_refresh: bool = True,
) -> dict[str, Any]:
    now = utc_now()
    today_key = dt.datetime.now().strftime("%Y-%m-%d")
    balance_dir = balance_dir_override or expand_path(cfg.get("balance_dir"), _DEFAULT_BALANCE_DIR)
    hb_max = float(cfg.get("heartbeat_max_age_sec", 90))
    fail_closed = bool(cfg.get("fail_closed_when_edge_offline", True))
    stop_threshold = float(cfg.get("stop_threshold_jpy", 150.0))
    alert_threshold = float(cfg.get("alert_threshold_jpy", 300.0))
    raw_daily_cap = cfg.get("daily_cap_jpy")
    daily_cap = float(raw_daily_cap) if raw_daily_cap is not None and float(raw_daily_cap) > 0 else None
    stale_sec = float(cfg.get("snapshot_stale_sec", 300))
    lag_window_sec = float(cfg.get("billing_lag_window_sec", 1800))

    state = read_balance_state(balance_dir)
    hb_dt: dt.datetime | None = state.get("heartbeat")
    hb_age = (now - hb_dt).total_seconds() if hb_dt is not None else None
    edge_online = hb_age is not None and hb_age <= hb_max

    snap = state.get("snapshot")
    if balance_dir_override is None:
        record_snapshot_history(snap, now)

    with _ledger_lock:
        ledger = _load_ledger_unlocked()
        day = ledger["daily"].get(today_key) or {}
        daily_spend = float(day.get("spend_jpy", 0.0))
        daily_requests = int(day.get("requests", 0))
        entries = list(ledger.get("entries", []))
        hist = list(ledger.get("snapshot_history", []))

    pending_since_check = 0.0
    recent_window_spend = 0.0
    window_start = now - dt.timedelta(seconds=lag_window_sec)
    snap_checked_dt = snap["checkedAt_dt"] if snap else None

    for e in entries:
        ts = parse_iso_utc(e.get("ts_iso"))
        if ts is None:
            continue
        cost = float(e.get("cost_jpy", 0.0))
        if snap_checked_dt is not None and ts > snap_checked_dt:
            pending_since_check += cost
        if ts >= window_start:
            recent_window_spend += cost

    unreflected_recent = 0.0
    if snap is not None and recent_window_spend > 0:
        baseline_promo = snap["promo"]
        for s in hist:
            ts = parse_iso_utc(s.get("checked_at"))
            if ts is not None and ts >= window_start:
                p_val = float(s.get("promo", baseline_promo))
                if p_val > baseline_promo:
                    baseline_promo = p_val
        observed_drop = max(0.0, baseline_promo - snap["promo"])
        unreflected_recent = max(0.0, recent_window_spend - observed_drop)

    pending_spend = max(pending_since_check, unreflected_recent)
    snapshot_age = (now - snap_checked_dt).total_seconds() if snap_checked_dt else None
    effective_promo = round(snap["promo"] - pending_spend, 4) if snap is not None else None

    if allow_refresh and edge_online and balance_dir_override is None:
        need_refresh = (
            snap is None
            or (snapshot_age is not None and snapshot_age > stale_sec)
            or (effective_promo is not None and effective_promo <= 2.0 * stop_threshold)
        )
        if need_refresh:
            trigger_refresh(cfg, force=False)

    allowed = True
    block_reason: str | None = None
    if fail_closed and not edge_online:
        allowed = False
        age_str = f"{hb_age:.0f}s" if hb_age is not None else "missing"
        block_reason = f"Edge 余额扩展离线（心跳超时: {age_str} > {hb_max:.0f}s）。请打开安装了 Gemini 余额扩展的 Edge。"
    elif snap is None:
        allowed = False
        block_reason = "未获取到 Gemini 余额快照（state.json 缺失或无效）。请先在 Edge 刷新余额。"
    elif effective_promo is not None and effective_promo <= stop_threshold:
        allowed = False
        block_reason = (
            f"有效赠金余额不足：账单快照 ¥{snap['promo']:.2f} − 未入账估算 ¥{pending_spend:.4f} "
            f"= ¥{effective_promo:.2f} ≤ 停止线 ¥{stop_threshold:.2f}。"
        )
    elif daily_cap is not None and daily_spend >= daily_cap:
        allowed = False
        block_reason = f"今日翻译估算消费已达上限：¥{daily_spend:.4f} ≥ ¥{daily_cap:.2f}。"

    snap_out = None
    if snap is not None:
        snap_out = {
            "promo": snap["promo"],
            "prepaid": snap["prepaid"],
            "checkedAt": snap["checkedAt"],
            "age_sec": round(snapshot_age, 1) if snapshot_age is not None else None,
        }
    att = state.get("attempt")
    att_out = None
    if att is not None:
        att_out = {
            "id": att["id"],
            "status": att["status"],
            "error": att["error"],
            "at": att["at"],
        }

    return {
        "allowed": allowed,
        "block_reason": block_reason,
        "edge_online": edge_online,
        "heartbeat_age_sec": round(hb_age, 1) if hb_age is not None else None,
        "heartbeat_max_age_sec": hb_max,
        "fail_closed_when_edge_offline": fail_closed,
        "snapshot": snap_out,
        "attempt": att_out,
        "pending_since_check_jpy": round(pending_since_check, 6),
        "unreflected_recent_jpy": round(unreflected_recent, 6),
        "pending_spend_jpy": round(pending_spend, 6),
        "effective_promo_jpy": effective_promo,
        "stop_threshold_jpy": stop_threshold,
        "alert_threshold_jpy": alert_threshold,
        "low_balance_alert": effective_promo is not None and effective_promo <= alert_threshold,
        "daily_spend_jpy": round(daily_spend, 6),
        "daily_cap_jpy": daily_cap,
        "daily_requests": daily_requests,
        "date": today_key,
    }


def extract_usage_from_sse_line(line: bytes) -> dict[str, Any] | None:
    if not line.startswith(b"data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == b"[DONE]":
        return None
    try:
        obj = json.loads(payload.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    usage = obj.get("usage")
    return usage if isinstance(usage, dict) else None


class GuardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_raw(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _check_local_auth(self, cfg: dict[str, Any]) -> bool:
        expected = str(cfg.get("local_api_key") or "").strip()
        if not expected:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip() == expected
        return False

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if not length:
            return b""
        try:
            n = int(length)
        except ValueError:
            return b""
        return self.rfile.read(n) if n > 0 else b""

    def do_GET(self) -> None:
        cfg = load_config()
        path = self.path.split("?", 1)[0]

        if path == "/health":
            self._send_json(200, {
                "status": "ok",
                "service": "gemini-quota-guard",
                "port": int(cfg.get("port", 18890)),
                "default_model": cfg.get("default_model", "gemini-4-helium"),
            })
            return

        if path == "/balance":
            self._send_json(200, evaluate_gate(cfg, allow_refresh=False))
            return

        if path == "/v1/models":
            if not self._check_local_auth(cfg):
                self._send_json(401, {
                    "error": {
                        "message": "Invalid local API key for GeminiQuotaGuard.",
                        "type": "invalid_request_error",
                        "code": "invalid_api_key",
                    }
                })
                return
            now_ts = int(time.time())
            models = [
                {"id": "gemini-4-helium", "object": "model", "created": now_ts, "owned_by": "google"},
                {"id": "gemini-helium", "object": "model", "created": now_ts, "owned_by": "google"},
            ]
            self._send_json(200, {"object": "list", "data": models})
            return

        self._send_json(404, {"error": {"message": f"Not found: {path}"}})

    def do_POST(self) -> None:
        cfg = load_config()
        path = self.path.split("?", 1)[0]

        if path == "/refresh":
            ok, req_id, reason = trigger_refresh(cfg, force=True)
            self._send_json(200 if ok else 500, {
                "ok": ok,
                "request_id": req_id,
                "reason": reason,
            })
            return

        if path == "/v1/chat/completions":
            self._handle_chat_completions(cfg)
            return

        self._send_json(404, {"error": {"message": f"Not found: {path}"}})

    def _handle_chat_completions(self, cfg: dict[str, Any]) -> None:
        if not self._check_local_auth(cfg):
            self._send_json(401, {
                "error": {
                    "message": "Invalid local API key for GeminiQuotaGuard.",
                    "type": "invalid_request_error",
                    "code": "invalid_api_key",
                }
            })
            return

        gate = evaluate_gate(cfg, allow_refresh=True)
        if not gate["allowed"]:
            reason = gate["block_reason"] or "Blocked by GeminiQuotaGuard."
            log_line(f"BLOCK 402 reason={reason}")
            self._send_json(402, {
                "error": {
                    "message": f"[GeminiQuotaGuard] {reason}",
                    "type": "quota_guard_blocked",
                    "code": "quota_exceeded",
                }
            })
            return

        raw_body = self._read_body()
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object")
        except Exception as exc:
            self._send_json(400, {"error": {"message": f"Invalid JSON body: {exc}"}})
            return

        model = str(payload.get("model") or cfg.get("default_model") or "gemini-4-helium").strip()
        payload["model"] = model

        override_effort = cfg.get("override_reasoning_effort")
        if override_effort and "reasoning_effort" not in payload:
            payload["reasoning_effort"] = override_effort

        is_stream = bool(payload.get("stream", False))
        if is_stream:
            stream_opts = payload.get("stream_options")
            if not isinstance(stream_opts, dict):
                payload["stream_options"] = {"include_usage": True}
            elif "include_usage" not in stream_opts:
                stream_opts["include_usage"] = True

        api_key = load_google_api_key(cfg)
        if not api_key:
            log_line("ERROR upstream Gemini API key not found")
            self._send_json(500, {
                "error": {
                    "message": "[GeminiQuotaGuard] Gemini API key not found in OpenCode config or GEMINI_API_KEY env.",
                    "type": "configuration_error",
                }
            })
            return

        upstream_url = f"{str(cfg['upstream_base_url']).rstrip('/')}/chat/completions"
        timeout = float(cfg.get("request_timeout_sec", 180))
        out_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(
            upstream_url,
            data=out_bytes,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "Accept": "text/event-stream" if is_stream else "application/json",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
                ctype = resp.headers.get("Content-Type", "application/json; charset=utf-8")
                if not is_stream:
                    resp_body = resp.read()
                    usage_info = None
                    try:
                        parsed = json.loads(resp_body.decode("utf-8", errors="replace"))
                        if isinstance(parsed.get("usage"), dict):
                            usage_info = parsed["usage"]
                    except json.JSONDecodeError:
                        pass
                    if usage_info is not None and 200 <= status < 300:
                        calc = record_usage(cfg, model, usage_info)
                        after = evaluate_gate(cfg, allow_refresh=False)
                        log_line(
                            f"OK model={normalize_model_name(model)} status={status} "
                            f"in={calc['input_tokens']} out={calc['output_tokens']} "
                            f"reason={calc['reasoning_tokens']} est=¥{calc['cost_jpy']:.5f} "
                            f"eff_promo=¥{after['effective_promo_jpy']}"
                        )
                    else:
                        log_line(f"OK model={normalize_model_name(model)} status={status} usage=none")
                    self._send_raw(status, ctype, resp_body)
                    return

                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                last_usage: dict[str, Any] | None = None
                for raw_line in resp:
                    maybe_usage = extract_usage_from_sse_line(raw_line)
                    if maybe_usage is not None:
                        last_usage = maybe_usage
                    try:
                        self.wfile.write(raw_line)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break

                if last_usage is not None and 200 <= status < 300:
                    calc = record_usage(cfg, model, last_usage)
                    after = evaluate_gate(cfg, allow_refresh=False)
                    log_line(
                        f"OK(stream) model={normalize_model_name(model)} status={status} "
                        f"in={calc['input_tokens']} out={calc['output_tokens']} "
                        f"reason={calc['reasoning_tokens']} est=¥{calc['cost_jpy']:.5f} "
                        f"eff_promo=¥{after['effective_promo_jpy']}"
                    )
                else:
                    log_line(f"OK(stream) model={normalize_model_name(model)} status={status} usage=none")

        except urllib.error.HTTPError as exc:
            err_body = exc.read()
            ctype = exc.headers.get("Content-Type", "application/json; charset=utf-8") if exc.headers else "application/json; charset=utf-8"
            log_line(f"UPSTREAM_ERR model={normalize_model_name(model)} status={exc.code} bytes={len(err_body)}")
            self._send_raw(exc.code, ctype, err_body)
        except Exception as exc:
            log_line(f"PROXY_ERR model={normalize_model_name(model)} err={type(exc).__name__}")
            self._send_json(502, {
                "error": {
                    "message": f"[GeminiQuotaGuard] Upstream request failed: {type(exc).__name__}",
                    "type": "upstream_error",
                }
            })


def main() -> None:
    cfg = load_config()
    host = str(cfg.get("host", "127.0.0.1"))
    port = int(cfg.get("port", 18890))
    server = ThreadingHTTPServer((host, port), GuardHandler)
    server.daemon_threads = True
    server.allow_reuse_address = True
    log_line(f"START GeminiQuotaGuard listening on http://{host}:{port} default_model={cfg.get('default_model')}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log_line("STOP GeminiQuotaGuard interrupted")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
