#!/usr/bin/env bash
# One-line installer: install the platform, the skills library, the CLI, hooks,
# agent links, and the periodic sync timer, then complete first-run bootstrap.
#
#   curl -fsSL https://raw.githubusercontent.com/lanshi17/Model-Aware-Skill-Lifecycle-Platform/master/scripts/install.sh | bash
#
# Override paths/URLs with:
#   SKILL_LIFECYCLE_PLATFORM_DIR   (default: ~/.local/share/skill-lifecycle-platform)
#   SKILL_LIFECYCLE_PLATFORM_URL   (default: the platform GitHub URL)
#   SKILL_LIFECYCLE_SKILLS_ROOT    (default: ~/.agents/skills)
#   SKILL_LIFECYCLE_SKILLS_REPO    (default: try git@github.com:lanshi17/my-skills.git,
#                                   then https://github.com/lanshi17/my-skills.git)
set -euo pipefail

PLATFORM_DIR="${SKILL_LIFECYCLE_PLATFORM_DIR:-$HOME/.local/share/skill-lifecycle-platform}"
PLATFORM_URL="${SKILL_LIFECYCLE_PLATFORM_URL:-https://github.com/lanshi17/Model-Aware-Skill-Lifecycle-Platform.git}"
SKILLS_ROOT="${SKILL_LIFECYCLE_SKILLS_ROOT:-$HOME/.agents/skills}"
SKILLS_REPO="${SKILL_LIFECYCLE_SKILLS_REPO:-}"

if ! command -v git >/dev/null 2>&1; then
  echo "error: git is required; install git and rerun the installer" >&2
  exit 1
fi

if [[ -d "$PLATFORM_DIR/.git" ]]; then
  git -C "$PLATFORM_DIR" pull --ff-only
elif [[ -e "$PLATFORM_DIR" && -n "$(ls -A "$PLATFORM_DIR" 2>/dev/null)" ]]; then
  echo "error: $PLATFORM_DIR exists and is not a Git repository" >&2
  exit 1
else
  mkdir -p "$(dirname -- "$PLATFORM_DIR")"
  git clone "$PLATFORM_URL" "$PLATFORM_DIR"
fi

if [[ -d "$SKILLS_ROOT/.git" ]]; then
  git -C "$SKILLS_ROOT" pull --ff-only >/dev/null 2>&1 \
    || echo "note: $SKILLS_ROOT could not be fast-forwarded; continuing with local copy" >&2
elif [[ -e "$SKILLS_ROOT" && -n "$(ls -A "$SKILLS_ROOT" 2>/dev/null)" ]]; then
  echo "error: $SKILLS_ROOT exists and is not a Git repository" >&2
  exit 1
else
  mkdir -p "$(dirname -- "$SKILLS_ROOT")"
  if [[ -n "$SKILLS_REPO" ]]; then
    git clone "$SKILLS_REPO" "$SKILLS_ROOT"
  elif ! git clone "git@github.com:lanshi17/my-skills.git" "$SKILLS_ROOT" >/dev/null 2>&1; then
    rm -rf "$SKILLS_ROOT"
    git clone "https://github.com/lanshi17/my-skills.git" "$SKILLS_ROOT"
  fi
fi

"$PLATFORM_DIR/scripts/bootstrap.sh" --skills-root "$SKILLS_ROOT" "$@"
