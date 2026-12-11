import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from smolnugget import __version__, letthub as lh
from smolnugget.config import AppConfig, ConfigError, LettHubConfig, Store
from tests.helpers import wait_for
from tests.test_cli import run

POSIX = sys.platform != "win32"
KEY = "lh_sk_testkey0123456789"

SYSTEM = {
    "cpu_percent": 12.34, "load_avg": [0.5, 0.4, 0.3], "uptime_seconds": 1234.9,
    "memory": {"total": 1000, "used": 400, "available": 600},
    "disk": {"total": 5000, "used": 1000, "free": 4000},
}
REPORT_KEYS = {"agent", "system", "apps"}
SYSTEM_KEYS = {"cpuPercent", "memUsedBytes", "memTotalBytes", "diskUsedBytes", "diskTotalBytes",
               "uptimeSec", "load1"}
APP_KEYS = {"name", "status", "commit", "branch", "uptimeSec", "restarts"}


def make_store(root: Path, names=("web", "bot")) -> Store:
    store = Store(root / "home")
    store.save({n: AppConfig(n, "https://example.com/r.git", ["python", "x.py"], branch="main")
                for n in names})
    return store


def write_key(path: Path, text=KEY, mode=0o600) -> Path:
    path.write_text(text, encoding="utf-8")
    if POSIX:
        os.chmod(path, mode)
    return path


