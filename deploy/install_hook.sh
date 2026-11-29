#!/usr/bin/env bash
# Install the git post-commit hook that auto-publishes to the Longhorn PVC.
#
# Run once per repo:  bash deploy/install_hook.sh
#
# The hook calls deploy/publish.sh after every commit, so the served content
# on the PVC always matches the latest commit. Idempotent — re-running just
# rewrites the hook.
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
HOOK="$REPO/.git/hooks/post-commit"

cat > "$HOOK" <<'EOF'
#!/usr/bin/env bash
# Auto-publish to the Longhorn PVC after each commit.
# Installed by deploy/install_hook.sh — do not edit by hand.
REPO=$(git rev-parse --show-toplevel)
if [ -f "$REPO/deploy/publish.sh" ]; then
  bash "$REPO/deploy/publish.sh" || echo "post-commit: publish failed (see above)" >&2
fi
EOF

chmod +x "$HOOK"
echo "installed post-commit hook -> $HOOK"
