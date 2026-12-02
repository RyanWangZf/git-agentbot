#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage:
  sudo bash deploy.sh install APP_ID PRIVATE_KEY.pem OWNER/REPO USER [USER ...]
  sudo bash deploy.sh add-repo OWNER/REPO USER [USER ...]
  sudo bash deploy.sh check

Set AGENTBOT_MENTION=@name when running install to use a prefix other than @agentbot.
EOF
}

if [[ ${1:-} == "--help" || ${1:-} == "-h" || $# == 0 ]]; then
    usage
    exit 0
fi

if [[ $EUID != 0 ]]; then
    echo "Run the deployment script via sudo." >&2
    exit 1
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
config_dir=/etc/agentbot
config_file=$config_dir/config.toml
key_file=$config_dir/github-app.pem
app_dir=/opt/agentbot

for tool in python3 openssl systemctl runuser; do
    command -v "$tool" >/dev/null || { echo "Missing required command $tool" >&2; exit 1; }
done
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
    echo "Python 3.11 or newer is required." >&2
    exit 1
}

operation=$1
shift
case "$operation" in
    install)
        [[ $# -ge 4 ]] || { usage >&2; exit 2; }
        app_id=$1
        key_source=$2
        shift 2
        mention=${AGENTBOT_MENTION:-@agentbot}
        [[ $app_id =~ ^[0-9]+$ && -r $key_source && $mention =~ ^@[A-Za-z0-9_-]+$ ]] || {
            echo "Provide an App ID, a readable PEM file and a valid mention such as @agentbot." >&2
            exit 2
        }
        [[ ! -e $config_file ]] || { echo "Agentbot is already configured. Use add-repo." >&2; exit 1; }
        ;;
    add-repo)
        [[ $# -ge 2 && -r $config_file ]] || { usage >&2; exit 2; }
        ;;
    check)
        [[ $# == 0 && -r $config_file ]] || { usage >&2; exit 2; }
        exec runuser -u agentbot -- python3 "$app_dir/agentbot.py" --config "$config_file" --check
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

repo=$1
shift
[[ $repo =~ ^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$ && $repo != */. && $repo != */.. ]] || {
    echo "Use OWNER/REPO as the repository name." >&2
    exit 2
}
for login in "$@"; do
    [[ $login =~ ^[A-Za-z0-9-]+$ ]] || { echo "Invalid GitHub login $login" >&2; exit 2; }
done

if [[ $operation == install ]]; then
    if ! id -u agentbot >/dev/null 2>&1; then
        useradd --system --user-group --home-dir /var/lib/agentbot --shell /usr/sbin/nologin agentbot
    fi
    install -d -m 0750 -o root -g agentbot "$config_dir"
fi

staging=$(mktemp -d "$config_dir/.setup.XXXXXX")
trap 'rm -f -- "$staging/config.toml" "$staging/github-app.pem"; rmdir -- "$staging"' EXIT
chown root:agentbot "$staging"
chmod 0750 "$staging"

if [[ $operation == install ]]; then
    install -m 0640 -o root -g agentbot -- "$key_source" "$staging/github-app.pem"
    cat > "$staging/config.toml" <<EOF
[github]
app_id = "$app_id"
private_key = "$staging/github-app.pem"

[worker]
mention = "$mention"
poll_seconds = 60
EOF
else
    cp -- "$config_file" "$staging/config.toml"
fi
chown root:agentbot "$staging/config.toml"
chmod 0640 "$staging/config.toml"

{
    printf '\n[repositories."%s"]\nallow_users = [' "$repo"
    separator=
    for login in "$@"; do
        printf '%s"%s"' "$separator" "$login"
        separator=', '
    done
    printf ']\n'
} >> "$staging/config.toml"

if [[ $operation == install ]]; then
    install -d -m 0755 "$app_dir"
    install -m 0644 "$source_dir/agentbot.py" "$app_dir/agentbot.py"
fi
runuser -u agentbot -- python3 "$app_dir/agentbot.py" --config "$staging/config.toml" --check

if [[ $operation == install ]]; then
    install -m 0640 -o root -g agentbot "$staging/github-app.pem" "$key_file"
    sed -i "s|^private_key = .*|private_key = \"$key_file\"|" "$staging/config.toml"
    chown root:agentbot "$staging/config.toml"
    install -m 0644 "$source_dir/agentbot.service" /etc/systemd/system/agentbot.service
fi
mv -T -- "$staging/config.toml" "$config_file"

if [[ $operation == install ]]; then
    systemctl daemon-reload
    systemctl enable --now agentbot.service
fi
echo "Configured $repo. Use journalctl -u agentbot.service -f to follow the service."
