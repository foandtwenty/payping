#!/usr/bin/env bash
set -Eeuo pipefail

app=/opt/payping
state=/var/lib/payping-deploy
repo="$state/repo.git"
identity="$state/github_ed25519"
runtime_python=/usr/bin/python3.13
uv=/opt/payping-deploy/tools/bin/uv
active="$app/current"

exec 9>"$state/lock"
flock -n 9 || exit 0

git_repo() {
    git --git-dir="$repo" "$@"
}

export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$state/github_known_hosts -o ConnectTimeout=10 -i $identity"
git_repo fetch --quiet --no-tags origin refs/heads/production:refs/remotes/origin/production
revision=$(git_repo rev-parse --verify 'refs/remotes/origin/production^{commit}')
[[ $revision =~ ^[0-9a-f]{40}$ ]]
release="$app/releases/$revision"
previous=$(readlink -f "$active")
if [[ $previous == "$release" ]]; then
    exit 0
fi
if [[ -f "$state/failed-$revision" ]]; then
    exit 0
fi

switch_release() {
    local target=$1
    local next
    next=$(mktemp -d "$app/.switch.XXXXXXXX")
    ln -s "$target" "$next/current"
    mv -Tf "$next/current" "$active"
    rmdir "$next"
}

rollback() {
    local status=$?
    trap - ERR
    # Mark the revision failed whether the build or the start failed, so the timer does
    # not rebuild a broken release every minute.
    touch "$state/failed-$revision"
    if [[ $(readlink -f "$active") == "$release" ]]; then
        switch_release "$previous"
        systemctl restart payping.service
    fi
    echo "PayPing revision $revision failed. Previous release: $previous" >&2
    exit "$status"
}
trap rollback ERR

if [[ ! -f "$release/.ready" ]]; then
    if [[ -d "$release" ]]; then
        rm -rf -- "$release"
    fi
    install -d -o payping-build -g payping-build -m 0755 "$release"
    git_repo archive "$revision" pyproject.toml uv.lock README.md src/payping |
        runuser -u payping-build -- tar -xf - -C "$release"
    runuser -u payping-build -- env UV_CACHE_DIR=/var/cache/payping-build \
        UV_PYTHON_DOWNLOADS=never "$uv" --directory "$release" sync --locked --no-dev \
        --no-editable --python "$runtime_python"
    runuser -u payping-build -- "$release/.venv/bin/python" -c \
        'from payping.__main__ import main; assert callable(main)'
    chmod -R a+rX "$release"
    chown -hR root:root "$release"
    touch "$release/.ready"
fi

new_started=$(date --iso-8601=seconds)
switch_release "$release"
systemctl restart payping.service
pid=$(systemctl show payping.service -p MainPID --value)
[[ $pid =~ ^[1-9][0-9]*$ ]]

# Require polling to start and the same process to stay up before accepting the release.
for attempt in {1..20}; do
    systemctl is-active --quiet payping.service
    [[ $(systemctl show payping.service -p MainPID --value) == "$pid" ]]
    if journalctl -u payping.service "_PID=$pid" --since "$new_started" --no-pager -o cat |
        awk '/Start polling/ {found=1} END {exit !found}'; then
        break
    fi
    [[ $attempt -lt 20 ]]
    sleep 1
done

sleep 2
systemctl is-active --quiet payping.service
[[ $(systemctl show payping.service -p MainPID --value) == "$pid" ]]
printf '%s\n' "$revision" > "$state/deployed-revision"
trap - ERR
echo "PayPing polling with revision $revision (PID $pid)"

# Keep the current release and the previous target for manual recovery.
for candidate in "$app/releases/"*; do
    [[ -d $candidate && ${candidate##*/} =~ ^[0-9a-f]{40}$ ]] || continue
    if [[ $candidate != "$release" && $candidate != "$previous" ]]; then
        rm -rf -- "$candidate"
    fi
done
