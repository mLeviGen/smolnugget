"""Reports to LettHub: the daemon periodically POSTs this host's metrics and app states.

Only numbers and short fixed phrases leave the machine: never logs, environment variables,
tokens, repository URLs or commands. The service key lives in its own file (never in
config.json) and is never logged.

LettHub is the owner's own portal; it has nothing to do with `snt hub`, the dashboard for
several servers.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from smolnugget import __version__
from smolnugget.config import ConfigError, LettHubConfig, Store, write_atomic
from smolnugget.state import app_status
from smolnugget.sysinfo import SystemInfo

log = logging.getLogger("snt.letthub")

MAX_APPS = 100
MAX_BODY = 64 * 1024
MAX_ERROR_LEN = 500
HTTP_TIMEOUT = 15.0
MAX_BACKOFF = 300.0  # errors: retry delay grows up to 5 minutes
AUTH_BACKOFF = 600.0  # 401/403: the key or its scope must be fixed by a person
MAX_RETRY_AFTER = 3600.0
CRASH_LOOP_AT = 3  # consecutive quick crashes shown as a crash loop

STATUSES = ("running", "stopped", "disabled", "crashed", "unknown")
SHA_RE = re.compile(r"[^A-Za-z0-9._-]")
NAME_BAD_RE = re.compile(r"[^A-Za-z0-9._-]")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


class LettHubError(Exception):
    pass


# --- key file ---------------------------------------------------------------------
def key_path(store: Store, cfg: LettHubConfig) -> Path:
    if cfg.key_file:
        return Path(cfg.key_file).expanduser()
    return store.letthub_key_path


def key_problem(path: Path) -> str | None:
    """Why the key file can't be used (None when it is fine). Never mentions the key itself."""
    try:
        st = path.stat()
    except OSError:
        return f"key file {path} not found (see 'Reporting to LettHub' in the README)"
    if not stat.S_ISREG(st.st_mode):
        return f"key file {path} is not a regular file"
    if sys.platform != "win32" and st.st_mode & 0o077:
        return (f"key file {path} is readable by other users (mode {st.st_mode & 0o777:o}); "
                f"refusing to use it - run: chmod 600 {path}")
    return None


def read_key(path: Path) -> str:
    if problem := key_problem(path):
        raise LettHubError(problem)
    try:
        with open(path, "rb") as f:
            raw = f.read(1025)
    except OSError as e:
        raise LettHubError(f"cannot read key file {path}: {e.strerror or 'error'}") from e
    try:
        key = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        key = ""
    if not key or len(key) > 512 or not re.fullmatch(r"[\x21-\x7e]+", key):
        raise LettHubError(f"key file {path} must hold just the service key (lh_sk_...)")
    return key


# --- building the report -----------------------------------------------------------
def clean_text(value, limit: int) -> str:
    """One line, no control characters, at most `limit` characters."""
    text = CONTROL_RE.sub(" ", str(value or ""))
    return " ".join(text.split())[:limit]


