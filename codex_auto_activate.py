#!/usr/bin/env python3
"""Codex Auto-Activate Daemon - zero-gap 5h window activation.

State machine per account:
    POLL -> WAIT -> RAPID-POLL -> ACTIVATE -> repeat

Codex exposes account-wide rate limits through `codex app-server` rather than a
direct public usage endpoint. This daemon reads the primary 300-minute window
from `account/rateLimits/read` and runs a tiny `codex exec` prompt immediately
after the window resets so the next 5-hour window starts with minimal dead time.
"""

from __future__ import annotations

import argparse
import atexit
import getpass
import glob
import json
import logging
import logging.handlers
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

LOG_DIR = Path.home() / ".local" / "share" / "codex-auto-activate"
LOG_FILE = LOG_DIR / "daemon.log"

APP_SERVER_TIMEOUT = 10
APP_SERVER_LIMIT_ID = "codex"
MODEL_SPECIFIC_LIMIT_HINTS = ("bengalfox", "spark")

POLL_CHUNK_SECS = 300
RAPID_POLL_INTERVAL = 3      # seconds between rapid polls (gentle on the API)
RAPID_POLL_TIMEOUT = 120
ACTIVATE_TIMEOUT = 180
ACTIVATE_RETRIES = 3
PRE_RESET_BUFFER = 5
REACTIVATION_GUARD = 300  # never re-activate within this many seconds of a fire

PRIMARY_WINDOW_MIN = 300
PRIMARY_WINDOW_TOLERANCE_MIN = 15

# Standard Codex home. Override with CODEX_HOME, or watch several at once with
# AUTO_CODEX_HOMES (comma- or os.pathsep-separated CODEX_HOME paths).
DEFAULT_CODEX_HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()

# Plans known not to have the 300-minute Codex primary window.
NON_ACTIVATING_PLAN_TYPES = {"", "free"}


@dataclass(frozen=True)
class AccountConfig:
    """A single Codex home to watch (one signed-in account)."""

    codex_home: Path

    @property
    def alias(self) -> str:
        name = self.codex_home.name or "codex"
        return name[1:] if name.startswith(".") else name

    @property
    def label(self) -> str:
        return self.alias

    @property
    def auth_path(self) -> Path:
        return self.codex_home / "auth.json"

    @property
    def models_cache_path(self) -> Path:
        return self.codex_home / "models_cache.json"


log = logging.getLogger("codex-auto-activate")


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE,
        maxBytes=1_000_000,
        backupCount=3,
    )
    file_handler.setFormatter(fmt)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(fmt)

    log.handlers.clear()
    log.addHandler(file_handler)
    log.addHandler(stream_handler)
    log.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Codex CLI/app-server helpers
# ---------------------------------------------------------------------------

