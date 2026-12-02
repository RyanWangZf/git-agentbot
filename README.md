# Git Agentbot

Run one Agentbot worker on an always-on Windows or Linux host and connect it to one or more GitHub repositories. A GitHub user can request work from any device. Each repository has its own allowed users and job profiles. Target repositories do not need a workflow file or source changes.

## Install on Linux

Use Linux with systemd, Python 3.11+, OpenSSL and HTTPS access to GitHub.

1. Register a private GitHub App with **Pull requests: Read and write**. Turn off its webhook and install the App on the repositories you select. Download the private key and copy it to the deployment host through your normal credential channel. The App's registered name determines the reply author shown on GitHub. The configurable trigger text defaults to `@agentbot` and works even when the App has a different name. [Create a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app) · [Install your own GitHub App](https://docs.github.com/en/apps/using-github-apps/installing-your-own-github-app)
2. Clone this repository on the host and install the service. Supply the App's numeric ID and one or more GitHub logins allowed to trigger the first repository.

   ```bash
   git clone https://github.com/RyanWangZf/git-agentbot.git
   cd git-agentbot
   sudo bash deploy.sh install APP_ID /path/to/github-app.pem RyanWangZf/UltraMAS RyanWangZf
   ```

3. Open a new PR with `@agentbot ping` on its own line, or post it as a new comment on an existing PR. Wait up to one poll interval for Agentbot to post a receipt on the PR. The receipt updates to `Pong.` and shows the associated commit. Use `sudo journalctl -u agentbot.service -f` to follow the service.

The installer checks app authentication, the repository installation and access to the three source endpoints before enabling the service. To choose a different prefix at install, use `sudo AGENTBOT_MENTION=@mybot bash deploy.sh install ...`.

## Install on Windows

Use Windows PowerShell or PowerShell 7, Python 3.11+ and OpenSSL. The script can use OpenSSL included with Git for Windows. Supply `-OpenSsl` if it is installed elsewhere.

```powershell
.\deploy.ps1 -AppId APP_ID -PrivateKey C:\path\to\github-app.pem -Repository RyanWangZf/UltraMAS -AllowedUser RyanWangZf
```

The `GitAgentbot` scheduled task starts immediately and whenever the current Windows user logs in. Keep the host awake and the Windows session signed in for polling. Settings, state, the key and the rotating log live under `%LOCALAPPDATA%\GitAgentbot`. Run the command with `-Check` to verify GitHub access without registering a task. Wait until the log shows `Watching PRs in RyanWangZf/UltraMAS` before sending `@agentbot ping`.

## Connect another repository

Add the new repository to the GitHub App installation on GitHub, or install the same App under the new repository's owner when the App is available to that account. Then run this from the deployment checkout:

```bash
sudo bash deploy.sh add-repo another-owner/another-repo maintainer-login
sudo bash deploy.sh check
```

The service reloads repository settings while it runs. Each repository starts listening for new activity on its first scan. Configure the App's distribution or use a separate App on hosts that manage repositories under another owner's control.

On Windows, add the new repository and its `allow_users` list to `%LOCALAPPDATA%\GitAgentbot\config.toml` after selecting the repository in the GitHub App installation.

## Configure work

Use `sudoedit /etc/agentbot/config.toml` to add repository-specific profiles:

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

For UltraMAS, the CPU launcher can delegate to a job that runs `python -m ultramas --benchmark kernel_builder verify --profile mac-test --candidate baselines/vanilla`. A GPU or training launcher can submit to your existing executor and wait for its final result. An `ask` launcher can delegate to `codex exec` in a read-only sandbox with repository context. Provision launchers and their code, model and compute access on each execution host. Treat questions and PR code as input to that separate execution environment. The Agentbot service account holds the App signing key, so launcher executables should be trusted adapters that keep model sessions and PR code outside the service account. [UltraMAS CPU entry point](https://github.com/RyanWangZf/UltraMAS#installation) · [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)

## Operation

Agentbot polls every 60 seconds by default. It checks newly opened PR descriptions, new PR Conversation comments, and new inline diff comments. Start a line with the exact trigger followed by a command. It accepts configured GitHub users and posts each response on the PR's Conversation tab with a link back to the request.

The SQLite database at `/var/lib/agentbot/jobs.db` keeps cursors, requests and replies across restarts. Execution is serial per host and polling continues during a job. After an interrupted execution, Agentbot reports the interruption so you can check the scheduler before submitting again. Keep one active poller per target repository. To move the same deployment, stop the old service, copy the database and credentials through your normal migration channel, and start the new service with the same configuration. A fresh deployment begins with new activity.
