import io
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import agentbot


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeGitHub:
    def __init__(self):
        self.items = {}
        self.replies = []
        self.account = "maintainer"
        self.posted_to = []

    def login(self, repo):
        return self.account

    def pages(self, repo, path, **query):
        if path.endswith(("/issues/7/comments", "/issues/8/comments")):
            return iter(self.replies)
        return iter(self.items.get((repo, path.split(f"/repos/{repo}")[1]), []))

    def send(self, repo, path, method="GET", data=None):
        if method == "GET":
            if path.endswith("/pulls/7"):
                return {"number": 7, "head": {"sha": "a" * 40}}, ""
            if path.endswith("/issues/7"):
                return {"number": 7, "pull_request": {"url": path.replace("/issues/", "/pulls/")}}, ""
            if path.endswith("/issues/8"):
                return {"number": 8}, ""
            raise HTTPError(path, 404, "missing", None, io.BytesIO())
        if method == "POST":
            self.posted_to.append(path)
            reply = {"id": 100 + len(self.replies), "user": {"login": self.account}, **data}
            self.replies.append(reply)
            return reply, ""
        comment_id = int(path.rsplit("/", 1)[1])
        reply = next(row for row in self.replies if row["id"] == comment_id)
        reply.update(data)
        return reply, ""


def event(number, body="@agentbot ping", age=0, login="maintainer", kind="User"):
    return {
        "id": number,
        "user": {"login": login, "type": kind},
        "body": body,
        "created_at": agentbot.timestamp(BASE + timedelta(seconds=age)),
        "number": 7,
        "head": {"sha": "a" * 40},
        "issue_url": "https://api.github.com/repos/owner/target/issues/7",
        "pull_request_url": "https://api.github.com/repos/owner/target/pulls/7",
        "html_url": "https://github.com/owner/target/pull/7",
    }


class AgentbotTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(directory) / "jobs.db"
        self.github = FakeGitHub()
        self.repo = "owner/target"
        self.settings = {"allow_users": ["Maintainer"]}
        agentbot.initialize(self.state)

    def jobs(self):
        with agentbot.database(self.state) as db:
            return db.execute("SELECT * FROM jobs ORDER BY rowid").fetchall()

    def poll(self, second=0, repo=None, settings=None):
        with patch("agentbot.now", return_value=BASE + timedelta(seconds=second)):
            agentbot.poll_repo(self.github, self.state, repo or self.repo, settings or self.settings, "@agentbot")

    def test_monitor_repository_sources_and_deduplicate_across_polls(self):
        self.github.items[(self.repo, "/pulls")] = [event(1)]
        self.github.items[(self.repo, "/issues/comments")] = [
            event(1), event(2, age=-1), event(3, login="outsider"),
            event(4, login="maintainer", kind="Bot"), event(5, body="@agentbot-else ping"),
            {**event(6), "issue_url": "https://api.github.com/repos/owner/target/issues/999"},
        ]
        self.github.items[(self.repo, "/pulls/comments")] = [event(1)]
        self.poll()
        self.poll(60)
        keys = [row["key"] for row in self.jobs()]
        self.assertEqual(keys, [f"{self.repo}:{kind}:1" for kind in ("pr", "comment", "review-comment")])

    def test_added_repository_starts_its_own_cursor_and_allowlist(self):
        other = "different-owner/repo"
        self.github.items[(self.repo, "/pulls")] = [event(1)]
        self.github.items[(other, "/pulls")] = [event(1, age=80, login="another")]
        self.poll()
        self.poll(70, repo=other, settings={"allow_users": ["another"]})
        self.poll(140, repo=other, settings={"allow_users": ["another"]})
        self.assertEqual([row["repo"] for row in self.jobs()], [self.repo, other])

    def test_queued_reply_is_reused_and_updated(self):
        self.github.items[(self.repo, "/issues/comments")] = [event(1)]
        self.poll()
        repos = {self.repo: self.settings}
        receipt = agentbot.publish(self.github, self.jobs()[0])
        agentbot.publish_updates(self.github, self.state, repos)
        self.assertEqual(len(self.github.replies), 1)
        self.assertEqual(self.jobs()[0]["reply"], receipt)
        stop = threading.Event()
        with patch("agentbot.execute", side_effect=lambda *args: stop.set() or "Pong."):
            agentbot.run_jobs(self.state, {"repositories": repos}, "@agentbot", stop)
        agentbot.publish_updates(self.github, self.state, repos)
        self.assertEqual(len(self.github.replies), 1)
        self.assertTrue(self.github.replies[0]["body"].endswith("Pong."))
        self.assertEqual(self.jobs()[0]["published"], 1)

    def test_running_stages_and_final_result_update_the_queued_reply(self):
        self.github.items[(self.repo, "/issues/comments")] = [event(1, body="@agentbot Run the smoke test")]
        self.poll()
        repos = {self.repo: self.settings}
        agentbot.publish_updates(self.github, self.state, repos)
        self.assertTrue(self.github.replies[0]["body"].endswith("Queued."))
        stop = threading.Event()

        def complete(job, *args):
            agentbot.publish_updates(self.github, self.state, repos)
            self.assertTrue(self.github.replies[0]["body"].endswith("**Running.** Work has started on the deployment host."))
            agentbot.update_progress(self.state, job["key"], "Codex is working in the checkout.")
            agentbot.publish_updates(self.github, self.state, repos)
            self.assertTrue(self.github.replies[0]["body"].endswith("**Running.** Codex is working in the checkout."))
            stop.set()
            return "**Blocked.** The test requires macOS."

        with patch("agentbot.execute", side_effect=complete):
            agentbot.run_jobs(self.state, {"repositories": repos}, "@agentbot", stop)
        agentbot.publish_updates(self.github, self.state, repos)
        self.assertEqual(len(self.github.replies), 1)
        self.assertTrue(self.github.replies[0]["body"].endswith("**Blocked.** The test requires macOS."))
        self.assertEqual(self.jobs()[0]["published"], 1)

    def test_waiting_job_releases_runner_and_resumes_after_restart(self):
        self.github.items[(self.repo, "/issues/comments")] = [
            event(1, body="@agentbot submit a job"), event(2),
        ]
        self.poll()
        repos = {self.repo: self.settings}
        config = {"repositories": repos}
        agentbot.publish_updates(self.github, self.state, repos)
        stop = threading.Event()
        started = 1000.0
        deadline = started + 24 * 60 * 60

        def submit_or_ping(job, *args):
            self.assertEqual(job["deadline_at"], deadline)
            if job["command"] == "ping":
                stop.set()
                return "Pong."
            return agentbot.WaitRequest(60, "Training job 42 is queued.", "Check training job 42.")

        with patch("agentbot.time.time", return_value=started):
            with patch("agentbot.execute", side_effect=submit_or_ping):
                agentbot.run_jobs(self.state, config, "@agentbot", stop)
            agentbot.publish_updates(self.github, self.state, repos)
        first, second = self.jobs()
        self.assertEqual((first["state"], first["wake_at"], first["deadline_at"]), ("waiting", 1060.0, deadline))
        self.assertEqual(second["result"], "Pong.")
        self.assertIn("**Waiting.** Training job 42", self.github.replies[0]["body"])
        self.assertIn("Next scheduled update: 1970-01-01T00:17:40Z.", self.github.replies[0]["body"])
        agentbot.initialize(self.state)
        self.assertEqual(self.jobs()[0]["state"], "waiting")
        stop.clear()

        def check_job(job, *args):
            self.assertEqual(job["checkpoint"], "Check training job 42.")
            self.assertEqual(job["deadline_at"], deadline)
            stop.set()
            return "**Completed.** Training job 42 finished."

        with patch("agentbot.time.time", return_value=1060.0):
            with patch("agentbot.execute", side_effect=check_job) as resumed:
                agentbot.run_jobs(self.state, config, "@agentbot", stop)
            agentbot.publish_updates(self.github, self.state, repos)
        resumed.assert_called_once()
        self.assertEqual(len(self.github.replies), 2)
        self.assertEqual(self.github.replies[0]["id"], first["reply"])
        self.assertTrue(self.github.replies[0]["body"].endswith("Training job 42 finished."))

    def test_waiting_job_expires_at_the_original_deadline(self):
        self.github.items[(self.repo, "/issues/comments")] = [event(1, body="@agentbot run training")]
        self.poll()
        repos = {self.repo: self.settings}
        agentbot.publish_updates(self.github, self.state, repos)
        stop = threading.Event()

        def wait_past_deadline(*args):
            stop.set()
            return agentbot.WaitRequest(60, "Job 42 is running.", "Check job 42.")

        config = {"repositories": repos, "worker": {"request_timeout_seconds": 20}}
        with patch("agentbot.time.time", return_value=1000.0):
            with patch("agentbot.execute", side_effect=wait_past_deadline):
                agentbot.run_jobs(self.state, config, "@agentbot", stop)
        job = self.jobs()[0]
        self.assertEqual((job["wake_at"], job["deadline_at"]), (1020.0, 1020.0))
        with patch("agentbot.time.time", return_value=1020.0):
            agentbot.publish_updates(self.github, self.state, repos)
        self.assertEqual(self.jobs()[0]["state"], "done")
        self.assertIn("A separately submitted job may still be running.", self.github.replies[0]["body"])
        self.assertTrue(self.github.replies[0]["body"].endswith("Job 42 is running."))

    def test_final_result_stays_pending_if_it_finishes_during_progress_publish(self):
        self.github.items[(self.repo, "/issues/comments")] = [event(1)]
        self.poll()
        repos = {self.repo: self.settings}
        agentbot.publish_updates(self.github, self.state, repos)
        with agentbot.database(self.state) as db:
            db.execute("UPDATE jobs SET state = 'running', progress = 'Starting.', published = 0")
        send = self.github.send

        def finish_while_sending(*args, **kwargs):
            with agentbot.database(self.state) as db:
                db.execute("UPDATE jobs SET state = 'done', progress = NULL, result = 'Pong.', published = 0")
            return send(*args, **kwargs)

        with patch.object(self.github, "send", side_effect=finish_while_sending):
            agentbot.publish_updates(self.github, self.state, repos)
        self.assertEqual(self.jobs()[0]["published"], 0)
        agentbot.publish_updates(self.github, self.state, repos)
        self.assertTrue(self.github.replies[0]["body"].endswith("Pong."))
        self.assertEqual(self.jobs()[0]["published"], 1)

    def test_issue_comment_queues_and_updates_the_same_reply(self):
        issue_comment = {
            **event(2, age=30),
            "issue_url": "https://api.github.com/repos/owner/target/issues/8",
            "html_url": "https://github.com/owner/target/issues/8#issuecomment-2",
        }
        self.poll()
        self.github.items[(self.repo, "/issues/comments")] = [issue_comment]
        self.poll(60)
        job = self.jobs()[0]
        self.assertEqual((job["target_kind"], job["target_number"]), ("issue", 8))
        repos = {self.repo: self.settings}
        agentbot.publish_updates(self.github, self.state, repos)
        self.assertEqual(self.github.posted_to, [f"/repos/{self.repo}/issues/8/comments"])
        self.assertTrue(self.github.replies[0]["body"].endswith("Queued."))
        stop = threading.Event()
        execute = agentbot.execute

        def complete(*args):
            stop.set()
            return execute(*args)

        with patch("agentbot.execute", side_effect=complete):
            agentbot.run_jobs(self.state, {"repositories": repos}, "@agentbot", stop)
        agentbot.publish_updates(self.github, self.state, repos)
        self.assertEqual(len(self.github.replies), 1)
        self.assertTrue(self.github.replies[0]["body"].endswith("Pong."))
        self.assertNotIn(" · Commit ", self.github.replies[0]["body"])

    def test_existing_pr_jobs_keep_tracking_and_reply_ids_after_upgrade(self):
        old_db = self.state.with_name("existing.db")
        with agentbot.database(old_db) as db:
            db.executescript("""
                CREATE TABLE jobs (
                    key TEXT PRIMARY KEY, repo TEXT NOT NULL, pr INTEGER NOT NULL,
                    sha TEXT NOT NULL, source TEXT NOT NULL, command TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', result TEXT, reply INTEGER,
                    published INTEGER NOT NULL DEFAULT 0
                );
                INSERT INTO jobs VALUES (
                    'owner/target:comment:1', 'owner/target', 7, 'commit-sha',
                    'request-url', 'ping', 'done', 'Pong.', 100, 1
                );
            """)
        agentbot.initialize(old_db)
        agentbot.initialize(old_db)
        with agentbot.database(old_db) as db:
            job = db.execute("SELECT * FROM jobs").fetchone()
        self.assertEqual((job["target_kind"], job["target_number"], job["reply"]), ("pr", 7, 100))
        self.assertEqual((job["state"], job["sha"], job["published"]), ("done", "commit-sha", 1))

    def test_generated_reply_with_command_does_not_trigger_itself(self):
        self.github.items[(self.repo, "/issues/comments")] = [event(1)]
        self.poll()
        agentbot.publish(self.github, self.jobs()[0], "@agentbot ping")
        generated = self.github.replies[0]
        self.github.items[(self.repo, "/issues/comments")].append(
            event(generated["id"], body=generated["body"], age=30, login=self.github.account),
        )
        self.poll(60)
        self.assertEqual(len(self.jobs()), 1)

    def test_restart_reports_interrupted_job(self):
        self.github.items[(self.repo, "/pulls")] = [event(1)]
        self.poll()
        with agentbot.database(self.state) as db:
            db.execute("UPDATE jobs SET state = 'running'")
        agentbot.initialize(self.state)
        self.assertEqual(self.jobs()[0]["state"], "done")
        self.assertIn("stopped during execution", self.jobs()[0]["result"])

    def test_launcher_gets_question_as_data(self):
        self.github.items[(self.repo, "/pulls")] = [event(1, body="@agentbot ask echo $(whoami)")]
        self.poll()
        profiles = {"ask": {"command": [sys.executable, "-c",
                                        "import json,sys; print(json.dumps(json.load(sys.stdin)))"]}}
        job = dict(self.jobs()[0]) | {"deadline_at": agentbot.time.time() + 60}
        result = agentbot.execute(job, profiles, "@agentbot", Mock())
        payload = json.loads(result.split("\n\n", 1)[1])
        self.assertEqual(payload["request"], "echo $(whoami)")
        self.assertEqual(payload["repo"], self.repo)
        self.assertEqual(payload["sha"], "a" * 40)

    def test_natural_language_after_mention_runs_without_a_profile(self):
        request = "run a smoke test of the autoresearch\nand report the actual results"
        self.github.items[(self.repo, "/issues/comments")] = [event(1, body=f"@agentbot {request}")]
        self.poll()
        job = self.jobs()[0]
        chat = Mock(return_value="Smoke test completed.")
        result = agentbot.execute(job, {}, "@agentbot", chat)
        self.assertEqual(result, "Smoke test completed.")
        chat.assert_called_once_with(job, request)

    def test_linux_sandbox_permission_denial_stops_before_checkout(self):
        job = {"key": "request-1", "deadline_at": agentbot.time.time() + 60, "checkpoint": None}

        def denied(command, data, timeout, output, **options):
            self.assertEqual(command[:3], ["fake-bwrap", "--unshare-user", "--unshare-net"])
            output.write(b"bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted")
            return 1

        with patch("agentbot.sys.platform", "linux"), \
             patch("agentbot.shutil.which", side_effect=lambda name: "fake-" + name), \
             patch("agentbot.prepare_checkout") as checkout, \
             patch("agentbot.run_process", side_effect=denied), \
             self.assertLogs("agentbot", level="WARNING") as logs:
            result = agentbot.run_codex(
                job, "run a smoke test", github=Mock(), state_dir=self.state.parent, progress=Mock(),
            )
        checkout.assert_not_called()
        self.assertIn("denied Bubblewrap permissions", result)
        self.assertIn("Failed RTM_NEWADDR", logs.output[0])
        self.assertNotIn("Failed RTM_NEWADDR", result)

    def test_codex_sees_a_workspace_and_prompt_without_the_fetch_credential(self):
        self.github.items[(self.repo, "/pulls")] = [event(1, body="@agentbot run a smoke test")]
        self.poll()
        job = dict(self.jobs()[0]) | {"deadline_at": agentbot.time.time() + 24 * 60 * 60}
        github = Mock()
        github.token.return_value = "fixture_token"
        progress = Mock()

        def run(command, data, timeout, output, **options):
            if command[0] == "fake-git" and command[1] == "init":
                (options["cwd"] / ".git").mkdir()
            if command[0] == "fake-codex":
                answer = Path(command[command.index("--output-last-message") + 1])
                if b"Checkpoint from the previous run" in data:
                    body = {"action": "complete", "message": "Smoke test completed.", "wait_seconds": 0, "checkpoint": ""}
                else:
                    body = {"action": "wait", "message": "Job 42 is running.", "wait_seconds": 60, "checkpoint": "Check job 42."}
                answer.write_text(json.dumps(body), encoding="utf-8")
            return 0

        with patch("agentbot.shutil.which", side_effect=lambda name: "fake-" + name), \
             patch("agentbot.linux_sandbox_permission_denied", return_value=False):
            with patch("agentbot.run_process", side_effect=run) as runner:
                waiting = agentbot.run_codex(
                    job, job["command"], github=github, state_dir=self.state.parent, progress=progress,
                )
                resumed = job | {"checkpoint": waiting.checkpoint}
                result = agentbot.run_codex(
                    resumed, job["command"], github=github, state_dir=self.state.parent, progress=progress,
                )
        fetch = runner.call_args_list[1]
        codex = runner.call_args_list[3]
        resumed_codex = runner.call_args_list[4]
        self.assertEqual(waiting, agentbot.WaitRequest(60, "Job 42 is running.", "Check job 42."))
        self.assertEqual(result, "Smoke test completed.")
        self.assertEqual(fetch.args[0][-1], "a" * 40)
        self.assertIn("AGENTBOT_FETCH_AUTH", fetch.kwargs["env"])
        self.assertIn(b"run a smoke test", codex.args[1])
        self.assertIn(b"Lead with the outcome of the requested work", codex.args[1])
        self.assertIn(b"at most three short bullets", codex.args[1])
        self.assertEqual(codex.kwargs["cwd"].name, "repo")
        self.assertIn("workspace-write", codex.args[0])
        self.assertGreater(codex.args[2], 1800)
        self.assertNotIn("AGENTBOT_FETCH_AUTH", codex.kwargs["env"])
        self.assertEqual(runner.call_count, 5)
        self.assertEqual(codex.kwargs["cwd"], resumed_codex.kwargs["cwd"])
        self.assertIn(b"Check job 42.", resumed_codex.args[1])
        self.assertEqual([args.args[1] for args in progress.call_args_list],
                         ["Preparing the repository checkout.", "Codex is working in the checkout.", "Checking the submitted job."])

    def test_token_selected_per_repo_and_reloaded_after_rotation(self):
        default = self.state.parent / "github-token"
        default.write_text("fake_default", encoding="utf-8")
        override = self.state.parent / "other-token"
        override.write_text("fake_other", encoding="utf-8")
        config_path = self.state.parent / "config.toml"
        config_path.write_text("""
[github]
token_file = "github-token"
[repositories."owner/target"]
allow_users = ["maintainer"]
[repositories."other/target"]
allow_users = ["another"]
token_file = "other-token"
""", encoding="utf-8")
        github = agentbot.GitHub(agentbot.load_config(config_path))
        github.request = Mock(side_effect=[
            ({"login": "Maintainer"}, ""), ({"login": "Another"}, ""),
            ({"login": "Another"}, ""), ([], ""),
        ])
        self.assertEqual(github.login(self.repo), "maintainer")
        self.assertEqual(github.login(self.repo), "maintainer")
        self.assertEqual(github.login("other/target"), "another")
        override.write_text("fake_rotated", encoding="utf-8")
        self.assertEqual(github.login("other/target"), "another")
        github.send("other/target", "/repos/other/target/pulls")
        github.request.assert_any_call("/user", "fake_other")
        github.request.assert_any_call("/user", "fake_rotated")
        github.request.assert_called_with("/repos/other/target/pulls", "fake_rotated", "GET", None)

    def test_saved_gh_login_is_default_and_environment_tokens_are_ignored(self):
        config_path = self.state.parent / "config.toml"
        config_path.write_text("""
[repositories."owner/target"]
allow_users = ["maintainer"]
""", encoding="utf-8")
        github = agentbot.GitHub(agentbot.load_config(config_path))
        github.request = Mock(side_effect=[({"login": "Maintainer"}, ""), ([], "")])
        with patch.dict("os.environ", {"GH_TOKEN": "wrong_token", "GITHUB_TOKEN": "also_wrong"}):
            with patch("agentbot.subprocess.run", return_value=Mock(returncode=0, stdout="saved_login\n")) as run:
                self.assertEqual(github.login(self.repo), "maintainer")
                github.send(self.repo, "/repos/owner/target/pulls")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["gh", "auth", "token", "--hostname", "github.com"])
        self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])
        self.assertNotIn("GITHUB_TOKEN", run.call_args.kwargs["env"])
        github.request.assert_called_with("/repos/owner/target/pulls", "saved_login", "GET", None)


if __name__ == "__main__":
    unittest.main()
