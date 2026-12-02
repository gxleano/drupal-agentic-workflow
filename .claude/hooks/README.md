# Claude Code Hooks

Hooks are the deterministic part of the workflow: Claude Code runs them every
time, whatever the model decides. Instructions in AGENTS.md are guidelines the
model may skip; rules that must never be broken belong here.

| Hook | Event | Matcher | Effect |
|------|-------|---------|--------|
| Pre-Bash Guard | PreToolUse | Bash | Blocks destructive commands and secrets reaching git |
| Drupal QA `pre-git` | PreToolUse | Bash | Runs every check below on the files of a `git commit` / `git push`; blocks while anything fails |
| Drupal QA `pre-edit` (user-level only) | PreToolUse | Write\|Edit\|MultiEdit | Asks once for the Drupal skills that cover the file, when they are installed |
| Drupal QA `post-edit` | PostToolUse | Write\|Edit\|MultiEdit | Syntax, phpcs, ESLint, Stylelint and a best-practice scan on the edited file |
| Drupal QA `post-bash` | PostToolUse | Bash | The same checks on files a Bash command changed (sed, heredocs, scripts) |
| Drupal QA `skill-used` (user-level only) | PostToolUse | Skill | Remembers which skills the session loaded |

The two skill events are not installed into projects: they depend on the
skills a person has installed, which is guidance, not a check. Register them
in `~/.claude/settings.json` to use them. A skill still not loaded at the end
of the turn is reported once; `report` counts it once per session, and lists
prompts that came from subagents by agent type.
| Drupal QA `stop` | Stop | — | PHPStan and cspell on every file edited in the session |

Exit code 2 sends the hook's stderr back to Claude. Any other non-zero exit is
a non-blocking error that Claude Code ignores, so the Drupal QA gate catches
its own crashes and says the checks did not run instead of failing silently.
`tests/hooks.sh` in the workflow repo covers each hook.

## Pre-Bash Guard

Blocks, with exit 2:

- `git reset --hard`, `git checkout -- .`, `git clean -f`, `git push --force`,
  `git branch -D`
- `rm -rf` on `/`, `.`, `..` or the home directory
- `ddev delete`
- `drush sql:drop`, `sql:query`/`sql:cli` with DROP/TRUNCATE/DELETE,
  `entity:delete`, `field:delete`, `state:delete`, `user:cancel`
- `DROP TABLE` / `DROP DATABASE`
- **Secrets reaching git:** `git add` of `.env`, `.env.local`,
  `.env.*.local` or `settings.local.php` (also with `-f`); `git add -A`/`.`
  when such a file is untracked and not ignored; `git commit` (and
  `commit -a`) when one is staged or modified. `.env.example` is allowed.

It pattern-matches command strings: a guardrail against accidents, not a
sandbox.

## Drupal QA gate

`drupal-qa/drupal_qa.py` (Python 3.8+, standard library only). It only acts on
files that belong to a Drupal codebase: a site with core checked out, or a
standalone module, theme or profile repository. Vendor, contrib, core,
`node_modules` and build output are skipped.

**Only changed lines count.** Findings are compared against `HEAD` (or the
push base for `git push`), so debt already in the file never blocks unrelated
work, but every line Claude touches has to be clean. Syntax errors always
count. A new, untracked file counts in full.

**A check that cannot run is reported as "not run", never as passed**, and
Claude is told to say so.

### What runs where

- **After each edit:** `php -l`; YAML parsed with Drupal's own parser
  options; Twig parsed by the site's Twig service (needs a running DDEV site
  with Drush); phpcs with the nearest `phpcs.xml(.dist)` — a git submodule's
  own ruleset wins — else `Drupal,DrupalPractice`; ESLint and Stylelint from
  Drupal core's `node_modules` with core's configs, or the project's own config
  below the docroot; and a best-practice scan.
