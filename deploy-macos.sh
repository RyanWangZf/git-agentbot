#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: bash deploy-macos.sh OWNER/REPO USER [USER ...]

The installer prompts for a personal access token without echoing it.
Set AGENTBOT_TOKEN_FILE to read it from a local file.
Set AGENTBOT_MENTION=@name to choose a prefix other than @agentbot.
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
if [[ $(uname -s) != Darwin || $EUID == 0 ]]; then
    echo "Run this script as your logged-in macOS user." >&2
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

python=$(command -v python3)
[[ $python == /* ]] && "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    echo "Python 3.11 or newer is required." >&2
    exit 1
}
label=io.github.git-agentbot
domain="gui/$EUID"
launchctl print "$domain" >/dev/null || {
    echo "Log in to the macOS desktop to create the LaunchAgent." >&2
    exit 1
}
if launchctl print "$domain/$label" >/dev/null 2>&1; then
    echo "Agentbot is already loaded. Edit its config to change repository settings." >&2
    exit 1
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
install_dir="$HOME/Library/Application Support/GitAgentbot"
launch_dir="$HOME/Library/LaunchAgents"
plist_path="$launch_dir/$label.plist"

umask 077
mkdir -p "$install_dir" "$launch_dir"
chmod 700 "$install_dir"
staging=$(mktemp -d "$install_dir/.setup.XXXXXX")
trap 'rm -f -- "$staging/config.toml" "$staging/github-token" "$staging/agentbot.plist"; rmdir -- "$staging"' EXIT
if [[ -n ${AGENTBOT_TOKEN_FILE:-} ]]; then
    /usr/bin/install -m 600 "$AGENTBOT_TOKEN_FILE" "$staging/github-token"
else
    [[ -t 0 ]] || { echo "Use AGENTBOT_TOKEN_FILE for a noninteractive install." >&2; exit 2; }
    IFS= read -r -s -p "GitHub personal access token: " personal_token
    printf '\n' >&2
    printf '%s\n' "$personal_token" > "$staging/github-token"
    unset personal_token
fi

"$python" - "$staging" "$install_dir" "$label" "$mention" "$python" "$repo" "$@" <<'PY'
import json
import plistlib
import sys
from pathlib import Path

stage, home, label, mention, python, repo, *users = sys.argv[1:]
stage, home = Path(stage), Path(home)
config = f"""[github]
token_file = "github-token"

[worker]
mention = {json.dumps(mention)}
poll_seconds = 60

[repositories.{json.dumps(repo)}]
allow_users = {json.dumps(users)}
"""
(stage / "config.toml").write_text(config, encoding="utf-8")
job = {
    "Label": label,
    "ProgramArguments": [
        python, str(home / "agentbot.py"), "--config", str(home / "config.toml"),
        "--state", str(home / "jobs.db"), "--log", str(home / "agentbot.log"),
    ],
    "WorkingDirectory": str(home),
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 10,
    "StandardOutPath": str(home / "launchd.out.log"),
    "StandardErrorPath": str(home / "launchd.err.log"),
}
with (stage / "agentbot.plist").open("wb") as file:
    plistlib.dump(job, file)
PY

"$python" "$source_dir/agentbot.py" --config "$staging/config.toml" --check
/usr/bin/plutil -lint "$staging/agentbot.plist"
/usr/bin/install -m 600 "$source_dir/agentbot.py" "$install_dir/agentbot.py"
/usr/bin/install -m 600 "$staging/github-token" "$install_dir/github-token"
/usr/bin/install -m 600 "$staging/config.toml" "$install_dir/config.toml"
/usr/bin/install -m 600 "$staging/agentbot.plist" "$plist_path"
launchctl bootstrap "$domain" "$plist_path"
echo "Started $label. Log: $install_dir/agentbot.log"
