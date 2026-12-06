# Git Agentbot

Run Agentbot on a Windows, macOS, or Linux machine and connect it to one or more GitHub repositories. Send a request from any device in a PR or issue comment. Agentbot runs Codex locally and replies under the worker's GitHub account. Each repository has its own list of allowed GitHub users.

## Prepare the deployment machine

Install Python 3.11 or newer and GitHub CLI. Agentbot uses the active GitHub CLI login for the OS user running the worker. Run `gh auth status` on that machine to check the account. Use `gh auth login` if the user has no saved login. Give that account permission to read and comment on the target repository's PRs and issues. The worker reads the saved credential at runtime. [GitHub CLI login](https://cli.github.com/manual/gh_auth_login)

For natural-language requests, install Git and the Codex CLI on the worker's PATH. Run `codex login status` as the deployment user to check access. [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)

Clone this repository on the deployment machine.

```bash
git clone https://github.com/RyanWangZf/git-agentbot.git
cd git-agentbot
```

In the examples below, replace `OWNER/REPO` with the target repository and `GITHUB_LOGIN` with an account allowed to send requests.

## Install on Windows

Run from Windows PowerShell or PowerShell 7.

```powershell
.\deploy.ps1 -Repository OWNER/REPO -AllowedUser GITHUB_LOGIN
```

The `GitAgentbot` scheduled task starts immediately and at sign-in for the current Windows user. The installer keeps settings and state under `%LOCALAPPDATA%\GitAgentbot`. Pass `-Mention @mybot` to choose a prefix, or `-Check` to run credential and repository read checks only.

```powershell
Get-Content "$env:LOCALAPPDATA\GitAgentbot\agentbot.log" -Wait
```

## Install on macOS

Run from a logged-in macOS desktop session.

```bash
bash deploy-macos.sh OWNER/REPO GITHUB_LOGIN
```

The installer loads the `io.github.git-agentbot` LaunchAgent immediately and at login. Agentbot stores its settings and state in `~/Library/Application Support/GitAgentbot`. Set `AGENTBOT_MENTION=@mybot` to choose a prefix.

```bash
tail -f "$HOME/Library/Application Support/GitAgentbot/agentbot.log"
```

## Install on Linux

Run as the Linux user whose `gh` and Codex logins the worker should use. The installer uses that account's systemd user manager.

```bash
bash deploy-linux.sh OWNER/REPO GITHUB_LOGIN
journalctl --user -u git-agentbot.service -f
```

The installer enables and starts `git-agentbot.service`. Settings and state live under `~/.local/share/git-agentbot` by default. The installer also honors `XDG_DATA_HOME` and `XDG_CONFIG_HOME`. To keep the user service running after logout or start it before login, enable lingering for the deployment user with `loginctl enable-linger "$USER"`. The service needs access to that user's saved credentials when it runs. [systemd lingering](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html)

### Check the Linux Codex sandbox

Run this check as the same user that runs Agentbot, without `sudo`. It tests whether Bubblewrap can set up the namespaces needed for a sandboxed shell command.

```bash
bwrap --unshare-user --unshare-net --ro-bind / / -- /usr/bin/true
```

