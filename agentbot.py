#!/usr/bin/env python3
"""Poll GitHub PRs and issues and dispatch configured local job launchers."""

import argparse
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import tomllib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


API = "https://api.github.com"
LOG = logging.getLogger("agentbot")
OVERLAP = timedelta(minutes=5)
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PROFILE_NAME = re.compile(r"[A-Za-z0-9_-]+")
REPLY_MARKER = "<!-- agentbot:"
TOKEN_VALUE = re.compile(r"[A-Za-z0-9_-]+")
GH_TOKEN_TTL_SECONDS = 60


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
    repos = config["repositories"]
    if not repos or len({repo.casefold() for repo in repos}) != len(repos):
        raise ValueError("Configure at least one repository and avoid duplicate names")
    for repo, settings in repos.items():
        users = settings["allow_users"]
        if not REPO_NAME.fullmatch(repo) or not isinstance(users, list) or not users:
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
            limit = profile.get("timeout_seconds", 900)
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
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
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
                state TEXT NOT NULL DEFAULT 'pending', result TEXT, reply INTEGER,
                published INTEGER NOT NULL DEFAULT 0
            );
        """)
        db.execute("BEGIN")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}
        if "pr" in columns:
            db.execute("ALTER TABLE jobs RENAME COLUMN pr TO target_number")
        if "target_kind" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN target_kind TEXT NOT NULL DEFAULT 'pr'")
        db.execute("""
            UPDATE jobs SET state = 'done', result = ?, published = 0 WHERE state = 'running'
        """, ("Worker stopped during execution. Check the launcher before resubmitting.",))


def parse_request(item, mention, allowed_users):
    body = item.get("body") or ""
    if body.startswith(REPLY_MARKER):
        return None
    user = item.get("user") or {}
    if user.get("type") != "User" or user.get("login", "").casefold() not in allowed_users:
        return None
    for line in body.splitlines():
        pieces = line.strip().split(maxsplit=1)
        if pieces and pieces[0].casefold() == mention.casefold():
            return pieces[1] if len(pieces) > 1 else "help"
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


def execute(job, profiles, mention):
    command = job["command"]
    if command.casefold() == "ping":
        return "Pong."
    if command.casefold() == "help":
        available = ", ".join(sorted(profiles)) or "(none configured)"
        return f"Use `{mention} ping`, `{mention} run <profile>`, or `{mention} ask <question>`. Available profiles: {available}."
    parts = command.split(maxsplit=1)
    if len(parts) == 2 and parts[0].casefold() == "ask":
        name, request = "ask", parts[1]
    elif len(parts) == 2 and parts[0].casefold() == "run" and PROFILE_NAME.fullmatch(parts[1]):
        name, request = parts[1], ""
    else:
        return f"Invalid command. Use `{mention} help`."
    profile = profiles.get(name)
    if not profile:
        return f"Profile `{name}` is unavailable in this repository."
    payload = {field: job[field] for field in ("key", "repo", "source")}
    if job["target_kind"] == "pr":
        payload.update(pr=job["target_number"], sha=job["sha"])
    else:
        payload.update(issue=job["target_number"], pr=None, sha=None)
    payload.update(profile=name, request=request)
    try:
        with tempfile.TemporaryFile() as output:
            with subprocess.Popen(
                profile["command"], stdin=subprocess.PIPE, stdout=output,
                start_new_session=(os.name == "posix"),
            ) as process:
                try:
                    process.communicate(json.dumps(payload).encode(), timeout=profile.get("timeout_seconds", 900))
                except subprocess.TimeoutExpired:
                    if os.name == "posix":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        process.kill()
                    raise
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
    status = "Completed." if process.returncode == 0 else f"Launcher failed (exit {process.returncode})."
    return f"{status}\n\n{result}" if result else status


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
        jobs = db.execute("""
            SELECT * FROM jobs WHERE (state = 'pending' AND reply IS NULL)
                OR (state = 'done' AND published = 0)
            ORDER BY rowid
        """).fetchall()
    for job in jobs:
        if job["repo"] not in repos:
            continue
        try:
            reply = publish(github, job, job["result"])
            with database(path) as db:
                db.execute("UPDATE jobs SET reply = ?, published = ? WHERE key = ?",
                           (reply, int(job["state"] == "done"), job["key"]))
        except (OSError, ValueError, KeyError) as error:
            LOG.warning("Reply to %s: %s", job["key"], error)


def run_jobs(path, config, mention, stop):
    while not stop.is_set():
        with database(path) as db:
            jobs = db.execute("""
                SELECT * FROM jobs WHERE state = 'pending' AND reply IS NOT NULL
                ORDER BY rowid
            """).fetchall()
        for job in jobs:
            if stop.is_set():
                break
            repo = config["repositories"].get(job["repo"])
            if repo is None:
                continue
            with database(path) as db:
                db.execute("UPDATE jobs SET state = 'running' WHERE key = ?", (job["key"],))
            result = execute(job, repo.get("profiles", {}), mention)
            with database(path) as db:
                db.execute("UPDATE jobs SET result = ?, state = 'done' WHERE key = ?", (result, job["key"]))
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
