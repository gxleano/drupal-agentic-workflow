#!/usr/bin/env bash
#
# Hook tests: feed each hook the JSON Claude Code sends and check the exit
# code. Exit 2 means "blocked / sent back to Claude"; 0 means "carry on".
#
set -euo pipefail

REPO="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOOKS="$REPO/.claude/hooks"

PASS=0
FAIL=0
ok()  { echo "  ✓ $1"; PASS=$((PASS + 1)); }
bad() { echo "  ✗ $1" >&2; FAIL=$((FAIL + 1)); }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# A session's own container settings must not reach the fake site.
unset DRUPAL_QA_EXEC DRUPAL_QA_CONTAINER_ROOT

git_q() { git -C "$1" -c user.email=t@example.com -c user.name=t "${@:2}" >/dev/null 2>&1; }

# expect_exit WANT LABEL HOOK PROJECT JSON
expect_exit() {
  local want="$1" label="$2" hook="$3" project="$4" json="$5" got=0
  echo "$json" | CLAUDE_PROJECT_DIR="$project" bash "$HOOKS/$hook" >/dev/null 2>&1 || got=$?
  [[ "$got" -eq "$want" ]] && ok "$label" || bad "$label (exit $got, want $want)"
}

bash_cmd() { jq -cn --arg c "$1" '{tool_input: {command: $c}}'; }

echo "── pre-bash-guard: secrets ─────────────────────"
P="$TMP/guard"
mkdir -p "$P"
git_q "$P" init
echo "x" > "$P/README.md"
git_q "$P" add README.md
git_q "$P" commit -m init
echo "SECRET=1" > "$P/.env"
echo "SECRET=" > "$P/.env.example"

expect_exit 2 "blocks git add .env"                  pre-bash-guard.sh "$P" "$(bash_cmd 'git add .env')"
expect_exit 2 "blocks git add -f settings.local.php" pre-bash-guard.sh "$P" "$(bash_cmd 'git add -f web/sites/default/settings.local.php')"
expect_exit 0 "allows git add .env.example"          pre-bash-guard.sh "$P" "$(bash_cmd 'git add .env.example')"
expect_exit 2 "blocks git add -A with an unignored .env" pre-bash-guard.sh "$P" "$(bash_cmd 'git add -A')"
echo ".env" > "$P/.gitignore"
expect_exit 0 "allows git add -A once .env is ignored"   pre-bash-guard.sh "$P" "$(bash_cmd 'git add -A')"
expect_exit 0 "allows a normal commit"               pre-bash-guard.sh "$P" "$(bash_cmd 'git commit -m "update docs"')"
git_q "$P" add -f .env
expect_exit 2 "blocks a commit with .env staged"     pre-bash-guard.sh "$P" "$(bash_cmd 'git commit -m wip')"
git_q "$P" reset -q
expect_exit 0 "allows git status"                    pre-bash-guard.sh "$P" "$(bash_cmd 'git status')"
expect_exit 2 "still blocks git reset --hard"        pre-bash-guard.sh "$P" "$(bash_cmd 'git reset --hard')"