On Ubuntu 24.04, an `Operation not permitted` error at namespace setup can come from AppArmor. A host administrator can install the distribution's `bubblewrap` and `apparmor-profiles` packages and load the packaged `bwrap-userns-restrict` AppArmor profile. The Codex sandbox and AppArmor's system-wide namespace restriction can both stay enabled. Run the check again as the deployment user after loading the profile. [Codex Linux sandbox](https://learn.chatgpt.com/docs/sandboxing) · [Ubuntu profile setup example](https://learn.chatgpt.com/blog/building-security-review-into-your-sdlc-with-codex-security)

## Test from another machine

Keep the deployment machine awake. Keep the OS user signed in on Windows and macOS. Wait for `Watching PRs and issue comments in OWNER/REPO` in the worker log. From another machine, post `@agentbot ping` as a new comment on an issue or a PR using an allowed GitHub account. A new PR can also include the command on its own line in the description. Agentbot detects it on the next poll, posts `Queued.`, and updates the same reply to `Pong.`. The account used by the worker can also send requests.

For work requests, write the task after the mention. For example, `@agentbot run a smoke test and tell me what passed`. Agentbot updates the queued reply to **Running** when the worker starts, then shows the current checkout or Codex stage on the same reply. Quick tasks may go directly to the final result. The final reply leads with the outcome of the requested work, then lists key results and local artifact paths where useful.

Agentbot uses a checkout under the worker's local `workspaces` directory for each request. PR requests use the triggering commit, and issue requests use the default branch as fetched at execution time. Codex works in the checkout with a workspace-write sandbox. Workspaces and artifacts stay on the deployment machine.

## Long-running jobs

For a request such as `@agentbot submit training and tell me the final metrics`, Codex can submit work to a local scheduler, save the job ID and how to check it, and put the request in **Waiting**. The worker updates the original reply with the next scheduled check and can handle other requests in the meantime. When the check is due and the worker is free, it resumes in the same checkout with the saved checkpoint. Waiting requests survive worker restarts.

The default request deadline is 24 hours from the start of execution, including time spent waiting. Set `request_timeout_seconds` under `[worker]` in `config.toml` and restart to change the default for future runs. A separately submitted job can continue after the request expires.

## Connect another repository

Check that the saved GitHub CLI account can read and comment on the new repository's issues and PRs, then add a section to `config.toml`. The worker reloads repository settings while it runs.

```toml
[repositories."another-owner/another-repo"]
allow_users = ["maintainer-login"]
```

## Use a personal access token file

To use a separately scoped token, pass `-TokenFile C:\path\to\github-token` on Windows or set `AGENTBOT_TOKEN_FILE` on macOS or Linux. For one repository, set its `token_file` in `config.toml`. Relative token paths start in the folder containing the TOML file.

Scope a fine-grained token to the target repository with **Pull requests: Read and write** and **Issues: Read and write**. Grant **Contents: Read-only** for Codex to fetch the code. GitHub limits fine-grained token contributions on repositories where you are an outside collaborator. [Fine-grained token limitations](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#fine-grained-personal-access-tokens-limitations)

## Configure optional launchers

Add profiles under the target repository in `config.toml`. Replace each example command with the absolute path to a launcher on the deployment machine.

```toml
[repositories."OWNER/REPO".profiles.cpu-smoke]
command = ["/path/to/cpu-smoke"]
timeout_seconds = 900

[repositories."OWNER/REPO".profiles.ask]
command = ["/path/to/ask"]
timeout_seconds = 600
```

- `@agentbot ping` tests GitHub reception and replies.
- `@agentbot help` shows usage and lists any configured launchers.
- `@agentbot run cpu-smoke` starts that repository's configured smoke launcher.
- `@agentbot ask Why is this test failing?` sends a question to the configured `ask` launcher.

The launcher is a host-owned executable. It reads one JSON object from stdin with `key` (request ID), `repo`, `pr`, `sha`, `source`, `profile` and `request` (question text or an empty string). Issue requests include an `issue` number and set `pr` and `sha` to null. The launcher can select a revision according to its own configuration for issue requests. It returns final Markdown on stdout and a success or failure exit status. Stderr goes to the service logs. Use `key` as an idempotency key when submitting jobs to a scheduler. Include the actual validated revision and any job or artifact link in the final report.

A smoke-test launcher can run the target repository's test command. A GPU or training launcher can submit to your existing executor and wait for its final result. Use host-owned launchers as adapters to isolated runners for PR code and model sessions, and keep GitHub credentials on the worker host.

## Operation

Agentbot polls every 60 seconds by default. It checks newly opened PR descriptions, new PR Conversation comments, new inline diff comments, and new comments on issues. Start a line with the exact trigger followed by a command. It accepts configured GitHub users and posts a reply on the originating issue or PR with a link back to the request.

The local `jobs.db` keeps cursors, requests and replies across restarts. Execution is serial per host and polling continues during a job. After an interrupted execution, Agentbot reports the interruption so you can check the scheduler before submitting again. Keep one active poller per target repository. A fresh deployment begins with new activity.

An existing Linux systemd deployment can use `sudo bash deploy.sh install /path/to/github-token OWNER/REPO USER` for a fresh instance. To switch an already installed worker to PAT, update its copy of `agentbot.py`, replace the credential settings in `config.toml` with `token_file`, and restart the worker. Retain `jobs.db` to keep the cursor and request history.