class FakeLettHub:
    """Records requests; answers with the queued (status, headers) or 204."""

    def __init__(self):
        self.requests = []
        self.replies = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.requests.append((self.path, dict(self.headers), body))
                status, headers = outer.replies.pop(0) if outer.replies else (204, {})
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_body_matches_the_contract(self):
        body = lh.build_report(make_store(self.root), SYSTEM)
        self.assertEqual(set(body), REPORT_KEYS)
        self.assertEqual(body["agent"], f"smolnugget/{__version__}")
        s = body["system"]
        self.assertEqual(set(s), SYSTEM_KEYS)
        self.assertEqual((s["cpuPercent"], s["load1"], s["uptimeSec"]), (12.34, 0.5, 1234))
        self.assertEqual((s["memUsedBytes"], s["memTotalBytes"]), (400, 1000))
        self.assertEqual((s["diskUsedBytes"], s["diskTotalBytes"]), (1000, 5000))
        for k in SYSTEM_KEYS - {"cpuPercent", "load1"}:
            self.assertIs(type(s[k]), int, k)
        self.assertEqual([a["name"] for a in body["apps"]], ["bot", "web"])
        for a in body["apps"]:
            self.assertTrue(APP_KEYS <= set(a) <= APP_KEYS | {"lastError"})
            self.assertIn(a["status"], lh.STATUSES)
            self.assertEqual(a["branch"], "main")
            self.assertRegex(a["commit"], r"^[A-Za-z0-9._-]{0,64}$")
        json.loads(lh.encode(body))

    def test_missing_platform_numbers_become_zero_and_used_stays_within_total(self):
        s = lh.system_report({"cpu_percent": None, "load_avg": None, "uptime_seconds": None,
                              "memory": None, "disk": {"total": 10, "used": 99}})
        self.assertEqual(s["cpuPercent"], 0.0)
        self.assertEqual((s["memUsedBytes"], s["memTotalBytes"]), (0, 0))
        self.assertEqual((s["diskUsedBytes"], s["diskTotalBytes"]), (10, 10))
        self.assertEqual((s["load1"], s["uptimeSec"]), (0.0, 0))
        self.assertEqual(lh.system_report({"cpu_percent": 250.0})["cpuPercent"], 100.0)
        self.assertEqual(lh.system_report({"cpu_percent": float("nan")})["cpuPercent"], 0.0)

    def test_names_are_sanitized_and_unique(self):
        item = lh.app_report({"name": "we\nb bot/é", "status": "stopped"}, None)
        self.assertRegex(item["name"], r"^[A-Za-z0-9._-]{1,64}$")
        self.assertIsNone(lh.app_report({"name": "  \n", "status": "stopped"}, None))
        long = lh.app_report({"name": "x" * 200, "status": "stopped"}, None)
        self.assertEqual(len(long["name"]), 64)
        store = make_store(self.root, names=("a", "b"))
        apps = list(store.load().values())
        apps.append(AppConfig("a", "https://example.com/r.git", ["x"]))
        names = [a["name"] for a in lh.build_report(store, SYSTEM, apps)["apps"]]
        self.assertEqual(names, ["a", "b"])

    def test_commit_and_branch_are_cleaned(self):
        item = lh.app_report({"name": "a", "status": "running", "commit": "ab12 cd\n;34" + "f" * 80,
                              "uptime_seconds": 5.7}, "feat/x\n" + "b" * 300)
        self.assertRegex(item["commit"], r"^[A-Za-z0-9._-]{0,64}$")
        self.assertLessEqual(len(item["branch"]), 128)
        self.assertNotIn("\n", item["branch"])
        self.assertEqual(item["uptimeSec"], 5)

    def test_error_is_a_short_fixed_phrase_never_log_text(self):
        secret = "fatal: could not read from https://user:ghp_SECRET@github.com/x.git\nline2"
        crashed = {"name": "a", "status": "waiting", "last_exit_code": 3, "crashes": 1,
                   "last_error": secret}
        item = lh.app_report(crashed, None)
        self.assertEqual((item["status"], item["lastError"]), ("crashed", "exited with code 3"))
        crashed["crashes"] = 4
        self.assertEqual(lh.app_report(crashed, None)["lastError"], "crash loop, last exit code 3")
        sync = lh.app_report({"name": "a", "status": "running", "last_error": secret}, None)
        self.assertEqual(sync["lastError"], "update check failed")
        setup = lh.app_report({"name": "a", "status": "waiting",
                               "last_error": "setup failed: pip said " + secret}, None)
        self.assertEqual((setup["status"], setup["lastError"]), ("crashed", "setup failed"))
        for it in (item, sync, setup):
            self.assertNotIn("SECRET", json.dumps(it))
            self.assertLessEqual(len(it["lastError"]), 500)
        self.assertNotIn("lastError", lh.app_report({"name": "a", "status": "running"}, None))

    def test_status_mapping(self):
        m = lh.map_status
        self.assertEqual(m({"status": "running"}), "running")
        self.assertEqual(m({"status": "disabled"}), "disabled")
        self.assertEqual(m({"status": "stopped"}), "stopped")
        self.assertEqual(m({"status": "waiting", "last_exit_code": 1}), "crashed")
        self.assertEqual(m({"status": "waiting", "last_exit_code": 0}), "stopped")
        self.assertEqual(m({"status": "waiting"}), "unknown")
        self.assertEqual(m({"status": "waiting", "last_error": "cannot start: x"}), "crashed")
        self.assertEqual(m({"status": "???"}), "unknown")

    def test_at_most_100_apps(self):
        names = [f"app{i:03d}" for i in range(130)]
        body = lh.build_report(make_store(self.root, names), SYSTEM)
        self.assertEqual(len(body["apps"]), 100)
        self.assertLessEqual(len(lh.encode(body)), lh.MAX_BODY)

    def test_branch_falls_back_to_the_checkout(self):
        store = Store(self.root / "home")
        store.save({"a": AppConfig("a", "https://example.com/r.git", ["x"])})
        git_dir = store.repo_dir("a") / ".git"
        git_dir.mkdir(parents=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/develop\n")
        self.assertEqual(lh.build_report(store, SYSTEM)["apps"][0]["branch"], "develop")

    def test_state_with_exit_code_is_written_by_the_supervisor(self):
        from smolnugget.supervisor import AppRunner
        store = make_store(self.root, names=("a",))
        r = AppRunner(store.get("a"), store)
        r.last_exit_code, r.crashes = 2, 3
        r.save_state()
        st = store.read_state("a")
        self.assertEqual((st["last_exit_code"], st["crashes"]), (2, 3))


class KeyFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_missing(self):
        with self.assertRaisesRegex(lh.LettHubError, "not found"):
            lh.read_key(self.root / "nope.key")

    def test_read_strips_newline(self):
        self.assertEqual(lh.read_key(write_key(self.root / "k", KEY + "\n")), KEY)

    def test_rejects_empty_or_odd_content(self):
        for text in ("", "  \n", "two words", "key\x00x", "ключ"):
            with self.subTest(text=text), self.assertRaises(lh.LettHubError) as cm:
                lh.read_key(write_key(self.root / "k", text))
            self.assertNotIn("two words", str(cm.exception))

    @unittest.skipIf(not POSIX, "POSIX permissions")
    def test_group_or_world_readable_is_refused(self):
        for mode in (0o640, 0o604, 0o644, 0o660):
            path = write_key(self.root / "k", mode=mode)
            with self.subTest(mode=oct(mode)), self.assertRaisesRegex(lh.LettHubError, "chmod 600"):
                lh.read_key(path)
        self.assertEqual(lh.read_key(write_key(self.root / "k", mode=0o400)), KEY)

    def test_default_path_and_override(self):
        store = Store(self.root / "h")
        self.assertEqual(lh.key_path(store, LettHubConfig()), store.home / "letthub.key")
        self.assertEqual(lh.key_path(store, LettHubConfig(key_file=str(self.root / "k"))),
                         self.root / "k")


class ConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "home")

    def test_defaults(self):
        cfg = self.store.load_letthub()
        self.assertEqual((cfg.enabled, cfg.url, cfg.interval_sec, cfg.key_file),
                         (False, "https://hub.lettcups.top", 30, None))
        self.assertRegex(cfg.effective_host(), r"^[a-z0-9][a-z0-9.-]{0,62}$")

    def test_validation(self):
        bad = [dict(url="http://example.com"), dict(url="ftp://localhost"), dict(url=""),
               dict(url="https://u:p@hub.example.com"), dict(url="https://h.example.com/?k=1"),
               dict(host="Bad_Host"), dict(host="-x"), dict(host="a" * 64),
               dict(interval_sec=9), dict(interval_sec=301), dict(interval_sec=True),
               dict(interval_sec="30"), dict(enabled="yes"), dict(key_file="")]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(ConfigError):
                LettHubConfig(**kw).validate()
        for kw in (dict(url="http://localhost:8080"), dict(url="http://127.0.0.1:1/"),
                   dict(url="https://hub.example.com/"), dict(host="a.b-c1", interval_sec=300)):
            LettHubConfig(**kw).validate()
        self.assertEqual(LettHubConfig(url="https://hub.example.com/").validate().url,
                         "https://hub.example.com")

    def test_unknown_keys_and_no_key_in_config(self):
        with self.assertRaisesRegex(ConfigError, "unknown"):
            LettHubConfig.from_dict({"enabled": True, "key": KEY})
        self.assertNotIn("key", LettHubConfig().to_dict())

    def test_saving_apps_keeps_the_letthub_section(self):
        self.store.save({"a": AppConfig("a", "https://example.com/r.git", ["x"])})
        self.store.save_letthub(LettHubConfig(enabled=True, interval_sec=60))
        apps = self.store.load()
        apps["a"].enabled = False
        self.store.save(apps)
        cfg = self.store.load_letthub()
        self.assertEqual((cfg.enabled, cfg.interval_sec), (True, 60))
        self.assertIn("a", self.store.load())

    def test_letthub_without_apps_section_yet(self):
        self.store.save_letthub(LettHubConfig(enabled=True))
        self.assertEqual(self.store.load(), {})
        self.store.save({"a": AppConfig("a", "https://example.com/r.git", ["x"])})
        self.assertTrue(self.store.load_letthub().enabled)


