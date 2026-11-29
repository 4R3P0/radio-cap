#!/usr/bin/env bash
# Build the remote radio UI dist (web/ -> web/dist). The deploy
# (deploy/frontend/radio-web.yaml) serves web/dist via a hostPath mount, so
# a rebuild refreshes the UI in place: no image build, no rollout.
# Refuses to build over a dirty working tree.
set -euo pipefail
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

cd "$REPO"
if [ -n "$(git status --porcelain)" ]; then
  echo "ERROR: working tree has uncommitted changes — refusing to build over them" >&2
  git status --short >&2
  exit 1
fi
export PATH="$HOME/.local/bin:$PATH"   # node/npm may live under ~/.local/bin
cd "$REPO/web"

# History-plane keys live in a git-ignored web/.env (see
# web/.env.example). Without them the UI runs fully; the history
# panel shows "not configured".

if [ ! -d node_modules ] || [ ! -x node_modules/.bin/vite ]; then
  npm ci    # package-lock.json checked in since Stage 5
fi
npm run build

echo "built at $(git rev-parse --short HEAD)"
