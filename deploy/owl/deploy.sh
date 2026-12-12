#!/usr/bin/env bash
#
# Pull-based, outbound-only deploy of Cairn onto a single host (e.g. owl).
#
# The host pulls origin/<branch> and, only if it is a verified fast-forward,
# rebuilds and restarts the stack with `docker compose up -d --build`, then
# health-checks and rolls back on failure. There is NO inbound exposure: the
# host only makes outbound calls to GitHub. Secrets live in dispatch.yaml on the
# host (git-ignored), never in the repo.
#
# Safe to run on a timer (see cairn-deploy.timer) or by hand:
#   sudo systemctl start cairn-deploy.service   # one-shot
#   journalctl -u cairn-deploy -f               # watch
#
# Config via environment (defaults in brackets):
#   CAIRN_DEPLOY_DIR     repo checkout + compose root     [/opt/cairn]
#   CAIRN_DEPLOY_BRANCH  branch to track                  [main]
#   CAIRN_DEPLOY_REMOTE  git remote                        [origin]
#   CAIRN_REQUIRE_SIGNED require a trusted commit signature [1]
#   CAIRN_HEALTH_URL     health probe                      [http://127.0.0.1:8000/projects]
#   CAIRN_HEALTH_RETRIES probes, 2s apart                  [30]
set -Euo pipefail

DEPLOY_DIR="${CAIRN_DEPLOY_DIR:-/opt/cairn}"
BRANCH="${CAIRN_DEPLOY_BRANCH:-main}"
REMOTE="${CAIRN_DEPLOY_REMOTE:-origin}"
REQUIRE_SIGNED="${CAIRN_REQUIRE_SIGNED:-1}"
HEALTH_URL="${CAIRN_HEALTH_URL:-http://127.0.0.1:8000/projects}"
HEALTH_RETRIES="${CAIRN_HEALTH_RETRIES:-30}"

log()  { printf '%s deploy: %s\n' "$(date -Is)" "$*"; }
fail() { log "ERROR: $*"; exit 1; }

cd "$DEPLOY_DIR" 2>/dev/null || fail "deploy dir $DEPLOY_DIR does not exist"

# Single-flight: never let two deploys race (timer + manual run).
exec 9>"$DEPLOY_DIR/.deploy.lock" || fail "cannot open lock file"
if ! flock -n 9; then log "another deploy is in progress; skipping"; exit 0; fi

# Secrets must already be present on the host, out of git.
[ -f "$DEPLOY_DIR/dispatch.yaml" ] || fail "dispatch.yaml missing in $DEPLOY_DIR (holds secrets; place it by hand, chmod 600)"

# Refuse to deploy over a dirty tree — only reviewed, pushed code ships.
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail "$DEPLOY_DIR is not a git checkout"
if ! git diff --quiet || ! git diff --cached --quiet; then
    fail "working tree has local changes; refusing to deploy (inspect $DEPLOY_DIR)"
fi

git fetch --quiet "$REMOTE" "$BRANCH" || fail "git fetch failed"
local_rev="$(git rev-parse HEAD)"
remote_rev="$(git rev-parse "$REMOTE/$BRANCH")"

if [ "$local_rev" = "$remote_rev" ]; then
    log "already at ${local_rev:0:12}; nothing to deploy"
    exit 0
fi

# Fast-forward only: the remote must descend from what we have. A rewritten or
# force-pushed history is refused and left for a human.
if ! git merge-base --is-ancestor "$local_rev" "$remote_rev"; then
    fail "$REMOTE/$BRANCH is not a fast-forward of local HEAD; refusing (needs manual review)"
fi

# Only deploy a commit signed by a key this host trusts (see README for setup).
# Set CAIRN_REQUIRE_SIGNED=0 to disable, but then branch protection is your only
# guard on what ships.
if [ "$REQUIRE_SIGNED" = "1" ]; then
    git verify-commit "$remote_rev" >/dev/null 2>&1 \
        || fail "commit ${remote_rev:0:12} is not signed by a trusted key; refusing"
fi

log "deploying ${local_rev:0:12} -> ${remote_rev:0:12}"
git merge --ff-only "$remote_rev" || fail "fast-forward merge failed"

redeploy() { docker compose up -d --build; }

healthy() {
    local i
    for i in $(seq 1 "$HEALTH_RETRIES"); do
        if curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then return 0; fi
        sleep 2
    done
    return 1
}

if redeploy && healthy; then
    log "deploy OK at ${remote_rev:0:12}"
    docker image prune -f >/dev/null 2>&1 || true
    exit 0
fi

log "deploy or health check FAILED; rolling back to ${local_rev:0:12}"
git reset --hard "$local_rev" || fail "rollback git reset failed — host left on ${remote_rev:0:12}"
redeploy || log "rollback compose failed too"
fail "deploy failed and was rolled back to ${local_rev:0:12}"
