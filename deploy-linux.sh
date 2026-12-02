#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: bash deploy-linux.sh OWNER/REPO USER [USER ...]

Installs a systemd user service using the current user's GitHub CLI login.
Set AGENTBOT_TOKEN_FILE to use a personal access token file.
Set AGENTBOT_MENTION=@name to change the command prefix.
EOF
}

if [[ ${1:-} == "--help" || ${1:-} == "-h" ]]; then
    usage
    exit 0
fi
if [[ $# -lt 2 ]]; then
    usage >&2
    exit 2
fi
if [[ $(uname -s) != Linux || $EUID == 0 ]]; then
    echo "Run this script on Linux as the user who will run Agentbot." >&2
    exit 1
fi

repo=$1
shift
mention=${AGENTBOT_MENTION:-@agentbot}
[[ $repo =~ ^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$ && $repo != */. && $repo != */.. ]] || {
    echo "Use OWNER/REPO as the repository name." >&2
    exit 2
}
[[ $mention =~ ^@[A-Za-z0-9_-]+$ ]] || { echo "Provide a valid @mention." >&2; exit 2; }
for login in "$@"; do
    [[ $login =~ ^[A-Za-z0-9-]+$ ]] || { echo "Invalid GitHub login $login" >&2; exit 2; }
done

python=$(command -v python3 || true)
[[ $python == /* ]] && "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    echo "Python 3.11 or newer is required." >&2
    exit 1
}
gh=
if [[ -z ${AGENTBOT_TOKEN_FILE:-} ]]; then
    gh=$(command -v gh || true)
    [[ $gh == /* ]] || {
        echo "Install GitHub CLI and run gh auth login as the deployment user." >&2
        exit 1
    }
fi
systemctl --user show-environment >/dev/null 2>&1 || {
    echo "A running systemd user manager is required. Run from the deployment user's login session." >&2
    exit 1
}

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
install_dir="${XDG_DATA_HOME:-$HOME/.local/share}/git-agentbot"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
service=git-agentbot.service
if [[ -e $install_dir/config.toml || -e $unit_dir/$service ]] || systemctl --user cat "$service" >/dev/null 2>&1; then
    echo "Agentbot is already configured. Edit $install_dir/config.toml to change repository settings." >&2
    exit 1
fi

umask 077
mkdir -p -- "$install_dir" "$unit_dir"
unit_dir=$(cd -- "$unit_dir" && pwd)
chmod 700 -- "$install_dir"
staging=$(mktemp -d "$install_dir/.setup.XXXXXX")
trap 'rm -f -- "$staging/config.toml" "$staging/github-token" "$staging/$service"; rmdir -- "$staging"' EXIT
if [[ -n ${AGENTBOT_TOKEN_FILE:-} ]]; then
    install -m 600 -- "$AGENTBOT_TOKEN_FILE" "$staging/github-token"
fi

"$python" - "$staging" "$install_dir" "$service" "$mention" "$gh" "$repo" "$@" <<'PY'
import json
import os
import sys
from pathlib import Path

stage, install, service, mention, gh, repo, *users = sys.argv[1:]
stage, install = Path(stage), Path(install).resolve()
auth_setting = f"gh_path = {json.dumps(gh)}" if gh else 'token_file = "github-token"'
(stage / "config.toml").write_text(f"""[github]
{auth_setting}

[worker]
mention = {json.dumps(mention)}
poll_seconds = 60

[repositories.{json.dumps(repo)}]
allow_users = {json.dumps(users)}
""", encoding="utf-8")

def unit_value(value):
    return json.dumps(str(value).replace("%", "%%"), ensure_ascii=False)

arguments = [sys.executable, install / "agentbot.py", "--config", install / "config.toml",
             "--state", install / "jobs.db"]
command = " ".join(unit_value(arg) for arg in arguments)
environment = ["PATH=" + os.environ.get("PATH", os.defpath)]
if gh:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    gh_config = Path(os.environ.get("GH_CONFIG_DIR") or config_home / "gh").expanduser().resolve()
    environment.append(f"GH_CONFIG_DIR={gh_config}")
env_settings = "\n".join(f"Environment={unit_value(value)}" for value in environment)
(stage / service).write_text(f"""[Unit]
Description=Git Agentbot

[Service]
Type=exec
ExecStart=:{command}
{env_settings}
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=default.target
""", encoding="utf-8")
PY

"$python" "$source_dir/agentbot.py" --config "$staging/config.toml" --check
install -m 600 -- "$source_dir/agentbot.py" "$install_dir/agentbot.py"
if [[ -f $staging/github-token ]]; then
    install -m 600 -- "$staging/github-token" "$install_dir/github-token"
fi
install -m 600 -- "$staging/config.toml" "$install_dir/config.toml"
install -m 644 -- "$staging/$service" "$unit_dir/$service"
systemctl --user enable --now "$unit_dir/$service"
echo "Started $service. Follow logs with journalctl --user -u $service -f."
