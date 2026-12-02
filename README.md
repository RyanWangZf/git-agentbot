# Git Agentbot

Run Agentbot on a Windows or macOS machine and connect it to one or more GitHub repositories. You can send requests from any device in a PR or issue comment. Replies appear under the GitHub account the worker uses. Each repository has its own allowed users and job profiles.

## Prepare the deployment machine

Install Python 3.11 or newer and GitHub CLI. Agentbot uses the active GitHub CLI login for the OS user running the worker. Run `gh auth status` on that machine to check the account. Use `gh auth login` if the user has no saved login. Give that account permission to read and comment on the target repository's PRs and issues. The worker reads the saved credential at runtime. [GitHub CLI login](https://cli.github.com/manual/gh_auth_login)

Clone this repository on the deployment machine.

```bash
git clone https://github.com/RyanWangZf/git-agentbot.git
cd git-agentbot
```

## Install on Windows

Run from Windows PowerShell or PowerShell 7.

```powershell
.\deploy.ps1 -Repository RyanWangZf/UltraMAS -AllowedUser RyanWangZf
```

The `GitAgentbot` scheduled task starts immediately and at sign-in for the current Windows user. The installer keeps settings and state under `%LOCALAPPDATA%\GitAgentbot`. Pass `-Mention @mybot` to choose a prefix, or `-Check` to run credential and repository read checks only.

```powershell
Get-Content "$env:LOCALAPPDATA\GitAgentbot\agentbot.log" -Wait
```

## Install on macOS

Run from a logged-in macOS desktop session.

```bash
bash deploy-macos.sh RyanWangZf/UltraMAS RyanWangZf
```

The installer loads the `io.github.git-agentbot` LaunchAgent immediately and at login. Agentbot stores its settings and state in `~/Library/Application Support/GitAgentbot`. Set `AGENTBOT_MENTION=@mybot` to choose a prefix.

```bash
tail -f "$HOME/Library/Application Support/GitAgentbot/agentbot.log"
```

## Test from another machine

Keep the deployment machine awake and its OS user signed in. Wait for `Watching PRs and issue comments in RyanWangZf/UltraMAS` in the worker log. From another machine, post `@agentbot ping` as a new comment on an issue or a PR using an allowed GitHub account. A new PR can also include the command on its own line in the description. Agentbot detects it on the next poll, posts `Queued.`, and updates the same reply to `Pong.`. The account used by the worker can also send requests.

## Connect another repository

Check that the saved GitHub CLI account can read and comment on the new repository's issues and PRs, then add a section to `config.toml`. The worker reloads repository settings while it runs.

```toml
[repositories."another-owner/another-repo"]
allow_users = ["maintainer-login"]
```

## Use a personal access token file

To use a separately scoped token, pass `-TokenFile C:\path\to\github-token` on Windows or set `AGENTBOT_TOKEN_FILE` on macOS. For one repository, set its `token_file` in `config.toml`. Relative token paths start in the folder containing the TOML file.

For UltraMAS, a fine-grained token can be scoped to `RyanWangZf/UltraMAS` with **Pull requests: Read and write** and **Issues: Read and write**. GitHub limits fine-grained token contributions on repositories where you are an outside collaborator. [Fine-grained token limitations](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#fine-grained-personal-access-tokens-limitations)

## Configure work

Add repository-specific profiles to the local `config.toml`.

```toml
[repositories."RyanWangZf/UltraMAS".profiles.cpu-smoke]
command = ["/opt/agentbot-launchers/ultramas-cpu-smoke"]
timeout_seconds = 900

[repositories."RyanWangZf/UltraMAS".profiles.ask]
command = ["/opt/agentbot-launchers/ultramas-ask"]
timeout_seconds = 600
```

- `@agentbot ping` tests GitHub reception and replies.
- `@agentbot help` lists the repository's configured profiles.
- `@agentbot run cpu-smoke` starts that repository's configured smoke launcher.
- `@agentbot ask Why is this test failing?` sends a question to the configured `ask` launcher.

The launcher is a host-owned executable. It reads one JSON object from stdin with `key` (request ID), `repo`, `pr`, `sha`, `source`, `profile` and `request` (question text or an empty string). Issue requests include an `issue` number and set `pr` and `sha` to null. The launcher can select a revision according to its own configuration for issue requests. It returns final Markdown on stdout and a success or failure exit status. Stderr goes to the service logs. Use `key` as an idempotency key when submitting jobs to a scheduler. Include the actual validated revision and any job or artifact link in the final report.

For UltraMAS, the CPU launcher can delegate to a job that runs `python -m ultramas --benchmark kernel_builder verify --profile mac-test --candidate baselines/vanilla`. A GPU or training launcher can submit to your existing executor and wait for its final result. An `ask` launcher can delegate to `codex exec` in a read-only sandbox with repository context. Use host-owned launchers as adapters to isolated runners for PR code and model sessions, and keep GitHub credentials on the worker host. [UltraMAS CPU entry point](https://github.com/RyanWangZf/UltraMAS#installation) · [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)

## Operation

Agentbot polls every 60 seconds by default. It checks newly opened PR descriptions, new PR Conversation comments, new inline diff comments, and new comments on issues. Start a line with the exact trigger followed by a command. It accepts configured GitHub users and posts a reply on the originating issue or PR with a link back to the request.

The local `jobs.db` keeps cursors, requests and replies across restarts. Execution is serial per host and polling continues during a job. After an interrupted execution, Agentbot reports the interruption so you can check the scheduler before submitting again. Keep one active poller per target repository. A fresh deployment begins with new activity.

An existing Linux systemd deployment can use `sudo bash deploy.sh install /path/to/github-token OWNER/REPO USER` for a fresh instance. To switch an already installed worker to PAT, update its copy of `agentbot.py`, replace the credential settings in `config.toml` with `token_file`, and restart the worker. Retain `jobs.db` to keep the cursor and request history.
