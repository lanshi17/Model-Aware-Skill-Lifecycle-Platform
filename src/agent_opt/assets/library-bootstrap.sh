#!/usr/bin/env bash
# Bootstrap the skill library on a machine that only cloned the skills repository.
# Managed by AgentOpt: refresh with
# `agent-opt library install-bootstrap --skills-root <library-root>`.
# Installs the platform when missing, then runs its bootstrap against this library root.
set -euo pipefail

LIBRARY_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PLATFORM_DIR="${AGENT_OPT_PLATFORM_DIR:-$HOME/.local/share/agent-opt}"
PLATFORM_URL="${AGENT_OPT_PLATFORM_URL:-https://github.com/lanshi17/AgentOpt.git}"

if [[ -d "$PLATFORM_DIR/.git" ]]; then
  git -C "$PLATFORM_DIR" pull --ff-only >/dev/null 2>&1 || true
fi

if [[ ! -f "$PLATFORM_DIR/scripts/bootstrap.sh" ]]; then
  if [[ -d "$PLATFORM_DIR/.git" ]]; then
    git -C "$PLATFORM_DIR" pull --ff-only
  else
    if ! command -v git >/dev/null 2>&1; then
      echo "error: git is required to install AgentOpt" >&2
      exit 1
    fi
    mkdir -p "$(dirname -- "$PLATFORM_DIR")"
    git clone --depth 1 "$PLATFORM_URL" "$PLATFORM_DIR"
  fi
fi

exec "$PLATFORM_DIR/scripts/bootstrap.sh" --skills-root "$LIBRARY_ROOT" "$@"