def _parse_iso_ts(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return None


def _parse_epoch(value):
    if value is None:
        return None
    if isinstance(value, str) and ("T" in value or value.endswith("Z")):
        return _parse_iso_ts(value)
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts > 10_000_000_000:
        ts /= 1000.0
    return ts


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _iter_path_executables(name):
    seen = set()
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        candidate = Path(directory) / name
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.exists() or not os.access(resolved, os.X_OK):
            continue
        seen.add(resolved)
        yield resolved


def _candidate_codex_paths():
    seen = set()

    for candidate in _iter_path_executables("codex"):
        if candidate not in seen:
            seen.add(candidate)
            yield candidate

    extra_globs = [
        Path.home() / ".nvm" / "versions" / "node" / "*" / "bin" / "codex",
        Path.home() / ".local" / "share" / "pnpm" / "codex",
        Path("/usr/local/bin/codex"),
        Path("/usr/bin/codex"),
    ]
    for pattern in extra_globs:
        matches = [pattern] if "*" not in str(pattern) else sorted(Path(p) for p in glob.glob(str(pattern)))
        for candidate in matches:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved in seen or not resolved.exists() or not os.access(resolved, os.X_OK):
                continue
            seen.add(resolved)
            yield resolved


def _is_wrapper_script(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return "codex wrapper" in head


def _resolve_node_runner(path):
    path = Path(path)
    if path.suffix != ".js":
        return [str(path)]

    for parent in path.parents:
        node_bin = parent / "bin" / "node"
        if node_bin.exists() and os.access(node_bin, os.X_OK):
            return [str(node_bin), str(path)]

    return [str(path)]


def _real_codex_cmd():
    candidates = list(_candidate_codex_paths())
    if not candidates:
        found = shutil.which("codex")
        if found:
            candidates = [Path(found).resolve()]

    binary = None
    for candidate in candidates:
        if not _is_wrapper_script(candidate):
            binary = candidate
            break
    if binary is None and candidates:
        binary = candidates[0]

    if binary is None:
        return ["codex"]
    return _resolve_node_runner(binary)


def _codex_env(account):
    env = os.environ.copy()
    env["CODEX_HOME"] = str(account.codex_home)
    env.setdefault("HOME", str(Path.home()))
    return env


def _available_models(models_cache_path):
    try:
        data = json.loads(models_cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    choices = []
    for model in data.get("models") or []:
        slug = model.get("slug")
        levels = model.get("supported_reasoning_levels") or []
        efforts = [level.get("effort") for level in levels if level.get("effort")]
        if slug:
            choices.append((slug, efforts))
    return choices


def _pick_model_overrides(models_cache_path, *, purpose):
    env_model = os.environ.get("AUTO_CODEX_MODEL")
    env_effort = os.environ.get("AUTO_CODEX_REASONING_EFFORT")
    choices = _available_models(models_cache_path)

    if env_model:
        effort = env_effort or "low"
        return ["-m", env_model, "-c", f'reasoning_effort="{effort}"']

    preferred_models = (
        "gpt-5.4-mini",
        "gpt-5.3-codex",
        "gpt-5.5",
        "gpt-5.4",
        "gpt-5.2",
    )
    preferred_efforts = ("low", "medium") if purpose == "activation" else ("low", "medium", "high")

    for wanted_model in preferred_models:
        for slug, efforts in choices:
            if slug == wanted_model:
                for effort in preferred_efforts:
                    if not efforts or effort in efforts:
                        return ["-m", slug, "-c", f'reasoning_effort="{effort}"']

    for effort in preferred_efforts:
        for slug, efforts in choices:
            if not efforts or effort in efforts:
                return ["-m", slug, "-c", f'reasoning_effort="{effort}"']

    if choices:
        slug, efforts = choices[0]
        effort = efforts[0] if efforts else "low"
        return ["-m", slug, "-c", f'reasoning_effort="{effort}"']

    return ["-m", "gpt-5.4-mini", "-c", 'reasoning_effort="low"']


def _codex_app_server_cmd(account):
    # app-server accepts the same model config flags as the main CLI.
    overrides = _pick_model_overrides(account.models_cache_path, purpose="app-server")
    config_overrides = []
    index = 0
    while index < len(overrides):
        if overrides[index] == "-m":
            config_overrides.extend(["-c", f'model="{overrides[index + 1]}"'])
            index += 2
        else:
            config_overrides.extend(overrides[index:index + 2])
            index += 2

    return [
        *_real_codex_cmd(),
        *config_overrides,
        "app-server",
        "--listen",
        "stdio://",
    ]


def _activation_cmd(account):
    return [
        *_real_codex_cmd(),
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--ask-for-approval",
        "never",
        "-C",
        "/tmp",
        *_pick_model_overrides(account.models_cache_path, purpose="activation"),
        "Reply exactly with: ok",
    ]


def _window_minutes(raw):
    if not raw:
        return None
    value = raw.get("windowDurationMins", raw.get("window_minutes"))
    if value is None and raw.get("limit_window_seconds") is not None:
        value = raw.get("limit_window_seconds") / 60
    return _to_float(value)


def _limit_text(limit_id=None, limit_name=None):
    return " ".join(str(value).lower() for value in (limit_id, limit_name) if value)


def _is_model_specific_limit(limit_id=None, limit_name=None):
    text = _limit_text(limit_id, limit_name)
    return any(hint in text for hint in MODEL_SPECIFIC_LIMIT_HINTS)


def _snapshot_limit_id(snapshot, fallback_id=None):
    if not snapshot:
        return fallback_id
    return snapshot.get("limitId") or snapshot.get("limit_id") or fallback_id


def _snapshot_limit_name(snapshot):
    if not snapshot:
        return None
    return snapshot.get("limitName") or snapshot.get("limit_name")


def _is_default_account_limit(snapshot, fallback_id=None):
    limit_id = _snapshot_limit_id(snapshot, fallback_id)
    limit_name = _snapshot_limit_name(snapshot)
    if _is_model_specific_limit(limit_id, limit_name):
        return False
    return limit_id in (None, "", APP_SERVER_LIMIT_ID)


def _pick_account_rate_snapshot(result):
    buckets = result.get("rateLimitsByLimitId") or {}
    if buckets:
        snapshot = buckets.get(APP_SERVER_LIMIT_ID)
        if snapshot is not None and not _is_model_specific_limit(
            _snapshot_limit_id(snapshot, APP_SERVER_LIMIT_ID),
            _snapshot_limit_name(snapshot),
        ):
            return snapshot, None

        for limit_id, bucket in buckets.items():
            if _is_default_account_limit(bucket, limit_id):
                return bucket, None

        legacy = result.get("rateLimits") or {}
        if legacy and _is_default_account_limit(legacy):
            return legacy, None

        return None, f"No default {APP_SERVER_LIMIT_ID!r} rate limit bucket returned"

    snapshot = result.get("rateLimits") or {}
    if not snapshot:
        return None, "No rate limit snapshot returned"
    if not _is_default_account_limit(snapshot):
        return None, f"Default {APP_SERVER_LIMIT_ID!r} rate limit unavailable"
    return snapshot, None


def _build_usage_result(primary, secondary, *, event_ts, limit_id, limit_name, plan_type, credits):
    primary_pct = primary.get("usedPercent", primary.get("used_percent")) if primary else None
    secondary_pct = secondary.get("usedPercent", secondary.get("used_percent")) if secondary else None

    primary_num = _to_float(primary_pct)
    secondary_num = _to_float(secondary_pct)
    primary_util = (primary_num / 100.0) if primary_num is not None else None
    secondary_util = (secondary_num / 100.0) if secondary_num is not None else None

    primary_reset = _parse_epoch(primary.get("resetsAt", primary.get("reset_at"))) if primary else None
    secondary_reset = _parse_epoch(secondary.get("resetsAt", secondary.get("reset_at"))) if secondary else None
    primary_window_min = _window_minutes(primary)
    secondary_window_min = _window_minutes(secondary)

    if (
        secondary_util is None
        and secondary_reset is None
        and not secondary_window_min
        and primary_window_min
        and primary_window_min >= 7 * 24 * 60
    ):
        secondary_util = primary_util
        secondary_reset = primary_reset
        secondary_window_min = primary_window_min
        primary_util = None
        primary_reset = None
        primary_window_min = None

    limited = (primary_util is not None and primary_util >= 1.0) or (
        secondary_util is not None and secondary_util >= 1.0
    )

    return {
        "event_ts": event_ts,
        "primary_util": primary_util,
        "secondary_util": secondary_util,
        "primary_reset": primary_reset,
        "secondary_reset": secondary_reset,
        "primary_window_min": primary_window_min,
        "secondary_window_min": secondary_window_min,
        "status": "rejected" if limited else "allowed",
        "limit_id": limit_id or APP_SERVER_LIMIT_ID,
        "limit_name": limit_name,
        "plan_type": plan_type,
        "credits": credits,
    }


def _usage_from_error_body(error_text):
    marker = "body="
    index = error_text.find(marker)
    if index < 0:
        return None

    body_text = error_text[index + len(marker):].strip()
    try:
        payload = json.loads(body_text)
    except json.JSONDecodeError:
        return None

    rate_limit = payload.get("rate_limit") or {}
    primary = rate_limit.get("primary_window") or {}
    secondary = rate_limit.get("secondary_window") or {}
    if not primary and not secondary:
        return None

    return _build_usage_result(
        primary,
        secondary,
        event_ts=time.time(),
        limit_id=APP_SERVER_LIMIT_ID,
        limit_name=None,
        plan_type=payload.get("plan_type"),
        credits=payload.get("credits"),
    )


class AppServerClient:
    """Persistent `codex app-server` JSON-RPC client."""

    def __init__(self, account):
        self.account = account
        self._lock = threading.Lock()
        self._proc = None
        self._next_id = 2
        atexit.register(self.close)

    def close(self):
        with self._lock:
            self._close_locked()

    def request(self, method, params=None, timeout=APP_SERVER_TIMEOUT):
        with self._lock:
            return self._request_locked(method, params=params, timeout=timeout, allow_retry=True)

    def _request_locked(self, method, params=None, timeout=APP_SERVER_TIMEOUT, allow_retry=True):
        try:
            self._ensure_started_locked(timeout=timeout)
            req_id = self._next_id
            self._next_id += 1
            request = {"id": req_id, "method": method}
            if params is not None:
                request["params"] = params
            self._send_locked(request)
            return self._read_response_locked(req_id, timeout=timeout)
        except Exception:
            self._close_locked()
            if not allow_retry:
                raise

            self._ensure_started_locked(timeout=timeout)
            req_id = self._next_id
            self._next_id += 1
            request = {"id": req_id, "method": method}
            if params is not None:
                request["params"] = params
            self._send_locked(request)
            return self._read_response_locked(req_id, timeout=timeout)

    def _ensure_started_locked(self, timeout):
        if self._proc and self._proc.poll() is None:
            return

        self._close_locked()
        try:
            self._proc = subprocess.Popen(
                _codex_app_server_cmd(self.account),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=_codex_env(self.account),
            )
        except OSError as exc:
            raise RuntimeError(f"Failed to start codex app-server: {exc}") from exc

        self._next_id = 2
        init_request = {
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 2,
                "clientInfo": {"name": "codex-auto-activate", "version": "1.0"},
                "capabilities": {},
            },
        }
        self._send_locked(init_request)
        try:
            self._read_response_locked(1, timeout=timeout)
        except Exception:
            self._close_locked()
            raise

    def _send_locked(self, request):
        if not self._proc or self._proc.stdin is None or self._proc.poll() is not None:
            raise RuntimeError("codex app-server is not running")
        try:
            line = json.dumps(request, separators=(",", ":"))
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            raise RuntimeError(f"Failed writing to codex app-server: {exc}") from exc

    def _read_response_locked(self, req_id, timeout):
        if not self._proc or self._proc.stdout is None:
            raise RuntimeError("codex app-server is not running")

        start = time.time()
        stderr_chunks = []

        while (time.time() - start) < timeout:
            remaining = timeout - (time.time() - start)
            wait = min(0.2, remaining)
            if wait <= 0:
                break

            reads = [stream for stream in (self._proc.stdout, self._proc.stderr) if stream is not None]
            ready, _, _ = select.select(reads, [], [], wait)
            if not ready:
                if self._proc.poll() is not None:
                    break
                continue

            for stream in ready:
                line = stream.readline()
                if line == "":
                    continue

                if stream is self._proc.stderr:
                    if len(stderr_chunks) < 3:
                        stderr_chunks.append(line.strip())
                    continue

                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if obj.get("id") != req_id:
                    continue
                if "error" in obj:
                    err = obj.get("error") or {}
                    message = err.get("message") or str(err) or "unknown error"
                    raise RuntimeError(message)
                return obj.get("result") or {}

        extra = f" ({stderr_chunks[0]})" if stderr_chunks else ""
        raise RuntimeError(f"Timed out reading {req_id} from account rate limits{extra}")

    def _close_locked(self):
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=0.5)


def fetch_usage(client):
    try:
        result = client.request("account/rateLimits/read", timeout=APP_SERVER_TIMEOUT)
    except RuntimeError as exc:
        fallback = _usage_from_error_body(str(exc))
        if fallback is not None:
            return fallback
        raise

    snapshot, error = _pick_account_rate_snapshot(result)
    if error:
        raise RuntimeError(error)

    return _build_usage_result(
        snapshot.get("primary") or {},
        snapshot.get("secondary") or {},
        event_ts=time.time(),
        limit_id=snapshot.get("limitId") or APP_SERVER_LIMIT_ID,
        limit_name=snapshot.get("limitName"),
        plan_type=snapshot.get("planType"),
        credits=snapshot.get("credits"),
    )


# ---------------------------------------------------------------------------
# Formatting and notifications
# ---------------------------------------------------------------------------

def fmt_time(ts):
    if ts is None:
        return "?"
    remaining = max(0, ts - time.time())
    if remaining == 0:
        return "now"
    days, remaining = divmod(int(remaining), 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes, seconds = divmod(remaining, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds and not days:
        parts.append(f"{seconds}s")
    return " ".join(parts) if parts else "now"


def fmt_ts(ts):
    if ts is None:
        return "?"
    return time.strftime("%H:%M:%S", time.localtime(ts))


def notify(title, body):
    try:
        subprocess.run(
            ["notify-send", "-a", "Codex Auto-Activate", title, body],
            timeout=5,
            capture_output=True,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Worker state machine
# ---------------------------------------------------------------------------

class AccountWorker:
    def __init__(self, account, running_event):
        self.account = account
        self.running = running_event
        self.client = AppServerClient(account)
        self.prefix = f"[{account.alias}]"
        self._last_activation_at = 0.0

    def close(self):
        self.client.close()

    def run(self):
        log.info("%s worker starting (CODEX_HOME=%s)", self.prefix, self.account.codex_home)
        while self.running.is_set():
            try:
                self._cycle()
            except Exception:
                log.exception("%s unhandled error in main cycle", self.prefix)
                self._sleep(60)
        self.close()
        log.info("%s worker stopped", self.prefix)

    def once(self):
        usage = self._fetch_with_retry()
        if usage is None:
            return 1
        self._log_usage(usage)
        self.close()
        return 0

    def _cycle(self):
        if not self._check_auth():
            self._sleep(300)
            return

        log.info("%s -- POLL: fetching Codex account usage", self.prefix)
        usage = self._fetch_with_retry()
        if usage is None:
            self._sleep(30)  # space out retry storms when the app-server is unreachable
            return

        self._log_usage(usage)
        primary_reset = usage.get("primary_reset")

        if not self._has_5h_window(usage):
            if self._should_activate_missing_window(usage):
                if time.time() - self._last_activation_at < REACTIVATION_GUARD:
                    log.info("%s no window yet but activated recently; waiting", self.prefix)
                    self._sleep(60)
                    return
                log.info(
                    "%s no active P5h window on paid plan '%s'; activating now",
                    self.prefix,
                    usage.get("plan_type") or "?",
                )
                if not self._activate(primary_reset):
                    self._sleep(60)
                return

            log.info(
                "%s no 300-minute P5h window returned (plan=%s); sleeping 5m",
                self.prefix,
                usage.get("plan_type") or "?",
            )
            self._sleep(300)
            return

        now = time.time()
        wait_until = primary_reset - PRE_RESET_BUFFER

        if now >= primary_reset:
            if now - self._last_activation_at < REACTIVATION_GUARD:
                log.info("%s window shows expired but we activated recently; "
                         "waiting for the API to catch up", self.prefix)
                self._sleep(60)
                return
            log.info("%s P5h window already expired, jumping to ACTIVATE", self.prefix)
            if not self._activate(primary_reset):
                self._sleep(60)
            return

        log.info(
            "%s -- WAIT: sleeping until %s (in %s)",
            self.prefix,
            fmt_ts(wait_until),
            fmt_time(wait_until),
        )

        while self.running.is_set() and time.time() < wait_until:
            remaining = wait_until - time.time()
            chunk = min(POLL_CHUNK_SECS, remaining)
            if chunk <= 0:
                break

            self._sleep(chunk)
            if not self.running.is_set():
                return

            if remaining > POLL_CHUNK_SECS:
                log.info("%s re-checking P5h reset during wait", self.prefix)
                check = self._fetch_with_retry()
                if check is None:
                    continue

                new_reset = check.get("primary_reset")
                if new_reset is not None and abs(new_reset - primary_reset) > 2:
                    log.warning(
                        "%s P5h reset shifted: %s -> %s, recalculating",
                        self.prefix,
                        fmt_ts(primary_reset),
                        fmt_ts(new_reset),
                    )
                    primary_reset = new_reset
                    wait_until = primary_reset - PRE_RESET_BUFFER

        if not self.running.is_set():
            return

        log.info("%s -- RAPID-POLL: watching for P5h rollover", self.prefix)
        self._rapid_poll(primary_reset)

    def _rapid_poll(self, old_reset):
        deadline = time.time() + RAPID_POLL_TIMEOUT
        polls = 0

        while self.running.is_set() and time.time() < deadline:
            polls += 1
            try:
                usage = self._fetch_usage_once()
            except Exception as exc:
                log.debug("%s rapid-poll fetch error: %s", self.prefix, exc)
                self._sleep(RAPID_POLL_INTERVAL)
                continue

            new_reset = usage.get("primary_reset")
            util = usage.get("primary_util")

            if new_reset is not None and abs(new_reset - old_reset) > 2:
                log.info(
                    "%s P5h rolled over after %d polls: %s -> %s",
                    self.prefix,
                    polls,
                    fmt_ts(old_reset),
                    fmt_ts(new_reset),
                )
                self._activate(new_reset)
                return

            if util is not None and util < 0.01:
                log.info(
                    "%s P5h utilization dropped to %.1f%% after %d polls",
                    self.prefix,
                    util * 100,
                    polls,
                )
                self._activate(new_reset or old_reset)
                return

            plan_type = str(usage.get("plan_type") or "").lower()
            if (usage.get("primary_reset") is None and usage.get("primary_window_min") is None
                    and plan_type not in NON_ACTIVATING_PLAN_TYPES):
                log.info("%s P5h window disappeared after reset; activating now", self.prefix)
                self._activate(old_reset)
                return

            self._sleep(RAPID_POLL_INTERVAL)

        if not self.running.is_set():
            return
        log.warning(
            "%s rapid-poll timed out after %ds (%d polls), activating anyway",
            self.prefix,
            RAPID_POLL_TIMEOUT,
            polls,
        )
        self._activate(old_reset)

    def _activate(self, old_reset):
        """Run codex exec to start a new P5h window.

        A returncode-0 run IS the activation. The post-run usage check is
        best-effort confirmation only and never downgrades a successful run to a
        failure. Retries happen only when codex exec itself fails or times out.
        """
        log.info("%s -- ACTIVATE: firing codex exec", self.prefix)

        for attempt in range(1, ACTIVATE_RETRIES + 1):
            if not self.running.is_set():
                return False

            log.info("%s activation attempt %d/%d", self.prefix, attempt, ACTIVATE_RETRIES)

            try:
                result = subprocess.run(
                    _activation_cmd(self.account),
                    capture_output=True,
                    text=True,
                    timeout=ACTIVATE_TIMEOUT,
                    env=_codex_env(self.account),
                )
            except subprocess.TimeoutExpired:
                log.warning("%s codex exec timed out after %ds", self.prefix, ACTIVATE_TIMEOUT)
                if attempt < ACTIVATE_RETRIES:
                    self._sleep(5)
                continue
            except FileNotFoundError:
                log.error("%s codex binary not found in PATH", self.prefix)
                notify("Codex Auto-Activate Failed", f"{self.account.alias}: codex binary not found")
                self._sleep(60)
                return False

            if result.returncode != 0:
                log.warning(
                    "%s codex exec exit code %d: stderr=%s",
                    self.prefix, result.returncode, result.stderr.strip()[:240],
                )
                if attempt < ACTIVATE_RETRIES:
                    self._sleep(5)
                continue

            # codex exec succeeded -> the window is activated. Confirm best-effort.
            log.info("%s codex exec succeeded: %s", self.prefix, result.stdout.strip()[:120])
            self._last_activation_at = time.time()
            # Force a fresh app-server process after the CLI may have refreshed auth/usage.
            self.client.close()
            new_reset = None
            try:
                self._sleep(2)
                usage = self._fetch_usage_once()
                new_reset = usage.get("primary_reset")
                util = usage.get("primary_util", 0) or 0
                if old_reset is not None and new_reset is not None and abs(new_reset - old_reset) > 2:
                    log.info("%s activation verified: new P5h resets at %s (in %s), util=%.1f%%",
                             self.prefix, fmt_ts(new_reset), fmt_time(new_reset), util * 100)
                else:
                    log.info("%s activation done; reset not yet reflected (old=%s got=%s util=%.1f%%)",
                             self.prefix, fmt_ts(old_reset),
                             fmt_ts(new_reset) if new_reset else "None", util * 100)
            except Exception as exc:
                log.info("%s activation done; could not verify via app-server (%s); "
                         "codex exec succeeded so treating as success", self.prefix, exc)

            if new_reset is not None:
                notify("Codex Window Activated",
                       f"{self.account.alias}: new P5h resets at {fmt_ts(new_reset)} ({fmt_time(new_reset)})")
            else:
                notify("Codex Window Activated", f"{self.account.alias}: new P5h window started")
            return True

        log.error("%s activation failed after %d attempts", self.prefix, ACTIVATE_RETRIES)
        notify("Codex Auto-Activate Failed", f"{self.account.alias}: failed after {ACTIVATE_RETRIES} attempts")
        return False

    def _fetch_usage_once(self):
        return fetch_usage(self.client)

    def _fetch_with_retry(self):
        for attempt in range(1, 4):
            if not self.running.is_set():
                return None
            try:
                return self._fetch_usage_once()
            except Exception as exc:
                log.warning(
                    "%s usage fetch failed (%d/3): %s; sleeping 30s",
                    self.prefix,
                    attempt,
                    exc,
                )
                self._sleep(30)

        log.error("%s failed to fetch usage after 3 attempts", self.prefix)
        return None

    def _check_auth(self):
        if not self.account.codex_home.exists():
            log.error("%s CODEX_HOME does not exist: %s", self.prefix, self.account.codex_home)
            return False
        if not self.account.auth_path.exists():
            log.error("%s auth.json missing: %s", self.prefix, self.account.auth_path)
            return False
        try:
            data = json.loads(self.account.auth_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.error("%s cannot read auth.json: %s", self.prefix, exc)
            return False
        if data.get("auth_mode") != "chatgpt":
            log.error("%s auth mode is %r, expected chatgpt", self.prefix, data.get("auth_mode"))
            return False
        return True

    def _has_5h_window(self, usage):
        reset = usage.get("primary_reset")
        window = usage.get("primary_window_min")
        if reset is None or window is None:
            return False
        return abs(window - PRIMARY_WINDOW_MIN) <= PRIMARY_WINDOW_TOLERANCE_MIN

    def _should_activate_missing_window(self, usage):
        plan_type = str(usage.get("plan_type") or "").lower()
        if plan_type in NON_ACTIVATING_PLAN_TYPES:
            return False
        primary_reset = usage.get("primary_reset")
        primary_window = usage.get("primary_window_min")
        if primary_reset is None and primary_window is None:
            return True
        if primary_window is not None and abs(primary_window - PRIMARY_WINDOW_MIN) <= PRIMARY_WINDOW_TOLERANCE_MIN:
            return True
        return False

    def _log_usage(self, usage):
        primary_util = usage.get("primary_util")
        primary_reset = usage.get("primary_reset")
        secondary_util = usage.get("secondary_util")
        secondary_reset = usage.get("secondary_reset")
        plan = usage.get("plan_type") or "?"
        limit_id = usage.get("limit_id") or "?"

        primary_text = (
            f"P5h {primary_util * 100:.1f}%, resets {fmt_ts(primary_reset)} ({fmt_time(primary_reset)})"
            if primary_util is not None and primary_reset is not None
            else "P5h unavailable"
        )
        secondary_text = (
            f"S7d {secondary_util * 100:.1f}%, resets {fmt_ts(secondary_reset)} ({fmt_time(secondary_reset)})"
            if secondary_util is not None and secondary_reset is not None
            else "S7d unavailable"
        )
        log.info("%s usage: %s; %s; plan=%s; limit=%s", self.prefix, primary_text, secondary_text, plan, limit_id)

    def _sleep(self, seconds):
        end = time.time() + seconds
        while self.running.is_set() and time.time() < end:
            time.sleep(min(1, end - time.time()))


class Daemon:
    def __init__(self, accounts):
        self.running = threading.Event()
        self.running.set()
        self.accounts = accounts
        self.workers = [AccountWorker(account, self.running) for account in accounts]
        self.threads = []
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum, frame):
        log.info("Received signal %d, shutting down", signum)
        self.running.clear()

    def run(self):
        setup_logging()
        aliases = ", ".join(account.alias for account in self.accounts)
        log.info("Codex Auto-Activate daemon starting (pid=%d, accounts=%s)", os.getpid(), aliases)

        for worker in self.workers:
            thread = threading.Thread(target=worker.run, name=worker.account.alias)
            thread.start()
            self.threads.append(thread)

        while self.running.is_set():
            alive = [thread for thread in self.threads if thread.is_alive()]
            if not alive:
                break
            time.sleep(1)

        self.running.clear()
        for thread in self.threads:
            thread.join(timeout=5)
        for worker in self.workers:
            worker.close()
        log.info("Daemon stopped")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _selected_accounts(raw):
    """Build the list of Codex homes to watch.

    `raw` is a comma- or os.pathsep-separated list of CODEX_HOME paths (from
    --home or AUTO_CODEX_HOMES). Empty selects the single standard home
    (CODEX_HOME or ~/.codex). Duplicate paths are collapsed.
    """
    if raw:
        parts = [p.strip() for chunk in raw.split(os.pathsep) for p in chunk.split(",") if p.strip()]
        homes = [Path(p).expanduser() for p in parts]
    else:
        homes = [DEFAULT_CODEX_HOME]

    seen = set()
    accounts = []
    for home in homes:
        key = str(home)
        if key in seen:
            continue
        seen.add(key)
        accounts.append(AccountConfig(codex_home=home))
    return accounts


SERVICE_NAME = "codex-auto-activate.service"


def _service_path_env():
    """A PATH for the unit that includes common node locations so codex resolves."""
    extra = [str(Path.home() / ".local" / "bin")]
    nvm = Path.home() / ".nvm" / "versions" / "node"
    if nvm.is_dir():
        extra += [str(d) for d in sorted(nvm.glob("*/bin"))]
    base = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    seen, parts = set(), []
    for entry in extra + base.split(os.pathsep):
        if entry and entry not in seen:
            seen.add(entry)
            parts.append(entry)
    return os.pathsep.join(parts)


def _service_unit_text(homes=None):
    python = sys.executable or "python3"
    script = str(Path(__file__).resolve())
    home_line = f'Environment="AUTO_CODEX_HOMES={homes}"\n' if homes else ""
    return (
        "[Unit]\n"
        "Description=Codex Auto-Activate Daemon (zero-gap P5h window activation)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f'ExecStart="{python}" "{script}"\n'
        "Restart=always\n"
        "RestartSec=30\n"
        f"Environment=PATH={_service_path_env()}\n"
        f"{home_line}\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_service(homes=None):
    """Write the systemd user unit and enable it (with linger). Returns exit code."""
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    dest = unit_dir / SERVICE_NAME
    dest.write_text(_service_unit_text(homes))
    print(f"Wrote {dest}")
    user = getpass.getuser()
    for cmd in (
        ["loginctl", "enable-linger", user],
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", SERVICE_NAME],
    ):
        try:
            subprocess.run(cmd, check=False)
        except FileNotFoundError:
            print(f"Skipped (not found): {' '.join(cmd)}")
    print(f"Done. Check it with:\n  systemctl --user status {SERVICE_NAME}")
    return 0


def uninstall_service():
    """Stop, disable, and remove the systemd user unit. Returns exit code."""
    try:
        subprocess.run(["systemctl", "--user", "disable", "--now", SERVICE_NAME], check=False)
    except FileNotFoundError:
        pass
    dest = Path.home() / ".config" / "systemd" / "user" / SERVICE_NAME
    if dest.exists():
        dest.unlink()
        print(f"Removed {dest}")
    try:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    except FileNotFoundError:
        pass
    print("Uninstalled.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Auto-activate Codex 5h windows the moment they reset.")
    parser.add_argument(
        "command", nargs="?", choices=["install", "uninstall"],
        help="install/uninstall the systemd user service (default: run the daemon).")
    parser.add_argument(
        "--home",
        dest="homes",
        default=os.environ.get("AUTO_CODEX_HOMES"),
        help="CODEX_HOME path(s) to watch, comma-separated. Default: $CODEX_HOME or ~/.codex.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Fetch and log current usage for the selected home(s), then exit without activating.",
    )
    args = parser.parse_args(argv)

    if args.command == "install":
        return install_service(args.homes)
    if args.command == "uninstall":
        return uninstall_service()

    accounts = _selected_accounts(args.homes)

    if args.once:
        setup_logging()
        status = 0
        running = threading.Event()
        running.set()
        for account in accounts:
            worker = AccountWorker(account, running)
            status = max(status, worker.once())
        return status

    Daemon(accounts).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
