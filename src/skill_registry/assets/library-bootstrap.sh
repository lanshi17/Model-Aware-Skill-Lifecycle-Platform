#!/usr/bin/env bash
# Bootstrap the skill library on a machine that only cloned the skills repository.
# Managed by SkillRegistry: refresh with
# `skill-registry library install-bootstrap --skills-root <library-root>`.
# Installs the platform when missing, then runs its bootstrap against this library root.
set -euo pipefail

LIBRARY_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PLATFORM_DIR="${SKILL_REGISTRY_PLATFORM_DIR:-$HOME/.local/share/skill-registry}"
PLATFORM_URL="${SKILL_REGISTRY_PLATFORM_URL:-https://github.com/lanshi17/SkillRegistry.git}"

# Skip recursive bootstrap triggered by the managed post-merge hook while the
# platform bootstrap that just pulled this library is still running.
if [[ "${SKILL_REGISTRY_BOOTSTRAP_ACTIVE:-}" == "1" ]]; then
  exit 0
fi

if [[ -d "$PLATFORM_DIR/.git" ]]; then
  git -C "$PLATFORM_DIR" pull --ff-only >/dev/null 2>&1 || true
fi

if [[ ! -f "$PLATFORM_DIR/scripts/bootstrap.sh" ]]; then
  if [[ -d "$PLATFORM_DIR/.git" ]]; then
    git -C "$PLATFORM_DIR" pull --ff-only
  else
    if ! command -v git >/dev/null 2>&1; then
      echo "error: git is required to install SkillRegistry" >&2
      exit 1
    fi
    mkdir -p "$(dirname -- "$PLATFORM_DIR")"
    git clone --depth 1 "$PLATFORM_URL" "$PLATFORM_DIR"
  fi
fi

exec "$PLATFORM_DIR/scripts/bootstrap.sh" --skills-root "$LIBRARY_ROOT" "$@"
