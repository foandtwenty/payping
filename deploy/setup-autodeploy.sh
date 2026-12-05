#!/usr/bin/env bash
set -euo pipefail
umask 022

[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

app=/opt/payping
state=/var/lib/payping-deploy
tools=/opt/payping-deploy
python=/usr/bin/python3.13

# Check the existing bot before creating any deployment state.
[[ -x $app/.venv/bin/python && -x $python ]]
systemctl cat payping.service >/dev/null

if ! command -v git >/dev/null; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends git
fi
if ! id -u payping-build >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/cache/payping-build \
        --shell /usr/sbin/nologin payping-build
fi

install -d -m 0700 "$state"
install -d -m 0755 "$tools" "$app/releases" /etc/systemd/system/payping.service.d
install -d -m 0750 -o payping-build -g payping-build /var/cache/payping-build
if [[ ! -x "$tools/tools/bin/uv" ]]; then
    "$python" -m venv "$tools/tools"
    "$tools/tools/bin/pip" install --disable-pip-version-check uv==0.13.9
fi
chmod -R a+rX "$tools/tools"
if [[ ! -f "$state/github_ed25519" ]]; then
    ssh-keygen -q -t ed25519 -N '' -C payping-production -f "$state/github_ed25519"
fi
install -m 0644 "$state/github_ed25519.pub" "$tools/github_ed25519.pub"
# GitHub publishes this Ed25519 host key in https://api.github.com/meta.
cat > "$state/github_known_hosts" <<'KEY'
github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl
KEY

if [[ ! -d "$state/repo.git" ]]; then
    git init --bare --quiet "$state/repo.git"
    git --git-dir="$state/repo.git" remote add origin git@github.com:foandtwenty/payping.git
fi
if [[ ! -L "$app/current" ]]; then
    ln -s "$app" "$app/current"
fi

install -m 0755 payping-update.sh /usr/local/sbin/payping-update
install -m 0644 payping-update.service payping-update.timer /etc/systemd/system/
cat > /etc/systemd/system/payping.service.d/10-release.conf <<'UNIT'
[Service]
ExecStart=
ExecStart=/opt/payping/current/.venv/bin/python -m payping
UNIT
chmod 0644 /etc/systemd/system/payping.service.d/10-release.conf
systemctl daemon-reload

export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$state/github_known_hosts -o ConnectTimeout=10 -i $state/github_ed25519"
if ! git --git-dir="$state/repo.git" ls-remote --exit-code origin refs/heads/production >/dev/null; then
    echo "Register $tools/github_ed25519.pub as a read-only deploy key and run setup again after CI."
    exit 0
fi
systemctl start payping-update.service
systemctl enable --now payping-update.timer
