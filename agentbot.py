#!/usr/bin/env python3
"""Poll GitHub PRs and issues and dispatch configured local job launchers."""

import argparse
import base64
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from hashlib import sha256
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


API = "https://api.github.com"
LOG = logging.getLogger("agentbot")
OVERLAP = timedelta(minutes=5)
REPO_NAME = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
PROFILE_NAME = re.compile(r"[A-Za-z0-9_-]+")
REPLY_MARKER = "<!-- agentbot:"
TOKEN_VALUE = re.compile(r"[A-Za-z0-9_-]+")
GH_TOKEN_TTL_SECONDS = 60
GITHUB_TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
DEFAULT_REQUEST_TIMEOUT_SECONDS = 24 * 60 * 60
TIMEOUT_RESULT = "**Timed out.** The request reached its execution deadline."
WAIT_TIMEOUT_RESULT = TIMEOUT_RESULT + " A separately submitted job may still be running."
REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["complete", "wait"]},
        "message": {"type": "string"},
        "wait_seconds": {"type": "integer"},
        "checkpoint": {"type": "string"},
    },
    "required": ["action", "message", "wait_seconds", "checkpoint"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class WaitRequest:
    seconds: int
    message: str
    checkpoint: str


def now():
    return datetime.now(timezone.utc)


def timestamp(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def load_config(path):
    with path.open("rb") as file:
        config = tomllib.load(file)
    github = config.setdefault("github", {})
    if not isinstance(github.get("gh_path", "gh"), str) or not github.get("gh_path", "gh").strip():
        raise ValueError("github.gh_path must be the GitHub CLI executable path")
    default_token = github.get("token_file")
    settings = config.get("worker", {})
    mention = settings.get("mention", "@agentbot")
    if not re.fullmatch(r"@[A-Za-z0-9_-]+", mention):
        raise ValueError("worker.mention must be an @name")
    if type(settings.get("poll_seconds", 60)) is not int or settings.get("poll_seconds", 60) < 10:
        raise ValueError("worker.poll_seconds must be an integer of at least 10")
    timeout = settings.get("request_timeout_seconds", DEFAULT_REQUEST_TIMEOUT_SECONDS)
    if type(timeout) is not int or timeout < 1:
        raise ValueError("worker.request_timeout_seconds must be a positive integer")
    repos = config["repositories"]
    if not repos or len({repo.casefold() for repo in repos}) != len(repos):
        raise ValueError("Configure at least one repository and avoid duplicate names")
    for repo, settings in repos.items():
        users = settings["allow_users"]
        if (not REPO_NAME.fullmatch(repo) or repo.endswith(("/.", "/.."))
                or not isinstance(users, list) or not users):
            raise ValueError(f"Set owner/repo and a nonempty allow_users list for {repo}")
        if any(not isinstance(user, str) or not user.strip() for user in users):
            raise ValueError(f"Invalid GitHub login in allow_users for {repo}")
        token_file = settings.get("token_file", default_token)
        if token_file is not None:
            if not isinstance(token_file, str) or not token_file.strip():
                raise ValueError(f"Set token_file to a file path for {repo}")
            token_file = path.parent / Path(token_file).expanduser()
            if not token_file.is_file():
                raise ValueError(f"The personal access token file for {repo} does not exist")
        settings["token_file"] = token_file
        for name, profile in settings.get("profiles", {}).items():
            command = profile["command"]
            limit = profile.get("timeout_seconds", timeout)
            if (not PROFILE_NAME.fullmatch(name) or not isinstance(command, list)
                    or not command or not all(isinstance(arg, str) for arg in command)
                    or not Path(command[0]).is_absolute()):
                raise ValueError(f"{repo}/{name} must use an absolute launcher path and argument list")
            if type(limit) is not int or limit < 1:
                raise ValueError(f"{repo}/{name} requires a positive integer timeout_seconds")
    return config


class GitHub:
    def __init__(self, config):
        self.config = config
        self.identities = {}
        self.cli_credential = None

    @staticmethod
    def request(path, token, method="GET", data=None):
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agentbot",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(data).encode()
        request = Request(API + path, data=data, headers=headers, method=method)
        with urlopen(request, timeout=20) as response:
            return json.load(response), response.headers.get("Link", "")

    def token(self, repo):
        token_file = self.config["repositories"][repo]["token_file"]
        if token_file is None:
            return self.cli_token()
        token = token_file.read_text(encoding="utf-8-sig").strip()
        if not TOKEN_VALUE.fullmatch(token):
            raise ValueError(f"Expected one personal access token in the token file for {repo}")
        return token

    def cli_token(self):
        gh = self.config["github"].get("gh_path", "gh")
        saved = self.cli_credential
        if saved and saved[0] == gh and time.monotonic() < saved[1]:
            return saved[2]
        env = os.environ.copy()
        for name in GITHUB_TOKEN_ENV:
            env.pop(name, None)
        env["GH_PROMPT_DISABLED"] = "1"
        try:
            process = subprocess.run(
                [gh, "auth", "token", "--hostname", "github.com"],
                env=env, stdin=subprocess.DEVNULL, capture_output=True,
                encoding="utf-8", errors="replace", timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("Could not read GitHub CLI credentials. Check gh auth status.") from None
        token = process.stdout.strip()
        if process.returncode or not TOKEN_VALUE.fullmatch(token):
            raise ValueError("GitHub CLI has no usable login for github.com. Run gh auth login.")
        self.cli_credential = (gh, time.monotonic() + GH_TOKEN_TTL_SECONDS, token)
        return token

    def login(self, repo):
        token = self.token(repo)
        token_file = self.config["repositories"][repo]["token_file"]
        cached = self.identities.get(token_file)
        if cached and cached[0] == token:
            return cached[1]
        data, _ = self.request("/user", token)
        login = data["login"].casefold()
        self.identities[token_file] = (token, login)
        return login

    def send(self, repo, path, method="GET", data=None):
        try:
            return self.request(path, self.token(repo), method, data)
        except HTTPError as error:
            if error.code == 401 and self.config["repositories"][repo]["token_file"] is None:
                self.cli_credential = None
            raise

    def pages(self, repo, path, **query):
        path += "?" + urlencode({"per_page": 100, **query})
        while path:
            items, links = self.send(repo, path)
            yield from items
            match = re.search(r'<(https://api\.github\.com/[^>]+)>;\s*rel="next"', links)
            path = match[1][len(API):] if match else None


@contextmanager
def database(path):
    connection = sqlite3.connect(path, timeout=20)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize(path):
    with database(path) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS cursors (
                repo TEXT PRIMARY KEY, since TEXT NOT NULL, enabled TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                key TEXT PRIMARY KEY, repo TEXT NOT NULL, target_number INTEGER NOT NULL,
                target_kind TEXT NOT NULL DEFAULT 'pr',
                sha TEXT NOT NULL, source TEXT NOT NULL, command TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', progress TEXT, result TEXT, reply INTEGER,
                published INTEGER NOT NULL DEFAULT 0, deadline_at REAL, wake_at REAL, checkpoint TEXT
            );
        """)
        db.execute("BEGIN")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}
        if "pr" in columns:
            db.execute("ALTER TABLE jobs RENAME COLUMN pr TO target_number")
        if "target_kind" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN target_kind TEXT NOT NULL DEFAULT 'pr'")
        if "progress" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN progress TEXT")
        if "deadline_at" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN deadline_at REAL")
        if "wake_at" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN wake_at REAL")
        if "checkpoint" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN checkpoint TEXT")
        db.execute("""
            UPDATE jobs SET state = 'done', progress = NULL, wake_at = NULL, result = ?, published = 0
            WHERE state = 'running'
        """, ("**Interrupted.** The worker stopped during execution. Check its local logs before resubmitting.",))


def parse_request(item, mention, allowed_users):
    body = item.get("body") or ""
    if body.startswith(REPLY_MARKER):
        return None
    user = item.get("user") or {}
    if user.get("type") != "User" or user.get("login", "").casefold() not in allowed_users:
        return None
    lines = body.splitlines()
    for index, line in enumerate(lines):
        pieces = line.strip().split(maxsplit=1)
        if pieces and pieces[0].casefold() == mention.casefold():
            command = pieces[1] if len(pieces) > 1 else ""
            if command.casefold() in ("ping", "help"):
                return command
            return "\n".join([command, *lines[index + 1:]]).strip() or "help"
    return None


def resolve_target(github, repo, kind, item):
    if kind == "pr":
        return item["number"], "pr", item["head"]["sha"]
    url_field = "issue_url" if kind == "comment" else "pull_request_url"
    number = int(item[url_field].rsplit("/", 1)[1])
    prefix = f"/repos/{repo}"
    if kind == "comment":
        issue, _ = github.send(repo, f"{prefix}/issues/{number}")
        if not issue.get("pull_request"):
            return number, "issue", ""
    pr, _ = github.send(repo, f"{prefix}/pulls/{number}")
    return number, "pr", pr["head"]["sha"]


def poll_repo(github, path, repo, config, mention):
    scan_start = timestamp(now())
    with database(path) as db:
        db.execute("INSERT OR IGNORE INTO cursors VALUES (?, ?, ?)", (repo, scan_start, scan_start))
        cursor = db.execute("SELECT * FROM cursors WHERE repo = ?", (repo,)).fetchone()
    cutoff = max(cursor["enabled"], timestamp(datetime.fromisoformat(cursor["since"]) - OVERLAP))
    since = timestamp(datetime.fromisoformat(cutoff) - timedelta(seconds=1))
    allowed = {user.casefold() for user in config["allow_users"]}
    prefix = f"/repos/{repo}"
    sources = (
        ("pr", "/pulls", {"state": "all", "sort": "created", "direction": "desc"}),
        ("comment", "/issues/comments", {"since": since}),
        ("review-comment", "/pulls/comments", {"since": since}),
    )
    for kind, endpoint, query in sources:
        for item in github.pages(repo, prefix + endpoint, **query):
            created = item["created_at"]
            if created < cutoff:
                if kind == "pr":
                    break
                continue
            command = parse_request(item, mention, allowed)
            if command is None:
                continue
            key = f"{repo.casefold()}:{kind}:{item['id']}"
            with database(path) as db:
                if db.execute("SELECT 1 FROM jobs WHERE key = ?", (key,)).fetchone():
                    continue
            try:
                number, target_kind, sha = resolve_target(github, repo, kind, item)
            except HTTPError as error:
                if kind == "comment" and error.code == 404:
                    error.close()
                    continue
                raise
            with database(path) as db:
                db.execute("""
                    INSERT OR IGNORE INTO jobs (key, repo, target_number, target_kind, sha, source, command)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (key, repo, number, target_kind, sha, item["html_url"], command))
    with database(path) as db:
        db.execute("UPDATE cursors SET since = ? WHERE repo = ?", (scan_start, repo))


def run_process(command, data, timeout, stdout, *, stderr=None, cwd=None, env=None):
    with subprocess.Popen(
        command, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
        stdout=stdout, stderr=stderr, cwd=cwd, env=env, start_new_session=(os.name == "posix"),
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        try:
            process.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
                subprocess.run(
                    [str(system_root / "System32" / "taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, check=False,
                )
                if process.poll() is None:
                    process.kill()
            raise
        return process.returncode


def log_process_failure(job, operation, output):
    length = output.seek(0, os.SEEK_END)
    output.seek(max(0, length - 4000))
    LOG.warning("%s for %s: %s", operation, job["key"], output.read().decode(errors="replace").strip())


def remaining_seconds(deadline, limit=None):
    remaining = deadline - time.time()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("Agentbot request", 0)
    return remaining if limit is None else min(remaining, limit)


def linux_sandbox_permission_denied(job, env, deadline):
    if sys.platform != "linux":
        return False
    bwrap, true = shutil.which("bwrap"), shutil.which("true")
    if not bwrap or not true:
        return False  # Codex can use its bundled helper when bwrap is absent.
    with tempfile.TemporaryFile() as output:
        try:
            status = run_process(
                [bwrap, "--unshare-user", "--unshare-net", "--ro-bind", "/", "/", "--", true],
                None, remaining_seconds(deadline, 5), output, stderr=subprocess.STDOUT, env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False  # Let Codex handle inconclusive probes.
        output.seek(0)
        detail = output.read(4000).lower()
        if status and any(error in detail for error in (
            b"operation not permitted", b"permission denied", b"no permissions to create",
        )):
            log_process_failure(job, "Codex Linux sandbox permission check failed", output)
            return True
    return False


def prepare_checkout(job, checkout, git, env, github, deadline):
    checkout.mkdir()
    git_env = {
        name: value for name, value in env.items()
        if not name.startswith(("GIT_CONFIG", "GIT_TRACE"))
        and name not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_NAMESPACE")
    }
    git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    repo = job["repo"]
    remote = f"https://github.com/{repo}.git"
    revision = job["sha"] or "HEAD"
    with tempfile.TemporaryFile() as output:
        status = run_process(
            [git, "init", "--quiet", "--template="], None, remaining_seconds(deadline, 30), output,
            stderr=subprocess.STDOUT, cwd=checkout, env=git_env,
        )
        if status == 0:
            token = github.token(repo)
            auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            fetch_env = {**git_env, "AGENTBOT_FETCH_AUTH": f"Authorization: Basic {auth}"}
            status = run_process(
                [git, "--config-env=http.https://github.com/.extraHeader=AGENTBOT_FETCH_AUTH",
                 "fetch", "--quiet", "--no-tags", "--depth=1", "--", remote, revision],
                None, remaining_seconds(deadline, 180), output, stderr=subprocess.STDOUT,
                cwd=checkout, env=fetch_env,
            )
        if status == 0:
            status = run_process(
                [git, "checkout", "--quiet", "--detach", "FETCH_HEAD"], None, remaining_seconds(deadline, 120),
                output, stderr=subprocess.STDOUT, cwd=checkout, env=git_env,
            )
        if status:
            log_process_failure(job, "Could not prepare checkout", output)
    return status == 0


def read_codex_result(answer):
    if not answer.is_file():
        return "**Failed.** Codex returned no final message. See the worker's local log."
    with answer.open("rb") as file:
        raw = file.read(64_001)
    if not raw:
        return "**Failed.** Codex returned no final message. See the worker's local log."
    if len(raw) > 64_000:
        raise ValueError("Codex final response exceeded the structured output limit")
    decoded = json.loads(raw)
    if not isinstance(decoded, dict) or not isinstance(decoded.get("message"), str):
        raise ValueError("Codex returned an invalid structured response")
    message = decoded["message"].strip()
    if not message:
        raise ValueError("Codex returned an empty response")
    if len(message) > 12_000:
        message = message[:12_000] + "\n\n[Output truncated.]"
    if decoded.get("action") == "complete":
        return message
    seconds, checkpoint = decoded.get("wait_seconds"), decoded.get("checkpoint")
    if (decoded.get("action") == "wait" and type(seconds) is int and seconds > 0
            and isinstance(checkpoint, str) and checkpoint.strip()):
        return WaitRequest(seconds, message, checkpoint.strip()[:6000])
    raise ValueError("Codex did not provide a valid wait interval and checkpoint")


def run_codex(job, request, *, github, state_dir, progress):
    git, codex = shutil.which("git"), shutil.which("codex")
    if not git or not codex:
        return "**Blocked.** The deployment host needs Git and the Codex CLI on its PATH."
    deadline = job["deadline_at"]
    checkpoint = job["checkpoint"]
    request_id = sha256(job["key"].encode()).hexdigest()[:24]
    job_dir = state_dir / "workspaces" / f"request-{request_id}"
    checkout = job_dir / "repo"
    try:
        env = {name: value for name, value in os.environ.items() if name not in GITHUB_TOKEN_ENV}
        if linux_sandbox_permission_denied(job, env, deadline):
            return (
                "**Blocked.** The worker host denied Bubblewrap permissions needed by the Codex Linux sandbox. "
                "Have the worker administrator check the host's user namespace and AppArmor policy. "
                "See the worker's local log for details."
            )
        if checkpoint:
            if not (checkout / ".git").is_dir():
                return "**Blocked.** The saved checkout for this request is missing."
        else:
            progress(job["key"], "Preparing the repository checkout.")
            job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                prepared = prepare_checkout(job, checkout, git, env, github, deadline)
            except subprocess.TimeoutExpired:
                if time.time() >= deadline:
                    raise
                return "**Blocked.** A Git checkout command reached its timeout. See the worker's local log."
            if not prepared:
                return "**Blocked.** The worker could not prepare the checkout. See its local log."

        context = f"{job['target_kind']} #{job['target_number']} in {job['repo']}"
        prompt = (
            f"Work in the current repository checkout for this GitHub request on {context}.\n"
            "Carry out the user's request there using tools available in the sandbox. "
            "Keep artifacts in this checkout. The final response will be posted to GitHub. "
            "Lead with the outcome of the requested work in a short sentence, using a bold status "
            "such as **Passed**, **Failed**, **Blocked**, or **Completed**. Give the most important "
            "result or blocker first. Follow with at most three short bullets for significant "
            "checks, numbers, or fallback results. A successful fallback does not change the "
            "outcome of the requested work. Use a final Artifacts line with checkout-relative paths "
            "when useful. Omit routine details and keep the reply concise. "
            "If the user needs results from a separately submitted job that is still running, "
            "yield to the worker instead of sleeping in a shell. Return action=wait, "
            "a short GitHub status in message, a positive wait_seconds, and a private checkpoint "
            "with the job ID, a status command or result path, work done, and the next step. "
            "Return action=complete with wait_seconds=0 and an empty checkpoint when done, "
            "including when the request only asked for submission and you have submitted it. "
            "Do not include credentials, private host details, or unrelated local data.\n\n"
            f"User request:\n{request}"
        )
        if checkpoint:
            prompt += (
                "\n\nCheckpoint from the previous run in this checkout:\n"
                f"{checkpoint}\n\nCheck the existing job before taking further action. "
                "Use its existing job ID and avoid submitting it again."
            )
        schema = job_dir / "reply-schema.json"
        schema.write_text(json.dumps(REPLY_SCHEMA), encoding="utf-8")
        answer = job_dir / "answer.json"
        answer.write_text("", encoding="utf-8")
        progress(job["key"], "Checking the submitted job." if checkpoint else "Codex is working in the checkout.")
        with tempfile.TemporaryFile() as output:
            status = run_process(
                [codex, "--ask-for-approval", "never", "exec", "--sandbox", "workspace-write",
                 "--ephemeral", "--output-schema", str(schema), "--output-last-message", str(answer), "-"],
                prompt.encode(), remaining_seconds(deadline), output, stderr=subprocess.STDOUT, cwd=checkout, env=env,
            )
            if status:
                log_process_failure(job, "Codex failed", output)
                return f"**Failed.** Codex exited with status {status}. See the worker's local log."
        return read_codex_result(answer)
    except subprocess.TimeoutExpired:
        LOG.warning("Execution deadline reached for %s", job["key"])
        return WAIT_TIMEOUT_RESULT if checkpoint else TIMEOUT_RESULT
    except (OSError, ValueError) as error:
        LOG.warning("Local request %s failed: %s", job["key"], error)
        return "**Failed.** The worker could not run this request. See its local log."


def execute(job, profiles, mention, chat):
    command = job["command"]
    if command.casefold() == "ping":
        return "Pong."
    if command.casefold() == "help":
        help_text = f"Start a comment with `{mention}` and describe what you want done. Use `{mention} ping` to check the worker."
        if profiles:
            help_text += " Configured launchers: " + ", ".join(sorted(profiles)) + "."
        return help_text
    parts = command.split(maxsplit=1)
    if len(parts) == 2 and parts[0].casefold() == "ask" and "ask" in profiles:
        name, request = "ask", parts[1]
    elif len(parts) == 2 and parts[0].casefold() == "run" and parts[1] in profiles:
        name, request = parts[1], ""
    else:
        return chat(job, command)
    profile = profiles[name]
    payload = {field: job[field] for field in ("key", "repo", "source")}
    if job["target_kind"] == "pr":
        payload.update(pr=job["target_number"], sha=job["sha"])
    else:
        payload.update(issue=job["target_number"], pr=None, sha=None)
    payload.update(profile=name, request=request)
    try:
        with tempfile.TemporaryFile() as output:
            status = run_process(
                profile["command"], json.dumps(payload).encode(),
                remaining_seconds(job["deadline_at"], profile.get("timeout_seconds")), output,
            )
            output.seek(0)
            body = output.read(6001)
    except subprocess.TimeoutExpired:
        return "The launcher timed out. Check its local logs for the job state."
    except OSError as error:
        LOG.error("Could not start launcher for %s: %s", job["key"], error)
        return "The worker could not start the launcher."
    result = body[:6000].decode(errors="replace").strip()
    if len(body) > 6000:
        result += "\n\n[Output truncated.]"
    summary = "Completed." if status == 0 else f"Launcher failed (exit {status})."
    return f"{summary}\n\n{result}" if result else summary


def publish(github, job, result=None):
    repo = job["repo"]
    marker = f"{REPLY_MARKER}{job['key']} -->"
    context = f"[Request]({job['source']})"
    if job["sha"]:
        context += f" · Commit `{job['sha']}`"
    body = f"{marker}\n{context}\n\n{result or 'Queued.'}"
    path = f"/repos/{repo}/issues/{job['target_number']}/comments"
    if job["reply"] is not None:
        try:
            github.send(repo, f"/repos/{repo}/issues/comments/{job['reply']}", "PATCH", {"body": body})
            return job["reply"]
        except HTTPError as error:
            if error.code != 404:
                raise
            error.close()
    account = github.login(repo)
    for comment in github.pages(repo, path):
        user = (comment.get("user") or {}).get("login", "").casefold()
        if user == account and (comment.get("body") or "").startswith(marker):
            if result and comment["body"] != body:
                github.send(repo, f"/repos/{repo}/issues/comments/{comment['id']}", "PATCH", {"body": body})
            return comment["id"]
    created, _ = github.send(repo, path, "POST", {"body": body})
    return created["id"]


def publish_updates(github, path, repos):
    with database(path) as db:
        db.execute("""
            UPDATE jobs SET state = 'done', result = ? || char(10) || char(10) || progress,
                progress = NULL, wake_at = NULL, published = 0
            WHERE state = 'waiting' AND deadline_at <= ?
        """, (WAIT_TIMEOUT_RESULT, time.time()))
        jobs = db.execute("""
            SELECT * FROM jobs WHERE (state = 'pending' AND reply IS NULL)
                OR (state IN ('running', 'waiting', 'done') AND published = 0)
            ORDER BY rowid
        """).fetchall()
    for job in jobs:
        if job["repo"] not in repos:
            continue
        try:
            body = job["result"]
            if job["state"] == "running":
                body = f"**Running.** {job['progress']}"
            elif job["state"] == "waiting":
                next_update = timestamp(datetime.fromtimestamp(job["wake_at"], timezone.utc))
                body = f"**Waiting.** {job['progress']}\n\nNext scheduled update: {next_update}."
            reply = publish(github, job, body)
            with database(path) as db:
                db.execute("""
                    UPDATE jobs SET reply = ?,
                        published = CASE WHEN state = ? AND progress IS ? THEN 1 ELSE 0 END
                    WHERE key = ?
                """, (reply, job["state"], job["progress"], job["key"]))
        except (OSError, ValueError, KeyError) as error:
            LOG.warning("Reply to %s: %s", job["key"], error)


def update_progress(path, key, progress):
    with database(path) as db:
        db.execute("""
            UPDATE jobs SET progress = ?, published = 0
            WHERE key = ? AND state = 'running' AND progress IS NOT ?
        """, (progress, key, progress))


def run_jobs(path, config, mention, stop):
    chat = partial(run_codex, github=GitHub(config), state_dir=path.parent, progress=partial(update_progress, path))
    timeout = config.get("worker", {}).get("request_timeout_seconds", DEFAULT_REQUEST_TIMEOUT_SECONDS)
    if shutil.which("git") and shutil.which("codex"):
        LOG.info("Git and Codex CLI are available for natural-language requests")
    while not stop.is_set():
        with database(path) as db:
            jobs = db.execute("""
                SELECT * FROM jobs WHERE (state = 'pending' AND reply IS NOT NULL)
                    OR (state = 'waiting' AND wake_at <= ?)
                ORDER BY rowid
            """, (time.time(),)).fetchall()
        for job in jobs:
            if stop.is_set():
                break
            repo = config["repositories"].get(job["repo"])
            if repo is None:
                continue
            job = dict(job)
            beginning = time.time()
            deadline = job["deadline_at"] or beginning + timeout
            if beginning >= deadline:
                continue
            job["deadline_at"] = deadline
            checking = job["state"] == "waiting"
            started = "Checking the submitted job." if checking else "Work has started on the deployment host."
            with database(path) as db:
                claimed = db.execute("""
                    UPDATE jobs SET state = 'running', progress = ?, deadline_at = ?, wake_at = NULL,
                        published = 0 WHERE key = ? AND state = ?
                """, (started, deadline, job["key"], job["state"])).rowcount
            if claimed != 1:
                continue
            result = execute(job, repo.get("profiles", {}), mention, chat)
            with database(path) as db:
                finished = time.time()
                if isinstance(result, WaitRequest):
                    if finished < deadline:
                        wake_at = finished + min(result.seconds, deadline - finished)
                        db.execute("""
                            UPDATE jobs SET state = 'waiting', progress = ?, checkpoint = ?, wake_at = ?,
                                published = 0 WHERE key = ?
                        """, (result.message, result.checkpoint, wake_at, job["key"]))
                        continue
                    result = f"{WAIT_TIMEOUT_RESULT}\n\n{result.message}"
                db.execute("""
                    UPDATE jobs SET result = ?, state = 'done', progress = NULL, wake_at = NULL,
                        published = 0 WHERE key = ?
                """, (result, job["key"]))
        stop.wait(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--log", type=Path, help="Write to a rotating log file")
    parser.add_argument("--check", action="store_true", help="Check GitHub authentication and repository read access")
    args = parser.parse_args()
    if args.log:
        handler = RotatingFileHandler(args.log, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    else:
        handler = logging.StreamHandler()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[handler])
    config = load_config(args.config)
    github = GitHub(config)
    if args.check:
        for repo in config["repositories"]:
            login = github.login(repo)
            github.send(repo, f"/repos/{repo}/pulls?per_page=1")
            github.send(repo, f"/repos/{repo}/issues/comments?per_page=1")
            github.send(repo, f"/repos/{repo}/pulls/comments?per_page=1")
            LOG.info("Can read pull requests and repository comments in %s as %s", repo, login)
        return
    if args.state is None:
        parser.error("--state is required unless --check is used")
    settings = config.get("worker", {})
    mention = settings.get("mention", "@agentbot")
    interval = settings.get("poll_seconds", 60)
    initialize(args.state)
    stop = threading.Event()
    runner = threading.Thread(target=run_jobs, args=(args.state, config, mention, stop), daemon=True)
    runner.start()
    next_poll = 0
    watching = set()
    config_mtime = args.config.stat().st_mtime_ns
    try:
        while runner.is_alive():
            try:
                modified = args.config.stat().st_mtime_ns
                if modified != config_mtime:
                    updated = load_config(args.config)
                    config["github"] = updated["github"]
                    config["repositories"] = updated["repositories"]
                    config_mtime = modified
                    next_poll = 0
                    LOG.info("Reloaded repository configuration")
            except (OSError, ValueError, KeyError) as error:
                LOG.warning("Reloading configuration: %s", error)
            if time.monotonic() >= next_poll:
                for repo, repo_config in config["repositories"].items():
                    try:
                        poll_repo(github, args.state, repo, repo_config, mention)
                        if repo not in watching:
                            LOG.info("Watching PRs and issue comments in %s as %s", repo, github.login(repo))
                            watching.add(repo)
                    except (OSError, ValueError, KeyError) as error:
                        LOG.warning("Polling %s: %s", repo, error)
                next_poll = time.monotonic() + interval
            publish_updates(github, args.state, config["repositories"])
            stop.wait(5)
        raise RuntimeError("Job worker stopped")
    finally:
        stop.set()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        LOG.exception("Agentbot stopped")
        raise SystemExit(1)
