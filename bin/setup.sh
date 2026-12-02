#!/usr/bin/env bash
#
# setup.sh — Install drupal-agentic-workflow into a target Drupal project.
#
# Usage: bin/setup.sh [TARGET_DIR] [OPTIONS]
#   TARGET_DIR    Path to a Drupal project root (default: current directory)
#   --force       Skip Drupal project detection; overwrite customized files
#   --dry-run     Show what would be done without making changes
#   --skip-tools  Skip code quality tools detection/installation
#   --yes, -y     Accept every offer without asking (scripts, CI)
#   --help        Show this help message
#
# Phases:
#   0. Validate target is a Drupal project (composer.json with drupal/core,
#      or a module with "type": "drupal-module")
#   1. Check and install code quality tools (phpcs, phpstan); write a
#      phpstan.neon that actually loads phpstan-drupal
#   2. Copy .claude/ (bash guard, Drupal QA gate, settings, site-api tool);
#      offer the drupal.org CI toolchain to contrib projects
#   3. Write a short AGENTS.md template and a CLAUDE.md that imports it
#      (only when missing — never touches existing instruction files)
#   4. Add generated files to .gitignore
#   5. Print summary and next steps
#
# The workflow installs checks that run (hooks) and a tool that reads the live
# site on demand. It deliberately does not generate descriptive context files:
# they go stale as soon as the code changes, and agents trust them anyway.
#
# Idempotency rules:
#   - File exists and matches source → "up to date"
#   - File exists and differs → "SKIPPED (customized)" — never overwrite user changes
#   - File missing → copy and log "installed"

set -euo pipefail

