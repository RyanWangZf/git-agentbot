#!/usr/bin/env python3
"""One-shot, cron-friendly Codex Remote Control watchdog (Linux/macOS)."""
import argparse
try:
    import fcntl
except ImportError:  # Windows does not provide POSIX file locking.
    fcntl = None
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import time


def positive(value):
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", help="Codex executable (default: managed CLI or PATH)")
    parser.add_argument("--codex-home", default=os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"))
    parser.add_argument("--state-dir", default=str(Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "git-agentbot/codex-watchdog"),
                        help="state root; host and profile subdirectories are added")
    parser.add_argument("--failures", type=positive, default=3)
    parser.add_argument("--cooldown", type=positive, default=600, help="minimum seconds between restarts")
    parser.add_argument("--check-timeout", type=positive, default=90)
    parser.add_argument("--restart-timeout", type=positive, default=360)
    parser.add_argument("--cron-line", action="store_true", help="print a once-per-minute crontab entry without running Codex")
    return parser.parse_args()


def find_codex(explicit, home):
    managed = home / "packages/app-server-daemon/current/bin/codex"
    if explicit:
        candidate = shutil.which(os.path.expanduser(explicit))
    elif managed.is_file() and os.access(managed, os.X_OK):
        candidate = str(managed)
    else:
        candidate = shutil.which("codex")
    if not candidate:
        raise ValueError("Codex executable not found; install Codex or pass --codex")
    # Keep the managed 'current' symlink so updates are picked up.
    return str(Path(candidate).absolute())


def profile_dir(root, home):
    host = socket.gethostname()
    safe_host = "".join(c if c.isalnum() or c in "-_." else "_" for c in host).strip(".") or "host"
    key = hashlib.sha256(str(home).encode()).hexdigest()[:16]
    return root / safe_host / key


def cron_line(args, codex, home, root):
    command = [
        "env", "PATH=" + os.environ.get("PATH", os.defpath),
        sys.executable, str(Path(__file__).resolve()), "--codex", codex,
        "--codex-home", str(home), "--state-dir", str(root),
        "--failures", str(args.failures), "--cooldown", str(args.cooldown),
        "--check-timeout", str(args.check_timeout), "--restart-timeout", str(args.restart_timeout),
    ]
    line = shlex.join(command)
    if any(c in line for c in "%\n\r"):
        raise ValueError("cron entry contains a percent sign or newline; configure cron manually")
    return "* * * * * " + line + " >/dev/null"


def run_cli(codex, home, command, timeout, capture=False):
    env = dict(os.environ, CODEX_HOME=str(home))
    try:
        result = subprocess.run([codex, *command], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return None, "timed out"
    except OSError as exc:
        return None, f"could not execute (errno={exc.errno})"
    if result.returncode:
        return None, f"exit code {result.returncode}"
    return result, None


def check_connection(codex, home, timeout):
    result, error = run_cli(codex, home, ["remote-control", "start", "--json"], timeout, capture=True)
    if error:
        return error
    try:
        data = json.loads(result.stdout)
    except (ValueError, UnicodeError):
        return "invalid JSON response"
    if (isinstance(data, dict) and data.get("mode") == "daemon"
            and data.get("status") == "connected" and data.get("timedOut") is False):
        return None
    return "remote control not connected"


def read_state(path):
    if not path.exists():
        return {"failures": 0, "last_restart": 0}
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or any(type(data.get(k)) is not int or data[k] < 0
                                        for k in ("failures", "last_restart")):
        raise ValueError("invalid state file; inspect and reset it manually")
    return data


def save_state(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data) + "\n")
    temporary.replace(path)


def check_once(args, codex, home, state_path, log):
    state = read_state(state_path)
    error = check_connection(codex, home, args.check_timeout)
    if error is None:
        state["failures"] = 0
        save_state(state_path, state)
        log.info("Remote control healthy.")
        return 0
    state["failures"] += 1
    save_state(state_path, state)
    log.warning("Remote control unhealthy: %s (consecutive failures: %s)", error, state["failures"])
    if state["failures"] < args.failures:
        return 1
    now = int(time.time())
    if now - state["last_restart"] < args.cooldown:
        log.warning("Restart cooldown active.")
        return 1
    # Persist the cooldown before attempting any potentially destructive operation.
    state["last_restart"] = now
    save_state(state_path, state)
    log.warning("Restarting Codex daemon; active turns may be interrupted.")
    _, error = run_cli(codex, home, ["app-server", "daemon", "restart"], args.restart_timeout)
    if error:
        log.error("Daemon restart failed: %s", error)
    else:
        log.info("Daemon restart returned successfully; checking connection next run.")
    return 1  # The next actual health check, not restart's exit code, confirms recovery.


def main():
    args = arguments()
    if fcntl is None:
        print("Codex watchdog requires POSIX file locking (Linux/macOS).", file=sys.stderr)
        return 2
    os.umask(0o077)
    home = Path(args.codex_home).expanduser().resolve()
    root = Path(args.state_dir).expanduser().resolve()
    try:
        codex = find_codex(args.codex, home)
        if args.cron_line:
            print(cron_line(args, codex, home, root))
            return 0
        directory = profile_dir(root, home)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (directory / "watchdog.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Watchdog check already running; skipping.")
                return 0
            log = logging.getLogger("codex-watchdog")
            log.setLevel(logging.INFO)
            formatter = logging.Formatter("[%(asctime)s] %(levelname)s %(message)s")
            for handler in (logging.StreamHandler(sys.stdout),
                            RotatingFileHandler(directory / "watchdog.log", maxBytes=1024 * 1024, backupCount=3)):
                handler.setFormatter(formatter)
                log.addHandler(handler)
            return check_once(args, codex, home, directory / "state.json", log)
    except (OSError, ValueError) as exc:
        print(f"Watchdog error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
