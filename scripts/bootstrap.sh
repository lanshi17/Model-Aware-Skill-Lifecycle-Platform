#!/usr/bin/env bash
# Bootstrap the SkillRegistry CLI and installed-skill library.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"

skills_root="${SKILL_REGISTRY_SKILLS_ROOT:-$HOME/.agents/skills}"
skills_repo="${SKILL_REGISTRY_SKILLS_REPO:-}"
reviewer="${SKILL_REGISTRY_REVIEWER:-${USER:-$(id -un)}}"
approve_mode=auto # auto: approve only on an empty/new registry; always; never
install_cli=1
sync_library_repo=1
install_sync_timer=1
sync_interval_seconds="${SKILL_REGISTRY_SYNC_INTERVAL_SECONDS:-43200}"
install_automation_service=1

usage() {
  cat <<'EOF'
Usage: scripts/bootstrap.sh [OPTIONS]

Install the skill-registry CLI, create the managed skills root, scan installed
skills into pending candidates, install the read hook, and link released skills
into the Claude / Codex / OpenCode agent roots.

On a new machine with an already-managed skills library cloned to the skills
root, the first run publishes the imported candidates automatically. Subsequent
runs stage changes as pending unless --approve is passed.

When the skills root is a Git repository, the launcher refresh is pulled (if
clean), committed, and pushed to its upstream branch. Set
SKILL_REGISTRY_SKILLS_REPO to clone the library automatically when the root is
missing or empty.

Options:
  --skills-root DIR   Managed skills root (default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills)
  --no-repo-sync      Do not pull/commit/push the skill library Git repository
  --no-sync-timer     Do not install the systemd user timer for periodic ledger sync
  --sync-interval-seconds N
                      Interval for the periodic shared-ledger upload sync timer
                      (default: $SKILL_REGISTRY_SYNC_INTERVAL_SECONDS or 43200 = 12h)
  --no-automation-service  Do not install the event-driven automation service
  --approve           Auto-approve candidates staged by this run even when the
                      registry already has records
  --no-approve        Never auto-approve; leave staged candidates pending
                      (alias: --stage-only)
  --reviewer NAME     Reviewer recorded for auto-approval
                      (default: $SKILL_REGISTRY_REVIEWER or $USER)
  --no-install        Do not install/update the global CLI; use an existing one
                      or `uv run skill-registry`
  -h, --help          Show this help

Runtime state (registry, Git repo, dashboard) is created in the repository root
under .skill-registry/.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skills-root)
      [[ $# -ge 2 ]] || { echo "error: --skills-root requires a directory" >&2; exit 2; }
      skills_root="$2"
      shift 2
      ;;
    --skills-root=*)
      skills_root="${1#*=}"
      shift
      ;;
    --approve)
      approve_mode=always
      shift
      ;;
    --no-approve|--stage-only)
      approve_mode=never
      shift
      ;;
    --reviewer)
      [[ $# -ge 2 ]] || { echo "error: --reviewer requires a name" >&2; exit 2; }
      reviewer="$2"
      shift 2
      ;;
    --reviewer=*)
      reviewer="${1#*=}"
      shift
      ;;
    --no-install)
      install_cli=0
      shift
      ;;
    --no-repo-sync)
      sync_library_repo=0
      shift
      ;;
    --no-sync-timer)
      install_sync_timer=0
      shift
      ;;
    --sync-interval-seconds)
      [[ $# -ge 2 ]] || {
        echo "error: --sync-interval-seconds requires a value" >&2
        exit 2
      }
      sync_interval_seconds="$2"
      shift 2
      ;;
    --sync-interval-seconds=*)
      sync_interval_seconds="${1#*=}"
      shift
      ;;
    --no-automation-service)
      install_automation_service=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

# A library pull triggered during this run fires the managed post-merge hook,
# which would recursively launch bootstrap.sh. The outer run already performs
# every refresh step, so skip the nested invocation.
if [[ "${SKILL_REGISTRY_BOOTSTRAP_ACTIVE:-}" == "1" ]]; then
  exit 0
fi
export SKILL_REGISTRY_BOOTSTRAP_ACTIVE=1

if [[ -z "$reviewer" ]]; then
  echo "error: --reviewer must not be empty" >&2
  exit 2
fi