# ── Drupal QA gate ───────────────────────────────────────────────────────────
# A fake site whose phpcs and PHPStan print what the test puts in phpcs.json
# and phpstan.json. HOME and the state folder are throwaway, so the user's
# own skills and metrics never leak into the results.
QA="$HOOKS/drupal-qa/drupal_qa.py"
Q="$TMP/site"
M="$Q/web/modules/custom/mine"
mkdir -p "$Q/web/core/lib" "$M/src" "$Q/vendor/bin" "$TMP/home"
echo '{"require": {"drupal/core-recommended": "^11"}}' > "$Q/composer.json"
echo '<?php' > "$Q/web/core/lib/Drupal.php"
printf 'name: Mine\ntype: module\ncore_version_requirement: ^11\n' > "$M/mine.info.yml"
echo 'parameters: {}' > "$Q/phpstan.neon"
printf '#!/usr/bin/env bash\nif [ -f "%s/phpcs.json" ]; then cat "%s/phpcs.json"; else echo "{\\"files\\": {}}"; fi\n' "$Q" "$Q" > "$Q/vendor/bin/phpcs"
printf '#!/usr/bin/env bash\nprev=""; for a in "$@"; do [ "$prev" = "-c" ] && cp "$a" "%s/last.neon"; prev="$a"; done\nif [ -f "%s/phpstan.json" ]; then cat "%s/phpstan.json"; else echo "{\\"files\\": {}, \\"errors\\": []}"; fi\n' "$Q" "$Q" "$Q" > "$Q/vendor/bin/phpstan"
chmod +x "$Q/vendor/bin/phpcs" "$Q/vendor/bin/phpstan"
printf '<?php\n\n/**\n * A.\n */\nfunction mine_a() {}\n' > "$M/src/Tracked.php"
git_q "$Q" init
git_q "$Q" add -A
git_q "$Q" commit -m init
realpath_of() { python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"; }
phpcs_finding() {  # phpcs_finding LINE: phpcs reports one error on LINE.
  printf '{"files": {"x": {"messages": [{"line": %s, "message": "Bad", "source": "Drupal.Test", "fixable": true}]}}}' "$1" > "$Q/phpcs.json"
}

# qa MODE JSON [PROJECT] [SCRIPT]: run the gate; sets rc, out, and $TMP/err.
qa() {
  out=$(echo "$2" | HOME="$TMP/home" DRUPAL_QA_STATE_DIR="$TMP/state" CLAUDE_PROJECT_DIR="${3:-$Q}" \
    DRUPAL_QA_TOOLCHAIN="$TMP/no-toolchain" python3 -I "${4:-$QA}" "$1" 2>"$TMP/err") && rc=0 || rc=$?
}
edit_json() { jq -cn --arg f "$1" --arg s "${2:-s1}" '{session_id: $s, tool_input: {file_path: $f}}'; }

echo "── drupal-qa: after an edit ────────────────────"
printf '<?php\n\n/**\n * B.\n */\nfunction mine_b() {}\n' > "$M/src/New.php"
rm -f "$Q/phpcs.json"
qa post-edit "$(edit_json "$M/src/New.php")"
[[ "$rc" -eq 0 ]] && ok "passes a clean file" || bad "passes a clean file (exit $rc: $(cat "$TMP/err"))"

phpcs_finding 2
qa post-edit "$(edit_json "$M/src/New.php")"
[[ "$rc" -eq 2 ]] && grep -qF "[phpcs] Bad" "$TMP/err" \
  && ok "sends phpcs findings back to Claude" || bad "sends phpcs findings back to Claude (exit $rc)"
rm -f "$Q/phpcs.json"

printf '<?php\n\n/**\n * C.\n */\nfunction mine_c($x) {\n  eval($x);\n}\n' > "$M/src/Eval.php"
qa post-edit "$(edit_json "$M/src/Eval.php")"
[[ "$rc" -eq 2 ]] && grep -qF "eval() is a code-injection risk" "$TMP/err" \
  && ok "blocks eval() through the best-practice scan" || bad "blocks eval() through the best-practice scan (exit $rc)"
rm "$M/src/Eval.php"

printf '<?php\n\n/**\n * A, changed.\n */\nfunction mine_a() {}\n' > "$M/src/Tracked.php"
phpcs_finding 2
qa post-edit "$(edit_json "$M/src/Tracked.php")"
[[ "$rc" -eq 0 ]] && ok "ignores findings on lines that did not change" \
  || bad "ignores findings on lines that did not change (exit $rc)"
phpcs_finding 4
qa post-edit "$(edit_json "$M/src/Tracked.php")"
[[ "$rc" -eq 2 ]] && ok "reports findings on the changed line" || bad "reports findings on the changed line (exit $rc)"
rm -f "$Q/phpcs.json"
git_q "$Q" checkout -- web/modules/custom/mine/src/Tracked.php

echo "── drupal-qa: php -l only reports parse errors ─"
if command -v php >/dev/null; then
  syntax() {  # syntax FILE: "errors|notrun" from check_php_syntax on FILE.
    python3 -I - "$QA" "$M/src/New.php" "$1" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("qa", sys.argv[1])
qa = importlib.util.module_from_spec(spec); spec.loader.exec_module(qa)
rep = qa.Report()
qa.check_php_syntax(qa.detect(sys.argv[2]), sys.argv[3], rep)
print("%d|%s|%s" % (len(rep.errors), " ".join(rep.errors), " ".join(rep.notrun)))
PY
  }
  r=$(syntax "$M/src/Missing.php")
  [[ "$r" == 0\|* ]] && grep -qF "Could not open input file" <<< "$r" \
    && ok "a file php -l cannot open is not run, not a syntax error" \
    || bad "a file php -l cannot open is not run, not a syntax error ($r)"
  printf '<?php\n$a = ;\n' > "$M/src/Broken.php"
  r=$(syntax "$M/src/Broken.php")
  [[ "$r" == 1\|* ]] && grep -qF "Broken.php:2 [php -l]" <<< "$r" \
    && ok "a parse error is reported on its line" || bad "a parse error is reported on its line ($r)"
  rm -f "$M/src/Broken.php"
else
  echo "  (php not found: skipping the php -l checks)"
fi

echo "── drupal-qa: one copy per project ─────────────"
mkdir -p "$TMP/global" "$Q/.claude/hooks/drupal-qa"
cp "$QA" "$TMP/global/drupal_qa.py"
cp "$QA" "$Q/.claude/hooks/drupal-qa/drupal_qa.py"
echo '{"hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command": "python3 -I \"$CLAUDE_PROJECT_DIR\"/.claude/hooks/drupal-qa/drupal_qa.py post-edit"}]}]}}' > "$Q/.claude/settings.json"
phpcs_finding 2
qa post-edit "$(edit_json "$M/src/New.php")" "$Q" "$TMP/global/drupal_qa.py"
[[ "$rc" -eq 0 ]] && ok "a user-level copy steps aside for an event the project runs" \
  || bad "a user-level copy steps aside for an event the project runs (exit $rc)"
mkdir -p "$TMP/home/.claude/skills/drupal-expert"
echo '# Drupal' > "$TMP/home/.claude/skills/drupal-expert/SKILL.md"
qa pre-edit "$(jq -cn --arg f "$M/src/New.php" '{session_id: "defer1", tool_input: {file_path: $f, content: "<?php"}}')" \
  "$Q" "$TMP/global/drupal_qa.py"
[[ "$rc" -eq 2 ]] && ok "…but still runs the events the project leaves to it (skill prompts)" \
  || bad "…but still runs the events the project leaves to it (skill prompts) (exit $rc)"
rm -rf "$TMP/home/.claude/skills"
qa post-edit "$(edit_json "$M/src/New.php")" "$Q" "$Q/.claude/hooks/drupal-qa/drupal_qa.py"
[[ "$rc" -eq 2 ]] && ok "the project's own copy still checks" || bad "the project's own copy still checks (exit $rc)"
rm -rf "$Q/.claude" "$Q/phpcs.json"

echo "── drupal-qa: when Claude stops ────────────────"
REAL_NEW="$(realpath_of "$M/src/New.php")"
qa post-edit "$(edit_json "$M/src/New.php" stop1)"
printf '{"files": {"%s": {"messages": [{"line": 6, "message": "Undefined thing", "identifier": "test.id"}]}}, "errors": []}' \
  "$REAL_NEW" > "$Q/phpstan.json"
qa stop '{"session_id": "stop1", "stop_hook_active": false}'
[[ "$rc" -eq 2 ]] && grep -qF "[phpstan] Undefined thing" "$TMP/err" \
  && ok "sends PHPStan errors in edited files back to Claude" \
  || bad "sends PHPStan errors in edited files back to Claude (exit $rc)"
qa stop '{"session_id": "stop1", "stop_hook_active": true}'
[[ "$rc" -eq 0 ]] && ok "does not block the follow-up stop again" || bad "does not block the follow-up stop again (exit $rc)"
rm -f "$Q/phpstan.json"
qa stop '{"session_id": "stop1", "stop_hook_active": false}'
[[ "$rc" -eq 0 ]] && ok "passes once PHPStan is clean" || bad "passes once PHPStan is clean (exit $rc)"
# Real PHPStan prints "files": [] when no file has errors.
echo '{"totals": {"errors": 0, "file_errors": 0}, "files": [], "errors": []}' > "$Q/phpstan.json"
printf '<?php\n\n/**\n * E.\n */\nfunction mine_e() {}\n' > "$M/src/Empty.php"
qa post-edit "$(edit_json "$M/src/Empty.php" stop2)"
qa stop '{"session_id": "stop2", "stop_hook_active": false}'
[[ "$rc" -eq 0 ]] && ! grep -q "crashed" "$TMP/err" && ! grep -q "crashed" <<< "$out" \
  && ok "reads PHPStan's empty \"files\": [] as clean" || bad "reads PHPStan's empty \"files\": [] as clean (exit $rc)"
rm -f "$Q/phpstan.json" "$M/src/Empty.php"
qa stop '{"session_id": "nothing-edited", "stop_hook_active": false}'
[[ "$rc" -eq 0 ]] && ok "skips sessions that edited nothing" || bad "skips sessions that edited nothing (exit $rc)"

echo "── drupal-qa: a module worktree next to the site ─"
grep -q "scanDirectories" "$Q/last.neon" && bad "no scanDirectories for a module inside the docroot" \
                                         || ok "no scanDirectories for a module inside the docroot"
WT="$Q/worktrees/mine-1"
mkdir -p "$WT/src" "$WT/tests/src"
cp "$M/mine.info.yml" "$WT/"
printf '<?php\n\n/**\n * W.\n */\nfunction mine_w() {}\n' > "$WT/src/W.php"
qa post-edit "$(edit_json "$WT/src/W.php" wt1)"
qa stop '{"session_id": "wt1", "stop_hook_active": false}'
grep -qF "$(realpath_of "$WT")/src" "$Q/last.neon" && grep -qF "$(realpath_of "$WT")/tests/src" "$Q/last.neon" \
  && ok "scans a worktree's own src/ and tests/src/ so PHPStan sees what it adds" \
  || bad "scans a worktree's own src/ and tests/src/ so PHPStan sees what it adds"
rm -rf "$Q/worktrees"

echo "── drupal-qa: when a check cannot run ──────────"
printf 'RuntimeException thrown in ExtensionDiscovery.php: Failed to open stream\n\nanalyse [-c|--configuration CONFIGURATION] [--] [<paths>...]\n' > "$Q/phpstan.json"
mkdir -p "$Q/.ddev"
echo 'name: site' > "$Q/.ddev/config.yaml"
qa post-edit "$(edit_json "$M/src/New.php" broken1)"
qa stop '{"session_id": "broken1", "stop_hook_active": false}'
jq -e '.systemMessage | test("RuntimeException thrown") and (test("analyse \\[-c") | not)' <<< "$out" >/dev/null \
  && ok "names the tool's exception, not its usage help" || bad "names the tool's exception, not its usage help (exit $rc)"
jq -e '.systemMessage | test("DDEV project is not running")' <<< "$out" >/dev/null \
  && ok "says when the site's DDEV project is down" || bad "says when the site's DDEV project is down"
rm -rf "$Q/.ddev"

echo "── drupal-qa: a container runner other than DDEV ─"
# The fake runner logs what it was asked and runs it on the host, with the
# container root set to the site itself so paths map one to one.
printf '#!/usr/bin/env bash\necho "$*" >> "%s/exec.log"\nexec "$@"\n' "$TMP" > "$TMP/fake-exec"
chmod +x "$TMP/fake-exec"
DRUPAL_QA_CONTAINER_ROOT="$(realpath_of "$Q")"
export DRUPAL_QA_EXEC="$TMP/fake-exec" DRUPAL_QA_CONTAINER_ROOT
phpcs_finding 2
qa post-edit "$(edit_json "$M/src/New.php" exec1)"
[[ "$rc" -eq 2 ]] && grep -qF "[phpcs] Bad" "$TMP/err" && grep -q "vendor/bin/phpcs" "$TMP/exec.log" \
  && ok "runs the tools through DRUPAL_QA_EXEC" || bad "runs the tools through DRUPAL_QA_EXEC (exit $rc)"
rm -f "$Q/phpcs.json"
export DRUPAL_QA_EXEC="false"
qa post-edit "$(edit_json "$M/src/New.php" exec2)"
qa stop '{"session_id": "exec2", "stop_hook_active": false}'
jq -e '.systemMessage | test("DRUPAL_QA_EXEC did not answer")' <<< "$out" >/dev/null \
  && ok "says when the DRUPAL_QA_EXEC container does not answer" \
  || bad "says when the DRUPAL_QA_EXEC container does not answer"
unset DRUPAL_QA_EXEC DRUPAL_QA_CONTAINER_ROOT
rm -f "$Q/phpstan.json" "$TMP/exec.log"
out=$(HOME="$TMP/home" DRUPAL_QA_STATE_DIR="$TMP/state" python3 -I "$QA" report 1 2>&1)
grep -qE "Checks that could not run, by tool \(runs\):.*phpstan [0-9]" <<< "$out" \
  && ok "report counts checks that could not run, by tool" || bad "report counts checks that could not run, by tool"

echo "── drupal-qa: before git commit ────────────────"
git_q "$Q" add web/modules/custom/mine/src/New.php
phpcs_finding 2
qa pre-git "$(jq -cn --arg d "$Q" '{cwd: $d, tool_input: {command: "git commit -m wip"}}')"
[[ "$rc" -eq 2 ]] && grep -qF "blocked \`git commit\`" "$TMP/err" \
  && ok "blocks a commit whose staged files fail" || bad "blocks a commit whose staged files fail (exit $rc)"
rm -f "$Q/phpcs.json"
qa pre-git "$(jq -cn --arg d "$Q" '{cwd: $d, tool_input: {command: "git commit -m wip"}}')"
[[ "$rc" -eq 0 ]] && ok "lets a clean commit through" || bad "lets a clean commit through (exit $rc)"
qa pre-git "$(jq -cn --arg d "$Q" '{cwd: $d, tool_input: {command: "git status"}}')"
[[ "$rc" -eq 0 ]] && ok "ignores other git commands" || bad "ignores other git commands (exit $rc)"

echo "── drupal-qa: git's own pre-commit hook ────────"
# The project's copy of the gate, so the hook resolves it from the checkout.
mkdir -p "$Q/.claude/hooks/drupal-qa"
cp "$QA" "$Q/.claude/hooks/drupal-qa/drupal_qa.py"
gitc() { HOME="$TMP/home" DRUPAL_QA_STATE_DIR="$TMP/state" DRUPAL_QA_TOOLCHAIN="$TMP/no-toolchain" \
  git -C "$Q" -c user.email=t@example.com -c user.name=t "$@"; }
HOME="$TMP/home" python3 -I "$Q/.claude/hooks/drupal-qa/drupal_qa.py" install-git-hook "$Q" >/dev/null
HOOK="$Q/.git/hooks/pre-commit"
[[ -x "$HOOK" ]] && grep -qF 'git rev-parse --show-toplevel)/.claude/hooks/drupal-qa/drupal_qa.py' "$HOOK" \
  && ok "installs a pre-commit hook that runs the checkout's own gate" \
  || bad "installs a pre-commit hook that runs the checkout's own gate"
git_q "$Q" add web/modules/custom/mine/src/New.php
rm -f "$TMP/state/passed-trees.json"  # The pre-git section above passed this same content.
phpcs_finding 2
rc=0; gitc commit -q -m "by hand" >/dev/null 2>"$TMP/err" || rc=$?
[[ "$rc" -ne 0 ]] && grep -qF "staged files do not pass" "$TMP/err" \
  && ok "stops a commit made outside Claude Code" || bad "stops a commit made outside Claude Code (exit $rc)"
qa pre-git "$(jq -cn --arg d "$Q" '{cwd: $d, tool_input: {command: "git commit -m wip"}}')"
rm -f "$Q/phpcs.json"
qa pre-git "$(jq -cn --arg d "$Q" '{cwd: $d, tool_input: {command: "git commit -m wip"}}')"
phpcs_finding 2  # Would fail again, but this exact staged content just passed pre-git.
rc=0; gitc commit -q -m "after pre-git" >/dev/null 2>"$TMP/err" || rc=$?
[[ "$rc" -eq 0 ]] && ok "does not check again what pre-git just passed" \
  || bad "does not check again what pre-git just passed (exit $rc: $(cat "$TMP/err"))"
[[ "$rc" -eq 0 ]] && git_q "$Q" reset -q --soft HEAD~1  # Later sections expect New.php uncommitted.
rm -f "$Q/phpcs.json"
echo '#!/bin/sh' > "$HOOK"
out=$(HOME="$TMP/home" python3 -I "$Q/.claude/hooks/drupal-qa/drupal_qa.py" install-git-hook "$Q") && rc=0 || rc=$?
[[ "$rc" -eq 1 ]] && grep -qF "is not ours" <<< "$out" && [[ "$(cat "$HOOK")" == "#!/bin/sh" ]] \
  && ok "never overwrites someone else's pre-commit hook" || bad "never overwrites someone else's pre-commit hook (exit $rc)"
rm -f "$HOOK"
rm -rf "$Q/.claude"

echo "── drupal-qa: files changed through Bash ───────"
bash_json() { jq -cn --arg d "$Q" --arg id "$1" '{session_id: "bash1", tool_use_id: $id, cwd: $d, tool_input: {command: "sed -i x"}}'; }
phpcs_finding 2  # New.php is already dirty from before the command: it must not count.
qa pre-git "$(bash_json t1)"
qa post-bash "$(bash_json t1)"
[[ "$rc" -eq 0 ]] && ok "ignores files that were already changed before the command" \
  || bad "ignores files that were already changed before the command (exit $rc)"
qa pre-git "$(bash_json t2)"
printf '<?php\n\n/**\n * E.\n */\nfunction mine_e() {}\n' > "$M/src/Bash.php"
qa post-bash "$(bash_json t2)"
[[ "$rc" -eq 2 ]] && grep -qF "files that command changed do not pass" "$TMP/err" \
  && ok "checks a file a Bash command wrote" || bad "checks a file a Bash command wrote (exit $rc)"
grep -qF "$(realpath_of "$M/src/Bash.php")" "$TMP/state/bash1.edits" \
  && ok "records it for the Stop gate" || bad "records it for the Stop gate"
qa post-bash "$(bash_json t3)"
[[ "$rc" -eq 0 ]] && ok "does nothing without a start mark" || bad "does nothing without a start mark (exit $rc)"
qa pre-git "$(bash_json t4)"
mkdir -p "$M/gen"
for i in $(seq 1 26); do echo '<?php' > "$M/gen/G$i.php"; done
qa post-bash "$(bash_json t4)"
[[ "$rc" -eq 0 ]] && jq -e '.hookSpecificOutput.additionalContext | test("26 files changed by one command")' <<< "$out" >/dev/null \
  && ok "leaves bulk output to the pre-commit gate and says so" \
  || bad "leaves bulk output to the pre-commit gate and says so (exit $rc)"
rm -f "$Q/phpcs.json" "$M/src/Bash.php" "$M"/gen/G*.php
rmdir "$M/gen"

echo "── drupal-qa: tests when Claude stops ──────────"
mkdir -p "$M/tests/src/Unit" "$M/tests/src/Kernel" "$Q/.claude"
printf '#!/bin/sh\necho "$1" >> "%s/test-calls"\nexit "$(cat "%s/test-rc" 2>/dev/null || echo 0)"\n' "$Q" "$Q" > "$Q/fake-tests.sh"
tests_settings() {  # tests_settings ENABLED [TIMEOUT]
  jq -n --arg on "$1" --arg t "${2:-300}" --arg cmd "sh $Q/fake-tests.sh {tests}" \
    '{env: {DRUPAL_QA_TESTS: $on, DRUPAL_QA_TEST_CMD: $cmd, DRUPAL_QA_TESTS_TIMEOUT: $t}}' > "$Q/.claude/settings.json"
}
stop_run() {  # stop_run SESSION: record New.php as edited, then stop.
  qa post-edit "$(edit_json "$M/src/New.php" "$1")"
  : > "$Q/test-calls"
  qa stop "$(jq -cn --arg s "$1" '{session_id: $s, stop_hook_active: false}')"
}
tests_settings 1
echo 1 > "$Q/test-rc"
stop_run tests1
[[ "$rc" -eq 2 ]] && grep -qF "[phpunit] tests fail" "$TMP/err" \
  && ok "sends failing module tests back to Claude" || bad "sends failing module tests back to Claude (exit $rc)"
grep -qxF "web/modules/custom/mine/tests/src/Unit" "$Q/test-calls" && grep -qxF "web/modules/custom/mine/tests/src/Kernel" "$Q/test-calls" \
  && ok "runs the module's Unit and Kernel folders through DRUPAL_QA_TEST_CMD" \
  || bad "runs the module's Unit and Kernel folders through DRUPAL_QA_TEST_CMD"
echo 0 > "$Q/test-rc"
stop_run tests2
[[ "$rc" -eq 0 ]] && [[ -s "$Q/test-calls" ]] && ok "passes when the tests pass" || bad "passes when the tests pass (exit $rc)"
tests_settings 0
stop_run tests3
[[ ! -s "$Q/test-calls" ]] && ok "runs no tests unless DRUPAL_QA_TESTS is on" || bad "runs no tests unless DRUPAL_QA_TESTS is on"
tests_settings 1 3
stop_run tests4
[[ "$rc" -eq 0 ]] && [[ ! -s "$Q/test-calls" ]] && jq -e '.systemMessage | test("time budget used up")' <<< "$out" >/dev/null \
  && ok "reports tests it had no time for as not run" || bad "reports tests it had no time for as not run (exit $rc)"
rm -rf "$Q/.claude" "$M/tests"
rm -f "$Q/fake-tests.sh" "$Q/test-calls" "$Q/test-rc"

echo "── drupal-qa: skills before Drupal code ────────"
mkdir -p "$TMP/home/.claude/skills/drupal-expert"
echo '# Drupal' > "$TMP/home/.claude/skills/drupal-expert/SKILL.md"
pre_edit_json() { jq -cn --arg f "$M/src/New.php" '{session_id: "skills1", tool_input: {file_path: $f, content: "<?php"}}'; }
qa pre-edit "$(pre_edit_json)"
[[ "$rc" -eq 2 ]] && grep -qF "drupal-expert" "$TMP/err" \
  && ok "asks for an installed skill before the first edit" || bad "asks for an installed skill before the first edit (exit $rc)"
qa pre-edit "$(pre_edit_json)"
[[ "$rc" -eq 0 ]] && ok "lets the second attempt through" || bad "lets the second attempt through (exit $rc)"
qa pre-edit "$(pre_edit_json)"
qa stop '{"session_id": "skills1", "stop_hook_active": false}'
jq -e '.systemMessage | test("not loaded this session: drupal-expert")' <<< "$out" >/dev/null \
  && ok "reports a skill that was never loaded at the end of the turn" \
  || bad "reports a skill that was never loaded at the end of the turn"
n=$(grep -c '"skipped": \["drupal-expert"\]' "$TMP/state/metrics.jsonl" || true)
[[ "$n" -eq 1 ]] && ok "counts it once in the metrics, however many edits went through" \
  || bad "counts it once in the metrics, however many edits went through ($n)"
skills2() { jq -cn --arg f "$M/src/New.php" '{session_id: "skills2", agent_type: "Explore", tool_input: {file_path: $f, content: "<?php"}}'; }
qa pre-edit "$(skills2)"
qa pre-edit "$(skills2)"
qa skill-used '{"session_id": "skills2", "tool_input": {"skill": "drupal-expert"}}'
qa stop '{"session_id": "skills2", "stop_hook_active": false}'
grep -qF "not loaded this session" <<< "$out" \
  && bad "does not report a skill loaded later in the session ($out)" || ok "does not report a skill loaded later in the session"
grep -q '"agent_type": "Explore"' "$TMP/state/metrics.jsonl" \
  && ok "records when a prompt came from a subagent" || bad "records when a prompt came from a subagent"
rm -rf "$TMP/home/.claude/skills"
# Only the render-pipeline skill installed: the prompt depends on it alone.
mkdir -p "$TMP/home/.claude/skills/drupal-render-pipeline"
echo '# Render' > "$TMP/home/.claude/skills/drupal-render-pipeline/SKILL.md"
rp() { jq -cn --arg f "$M/src/Form.php" --arg c "$1" --arg s "$2" '{session_id: $s, tool_input: {file_path: $f, content: $c}}'; }
qa pre-edit "$(rp "\$form['name'] = ['#type' => 'textfield', '#markup' => 'x'];" rp1)"
[[ "$rc" -eq 0 ]] && ok "does not ask for render-pipeline on plain form elements" \
  || bad "does not ask for render-pipeline on plain form elements (exit $rc)"
qa pre-edit "$(rp "\$build['#cache']['tags'] = ['node_list'];" rp2)"
[[ "$rc" -eq 2 ]] && grep -qF "drupal-render-pipeline" "$TMP/err" \
  && ok "asks for render-pipeline when the code sets cache metadata" \
  || bad "asks for render-pipeline when the code sets cache metadata (exit $rc)"
rm -rf "$TMP/home/.claude/skills"

echo "── drupal-qa: drupal.org CI projects ───────────"
X="$TMP/contrib"
mkdir -p "$X/src"
printf 'name: Contrib\ntype: module\ncore_version_requirement: ^11\n' > "$X/contrib.info.yml"
printf "include:\n  - project: \$_GITLAB_TEMPLATES_REPO\n    file:\n      - '/includes/include.drupalci.main.yml'\n" > "$X/.gitlab-ci.yml"
printf '<?php\n\n/**\n * D.\n */\nfunction contrib_d() {}\n' > "$X/src/D.php"
git_q "$X" init
qa post-edit "$(edit_json "$X/src/D.php" ci1)" "$X"
[[ "$rc" -eq 0 ]] && jq -e '.hookSpecificOutput.additionalContext | test("NOT RUN") and test("toolchain not installed")' <<< "$out" >/dev/null \
  && ok "reports a missing CI toolchain as not run, never as passed" \
  || bad "reports a missing CI toolchain as not run, never as passed (exit $rc)"
out=$(edit_json "$X/src/D.php" ci2 | HOME="$TMP/home" DRUPAL_QA_STATE_DIR="$TMP/state" CLAUDE_PROJECT_DIR="$X" \
  DRUPAL_QA_PHP_CI=/nonexistent/php python3 -I "$QA" post-edit 2>/dev/null) || true
jq -e '.hookSpecificOutput.additionalContext | test("DRUPAL_QA_PHP_CI is not an executable")' <<< "$out" >/dev/null \
  && ok "says when DRUPAL_QA_PHP_CI points nowhere" || bad "says when DRUPAL_QA_PHP_CI points nowhere"

rc=0; HOME="$TMP/home" python3 -I "$QA" sync-ci 12345 >/dev/null 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] && ok "sync-ci wants a full job URL" || bad "sync-ci wants a full job URL (exit $rc)"

echo ""
echo "hooks: $PASS passed, $FAIL failed"
[[ "$FAIL" -eq 0 ]]
