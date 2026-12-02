# Git Agentbot

Run Agentbot on a Windows or macOS machine and connect it to one or more GitHub repositories. You can send PR requests from any device. Replies appear under the GitHub account that owns the personal access token. Each repository has its own allowed users and job profiles.

## Prepare a GitHub personal access token

Create a fine-grained personal access token. For UltraMAS, set **Resource owner** to `RyanWangZf`, select **Only select repositories → UltraMAS**, and set **Repository permissions → Pull requests** to **Read and write**. Choose an expiration date. The installers accept the token through a hidden prompt or a private local file. [Creating a fine-grained token](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token)

Clone this repository on the machine running the worker. Use Python 3.11 or newer.

```bash
git clone https://github.com/RyanWangZf/git-agentbot.git
cd git-agentbot
```

## Install on Windows

Run from Windows PowerShell or PowerShell 7.

```powershell
.\deploy.ps1 -Repository RyanWangZf/UltraMAS -AllowedUser RyanWangZf
```

The `GitAgentbot` scheduled task starts immediately and at sign-in for the current Windows user. The installer restricts access to the settings and token under `%LOCALAPPDATA%\GitAgentbot`. Pass `-TokenFile C:\path\to\github-token` to use a local token file, `-Mention @mybot` to choose a prefix, or `-Check` to run credential and repository read checks only.

```powershell
Get-Content "$env:LOCALAPPDATA\GitAgentbot\agentbot.log" -Wait
```

## Install on macOS

Run from a logged-in macOS desktop session.

```bash
bash deploy-macos.sh RyanWangZf/UltraMAS RyanWangZf
```

The installer loads the `io.github.git-agentbot` LaunchAgent immediately and at login. Agentbot stores its settings, token and state in `~/Library/Application Support/GitAgentbot`. Set `AGENTBOT_TOKEN_FILE` to the path of a local token file, or set `AGENTBOT_MENTION=@mybot` to choose a prefix.

```bash
tail -f "$HOME/Library/Application Support/GitAgentbot/agentbot.log"
```

## Test from another machine

Keep the deployment machine awake and its OS user signed in. Wait for `Watching PRs in RyanWangZf/UltraMAS` in the worker log. From another machine, create a PR with `@agentbot ping` on its own line or post it as a fresh PR comment using an allowed GitHub account. Agentbot detects it on the next poll, posts `Queued.`, and updates the same reply to `Pong.`. The account that owns the token can also send requests.

## Connect another repository

Ensure your token covers the new repository and add a section to `config.toml`. The worker reloads repository settings while it runs.

```toml
[repositories."another-owner/another-repo"]
allow_users = ["maintainer-login"]
token_file = "another-owner-token"
```

Omit the repository's `token_file` to use the default PAT. Relative paths start in the folder containing the TOML file. Fine-grained PATs apply to one resource owner. GitHub also limits fine-grained PAT contributions to repositories where you are an outside collaborator. Check the target organization's token policy when onboarding one of these repositories. [Fine-grained token limitations](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#fine-grained-personal-access-tokens-limitations)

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

The launcher is a host-owned executable. It reads one JSON object from stdin with `key` (request ID), `repo`, `pr`, `sha`, `source`, `profile` and `request` (question text or an empty string). It returns final Markdown on stdout and a success or failure exit status. Stderr goes to the service logs. Use `key` as an idempotency key when submitting jobs to a scheduler. Use `sha` to select the revision and include the actual validated revision and any job or artifact link in the final report.

For UltraMAS, the CPU launcher can delegate to a job that runs `python -m ultramas --benchmark kernel_builder verify --profile mac-test --candidate baselines/vanilla`. A GPU or training launcher can submit to your existing executor and wait for its final result. An `ask` launcher can delegate to `codex exec` in a read-only sandbox with repository context. Use host-owned launchers as adapters to isolated runners for PR code and model sessions, and keep the PAT on the worker host. [UltraMAS CPU entry point](https://github.com/RyanWangZf/UltraMAS#installation) · [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)

## Operation

Agentbot polls every 60 seconds by default. It checks newly opened PR descriptions, new PR Conversation comments, and new inline diff comments. Start a line with the exact trigger followed by a command. It accepts configured GitHub users and posts each response on the PR's Conversation tab with a link back to the request.

The local `jobs.db` keeps cursors, requests and replies across restarts. Execution is serial per host and polling continues during a job. After an interrupted execution, Agentbot reports the interruption so you can check the scheduler before submitting again. Keep one active poller per target repository. A fresh deployment begins with new activity.

An existing Linux systemd deployment can use `sudo bash deploy.sh install /path/to/github-token OWNER/REPO USER` for a fresh instance. To switch an already installed worker to PAT, update its copy of `agentbot.py`, replace the credential settings in `config.toml` with `token_file`, and restart the worker. Retain `jobs.db` to keep the cursor and request history.