if [[ ! "$sync_interval_seconds" =~ ^[0-9]+$ ]] \
  || (( 10#$sync_interval_seconds < 60 )); then
  echo "error: --sync-interval-seconds must be an integer >= 60" >&2
  exit 2
fi

resolve_skills_root() {
  local path="$1"
  if [[ -z "$path" ]]; then
    echo "error: --skills-root must not be empty" >&2
    return 2
  fi
  case "$path" in
    "~") path="$HOME" ;;
    "~/"*) path="$HOME/${path#\~/}" ;;
    "~"*)
      echo "error: --skills-root does not support ~user expansion: $path" >&2
      return 2
      ;;
  esac
  if [[ "$path" != /* ]]; then
    path="$PWD/$path"
  fi
  printf '%s\n' "$path"
}

if ! skills_root="$(resolve_skills_root "$skills_root")"; then
  exit 2
fi

if [[ "$install_sync_timer" -eq 0 ]]; then
  export SKILL_REGISTRY_SYNC_TIMER=0
fi

if ! command -v git >/dev/null 2>&1; then
  echo "error: git is required; install git and rerun scripts/bootstrap.sh" >&2
  exit 1
fi

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    return 0
  fi
  local dir
  for dir in "${XDG_BIN_HOME:-$HOME/.local/bin}" "$HOME/.local/bin" "$HOME/.cargo/bin"; do
    if [[ -x "$dir/uv" ]]; then
      export PATH="$dir:$PATH"
      return 0
    fi
  done
  return 1
}

if [[ "$install_cli" -eq 1 ]]; then
  if ! find_uv; then
    if ! command -v curl >/dev/null 2>&1; then
      echo "error: uv is not installed and curl is unavailable; install uv first" >&2
      exit 1
    fi
    echo "uv not found; installing via https://astral.sh/uv/install.sh" >&2
    curl -LsSf https://astral.sh/uv/install.sh | sh >&2
    if ! find_uv; then
      echo "error: uv installation did not add uv to PATH" >&2
      exit 1
    fi
  fi

  uv tool install --force --editable "$REPO_ROOT"
  tool_bin="$(uv tool dir --bin)"
  case ":$PATH:" in
    *":$tool_bin:"*) ;;
    *)
      echo "note: add $tool_bin to your PATH to use 'skill-registry' in new shells" >&2
      echo "      export PATH=\"$tool_bin:\$PATH\"" >&2
      ;;
  esac
  export PATH="$tool_bin:$PATH"
else
  find_uv || true
fi

if command -v skill-registry >/dev/null 2>&1; then
  cli=(skill-registry)
elif command -v uv >/dev/null 2>&1; then
  cli=(uv run --project "$REPO_ROOT" skill-registry)
else
  echo "error: skill-registry is not installed and uv is unavailable" >&2
  exit 1
fi

if [[ -e "$skills_root" && ! -d "$skills_root" ]]; then
  echo "error: $skills_root exists and is not a directory" >&2
  exit 1
fi

if [[ -n "$skills_repo" && ! -e "$skills_root/.git" ]]; then
  if [[ -d "$skills_root" && -n "$(ls -A "$skills_root" 2>/dev/null)" ]]; then
    echo "error: $skills_root is not empty and is not a Git repository" >&2
    exit 1
  fi
  mkdir -p "$(dirname -- "$skills_root")"
  git clone "$skills_repo" "$skills_root"
fi
mkdir -p "$skills_root"
cd "$REPO_ROOT"

if [[ "$sync_library_repo" -eq 1 ]]; then
  "${cli[@]}" library install-bootstrap --skills-root "$skills_root" --sync-repo --json
else
  "${cli[@]}" library install-bootstrap --skills-root "$skills_root" --json
fi

registry_empty=0
if [[ ! -f .skill-registry/registry.db ]]; then
  registry_empty=1
else
  registry_list="$("${cli[@]}" list --all --json)"
  if [[ "$registry_list" == "[]" ]]; then
    registry_empty=1
  fi
fi

sync_status=0
sync_output="$("${cli[@]}" sync --apply --json --skills-root "$skills_root")" || sync_status=$?
if [[ "$sync_status" -ne 0 ]]; then
  printf '%s\n' "$sync_output" >&2
  echo "error: sync --apply failed" >&2
  exit "$sync_status"
fi
printf '%s\n' "$sync_output"

should_approve=0
case "$approve_mode" in
  always) should_approve=1 ;;
  never) should_approve=0 ;;
  auto) should_approve="$registry_empty" ;;
esac

if [[ "$should_approve" -eq 1 ]]; then
  python_bin=""
  if command -v python3 >/dev/null 2>&1; then
    python_bin="python3"
  elif command -v uv >/dev/null 2>&1; then
    python_bin="$(uv python find --no-project 2>/dev/null || true)"
  fi
  if [[ -z "$python_bin" ]]; then
    echo "error: --approve requires python3 or uv to parse staged candidates" >&2
    exit 1
  fi

  staged="$(
    printf '%s\n' "$sync_output" | "$python_bin" -c '
import json
import sys

for item in json.load(sys.stdin).get("imported", []):
    if item.get("status") == "pending":
        print(item["skill"] + "\t" + item["version"])
'
  )" || { echo "error: could not parse sync output" >&2; exit 1; }

  while IFS=$'\t' read -r name version; do
    [[ -n "$name" ]] || continue
    "${cli[@]}" approve "$name" "$version" \
      --reviewer "$reviewer" --reason "initial import from installed skills"
  done <<< "$staged"
fi

status=0
"${cli[@]}" events install-hook --json \
  --sync-interval-seconds "$sync_interval_seconds" || status=1
if [[ "$install_automation_service" -eq 1 ]]; then
  "${cli[@]}" automation install-service \
    --skills-root "$skills_root" \
    --reviewer "$reviewer" \
    --json || status=1
fi
"${cli[@]}" agents sync --json --skills-root "$skills_root" || status=1
"${cli[@]}" discover --json --skills-root "$skills_root" || status=1
"${cli[@]}" audit --json --skills-root "$skills_root" || status=1
exit "$status"
