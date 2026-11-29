#!/usr/bin/env bash
# Publish the served content to the Longhorn PVC via the running pod.
#
# Called automatically by the git post-commit hook (deploy/install_hook.sh),
# and can be run manually:  bash deploy/publish.sh
#
# Design:
#   - The repo stays on the build host's local disk (git workflow unchanged).
#   - The served content lives on a per-app Longhorn PVC (RWO), so the nginx
#     pod can schedule on any node and survives a node drain.
#   - This script builds and copies the output into the PVC through the running
#     pod using `tar | kubectl exec -i`. That does NOT wait for the pod to be
#     Ready (unlike `kubectl cp`), so it works even while the readiness probe
#     is still waiting for the very content we are about to deliver — no
#     chicken-and-egg, and a post-commit hook can never hang a git commit.
#   - Copy is an in-place overwrite: zero downtime, no readiness flap.
set -uo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

APP="radio-web"        # pod label selector value (app=<APP>)
NS="radio"          # namespace
SRC="web/dist"        # served dir relative to repo root
BUILD=1      # 1 = run npm build first, 0 = copy as-is

# --- find a running pod (any node) ----------------------------------------
POD=$(kubectl -n "$NS" get pod -l "app=$APP" \
      -o jsonpath='{.items[?(@.status.phase=="Running")].metadata.name}' 2>/dev/null \
      | awk '{print $1}')
if [ -z "$POD" ]; then
  echo "publish[$NS/$APP]: no running pod found" >&2
  exit 1
fi

# --- build (build apps only) ---------------------------------------------
if [ "$BUILD" = "1" ]; then
  export PATH="$HOME/.local/bin:$PATH"
  if ! (cd "$REPO/web" && npm run build >/tmp/publish_radio-web_build.log 2>&1); then
    echo "publish[$NS/$APP]: npm build failed (see /tmp/publish_radio-web_build.log)" >&2
    tail -5 /tmp/publish_radio-web_build.log >&2
    exit 1
  fi
fi

# --- copy into the PVC (in-place overwrite, no readiness wait) ------------
if ! tar -C "$REPO/$SRC" -cf - . \
      | kubectl -n "$NS" exec -i "$POD" -c web -- sh -c 'tar -xf - -C /usr/share/nginx/html' 2>/tmp/publish_radio-web_cp.log; then
  echo "publish[$NS/$APP]: copy into PVC failed" >&2
  tail -5 /tmp/publish_radio-web_cp.log >&2
  exit 1
fi

echo "published $NS/$APP -> $POD  ($(date -u +%H:%M:%S)Z)"