# ---------------------------------------------------------------------------
# Resolve TEMPLATE_DIR: the root of the drupal-agentic-workflow repository.
# This script lives at bin/setup.sh, so the template root is one level up.
# Follow symlinks so the script still resolves its package root when invoked
# through Composer's vendor/bin (e.g. vendor/bin/daw → bin/setup.sh). Portable:
# avoids `readlink -f`, which is absent on macOS.
# ---------------------------------------------------------------------------
_daw_src="${BASH_SOURCE[0]}"
while [[ -h "$_daw_src" ]]; do
  _daw_dir="$(cd -P "$(dirname "$_daw_src")" >/dev/null 2>&1 && pwd)"
  _daw_src="$(readlink "$_daw_src")"
  [[ "$_daw_src" != /* ]] && _daw_src="$_daw_dir/$_daw_src"
done
TEMPLATE_DIR="$(cd -P "$(dirname "$_daw_src")/.." >/dev/null 2>&1 && pwd)"
unset _daw_src _daw_dir

# ---------------------------------------------------------------------------
# Color helpers — degrade gracefully when output is not a terminal.
# ---------------------------------------------------------------------------
if [[ -t 1 ]] && command -v tput &>/dev/null && [[ "$(tput colors 2>/dev/null || echo 0)" -ge 8 ]]; then
  GREEN=$(tput setaf 2)
  YELLOW=$(tput setaf 3)
  GRAY=$(tput setaf 8)
  BOLD=$(tput bold)
  RESET=$(tput sgr0)
else
  GREEN=""
  YELLOW=""
  GRAY=""
  BOLD=""
  RESET=""
fi

# ---------------------------------------------------------------------------
# Counters
# ---------------------------------------------------------------------------
INSTALLED=0
UP_TO_DATE=0
SKIPPED=0

# ---------------------------------------------------------------------------
# Flags / defaults
# ---------------------------------------------------------------------------
TARGET_DIR=""
FORCE=false
ASSUME_YES=false
DRY_RUN=false
SKIP_TOOLS=false

# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------
usage() {
  cat <<'HELP'
Usage: bin/setup.sh [TARGET_DIR] [OPTIONS]

Install drupal-agentic-workflow into a target Drupal project.

Arguments:
  TARGET_DIR    Path to a Drupal project root (default: current directory)

Options:
  --force       Skip Drupal project detection; overwrite customized files
  --dry-run     Show what would be done without making changes
  --skip-tools  Skip code quality tools detection/installation
  --yes, -y     Accept every offer without asking (scripts, CI)
  --help        Show this help message

Phases:
  0. Validate target is a Drupal project (drupal/core or a drupal-module)
  1. Check and install code quality tools; write a working phpstan.neon
  2. Copy .claude/ (bash guard, Drupal QA gate, settings, site-api tool)
  3. Write AGENTS.md template + CLAUDE.md import (only when missing)
  4. Add generated files to .gitignore
  5. Print summary and next steps
HELP
}

# ---------------------------------------------------------------------------
# Parse arguments
# ---------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    --force)
      FORCE=true
      shift
      ;;
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --skip-tools)
      SKIP_TOOLS=true
      shift
      ;;
    --yes|-y)
      ASSUME_YES=true
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    -*)
      echo "Error: Unknown option '$1'" >&2
      usage >&2
      exit 1
      ;;
    *)
      if [[ -z "$TARGET_DIR" ]]; then
        TARGET_DIR="$1"
      else
        echo "Error: Unexpected argument '$1'" >&2
        usage >&2
        exit 1
      fi
      shift
      ;;
  esac
done

# Default TARGET_DIR to the current working directory.
if [[ -z "$TARGET_DIR" ]]; then
  TARGET_DIR="$(pwd)"
fi

# Normalise to an absolute path.
TARGET_DIR="$(cd "$TARGET_DIR" 2>/dev/null && pwd)" || {
  echo "Error: Target directory does not exist: $TARGET_DIR" >&2
  exit 1
}

# ---------------------------------------------------------------------------
# Helper: log with prefix
# ---------------------------------------------------------------------------
log_installed() {
  echo "  ${GREEN}✚ installed:${RESET} $1"
}

log_up_to_date() {
  echo "  ${GRAY}✓ up to date:${RESET} $1"
}

log_skipped() {
  echo "  ${YELLOW}⊘ SKIPPED (customized):${RESET} $1"
}

warn() {
  echo "  ${YELLOW}⚠${RESET} $*" >&2
}

# Reads the answer to a prompt into REPLY: "y" with --yes, else from the
# terminal ("n" when there is none, so a script never installs by accident).
read_reply() {
  if [[ "$ASSUME_YES" == true ]]; then
    REPLY="y"
    echo "y"
  else
    read -r REPLY < /dev/tty 2>/dev/null || REPLY="n"
  fi
}

# ---------------------------------------------------------------------------
# Helper: install_file SOURCE DEST [executable]
#
# Implements the idempotency rules described at the top of this file.
# ---------------------------------------------------------------------------
install_file() {
  local src="$1"
  local dest="$2"
  local executable="${3:-}"
  local relative_dest="${dest#"$TARGET_DIR"/}"

  if [[ -f "$dest" ]] && diff -q "$src" "$dest" &>/dev/null; then
    log_up_to_date "$relative_dest"
    UP_TO_DATE=$((UP_TO_DATE + 1))
    return
  fi

  if [[ -f "$dest" && "$FORCE" != true ]]; then
    log_skipped "$relative_dest"
    SKIPPED=$((SKIPPED + 1))
    return
  fi

  local note=""
  [[ -f "$dest" ]] && note=" (forced)"
  if [[ "$DRY_RUN" == true ]]; then
    log_installed "$relative_dest$note (dry-run)"
  else
    mkdir -p "$(dirname "$dest")"
    cp "$src" "$dest"
    [[ "$executable" == executable ]] && chmod +x "$dest"
    log_installed "$relative_dest$note"
  fi
  INSTALLED=$((INSTALLED + 1))
}

# ---------------------------------------------------------------------------
# Helper: merge_settings SOURCE DEST
#
# A project's settings.json often holds other hooks or permissions already,
# so it is merged instead of skipped: each hook command of SOURCE that DEST
# lacks is added under the same event. The project's own entries are never
# changed, not even with --force: overwriting would drop its own hooks. The
# exceptions are hooks the workflow itself used to register: the former bash
# lint and PHPStan hooks, which the Drupal QA gate replaces, and the gate's
# skill prompts (pre-edit, skill-used), which are left to a user-level hook.
# ---------------------------------------------------------------------------
LEGACY_HOOKS=(post-generation-lint.sh post-session-phpstan.sh)

merge_settings() {
  local src="$1" dest="$2" merged
  local relative_dest="${dest#"$TARGET_DIR"/}"

  if [[ ! -f "$dest" ]] || ! command -v jq &>/dev/null; then
    install_file "$src" "$dest"
    return
  fi

  if ! merged=$(jq -s '
      def legacy: test("post-generation-lint\\.sh|post-session-phpstan\\.sh|drupal-qa/drupal_qa\\.py (pre-edit|skill-used)$");
      (.[0] | if .hooks then .hooks |= (
          with_entries(.value |= (
            map(.hooks |= map(select((.command // "") | legacy | not)))
            | map(select((.hooks | length) > 0))))
          | with_entries(select((.value | length) > 0)))
        else . end) as $dest
      | .[1] as $src
      | [$dest | .. | objects | select(has("command")) | .command] as $have
      | reduce ($src.hooks // {} | to_entries[]) as $event ($dest;
          reduce $event.value[] as $group (.;
            [$group.hooks[] | select(.command as $c | any($have[]; . == $c) | not)] as $new
            | if ($new | length) == 0 then .
              else .hooks[$event.key] = ((.hooks[$event.key] // []) + [$group + {hooks: $new}])
              end))
    ' "$dest" "$src" 2>/dev/null); then
    warn "$relative_dest is not valid JSON — left untouched; add the hooks from $src by hand."
    SKIPPED=$((SKIPPED + 1))
    return
  fi

  if [[ "$(jq -S . "$dest")" == "$(jq -S . <<< "$merged")" ]]; then
    log_up_to_date "$relative_dest"
    UP_TO_DATE=$((UP_TO_DATE + 1))
  elif [[ "$DRY_RUN" == true ]]; then
    log_installed "$relative_dest (hooks merged, dry-run)"
    INSTALLED=$((INSTALLED + 1))
  else
    printf '%s\n' "$merged" > "$dest"
    log_installed "$relative_dest (hooks merged)"
    INSTALLED=$((INSTALLED + 1))
  fi
}

# ---------------------------------------------------------------------------
# Helper: composer_has PACKAGE — true when composer.json requires PACKAGE in
# require or require-dev.
# ---------------------------------------------------------------------------
composer_has() {
  jq -e --arg p "$1" '(.require[$p] // .["require-dev"][$p]) != null' \
    "$TARGET_DIR/composer.json" >/dev/null 2>&1
}

# ---------------------------------------------------------------------------
# Helper: allow_composer_plugin PLUGIN — Composer 2.2+ refuses to run a plugin
# that is not allow-listed, which makes every later `composer require` fail.
# ---------------------------------------------------------------------------
allow_composer_plugin() {
  local plugin="$1"
  if jq -e --arg p "$plugin" \
      '(.config["allow-plugins"] == true) or (.config["allow-plugins"][$p] == true)' \
      "$TARGET_DIR/composer.json" >/dev/null 2>&1; then
    return
  fi
  if [[ "$DRY_RUN" == true ]]; then
    echo "  ${GRAY}(dry-run) Would allow Composer plugin: $plugin${RESET}"
    return
  fi
  echo "  ${YELLOW}⚠ Composer plugin not allow-listed: $plugin${RESET}"
  echo -n "  Allow it? [Y/n] "
  read_reply
  if [[ "$REPLY" =~ ^[Yy]?$ ]]; then
    if "${COMPOSER_RUN[@]}" config --no-plugins "allow-plugins.$plugin" true 2>&1 | sed 's/^/    /'; then
      echo "  ${GREEN}✓ allowed $plugin${RESET}"
    else
      warn "Failed — set manually: $COMPOSER_HINT config allow-plugins.$plugin true"
    fi
  else
    echo "  ${GRAY}Skipped — composer installs that need it will fail.${RESET}"
  fi
}

# ---------------------------------------------------------------------------
# Helper: offer_require LABEL DEFAULT PACKAGE... — prompt, then
# `composer require --dev`. DEFAULT is Y or N.
# ---------------------------------------------------------------------------
offer_require() {
  local label="$1" default="$2"
  shift 2
  echo ""
  echo "  Missing $label packages: $*"
  if [[ "$DRY_RUN" == true ]]; then
    echo "  ${GRAY}(dry-run) Would offer: $COMPOSER_HINT require --dev $*${RESET}"
    return
  fi
  local prompt="[Y/n]" pattern='^[Yy]?$'
  if [[ "$default" == N ]]; then
    prompt="[y/N]"
    pattern='^[Yy]$'
  fi
  echo -n "  Install via $COMPOSER_HINT require --dev? $prompt "
  read_reply
  if [[ "$REPLY" =~ $pattern ]]; then
    if "${COMPOSER_RUN[@]}" require --dev "$@" 2>&1 | sed 's/^/    /'; then
      echo "  ${GREEN}✓ installed${RESET}"
    else
      warn "Installation failed — install manually: $COMPOSER_HINT require --dev $*"
    fi
  else
    echo "  ${GRAY}Skipped. Install manually: $COMPOSER_HINT require --dev $*${RESET}"
  fi
}

# ═══════════════════════════════════════════════════════════════════════════
# Phase 0 — Validate target is a Drupal project
# ═══════════════════════════════════════════════════════════════════════════
echo ""
echo "${BOLD}Phase 0: Validating Drupal project${RESET}"
echo "  Target: $TARGET_DIR"

if [[ "$FORCE" == true ]]; then
  echo "  ${YELLOW}--force: skipping Drupal project detection${RESET}"
elif [[ ! -f "$TARGET_DIR/composer.json" ]]; then
  echo "  ${YELLOW}Error: No composer.json found in $TARGET_DIR${RESET}" >&2
  echo "  This does not appear to be a Drupal project." >&2
  echo "  Use --force to skip this check." >&2
  exit 1
elif grep -Eq '"type"[[:space:]]*:[[:space:]]*"drupal-module"' "$TARGET_DIR/composer.json"; then
  # A contrib module's own composer.json does not require drupal/core; the
  # core constraint lives in core_version_requirement in its .info.yml.
  echo "  ${GREEN}✓ Drupal module detected (\"type\": \"drupal-module\")${RESET}"
elif ! grep -q '"drupal/core' "$TARGET_DIR/composer.json"; then
  echo "  ${YELLOW}Error: composer.json does not reference drupal/core${RESET}" >&2
  echo "  This does not appear to be a Drupal project." >&2
  echo "  Use --force to skip this check." >&2
  exit 1
else
  echo "  ${GREEN}✓ Drupal project detected${RESET}"
fi

if ! command -v jq &>/dev/null; then
  warn "jq not found — the hooks need it. Install: brew install jq (macOS) or apt-get install jq"
fi
if ! command -v python3 &>/dev/null; then
  warn "python3 not found — the Drupal QA gate needs it (3.8 or later). Install: brew install python (macOS) or apt-get install python3"
fi

# Web root from the scaffold config (drupal/recommended-project uses web/).
WEB_ROOT="web"
if [[ -f "$TARGET_DIR/composer.json" ]] && command -v jq &>/dev/null; then
  WEB_ROOT=$(jq -r '.extra["drupal-scaffold"].locations["web-root"] // "web/"' \
    "$TARGET_DIR/composer.json" 2>/dev/null || echo "web/")
  WEB_ROOT="${WEB_ROOT%/}"
  WEB_ROOT="${WEB_ROOT#./}"
fi

# ═══════════════════════════════════════════════════════════════════════════
# Phase 1 — Code Quality Tools
# ═══════════════════════════════════════════════════════════════════════════
echo ""
echo "${BOLD}Phase 1: Code Quality Tools${RESET}"

if [[ "$SKIP_TOOLS" == true ]]; then
  echo "  ${YELLOW}--skip-tools: skipping code quality tools check${RESET}"
elif [[ ! -f "$TARGET_DIR/composer.json" ]]; then
  warn "No composer.json — skipping tool checks"
else
  # Prefer DDEV, else fall back to host binaries so non-DDEV projects work.
  if command -v ddev &>/dev/null && [[ -f "$TARGET_DIR/.ddev/config.yaml" ]]; then
    COMPOSER_RUN=(ddev composer)
  else
    COMPOSER_RUN=(composer "--working-dir=$TARGET_DIR")
  fi
  COMPOSER_HINT="${COMPOSER_RUN[*]}"

  # drupal/coder pulls in the phpcs installer plugin; phpstan's extension
  # installer is a plugin too. Both must be allow-listed before any require.
  allow_composer_plugin "dealerdirect/phpcodesniffer-composer-installer"
  # Only when the project uses it already (setup does not need it).
  composer_has "phpstan/extension-installer" && allow_composer_plugin "phpstan/extension-installer"

  MISSING_REQUIRED=()
  MISSING_RECOMMENDED=()
  if composer_has "drupal/coder"; then
    echo "  ${GREEN}✓ drupal/coder${RESET}"
  else
    MISSING_REQUIRED+=("drupal/coder")
    echo "  ${YELLOW}✗ drupal/coder${RESET} — required for phpcs Drupal/DrupalPractice standards"
  fi
  # phpstan.neon includes phpstan-drupal and the deprecation rules itself, so
  # phpstan/extension-installer is not needed (with it, setup leaves the
  # includes out; with both, the extension would load twice).
  for pkg in phpstan/phpstan mglaman/phpstan-drupal phpstan/phpstan-deprecation-rules; do
    if composer_has "$pkg"; then
      echo "  ${GREEN}✓ $pkg${RESET}"
    else
      MISSING_RECOMMENDED+=("$pkg")
      echo "  ${GRAY}○ $pkg${RESET} (for the PHPStan hook)"
    fi
  done

  if [[ ${#MISSING_REQUIRED[@]} -gt 0 ]]; then
    offer_require "required" Y "${MISSING_REQUIRED[@]}"
  fi
  if [[ ${#MISSING_RECOMMENDED[@]} -gt 0 ]]; then
    # Default yes: without them the PHPStan hook has nothing to run.
    offer_require "PHPStan" Y "${MISSING_RECOMMENDED[@]}"
  fi

  # --- Drupal core's JS dev tools -------------------------------------------
  # ESLint, Stylelint, Prettier and cspell as drupal.org's GitLab CI runs
  # them: core's own, from `yarn install` in core (Yarn 4 through corepack).
  # They land in core/node_modules, which Composer replaces when core is
  # updated: run `daw install` again after a core update.
  CORE_PKG="$TARGET_DIR/$WEB_ROOT/core/package.json"
  CORE_REL="$WEB_ROOT/core"
  CORE_REL="${CORE_REL#./}"
  echo ""
  if [[ ! -f "$CORE_PKG" ]]; then
    echo "  ${GRAY}○ Drupal core's JS tools: no $CORE_REL/package.json (core not installed yet?)${RESET}"
  elif [[ -x "$TARGET_DIR/$CORE_REL/node_modules/.bin/eslint" ]] \
      || { [[ "${COMPOSER_RUN[0]}" == ddev ]] \
           && (cd "$TARGET_DIR" && ddev exec test -x "$CORE_REL/node_modules/.bin/eslint") >/dev/null 2>&1; }; then
    echo "  ${GREEN}✓ Drupal core's JS tools${RESET} (ESLint, Stylelint, Prettier, cspell)"
  elif [[ "$DRY_RUN" == true ]]; then
    echo "  ${GRAY}(dry-run) Would offer to install Drupal core's JS tools (yarn install in $CORE_REL)${RESET}"
  else
    YARN_CMD="cd $CORE_REL && COREPACK_ENABLE_DOWNLOAD_PROMPT=0 corepack yarn install --immutable"
    echo "  ${YELLOW}✗ Drupal core's JS tools${RESET} — ESLint, Stylelint, Prettier and cspell for the hooks"
    echo -n "  Install them (yarn install in $CORE_REL)? [Y/n] "
    read_reply
    if [[ "$REPLY" =~ ^[Yy]?$ ]]; then
      if [[ "${COMPOSER_RUN[0]}" == ddev ]]; then
        JS_INSTALL=(ddev exec "$YARN_CMD")
      elif command -v corepack &>/dev/null; then
        JS_INSTALL=(bash -c "cd \"$TARGET_DIR\" && $YARN_CMD")
      else
        JS_INSTALL=()
        warn "corepack not found (it ships with Node.js 16.9–24). Install Node, then: $YARN_CMD"
      fi
      if [[ ${#JS_INSTALL[@]} -gt 0 ]]; then
        if (cd "$TARGET_DIR" && "${JS_INSTALL[@]}") 2>&1 | tail -n 3 | sed 's/^/    /'; then
          echo "  ${GREEN}✓ Drupal core's JS tools installed${RESET}"
        else
          warn "Installation failed — run manually: $YARN_CMD"
        fi
      fi
    else
      echo "  ${GRAY}Skipped. The hooks then lint JS and CSS only where the project has its own tools.${RESET}"
    fi
  fi
fi

# --- phpstan.neon -----------------------------------------------------------
# Without phpstan/extension-installer nothing loads phpstan-drupal, so the
# extension files are listed under includes: explicitly.
PHPSTAN_NEON="$TARGET_DIR/phpstan.neon"
if [[ -f "$PHPSTAN_NEON" || -f "$TARGET_DIR/phpstan.neon.dist" ]]; then
  echo ""
  echo "  ${GREEN}✓ phpstan config exists${RESET}"
  EXISTING_NEON="$PHPSTAN_NEON"
  [[ -f "$EXISTING_NEON" ]] || EXISTING_NEON="$TARGET_DIR/phpstan.neon.dist"
  if grep -qE '^[[:space:]]+drupal:' "$EXISTING_NEON" \
      && ! grep -q 'phpstan-drupal' "$EXISTING_NEON" \
      && ! composer_has "phpstan/extension-installer"; then
    warn "${EXISTING_NEON##*/} sets drupal: parameters but nothing loads phpstan-drupal."
    echo "    PHPStan fails with \"Unexpected item 'parameters › drupal'\" until it does."
    NEON_FIX=("vendor/mglaman/phpstan-drupal/extension.neon" "vendor/mglaman/phpstan-drupal/rules.neon")
    composer_has "phpstan/phpstan-deprecation-rules" && NEON_FIX+=("vendor/phpstan/phpstan-deprecation-rules/rules.neon")
    REPLY="n"
    if [[ "$DRY_RUN" == true ]]; then
      echo "    ${GRAY}(dry-run) Would offer to add includes: ${NEON_FIX[*]}${RESET}"
    elif [[ "$SKIP_TOOLS" != true ]] && ! grep -q '^includes:' "$EXISTING_NEON"; then
      echo -n "    Add the includes to ${EXISTING_NEON##*/}? [Y/n] "
      read_reply
    fi
    if [[ "$REPLY" =~ ^[Yy]?$ && "$DRY_RUN" != true ]]; then
      { echo "includes:"; printf '  - %s\n' "${NEON_FIX[@]}"; echo ""; cat "$EXISTING_NEON"; } > "$EXISTING_NEON.tmp"
      mv "$EXISTING_NEON.tmp" "$EXISTING_NEON"
      echo "    ${GREEN}✓ includes added${RESET}"
    elif [[ "$DRY_RUN" != true ]]; then
      echo "    Fix: add to ${EXISTING_NEON##*/}:"
      echo "      includes:"
      printf '        - %s\n' "${NEON_FIX[@]}"
      echo "    or: composer require --dev phpstan/extension-installer"
    fi
  fi
else
  NEON_INCLUDES=()
  if ! composer_has "phpstan/extension-installer"; then
    if composer_has "mglaman/phpstan-drupal"; then
      NEON_INCLUDES+=("vendor/mglaman/phpstan-drupal/extension.neon" "vendor/mglaman/phpstan-drupal/rules.neon")
    fi
    if composer_has "phpstan/phpstan-deprecation-rules"; then
      NEON_INCLUDES+=("vendor/phpstan/phpstan-deprecation-rules/rules.neon")
    fi
  fi
  if [[ "$DRY_RUN" == true ]]; then
    log_installed "phpstan.neon (dry-run)"
  else
    {
      if [[ ${#NEON_INCLUDES[@]} -gt 0 ]]; then
        echo "includes:"
        for inc in "${NEON_INCLUDES[@]}"; do
          echo "  - $inc"
        done
      fi
      echo "parameters:"
      echo "  level: 2"
      echo "  paths:"
      echo "    - $WEB_ROOT/modules/custom"
    } > "$PHPSTAN_NEON"
    log_installed "phpstan.neon"
  fi
  INSTALLED=$((INSTALLED + 1))
fi

# ═══════════════════════════════════════════════════════════════════════════
# Phase 2 — Copy .claude/ (hooks + lib, settings, site-api tool)
# ═══════════════════════════════════════════════════════════════════════════
echo ""
echo "${BOLD}Phase 2: Installing .claude/ directory${RESET}"

merge_settings "$TEMPLATE_DIR/.claude/settings.json" "$TARGET_DIR/.claude/settings.json"

install_file "$TEMPLATE_DIR/.claude/hooks/pre-bash-guard.sh" "$TARGET_DIR/.claude/hooks/pre-bash-guard.sh" executable
QA_SRC="$TEMPLATE_DIR/.claude/hooks/drupal-qa"
QA_DEST="$TARGET_DIR/.claude/hooks/drupal-qa"
for f in drupal_qa.py ci/cspell.json ci/phpcs.xml.dist toolchain/composer.json toolchain/composer.lock; do
  install_file "$QA_SRC/$f" "$QA_DEST/$f"
done
install_file "$TEMPLATE_DIR/.claude/hooks/README.md" "$TARGET_DIR/.claude/hooks/README.md"

# The former bash hooks are no longer registered (merge_settings removed
# them). Their files may hold local changes, so they are reported, not deleted.
for old in "${LEGACY_HOOKS[@]}" lib/php-tools.sh; do
  if [[ -f "$TARGET_DIR/.claude/hooks/$old" ]]; then
    warn ".claude/hooks/$old is no longer used (the Drupal QA gate replaces it). Delete it when you are sure."
  fi
done

# git's own pre-commit hook runs the same gate for commits made outside
# Claude Code (by hand, other agents). It never replaces a hook it did not
# write; the gate prints the lines to add instead.
if git -C "$TARGET_DIR" rev-parse --git-dir &>/dev/null && command -v python3 &>/dev/null; then
  if [[ "$DRY_RUN" == true ]]; then
    echo "  ${GRAY}(dry-run) Would install git's pre-commit hook${RESET}"
  elif out=$(python3 -I "$QA_DEST/drupal_qa.py" install-git-hook "$TARGET_DIR" 2>&1); then
    log_installed "git pre-commit hook (Drupal QA gate)"
    INSTALLED=$((INSTALLED + 1))
  else
    warn "git pre-commit hook not installed: $out"
  fi
fi

# drupal.org CI toolchain: phpcs and PHPStan at the versions drupal.org's
# GitLab CI installs, only used for projects that include its CI templates.
if [[ -f "$TARGET_DIR/.gitlab-ci.yml" ]] && grep -q 'include.drupalci.main.yml' "$TARGET_DIR/.gitlab-ci.yml"; then
  echo ""
  if [[ -x "$QA_DEST/toolchain/vendor/bin/phpcs" ]]; then
    echo "  ${GREEN}✓ drupal.org CI toolchain${RESET}"
  elif [[ "$DRY_RUN" == true ]]; then
    echo "  ${GRAY}(dry-run) Would offer to install the drupal.org CI toolchain${RESET}"
  elif [[ "$SKIP_TOOLS" == true ]]; then
    echo "  ${GRAY}○ drupal.org CI toolchain not installed. Run: composer install --working-dir=.claude/hooks/drupal-qa/toolchain${RESET}"
  elif ! command -v composer &>/dev/null; then
    warn "composer not found on the host — install the CI toolchain with: composer install --working-dir=.claude/hooks/drupal-qa/toolchain"
  else
    echo "  ${YELLOW}✗ drupal.org CI toolchain${RESET} — phpcs and PHPStan at the versions drupal.org CI runs"
    echo -n "  Install it (composer install in .claude/hooks/drupal-qa/toolchain)? [Y/n] "
    read_reply
    if [[ "$REPLY" =~ ^[Yy]?$ ]]; then
      if composer install --working-dir="$QA_DEST/toolchain" --no-interaction --no-progress 2>&1 | tail -n 3 | sed 's/^/    /'; then
        echo "  ${GREEN}✓ drupal.org CI toolchain installed${RESET}"
      else
        warn "Installation failed — run: composer install --working-dir=.claude/hooks/drupal-qa/toolchain"
      fi
    else
      echo "  ${GRAY}Skipped. phpcs is then reported as not run for this project.${RESET}"
    fi
  fi
fi


# Core's Prettier config at the docroot, as a link so it follows core updates.
# Prettier, and the Prettier rules inside core's ESLint and Stylelint configs,
# look for it from the edited file upward; without it they find whatever sits
# at the project root and disagree with drupal.org's CI.
DOCROOT_DIR="$TARGET_DIR/$WEB_ROOT"
DOCROOT_DIR="${DOCROOT_DIR%/.}"
if [[ -f "$DOCROOT_DIR/core/.prettierrc.json" ]]; then
  if [[ -L "$DOCROOT_DIR/.prettierrc.json" && "$(readlink "$DOCROOT_DIR/.prettierrc.json")" == "core/.prettierrc.json" ]]; then
    log_up_to_date "${WEB_ROOT}/.prettierrc.json → core/.prettierrc.json"
    UP_TO_DATE=$((UP_TO_DATE + 1))
  elif compgen -G "$DOCROOT_DIR/.prettierrc*" >/dev/null || compgen -G "$DOCROOT_DIR/prettier.config.*" >/dev/null; then
    log_up_to_date "${WEB_ROOT}/.prettierrc (the project's own, left as is)"
    UP_TO_DATE=$((UP_TO_DATE + 1))
  elif [[ "$DRY_RUN" == true ]]; then
    log_installed "${WEB_ROOT}/.prettierrc.json → core/.prettierrc.json (dry-run)"
    INSTALLED=$((INSTALLED + 1))
  else
    ln -s core/.prettierrc.json "$DOCROOT_DIR/.prettierrc.json"
    log_installed "${WEB_ROOT}/.prettierrc.json → core/.prettierrc.json"
    INSTALLED=$((INSTALLED + 1))
  fi
fi

# site-api reads the running site on demand. It is installed, not run: a
# snapshot taken at setup time is stale after the next module or field change.
install_file "$TEMPLATE_DIR/assets/tools/site-api.php" "$TARGET_DIR/.claude/tools/site-api.php"
install_file "$TEMPLATE_DIR/assets/tools/site-api.sh" "$TARGET_DIR/.claude/tools/site-api.sh" executable

# ═══════════════════════════════════════════════════════════════════════════
# Phase 3 — AGENTS.md + CLAUDE.md (only when missing)
# ═══════════════════════════════════════════════════════════════════════════
echo ""
echo "${BOLD}Phase 3: Instruction files${RESET}"

AGENTS_DEST="$TARGET_DIR/AGENTS.md"
if [[ -f "$AGENTS_DEST" ]]; then
  echo "  ${GRAY}✓ AGENTS.md exists — left untouched${RESET}"
  if grep -q 'drupal-agentic-workflow:start' "$AGENTS_DEST"; then
    warn "AGENTS.md still has the old managed block (drupal-agentic-workflow:start/end)."
    echo "    It is no longer updated. Trim it by hand using AGENTS-TEMPLATE.md as a guide."
  fi
else
  install_file "$TEMPLATE_DIR/AGENTS-TEMPLATE.md" "$AGENTS_DEST"
fi

CLAUDE_DEST="$TARGET_DIR/CLAUDE.md"
if [[ -f "$CLAUDE_DEST" ]]; then
  if grep -q '^@AGENTS.md' "$CLAUDE_DEST"; then
    echo "  ${GRAY}✓ CLAUDE.md imports AGENTS.md${RESET}"
  else
    warn "CLAUDE.md exists but does not import AGENTS.md — add a line: @AGENTS.md"
  fi
elif [[ "$DRY_RUN" == true ]]; then
  log_installed "CLAUDE.md (dry-run)"
  INSTALLED=$((INSTALLED + 1))
else
  printf '@AGENTS.md\n' > "$CLAUDE_DEST"
  log_installed "CLAUDE.md"
  INSTALLED=$((INSTALLED + 1))
fi

# ═══════════════════════════════════════════════════════════════════════════
# Phase 4 — .gitignore
# ═══════════════════════════════════════════════════════════════════════════
echo ""
echo "${BOLD}Phase 4: .gitignore${RESET}"

GITIGNORE="$TARGET_DIR/.gitignore"
for entry in ".claude/site-api.json" ".claude/settings.local.json" ".claude/hooks/drupal-qa/toolchain/vendor/"; do
  if [[ -f "$GITIGNORE" ]] && grep -qxF "$entry" "$GITIGNORE"; then
    echo "  ${GRAY}✓ $entry already ignored${RESET}"
  elif [[ "$DRY_RUN" == true ]]; then
    echo "  ${GRAY}(dry-run) Would add $entry${RESET}"
  else
    printf '%s\n' "$entry" >> "$GITIGNORE"
    echo "  ${GREEN}✚ ignored:${RESET} $entry"
  fi
done

# ═══════════════════════════════════════════════════════════════════════════
# Phase 5 — Summary
# ═══════════════════════════════════════════════════════════════════════════
echo ""
echo "${BOLD}Summary${RESET}"
echo "  installed: $INSTALLED   up to date: $UP_TO_DATE   skipped (customized): $SKIPPED"
if [[ "$SKIPPED" -gt 0 ]]; then
  echo "  ${GRAY}Re-run with --force to overwrite customized files.${RESET}"
fi
echo ""
echo "${BOLD}Next steps${RESET}"
echo "  1. Fill in AGENTS.md. Run every command before you write it down."
echo "  2. Check the gate fires: edit a PHP file in a session and watch for the Drupal QA output."
echo "     What it did over time: python3 .claude/hooks/drupal-qa/drupal_qa.py report"
echo "  3. When an agent needs real service/field/route names: .claude/tools/site-api.sh"
