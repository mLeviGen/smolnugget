"""Installing `snt run` as a systemd service (Linux)."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from smolnugget.config import Store

UNIT = "smolnugget.service"
HUB_UNIT = "smolnugget-hub.service"


class ServiceError(Exception):
    pass


def _check_platform() -> None:
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        raise ServiceError(
            "services are supported on Linux with systemd only; "
            "elsewhere keep 'snt run' running (e.g. Task Scheduler on Windows, launchd on macOS)"
        )


def unit_name(hub: bool = False) -> str:
    return HUB_UNIT if hub else UNIT


def unit_path(system: bool, hub: bool = False) -> Path:
    if system:
        return Path("/etc/systemd/system") / unit_name(hub)
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "systemd" / "user" / unit_name(hub)


def hub_command(home: Path, host: str, port: int, allow_hosts: list[str]) -> list[str]:
    """`snt hub` arguments for a hub that runs as a service: a key kept in HOME/hub.token."""
    cmd = ["hub", "--host", host, "--port", str(port), "--token-file", str(home / "hub.token")]
    for h in allow_hosts:
        cmd += ["--allow-host", h]
    return cmd


def service_home(store: Store, explicit_home: bool, system: bool) -> tuple[Path, str | None]:
    """Home directory and user for a system service started via sudo."""
    run_as = os.environ.get("SUDO_USER") if system else None
    home = store.home
    if run_as and not explicit_home:
        import pwd
        home = Path(pwd.getpwnam(run_as).pw_dir) / ".smolnugget"
    return home, run_as


def unit_text(home: Path, system: bool, run_as: str | None = None,
              hub_args: list[str] | None = None) -> str:
    pkg_parent = Path(__file__).resolve().parent.parent
    what = "one dashboard for every saved server" if hub_args \
        else "keeps GitHub repos and their processes running"
    command = " ".join(shlex.quote(a) for a in hub_args) if hub_args else "run"
    lines = [
        "[Unit]",
        f"Description=smolnugget - {what}",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
    ]
    if system and run_as:
        lines.append(f"User={run_as}")
    lines += [
        f"WorkingDirectory={pkg_parent}",
        f"ExecStart={sys.executable} -m smolnugget --home {home} {command}",
        "Environment=PYTHONUNBUFFERED=1",
        "Restart=always",
        "RestartSec=5",
    ]
    if not hub_args:  # the hub has no apps to stop, only its ssh tunnels
        lines += [
            "# SIGTERM goes to snt only; it stops the apps itself, then systemd kills leftovers",
            "KillMode=mixed",
            "TimeoutStopSec=90",
        ]
    lines += [
        "",
        "[Install]",
        f"WantedBy={'multi-user.target' if system else 'default.target'}",
        "",
    ]
    return "\n".join(lines)


def _systemctl(system: bool, *args: str) -> None:
    cmd = ["systemctl"] + ([] if system else ["--user"]) + list(args)
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise ServiceError(f"{' '.join(cmd)} failed: {(res.stderr or res.stdout).strip()}")


def install(store: Store, explicit_home: bool, system: bool,
            hub_args: list[str] | None = None) -> list[str]:
    _check_platform()
    if system and os.geteuid() != 0:
        raise ServiceError("a system service needs root: run with sudo, or drop --system")
    home, run_as = service_home(store, explicit_home, system)
    hub = hub_args is not None
    unit = unit_name(hub)
    path = unit_path(system, hub)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit_text(home, system, run_as, hub_args), encoding="utf-8")
    _systemctl(system, "daemon-reload")
    _systemctl(system, "enable", unit)
    _systemctl(system, "restart", unit)
    ctl = "systemctl" if system else "systemctl --user"
    journal = "journalctl -u" if system else "journalctl --user -u"
    short = unit.removesuffix(".service")
    notes = [f"installed {path}", f"service is running: {ctl} status {short}",
             f"logs: {journal} {short} -f"]
    if hub:
        notes.append(f"access key: {home / 'hub.token'} (open the hub as http://HOST:PORT/?t=<key>)")
    if not system:
        user = os.environ.get("USER", "")
        res = subprocess.run(["loginctl", "show-user", user, "-p", "Linger"],
                             capture_output=True, text=True)
        if "Linger=yes" not in res.stdout:
            notes.append("to keep it running after you log out / start on boot, run once:\n"
                         f"  sudo loginctl enable-linger {user}")
    return notes


def uninstall(system: bool, hub: bool = False) -> list[str]:
    _check_platform()
    path = unit_path(system, hub)
    if not path.exists():
        raise ServiceError(f"no service installed at {path}")
    try:
        _systemctl(system, "disable", "--now", unit_name(hub))
    except ServiceError:
        pass
    path.unlink()
    _systemctl(system, "daemon-reload")
    return [f"removed {path} (apps and their files are kept)"]
