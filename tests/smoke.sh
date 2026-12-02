#!/usr/bin/env bash
#
# Smoke test: install drupal-agentic-workflow into throwaway fixture projects
# and assert what lands on disk, that a re-run never touches the instruction
# files, and that the generated phpstan.neon loads phpstan-drupal.
#
set -euo pipefail

REPO="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DAW="$REPO/bin/daw"

PASS=0
FAIL=0
ok()   { echo "  ✓ $1"; PASS=$((PASS + 1)); }
bad()  { echo "  ✗ $1" >&2; FAIL=$((FAIL + 1)); }

# Assert a file contains / does not contain a fixed string.
has()    { grep -qF "$2" "$1" && ok "$3" || bad "$3"; }
hasnot() { grep -qF "$2" "$1" && bad "$3" || ok "$3"; }
exists() { [[ -e "$1" ]] && ok "$2" || bad "$2"; }
absent() { [[ -e "$1" ]] && bad "$2" || ok "$2"; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

new_project() {
  local dir="$1" json="$2"
  mkdir -p "$dir/web/modules/custom"
  printf '%s\n' "$json" > "$dir/composer.json"
}

echo "── install ─────────────────────────────────────"
PROJ="$TMP/mysite"
new_project "$PROJ" '{ "name": "acme/mysite", "require": { "drupal/core-recommended": "^11" } }'
# Hermetic: no tool install, so no network and no prompts.
"$DAW" install "$PROJ" --skip-tools >/dev/null

exists "$PROJ/AGENTS.md"                               "AGENTS.md created"
has    "$PROJ/AGENTS.md" "## Commands"                 "AGENTS.md is the short template"
hasnot "$PROJ/AGENTS.md" "Critical Code Rules"         "no old rules block"
[[ "$(cat "$PROJ/CLAUDE.md")" == "@AGENTS.md" ]] && ok "CLAUDE.md only imports AGENTS.md" \
                                                 || bad "CLAUDE.md only imports AGENTS.md"
n=$(wc -l < "$PROJ/AGENTS.md" | tr -d ' ')
[[ "$n" -le 150 ]] && ok "AGENTS.md template is short ($n lines)" || bad "AGENTS.md template too long ($n lines)"

[[ -x "$PROJ/.claude/hooks/pre-bash-guard.sh" ]] && ok "bash guard executable" || bad "bash guard executable"
for f in drupal_qa.py ci/cspell.json ci/phpcs.xml.dist toolchain/composer.json toolchain/composer.lock; do
  exists "$PROJ/.claude/hooks/drupal-qa/$f"             "Drupal QA gate: $f installed"
done
for h in post-generation-lint.sh post-session-phpstan.sh lib/php-tools.sh; do
  absent "$PROJ/.claude/hooks/$h"                       "former bash hook $h not installed"
done
exists "$PROJ/.claude/settings.json"                    "settings.json installed"
for mode in post-edit post-bash stop pre-git; do
  jq -e --arg m "$mode" '[.. | objects | .command? // empty | select(endswith("drupal_qa.py " + $m))] | length == 1' \
    "$PROJ/.claude/settings.json" >/dev/null && ok "settings.json registers drupal_qa.py $mode" \
                                             || bad "settings.json registers drupal_qa.py $mode"
done
for mode in pre-edit skill-used; do
  hasnot "$PROJ/.claude/settings.json" "drupal_qa.py $mode" "skill prompts ($mode) are left to the user-level hook"
done
has "$PROJ/.gitignore" ".claude/hooks/drupal-qa/toolchain/vendor/" ".gitignore ignores the CI toolchain's vendor/"
absent "$PROJ/.claude/skills"                           "no skills installed"
[[ -x "$PROJ/.claude/tools/site-api.sh" ]] && ok "site-api.sh installed" || bad "site-api.sh installed"
exists "$PROJ/.claude/tools/site-api.php"               "site-api.php installed"
absent "$PROJ/.claude/site-api.json"                    "site-api.json not generated at setup"
for f in conventions.md project-map.md stack.json glossary.md external-systems.md; do
  absent "$PROJ/.claude/$f"                             "no generated $f"
done
has "$PROJ/.gitignore" ".claude/site-api.json"          ".gitignore ignores site-api.json"

echo "── contrib module ──────────────────────────────"
MODULE="$TMP/my_module"
new_project "$MODULE" '{ "name": "drupal/my_module", "type": "drupal-module", "require": { "php": ">=8.3" } }'
"$DAW" install "$MODULE" --skip-tools >/dev/null 2>&1 && ok "module without drupal/core is accepted" \
                                                    || bad "module without drupal/core is accepted"
NOTDRUPAL="$TMP/not-drupal"
new_project "$NOTDRUPAL" '{ "name": "acme/lib", "type": "library" }'
"$DAW" install "$NOTDRUPAL" --skip-tools >/dev/null 2>&1 && bad "non-Drupal project still rejected" \
                                                       || ok "non-Drupal project still rejected"

echo "── phpstan.neon ────────────────────────────────"
has    "$PROJ/phpstan.neon" "web/modules/custom"        "scans the custom modules"
hasnot "$PROJ/phpstan.neon" "drupal:"                   "no drupal: params without phpstan-drupal"

DRUPAL="$TMP/with-phpstan-drupal"
new_project "$DRUPAL" '{ "require": { "drupal/core-recommended": "^11" }, "require-dev": { "phpstan/phpstan": "^2", "mglaman/phpstan-drupal": "^2", "phpstan/phpstan-deprecation-rules": "^2" } }'
"$DAW" install "$DRUPAL" --skip-tools >/dev/null
has "$DRUPAL/phpstan.neon" "vendor/mglaman/phpstan-drupal/extension.neon" "includes phpstan-drupal when no extension installer"
has "$DRUPAL/phpstan.neon" "phpstan-deprecation-rules/rules.neon"         "includes deprecation rules"
hasnot "$DRUPAL/phpstan.neon" "drupal_root"                              "no deprecated drupal_root"

INSTALLER="$TMP/with-installer"
new_project "$INSTALLER" '{ "require": { "drupal/core-recommended": "^11" }, "require-dev": { "mglaman/phpstan-drupal": "^2", "phpstan/extension-installer": "^1" } }'
"$DAW" install "$INSTALLER" --skip-tools >/dev/null
hasnot "$INSTALLER/phpstan.neon" "includes:"            "no includes when the extension installer loads them"
hasnot "$INSTALLER/phpstan.neon" "drupal_root"          "no deprecated drupal_root either"

BROKEN="$TMP/broken-neon"
new_project "$BROKEN" '{ "require": { "drupal/core-recommended": "^11" }, "require-dev": { "mglaman/phpstan-drupal": "^2" } }'
printf 'parameters:\n  level: 2\n  drupal:\n    drupal_root: web\n' > "$BROKEN/phpstan.neon"
out=$("$DAW" install "$BROKEN" --skip-tools 2>&1 >/dev/null || true)
grep -qF "nothing loads phpstan-drupal" <<< "$out" && ok "warns about an existing neon that cannot load phpstan-drupal" \
                                               || bad "warns about an existing neon that cannot load phpstan-drupal"

echo "── core's Prettier config at the docroot ───────"
PRETTY="$TMP/prettier"
new_project "$PRETTY" '{ "require": { "drupal/core-recommended": "^11" } }'
mkdir -p "$PRETTY/web/core"
echo '{"singleQuote": true}' > "$PRETTY/web/core/.prettierrc.json"
"$DAW" install "$PRETTY" --skip-tools >/dev/null
[[ -L "$PRETTY/web/.prettierrc.json" && "$(readlink "$PRETTY/web/.prettierrc.json")" == "core/.prettierrc.json" ]] \
  && ok "links web/.prettierrc.json to core's" || bad "links web/.prettierrc.json to core's"
OWNP="$TMP/own-prettier"
new_project "$OWNP" '{ "require": { "drupal/core-recommended": "^11" } }'
mkdir -p "$OWNP/web/core"
echo '{}' > "$OWNP/web/core/.prettierrc.json"
echo '{"semi": false}' > "$OWNP/web/.prettierrc.json"
"$DAW" install "$OWNP" --skip-tools >/dev/null
[[ ! -L "$OWNP/web/.prettierrc.json" ]] && has "$OWNP/web/.prettierrc.json" '"semi": false' "keeps the project's own Prettier config"

echo "── re-run leaves instruction files alone ───────"
echo "Team-written line." >> "$PROJ/AGENTS.md"
"$DAW" update "$PROJ" >/dev/null
has "$PROJ/AGENTS.md" "Team-written line."              "AGENTS.md edits survive update"
n=$(grep -cxF ".claude/site-api.json" "$PROJ/.gitignore")
[[ "$n" -eq 1 ]] && ok ".gitignore entry added once" || bad ".gitignore entry added $n times"

echo "── old managed AGENTS.md ───────────────────────"
LEGACY="$TMP/legacy"
new_project "$LEGACY" '{ "require": { "drupal/core-recommended": "^11" } }'
printf '# AGENTS.md\n<!-- drupal-agentic-workflow:start -->\nold rules\n<!-- drupal-agentic-workflow:end -->\n' > "$LEGACY/AGENTS.md"
out=$("$DAW" update "$LEGACY" 2>&1 >/dev/null || true)
has "$LEGACY/AGENTS.md" "old rules"                     "old AGENTS.md is not rewritten"
grep -qF "old managed block" <<< "$out" && ok "warns that the old block is no longer updated" \
                                        || bad "warns that the old block is no longer updated"

echo "── settings.json with other hooks ──────────────"
MERGE="$TMP/merge"
new_project "$MERGE" '{ "require": { "drupal/core-recommended": "^11" } }'
mkdir -p "$MERGE/.claude"
printf '%s\n' '{"permissions":{"allow":["Bash(ls:*)"]},"hooks":{"Stop":[{"hooks":[{"type":"command","command":"node other.cjs"}]}]}}' > "$MERGE/.claude/settings.json"
"$DAW" install "$MERGE" --skip-tools >/dev/null
S="$MERGE/.claude/settings.json"
jq -e '[.. | objects | .command? // empty] | index("node other.cjs")' "$S" >/dev/null \
  && ok "keeps the project's own hooks" || bad "keeps the project's own hooks"
jq -e '.permissions.allow == ["Bash(ls:*)"]' "$S" >/dev/null && ok "keeps the project's permissions" || bad "keeps the project's permissions"
for h in pre-bash-guard.sh "drupal_qa.py post-edit" "drupal_qa.py stop"; do
  grep -qF "$h" "$S" && ok "adds $h to an existing settings.json" || bad "adds $h to an existing settings.json"
done
before=$(cat "$S")
"$DAW" update "$MERGE" >/dev/null
[[ "$(cat "$S")" == "$before" ]] && ok "a second run adds nothing" || bad "a second run adds nothing"
"$DAW" update "$MERGE" --force >/dev/null
jq -e '[.. | objects | .command? // empty] | index("node other.cjs")' "$S" >/dev/null \
  && ok "--force still keeps the project's own hooks" || bad "--force still keeps the project's own hooks"

echo "── git pre-commit hook ─────────────────────────"
GITP="$TMP/git-project"
new_project "$GITP" '{ "require": { "drupal/core-recommended": "^11" } }'
git -C "$GITP" init -q
"$DAW" install "$GITP" --skip-tools >/dev/null 2>&1
[[ -x "$GITP/.git/hooks/pre-commit" ]] && grep -qF "drupal_qa.py\" git-pre-commit" "$GITP/.git/hooks/pre-commit" \
  && ok "installs git's pre-commit hook in a git repository" || bad "installs git's pre-commit hook in a git repository"
absent "$PROJ/.git"                                     "a folder that is not a git repository gets no .git"

echo "── project set up with the former bash hooks ───"
OLD="$TMP/old-hooks"
new_project "$OLD" '{ "require": { "drupal/core-recommended": "^11" } }'
mkdir -p "$OLD/.claude/hooks/lib"
echo '# old' > "$OLD/.claude/hooks/post-generation-lint.sh"
echo '# old' > "$OLD/.claude/hooks/lib/php-tools.sh"
cat > "$OLD/.claude/settings.json" <<'JSON'
{"hooks": {
  "PostToolUse": [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "\"$CLAUDE_PROJECT_DIR\"/.claude/hooks/post-generation-lint.sh"}]}],
  "Stop": [{"hooks": [
    {"type": "command", "command": "\"$CLAUDE_PROJECT_DIR\"/.claude/hooks/post-session-phpstan.sh"},
    {"type": "command", "command": "node keep-me.cjs"}]}],
  "PreToolUse": [{"matcher": "Write|Edit|MultiEdit", "hooks": [
    {"type": "command", "command": "python3 -I \"$CLAUDE_PROJECT_DIR\"/.claude/hooks/drupal-qa/drupal_qa.py pre-edit"}]}]
}}
JSON
out=$("$DAW" update "$OLD" 2>&1 >/dev/null || true)
S="$OLD/.claude/settings.json"
hasnot "$S" "post-generation-lint.sh"                    "former lint hook unregistered"
hasnot "$S" "post-session-phpstan.sh"                    "former PHPStan hook unregistered"
hasnot "$S" "drupal_qa.py pre-edit"                      "former skill prompt hook unregistered"
has    "$S" "node keep-me.cjs"                           "the project's own hook next to it is kept"
has    "$S" "drupal_qa.py stop"                          "the Drupal QA gate is registered instead"
exists "$OLD/.claude/hooks/post-generation-lint.sh"      "former hook file is not deleted (may hold local changes)"
grep -qF "post-generation-lint.sh is no longer used" <<< "$out" && ok "says the former hook file can go" \
                                                          || bad "says the former hook file can go"

echo ""
echo "smoke: $PASS passed, $FAIL failed"
[[ "$FAIL" -eq 0 ]]