def _int(value, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _float(value, hi: float | None = None) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v != v or v in (float("inf"), float("-inf")) or v < 0:
        return 0.0
    return round(min(v, hi) if hi is not None else v, 2)


def system_report(info: dict) -> dict:
    """The `system` object from SystemInfo.snapshot(); 0 where the platform can't tell."""
    mem = info.get("memory") or {}
    disk = info.get("disk") or {}
    mem_total = _int(mem.get("total"))
    disk_total = _int(disk.get("total"))
    load = info.get("load_avg")
    return {
        "cpuPercent": _float(info.get("cpu_percent"), 100.0),
        "memUsedBytes": min(_int(mem.get("used")), mem_total),
        "memTotalBytes": mem_total,
        "diskUsedBytes": min(_int(disk.get("used")), disk_total),
        "diskTotalBytes": disk_total,
        "uptimeSec": _int(info.get("uptime_seconds")),
        "load1": _float(load[0]) if load else 0.0,
    }


def map_status(st: dict) -> str:
    """smolnugget's app status -> LettHub's."""
    status = st.get("status")
    if status == "running":
        return "running"
    if status == "disabled":
        return "disabled"
    if status == "stopped":
        return "stopped"
    if status == "waiting":  # managed, no process: crashed, restarting or failing to set up
        code = st.get("last_exit_code")
        error = str(st.get("last_error") or "")
        if error.startswith(("setup failed", "cannot start")):
            return "crashed"
        if code is None:
            return "unknown"
        return "stopped" if code == 0 else "crashed"
    return "unknown"


def error_summary(st: dict, status: str) -> str | None:
    """A short fixed phrase from what the supervisor already knows; never log text."""
    error = str(st.get("last_error") or "")
    code = st.get("last_exit_code")
    if status == "crashed":
        if error.startswith("setup failed"):
            return "setup failed"
        if error.startswith("cannot start"):
            return "cannot start the process"
        if isinstance(code, int) and not isinstance(code, bool):
            if _int(st.get("crashes")) >= CRASH_LOOP_AT:
                return clean_text(f"crash loop, last exit code {code}", MAX_ERROR_LEN)
            return clean_text(f"exited with code {code}", MAX_ERROR_LEN)
        return "crashed"
    if error.startswith("setup failed"):
        return "setup failed"
    if error:
        return "update check failed"
    return None


def checkout_branch(repo_dir: Path) -> str:
    try:
        head = (repo_dir / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else ""


def app_report(st: dict, branch: str | None) -> dict | None:
    name = NAME_BAD_RE.sub("-", clean_text(st.get("name"), 64))[:64]
    if not name:
        return None
    status = map_status(st)
    commit = SHA_RE.sub("", str(st.get("commit") or st.get("checkout") or ""))[:10]
    branch = clean_text(branch or "", 128)
    item = {
        "name": name,
        "status": status,
        "commit": commit,
        "branch": branch,
        "uptimeSec": _int(st.get("uptime_seconds")) if status == "running" else 0,
        "restarts": _int(st.get("restarts")),
    }
    if err := error_summary(st, status):
        item["lastError"] = clean_text(err, MAX_ERROR_LEN)
    return item


def build_report(store: Store, system: dict, apps: list | None = None) -> dict:
    """The exact JSON body LettHub expects (it rejects unknown fields)."""
    if apps is None:
        apps = [a for _, a in sorted(store.load().items())]
    items, seen = [], set()
    for app in apps:
        branch = app.branch or checkout_branch(store.repo_dir(app.name))
        item = app_report(app_status(app, store), branch)
        if item is None or item["name"] in seen:
            continue
        seen.add(item["name"])
        items.append(item)
        if len(items) >= MAX_APPS:
            break
    body = {"agent": f"smolnugget/{__version__}", "system": system_report(system), "apps": items}
    while body["apps"] and len(encode(body)) > MAX_BODY:
        body["apps"].pop()
    return body


def encode(body: dict) -> bytes:
    return json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("ascii")


# --- sending -----------------------------------------------------------------------
@dataclass
class Outcome:
    status: int | None = None  # HTTP status; None when there was no response
    error: str | None = None  # short reason, never the key or a response body
    retry_after: float | None = None

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The key must never follow a redirect to another address."""

    def redirect_request(self, *args, **kwargs):
        return None


def report_url(cfg: LettHubConfig) -> str:
    return f"{cfg.url}/api/svc/hosts/{quote(cfg.effective_host(), safe='')}/report"


def parse_retry_after(value: str | None) -> float | None:
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None


def send_report(cfg: LettHubConfig, key: str, payload: bytes, timeout: float = HTTP_TIMEOUT
                ) -> Outcome:
    req = urllib.request.Request(report_url(cfg), data=payload, method="POST", headers={
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": f"smolnugget/{__version__}",
    })
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read(1024)
            return Outcome(resp.status)
    except urllib.error.HTTPError as e:
        retry = parse_retry_after(e.headers.get("Retry-After") if e.headers else None)
        e.close()
        return Outcome(e.code, f"HTTP {e.code}", retry)
    except urllib.error.URLError as e:
        reason = e.reason
        return Outcome(None, f"cannot reach LettHub: {clean_text(type(reason).__name__, 60)}")
    except (OSError, ValueError) as e:  # timeouts, resets, bad URL
        return Outcome(None, f"cannot reach LettHub: {type(e).__name__}")


def explain(outcome: Outcome) -> str:
    return {
        204: "ok",
        400: "LettHub rejected the report as invalid (400)",
        401: "the key is wrong or revoked (401)",
        403: "the key lacks the hosts:report scope (403)",
        413: "the report is too big (413)",
        429: "rate limited (429)",
    }.get(outcome.status, outcome.error or f"unexpected answer (HTTP {outcome.status})")


# --- timing ------------------------------------------------------------------------
def next_delay(outcome: Outcome, failures: int, interval: float) -> tuple[float, int]:
    """(seconds until the next try, consecutive failures) after an attempt."""
    if outcome.ok:
        return float(interval), 0
    failures += 1
    if outcome.status in (401, 403):
        return AUTH_BACKOFF, failures
    if outcome.status == 429 and outcome.retry_after is not None:
        return min(max(outcome.retry_after, 1.0), MAX_RETRY_AFTER), failures
    return min(MAX_BACKOFF, interval * 2 ** (failures - 1)), failures


# --- one attempt, shared by the daemon and `snt letthub test` ------------------------
def attempt(store: Store, cfg: LettHubConfig, sysinfo: SystemInfo) -> Outcome:
    try:
        key = read_key(key_path(store, cfg))
    except LettHubError as e:
        return Outcome(None, str(e))
    try:
        payload = encode(build_report(store, sysinfo.snapshot()))
    except (ConfigError, OSError) as e:
        return Outcome(None, f"cannot build the report: {e}")
    return send_report(cfg, key, payload)


def read_status(store: Store) -> dict:
    try:
        data = json.loads(store.letthub_status_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


class Reporter:
    """Background thread of `snt run`. Nothing here may disturb app supervision: every error
    is caught and only delays the next report."""

    POLL = 1.0

    def __init__(self, store: Store, stop: threading.Event, sender=attempt, clock=time.monotonic):
        self.store = store
        self.stop = stop
        self.sender = sender
        self.clock = clock
        self.sysinfo: SystemInfo | None = None
        self.due = 0.0
        self.failures = 0
        self.last_message: str | None = None  # last failure reason that was logged
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self.run, name="letthub", daemon=True)
        self.thread.start()

    def join(self, timeout: float = 5.0) -> None:
        if self.thread:
            self.thread.join(timeout)

    def run(self) -> None:
        while not self.stop.wait(self.POLL):
            try:
                self.step(self.clock())
            except Exception:  # never let reporting take anything down
                log.debug("letthub report failed unexpectedly", exc_info=True)
                self.due = self.clock() + MAX_BACKOFF

    def step(self, now: float) -> None:
        if now < self.due:
            return
        try:
            cfg = self.store.load_letthub()
        except ConfigError as e:
            self._log_failure(f"invalid letthub config: {e}")
            self.due = now + 30
            return
        if not cfg.enabled:
            self.due = now + 5
            self.failures = 0
            self.last_message = None
            return
        if self.sysinfo is None:
            self.sysinfo = SystemInfo(self.store.home)
            self.due = now + 2  # let the CPU counters build a first interval
            return
        outcome = self.sender(self.store, cfg, self.sysinfo)
        delay, self.failures = next_delay(outcome, self.failures, cfg.interval_sec)
        self.due = now + delay
        if outcome.ok:
            if self.last_message:
                log.info("LettHub reports are going through again")
            self.last_message = None
        else:
            self._log_failure(explain(outcome))
        self._write_status(cfg, outcome, delay)

    def _log_failure(self, message: str) -> None:
        if message != self.last_message:  # once per distinct problem, not every retry
            self.last_message = message
            log.warning("LettHub report not sent: %s", message)

    def _write_status(self, cfg: LettHubConfig, outcome: Outcome, delay: float) -> None:
        old = read_status(self.store)
        now = time.time()
        data = {
            "pid": os.getpid(),
            "host": cfg.effective_host(),
            "last_attempt": now,
            "last_ok": now if outcome.ok else old.get("last_ok"),
            "last_status": outcome.status,
            "last_error": None if outcome.ok else explain(outcome),
            "next_send": now + delay,
            "failures": self.failures,
        }
        try:
            write_atomic(self.store.letthub_status_path, json.dumps(data, indent=2) + "\n")
        except OSError as e:
            log.debug("cannot write letthub status: %s", e)