class TimingTest(unittest.TestCase):
    def test_success_resets(self):
        self.assertEqual(lh.next_delay(lh.Outcome(204), 5, 30), (30.0, 0))

    def test_errors_back_off_up_to_five_minutes(self):
        delays, failures = [], 0
        for _ in range(8):
            delay, failures = lh.next_delay(lh.Outcome(None, "x"), failures, 30)
            delays.append(delay)
        self.assertEqual(delays, [30, 60, 120, 240, 300, 300, 300, 300])
        self.assertEqual(lh.next_delay(lh.Outcome(500), 0, 10), (10, 1))

    def test_retry_after_is_honoured_and_capped(self):
        self.assertEqual(lh.next_delay(lh.Outcome(429, retry_after=77), 0, 30)[0], 77)
        self.assertEqual(lh.next_delay(lh.Outcome(429, retry_after=99999), 0, 30)[0],
                         lh.MAX_RETRY_AFTER)
        self.assertEqual(lh.next_delay(lh.Outcome(429), 0, 30)[0], 30)  # no header: backoff
        self.assertEqual(lh.parse_retry_after("12"), 12.0)
        self.assertIsNone(lh.parse_retry_after("Wed, 21 Oct"))

    def test_auth_errors_wait_ten_minutes(self):
        for status in (401, 403):
            self.assertEqual(lh.next_delay(lh.Outcome(status), 0, 30)[0], 600)


class ReporterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = make_store(Path(tmp.name))
        self.outcomes = []
        self.calls = 0

        def sender(store, cfg, sysinfo):
            self.calls += 1
            return self.outcomes.pop(0)

        self.rep = lh.Reporter(self.store, threading.Event(), sender=sender)

    def enable(self, **kw):
        self.store.save_letthub(LettHubConfig(enabled=True, **kw))

    def test_does_nothing_while_disabled(self):
        for t in range(0, 100, 6):
            self.rep.step(float(t))
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.letthub_status_path.exists())

    def test_schedule_backoff_and_recovery(self):
        self.enable(interval_sec=30)
        self.outcomes = [lh.Outcome(204), lh.Outcome(None, "net"), lh.Outcome(None, "net"),
                         lh.Outcome(204)]
        self.rep.step(0.0)  # first call only prepares the CPU counters
        self.assertEqual(self.calls, 0)
        self.rep.step(2.0)
        self.assertEqual((self.calls, self.rep.due), (1, 32.0))
        self.rep.step(31.0)  # not due
        self.assertEqual(self.calls, 1)
        self.rep.step(32.0)
        self.assertEqual(self.rep.due, 32 + 30)
        self.rep.step(62.0)
        self.assertEqual(self.rep.due, 62 + 60)
        self.rep.step(122.0)
        self.assertEqual((self.rep.due, self.rep.failures), (152.0, 0))
        status = lh.read_status(self.store)
        self.assertEqual(status["last_status"], 204)
        self.assertGreater(status["next_send"], status["last_attempt"])

    def test_auth_failure_logged_once_and_backs_off(self):
        self.enable()
        self.outcomes = [lh.Outcome(401, "HTTP 401"), lh.Outcome(401, "HTTP 401")]
        self.rep.step(0.0)
        with self.assertLogs("snt.letthub", "WARNING") as cm:
            self.rep.step(2.0)
            self.assertEqual(self.rep.due, 602.0)
            self.rep.step(602.0)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("401", cm.output[0])
        self.assertEqual(lh.read_status(self.store)["last_status"], 401)

    def test_429_uses_retry_after(self):
        self.enable()
        self.outcomes = [lh.Outcome(429, "HTTP 429", 120)]
        self.rep.step(0.0)
        self.rep.step(2.0)
        self.assertEqual(self.rep.due, 122.0)

    def test_broken_config_is_not_fatal(self):
        self.store.config_path.write_text('{"apps": {}, "letthub": {"interval_sec": 1}}')
        self.rep.step(0.0)
        self.assertEqual(self.calls, 0)

    def test_exception_in_sender_does_not_escape_run(self):
        self.enable()
        self.rep.sysinfo = object()
        self.rep.sender = lambda *a: 1 / 0
        self.rep.POLL = 0.01
        self.rep.start()
        time.sleep(0.2)
        self.assertTrue(self.rep.thread.is_alive())
        self.rep.stop.set()
        self.rep.join()
        self.assertFalse(self.rep.thread.is_alive())


class CliHttpTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.store = make_store(self.root)
        self.hub = FakeLettHub()
        self.addCleanup(self.hub.close)
        self.keyfile = write_key(self.root / "my.key")

    def snt(self, *argv):
        return run("--home", str(self.home), *argv)

    def enable(self, *extra):
        return self.snt("letthub", "enable", "--url", self.hub.url, "--host", "Box-1",
                        "--interval", "45", "--key-file", str(self.keyfile), *extra)

    def test_enable_status_disable(self):
        code, out, err = self.enable()
        self.assertEqual(code, 0, err)
        self.assertIn("box-1", out)
        cfg = self.store.load_letthub()
        self.assertEqual((cfg.enabled, cfg.host, cfg.interval_sec), (True, "box-1", 45))
        self.assertEqual(cfg.key_file, str(self.keyfile.absolute()))
        self.assertNotIn(KEY, self.store.config_path.read_text())
        self.assertEqual(set(self.store.load()), {"web", "bot"})

        code, out, _ = self.snt("letthub", "status")
        self.assertEqual(code, 0)
        self.assertIn("enabled", out)
        self.assertIn("never", out)
        self.assertIn("snt is not running", out)
        self.assertNotIn(KEY, out)

        code, out, _ = self.snt("letthub", "disable")
        self.assertEqual(code, 0)
        self.assertFalse(self.store.load_letthub().enabled)
        self.assertEqual(self.store.load_letthub().host, "box-1")
        self.assertIn("disabled", self.snt("letthub", "status")[1])

    def test_enable_validates_and_warns_about_the_key(self):
        code, _, err = self.snt("letthub", "enable", "--url", "http://example.com")
        self.assertEqual(code, 1)
        self.assertIn("https", err)
        self.assertFalse(self.store.load_letthub().enabled)
        code, _, err = self.snt("letthub", "enable", "--interval", "5")
        self.assertEqual(code, 1)
        code, _, err = self.snt("letthub", "enable", "--host", "Bad Host")
        self.assertEqual(code, 1)
        code, out, _ = self.snt("letthub", "enable", "--key-file", str(self.root / "missing"))
        self.assertEqual(code, 0)
        self.assertIn("not found", out)
        code, _, err = self.snt("letthub", "disable", "--host", "x")
        self.assertEqual(code, 1)
        self.assertIn("only go with", err)

    def test_test_sends_the_documented_request(self):
        self.enable()
        code, out, err = self.snt("letthub", "test")
        self.assertEqual(code, 0, err)
        self.assertIn("HTTP 204", out)
        self.assertNotIn(KEY, out + err)
        (path, headers, raw), = self.hub.requests
        self.assertEqual(path, "/api/svc/hosts/box-1/report")
        h = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(h["authorization"], f"Bearer {KEY}")
        self.assertEqual(h["content-type"], "application/json")
        self.assertLessEqual(len(raw), 64 * 1024)
        body = json.loads(raw)
        self.assertEqual(set(body), REPORT_KEYS)
        self.assertEqual(set(body["system"]), SYSTEM_KEYS)
        self.assertEqual(body["agent"], f"smolnugget/{__version__}")
        self.assertEqual([a["name"] for a in body["apps"]], ["bot", "web"])
        for a in body["apps"]:
            self.assertTrue(APP_KEYS <= set(a) <= APP_KEYS | {"lastError"})
        s = body["system"]
        self.assertLessEqual(s["memUsedBytes"], s["memTotalBytes"])
        self.assertLessEqual(s["diskUsedBytes"], s["diskTotalBytes"])
        self.assertTrue(0 <= s["cpuPercent"] <= 100)
        self.assertGreater(s["diskTotalBytes"], 0)

    def test_test_reports_errors(self):
        self.enable()
        for status, text in ((401, "wrong or revoked"), (403, "hosts:report"), (400, "invalid"),
                             (413, "too big"), (429, "rate limited")):
            self.hub.replies.append((status, {"Retry-After": "5"}))
            code, out, err = self.snt("letthub", "test")
            self.assertEqual(code, 1)
            self.assertIn(text, err)
            self.assertNotIn(KEY, out + err)

    def test_test_without_key_sends_nothing(self):
        self.enable()
        self.keyfile.unlink()
        code, _, err = self.snt("letthub", "test")
        self.assertEqual(code, 1)
        self.assertIn("not found", err)
        self.assertEqual(self.hub.requests, [])

    @unittest.skipIf(not POSIX, "POSIX permissions")
    def test_world_readable_key_is_not_sent(self):
        self.enable()
        os.chmod(self.keyfile, 0o644)
        code, _, err = self.snt("letthub", "test")
        self.assertEqual(code, 1)
        self.assertIn("chmod 600", err)
        self.assertEqual(self.hub.requests, [])

    def test_redirects_are_not_followed(self):
        other = FakeLettHub()
        self.addCleanup(other.close)
        self.enable()
        self.hub.replies.append((307, {"Location": other.url + "/steal"}))
        code, _, err = self.snt("letthub", "test")
        self.assertEqual(code, 1)
        self.assertEqual(other.requests, [])

    def test_unreachable_server(self):
        self.enable()
        self.hub.close()
        code, _, err = self.snt("letthub", "test")
        self.assertEqual(code, 1)
        self.assertIn("cannot reach", err)

    def test_status_after_a_daemon_report(self):
        self.enable()
        cfg = self.store.load_letthub()
        rep = lh.Reporter(self.store, threading.Event())
        rep.sysinfo = lh.SystemInfo(self.store.home)
        rep.step(0.0)
        self.assertEqual(len(self.hub.requests), 1)
        code, out, _ = self.snt("letthub", "status")
        self.assertIn("HTTP 204", out.replace("last HTTP ", "HTTP "))
        self.assertIn(cfg.effective_host(), out)
        self.assertNotRegex(out, r"last send never")

    def test_daemon_reports_in_the_background(self):
        from smolnugget.supervisor import Daemon
        self.enable("--interval", "10")
        d = Daemon(self.store, None, tick=0.1)
        t = threading.Thread(target=d.run)
        t.start()
        self.addCleanup(lambda: (d.request_stop(), t.join(30)))
        wait_for(lambda: self.hub.requests, timeout=20)
        self.assertEqual(self.hub.requests[0][0], "/api/svc/hosts/box-1/report")
        wait_for(lambda: self.store.letthub_status_path.exists(), timeout=5)
        self.assertEqual(lh.read_status(self.store)["last_status"], 204)

    def test_remote_forwarding_keeps_the_arguments(self):
        from smolnugget.remote import strip_remote_args
        argv = ["-r", "prod", "letthub", "enable", "--interval", "60"]
        self.assertEqual(strip_remote_args(argv), ["letthub", "enable", "--interval", "60"])


if __name__ == "__main__":
    unittest.main()