- **After each Bash command:** files in the working directory's repository
  (and the project's) modified while the command ran, by mtime, get the same
  per-file checks and count as edited for the Stop gate. Files that were
  already changed before the command are left alone. More than 25 files from
  one command (`drush cex`, a generator, a checkout) are taken as generated
  output: they are reported as not checked and left to the pre-commit gate.
- **When Claude stops:** PHPStan with the project's `phpstan.neon(.dist)`,
  plus the phpstan-drupal and deprecation-rules includes it lacks (level 6 when
  there is no config at all). Errors the file already had at `HEAD` are
  subtracted, so only new ones count. A module edited in a git worktree that
  lives in the site but outside the docroot (for example
  `worktrees/<module>-<issue>`) gets its `src/` and `tests/src/` added as
  `scanDirectories`, so PHPStan sees the classes and constants the worktree
  adds. phpstan-drupal still loads the docroot copy of the module first, so
  a method the worktree adds to a class that also exists there can be
  reported as undefined until that change is committed in the worktree.
  A worktree outside the site cannot be analysed at all: DDEV does not see
  it. Then cspell with core's dictionaries,
  the module's machine-name parts and its `.cspell-project-words.txt`. It
  blocks once; on the follow-up stop (`stop_hook_active`) it only reports, so
  pre-existing errors cannot trap Claude in a loop. Only files Claude edited in
  this session are checked.
- **Tests, when Claude stops (opt-in):** with `DRUPAL_QA_TESTS=1`, the
  `tests/src/Unit` and `tests/src/Kernel` folders of every module, theme or
  profile Claude edited, one PHPUnit run per folder, within
  `DRUPAL_QA_TESTS_TIMEOUT` seconds (300) for the whole stop. They only run
  when PHPStan and cspell are clean. A test that already failed before the
  change still blocks once; the follow-up stop only reports.
- **Before `git commit` / `git push`:** all of the above over the staged or
  pushed files.

### Best-practice scan

Blocks: `eval()`, shell execution functions, superglobals, `unserialize()`
without `allowed_classes`, `extract()`, debug output (`var_dump`, `dpm`,
`kint`, `console.log`, `debugger`, Twig `dump`), the removed `db_*()` API, SQL
built by string concatenation, `\Drupal::` in a class under `src/`, and entity
queries without `->accessCheck()`.

Warns (Claude has to justify the code to the user): `Markup::create($var)`,
`#markup` from a variable, `innerHTML`, `|raw`, `!important`, and any
`phpcs:ignore`, `@phpstan-ignore`, `eslint-disable` or `stylelint-disable`.

### Tools

From the project, in this order: `ddev exec` when the site's DDEV project is
running, the `DRUPAL_QA_EXEC` container when it is set and answers, then
`vendor/bin`, `$PATH` and the global Composer bin directory.

**Other container stacks** (docker compose, Lagoon images, Lando) set
`DRUPAL_QA_EXEC` to a command prefix that runs a shell command in the PHP
container, from the project root, and `DRUPAL_QA_CONTAINER_ROOT` to the
project root inside it. Set both in the `env` block of
`.claude/settings.local.json`:

```json
{
  "env": {
    "DRUPAL_QA_EXEC": "docker compose exec -T cli",
    "DRUPAL_QA_CONTAINER_ROOT": "/app"
  }
}
```

The gate checks once per run that the prefix answers. When it does not (the
stack is down), the tools run on the host and a check that fails there says
so.

**drupal.org contrib projects** (a `.gitlab-ci.yml` that includes
`include.drupalci.main.yml`) are checked the way drupal.org's GitLab CI checks
them: its `SKIP_*` and `_*_EXTRA` variables, its default phpcs ruleset and
cspell config (`drupal-qa/ci/`), and phpcs from `drupal-qa/toolchain/`, pinned
to the versions the CI installs. Install it once with
`composer install --working-dir=.claude/hooks/drupal-qa/toolchain` (`daw
install` offers it). Re-pin it after a CI update with
`drupal_qa.py sync-ci <URL of a pipeline's composer job>`. PHPStan runs from
the site, not the toolchain: phpstan-drupal only finds Drupal inside its own
Composer project.

### Environment

| Variable | Default |
|----------|---------|
| `DRUPAL_QA_PHP_CI` | The first PHP at the toolchain's pinned minor version: Homebrew's `php@X.Y`, `phpX.Y` on `$PATH`, then `php` on `$PATH` |
| `DRUPAL_QA_TOOLCHAIN` | `drupal-qa/toolchain/` next to the script |
| `DRUPAL_QA_STATE_DIR` | `~/.claude/state/drupal-qa` (session state, kept 7 days, and `metrics.jsonl`) |
| `DRUPAL_QA_EXEC` | Unset. A command prefix that runs a shell command in the site's container (see Tools) |
| `DRUPAL_QA_CONTAINER_ROOT` | `/app`. The project root inside the `DRUPAL_QA_EXEC` container |

| `DRUPAL_QA_TESTS` | Off. `1` runs the tests above when Claude stops |
| `DRUPAL_QA_TEST_CMD` | `vendor/bin/phpunit -c <docroot>/core/phpunit.xml.dist <folder>` through the project's runner. A shell command run from the project root replaces it; `{tests}` becomes the folder, relative to that root |
| `DRUPAL_QA_TESTS_TIMEOUT` | `300` seconds for all test runs of one stop |

The three test settings are read from the environment, then from the `env`
block of the project's `.claude/settings.local.json` and
`.claude/settings.json`. Kernel tests need `SIMPLETEST_DB` (core's
`phpunit.xml.dist` leaves it empty). A project whose tests need a wrapper sets
the command, for example:

```json
{
  "env": {
    "DRUPAL_QA_TESTS": "1",
    "DRUPAL_QA_TEST_CMD": "ddev worktree-test 3585886 {tests}"
  }
}
```

### git's own pre-commit hook

The Claude Code hooks only see what Claude does. `drupal_qa.py
install-git-hook [repo]` (run by `daw install`) adds git's `pre-commit`
hook, so commits made by hand or by other agents pass the same gate on the
staged files. It respects `core.hooksPath` and worktrees, resolves the gate
from the checkout being committed, and never replaces a `pre-commit` hook it
did not write: it prints the two lines to add instead.

When Claude commits, the `pre-git` hook already checked the staged content.
It records that content's tree hash, and git's hook skips the same tree for
the next 10 minutes, so nothing runs twice. Skip the hook once with
`git commit --no-verify`.

### One copy per project

The same script can also be registered as a user-level hook in
`~/.claude/settings.json`. For each event the session's project registers
with its own `drupal_qa.py`, the user-level copy steps aside, so nothing runs
twice; events the project leaves out (the skill prompts) still run from the
user-level copy.

### Commands

```bash
python3 .claude/hooks/drupal-qa/drupal_qa.py check <file>...   # every line counts
python3 .claude/hooks/drupal-qa/drupal_qa.py report [days]     # blocks, findings, skills, timings
python3 .claude/hooks/drupal-qa/drupal_qa.py sync-ci <job URL> # re-pin the CI toolchain
python3 .claude/hooks/drupal-qa/drupal_qa.py install-git-hook [repo] # git's pre-commit hook
```
