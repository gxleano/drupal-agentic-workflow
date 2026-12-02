#!/usr/bin/env python3
"""Quality gate for code Claude writes in Drupal projects.

Detects the technology of the project a file belongs to and, when it is
Drupal (a site with core checked out, or a standalone module/theme/profile
repository), runs the checks drupal.org CI runs plus a best-practice scan:

  post-edit  PostToolUse (Write|Edit|MultiEdit). Per file: syntax (php -l,
             YAML, Twig), phpcs, ESLint, Stylelint and the best-practice
             scan. Blocks (exit 2) so Claude fixes the findings at once.
  stop       Stop. PHPStan and cspell over every file edited in the session
             that still has uncommitted changes; with DRUPAL_QA_TESTS=1, then
             the Unit and Kernel tests of the extensions those files belong
             to. Blocks once per stop.
  pre-git    PreToolUse (Bash). On `git commit` / `git push`, everything
             above over the files being committed or pushed. Blocks the
             command while anything fails. Also notes when every Bash
             command starts, for post-bash.
  post-bash  PostToolUse (Bash). Files the command changed (sed, heredocs,
             scripts) get the post-edit checks and count for stop.

Only findings on lines that changed (against HEAD, or the push base) count,
so pre-existing debt never blocks unrelated work, but every line Claude
touches has to be clean. Syntax errors always count.

Tools come from the project's own toolchain: `ddev exec` when the site's
DDEV project is running, the DRUPAL_QA_EXEC container when it is set and
answers, then vendor/bin, $PATH and the global Composer bin.
The project's phpcs.xml(.dist), phpstan.neon(.dist), .eslintrc.json,
.stylelintrc.json and cspell config win over the Drupal defaults. A check
that cannot run is reported as "not run", never as passed.

The same script can run as a project hook (installed by drupal-agentic-workflow
into <project>/.claude/hooks/drupal-qa/) and as a user-level hook. When the
session's project registers its own copy, the user-level one steps aside, so
no check runs twice.

Environment:
  DRUPAL_QA_PHP_CI     PHP binary for the drupal.org CI toolchain. Default:
                       the first PHP found at the minor version the toolchain
                       is pinned to (toolchain/composer.json config.platform).
  DRUPAL_QA_TOOLCHAIN  The CI toolchain folder. Default: toolchain/ next to
                       this script.
  DRUPAL_QA_EXEC       Command prefix that runs a shell command in the site's
                       PHP container, for stacks other than DDEV, for example
                       `docker compose exec -T cli`. Run from the project
                       root; the gate appends `sh -c '<command>'`.
  DRUPAL_QA_CONTAINER_ROOT  The project root inside that container (/app).
  DRUPAL_QA_STATE_DIR  Session state and metrics. Default:
                       ~/.claude/state/drupal-qa.
  DRUPAL_QA_TESTS      1 to run tests when Claude stops. Off by default.
  DRUPAL_QA_TEST_CMD   Test runner, with {tests} for a tests folder relative
                       to the project root. Default: core's PHPUnit config.
  DRUPAL_QA_TESTS_TIMEOUT  Seconds for all test runs of one stop (300).
The three test settings and the two container settings are also read from
the `env` block of the project's .claude/settings.local.json and
.claude/settings.json.
"""

import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

CONTAINER_ROOT = "/var/www/html"
STATE_DIR = os.path.expanduser(os.environ.get("DRUPAL_QA_STATE_DIR") or "~/.claude/state/drupal-qa")
METRICS = os.path.join(STATE_DIR, "metrics.jsonl")
HERE = os.path.dirname(os.path.abspath(__file__))
# drupal.org CI mirror for contrib projects: the PHP tools at the versions the
# CI installs (see toolchain/composer.json, kept in sync with `sync-ci`), the
# PHP minor version CI runs, and the template's default configs.
TOOLCHAIN = os.path.expanduser(os.environ.get("DRUPAL_QA_TOOLCHAIN") or os.path.join(HERE, "toolchain"))
CI_DIR = os.path.join(HERE, "ci")
CI_PACKAGES = ("drupal/coder", "squizlabs/php_codesniffer", "slevomat/coding-standard",
               "phpstan/phpstan", "phpstan/phpdoc-parser", "mglaman/phpstan-drupal",
               "phpstan/phpstan-deprecation-rules", "phpstan/phpstan-phpunit",
               "phpstan/extension-installer")
CURRENT_SID = ""

PHP_EXT = {"php", "module", "inc", "install", "theme", "profile", "test", "engine"}
YAML_EXT = {"yml", "yaml"}
JS_EXT = {"js", "mjs", "cjs"}
CSS_EXT = {"css"}
TWIG_EXT = {"twig"}
TEXT_EXT = {"md", "txt"}
SPELL_EXT = PHP_EXT | YAML_EXT | JS_EXT | CSS_EXT | TWIG_EXT | TEXT_EXT

PHPCS_EXTENSIONS = "php,module,inc,install,test,profile,theme,engine,info,txt,md,yml"
PHPCS_CONFIGS = ("phpcs.xml", "phpcs.xml.dist", ".phpcs.xml", ".phpcs.xml.dist")
PHPSTAN_CONFIGS = ("phpstan.neon", "phpstan.neon.dist", "phpstan.dist.neon")
ESLINT_CONFIGS = (".eslintrc.json", ".eslintrc.js", ".eslintrc.yml", ".eslintrc")
STYLELINT_CONFIGS = (".stylelintrc.json", ".stylelintrc", ".stylelintrc.yml")
CSPELL_CONFIGS = (".cspell.json", "cspell.json", ".cspell.config.json")
SYNTH_PHPSTAN_LEVEL = 6

# Best-practice scan: (extensions, regex, message, blocking).
# Blocking entries are high-confidence; the rest go back as warnings that
# Claude has to justify to the user.
SCAN_RULES = [
    (PHP_EXT, r"(?<![\w>$:])eval\s*\(", "eval() is a code-injection risk.", True),
    (PHP_EXT, r"(?<![\w>$:])(shell_exec|passthru|proc_open|popen|system|exec)\s*\(",
     "Shell execution: command-injection risk. Use Symfony Process with an argument array.", True),
    (PHP_EXT, r"\$_(GET|POST|REQUEST|COOKIE|FILES)\b",
     "Superglobal access. Use the Request object from the RequestStack.", True),
    (PHP_EXT, r"(?<![\w>$:])unserialize\s*\((?![^;]*allowed_classes)",
     "unserialize() without allowed_classes: object-injection risk.", True),
    (PHP_EXT, r"(?<![\w>$:])extract\s*\(", "extract() overwrites variables. Use explicit keys.", True),
    (PHP_EXT, r"(?<![\w>$:])(var_dump|print_r|var_export|dpm|dsm|kint|ksm|dd|dump|debug_zval_dump)\s*\(",
     "Debug output left in code.", True),
    (PHP_EXT, r"(?<![\w>$:])(db_query|db_select|db_insert|db_update|db_delete)\s*\(",
     "Removed procedural database API. Inject the database connection.", True),
    (PHP_EXT, r"->query\(\s*['\"][^'\"]*['\"]\s*\.\s*\$",
     "SQL built by string concatenation. Use placeholders.", True),
    (PHP_EXT, r"\bMarkup::create\(\s*\$",
     "Markup::create() on a variable bypasses escaping. Sanitize first or justify.", False),
    (PHP_EXT, r"#markup'\s*=>\s*\$(?!this->t\b)",
     "#markup from a variable: make sure it is sanitized (Xss::filterAdmin, #plain_text).", False),
    (PHP_EXT, r"(phpcs:ignore|phpcs:disable|@codingStandardsIgnore|@phpstan-ignore|@phpstan-ignore-next-line|@psalm-suppress)",
     "A check is being suppressed. Fix the code instead, or tell the user why it cannot be.", False),
    (JS_EXT, r"\bconsole\.(log|debug|dir|trace)\s*\(", "console output left in code.", True),
    (JS_EXT, r"^\s*debugger\s*;?", "debugger statement left in code.", True),
    (JS_EXT, r"(?<![\w.])eval\s*\(", "eval() is a code-injection risk.", True),
    (JS_EXT, r"\.(innerHTML|outerHTML)\s*\+?=(?!=)",
     "innerHTML from data is an XSS risk. Use textContent or Drupal.checkPlain().", False),
    (JS_EXT, r"(eslint-disable|@ts-ignore)",
     "A check is being suppressed. Fix the code instead, or tell the user why it cannot be.", False),
    (CSS_EXT, r"stylelint-disable",
     "A check is being suppressed. Fix the code instead, or tell the user why it cannot be.", False),
    (CSS_EXT, r"!important", "!important: prefer a more specific selector.", False),
    (TWIG_EXT, r"\|\s*raw\b", "|raw disables autoescaping: XSS risk unless the value is already safe markup.", False),
    (TWIG_EXT, r"\{\{\s*dump\(|\{\{\s*kint\(|\{\{\s*devel_", "Debug output left in the template.", True),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def run(argv, cwd=None, timeout=300, stdin=None):
    try:
        p = subprocess.run(argv, cwd=cwd, input=stdin, capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", "not found: %s" % argv[0]
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout


def failure_text(text, limit=400):
    """The informative part of a failed tool run.

    Tools print the exception first and their usage help after it, so the
    first line that names an error beats the end of the output.
    """
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for l in lines:
        if re.search(r"Exception|Error|error:|Fatal|Failed|failed", l):
            return l[:limit]
    return " ".join(lines)[-limit:]


def parse_json(opener, *texts):
    """First JSON object ({) or array ([) in the outputs (tools mix in noise)."""
    for text in texts:
        i = text.find(opener)
        while i != -1:
            try:
                return json.JSONDecoder().raw_decode(text[i:])[0]
            except ValueError:
                i = text.find(opener, i + 1)
    raise ValueError("no JSON in tool output")


def ext_of(path):
    base = os.path.basename(path)
    if base.endswith(".html.twig"):
        return "twig"
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def ancestors(start, stop=None):
    """start, its parent, ... up to stop (inclusive) or the filesystem root."""
    d = start
    while True:
        yield d
        if stop and os.path.realpath(d) == os.path.realpath(stop):
            return
        parent = os.path.dirname(d)
        if parent == d:
            return
        d = parent


def nearest(start, names, stop=None):
    for d in ancestors(start, stop):
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p):
                return p
    return None


def git_root(path):
    rc, out, _ = run(["git", "-C", os.path.dirname(path), "rev-parse", "--show-toplevel"], timeout=20)
    return out.strip() if rc == 0 and out.strip() else None


def changed_lines(path, base="HEAD"):
    """Set of changed line numbers, or None when every line counts."""
    if base is None:
        return None
    root = git_root(path)
    if not root:
        return None
    rc, _, _ = run(["git", "-C", root, "ls-files", "--error-unmatch", "--", path], timeout=20)
    if rc != 0:
        return None  # Untracked: the whole file is new.
    rc, _, _ = run(["git", "-C", root, "rev-parse", "--verify", "-q", base], timeout=20)
    if rc != 0:
        return None
    rc, out, _ = run(["git", "-C", root, "diff", "-U0", "--no-color", "--no-ext-diff",
                      base, "--", path], timeout=60)
    lines = set()
    for m in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", out, re.M):
        start, count = int(m.group(1)), int(m.group(2) or "1")
        lines.update(range(start, start + count))
    return lines


def counts(line, changed):
    return changed is None or (line or 0) in changed or (line or 0) == 0


# ---------------------------------------------------------------------------
# Technology detection
# ---------------------------------------------------------------------------

def _is_site_root(d):
    if not os.path.isfile(os.path.join(d, "composer.json")):
        return None
    for web in _docroot_candidates(d):
        if os.path.isfile(os.path.join(d, web, "core", "lib", "Drupal.php")):
            return web
    return None


def _docroot_candidates(d):
    cands = []
    try:
        with open(os.path.join(d, "composer.json")) as fh:
            data = json.load(fh)
        loc = (data.get("extra", {}).get("drupal-scaffold", {})
               .get("locations", {}).get("web-root"))
        if loc:
            cands.append(loc.strip("./") or ".")
    except (OSError, ValueError, AttributeError):
        pass
    return cands + ["web", "docroot", "html", "."]


def _is_drupal_extension_dir(d):
    try:
        names = os.listdir(d)
    except OSError:
        return False
    for n in names:
        if n.endswith(".info.yml"):
            try:
                with open(os.path.join(d, n)) as fh:
                    if re.search(r"^(core_version_requirement|core)\s*:", fh.read(), re.M):
                        return True
            except OSError:
                pass
    cj = os.path.join(d, "composer.json")
    if os.path.isfile(cj):
        try:
            with open(cj) as fh:
                data = json.load(fh)
            if str(data.get("type", "")).startswith("drupal-"):
                return True
            req = dict(data.get("require", {}), **data.get("require-dev", {}))
            if any(k.startswith("drupal/core") for k in req):
                return True
        except (OSError, ValueError, AttributeError):
            pass
    return False


class Project:
    """A Drupal codebase plus the way to run its tools."""

    _ddev_cache = {}
    _exec_cache = {}

    def __init__(self, tech, site_root=None, docroot=None, ext_root=None):
        self.tech = tech
        self.site_root = site_root
        self.docroot = docroot
        self.ext_root = ext_root
        self.ddev = bool(site_root) and self._ddev_running(site_root)
        self.ddev_down = bool(site_root) and not self.ddev and os.path.isfile(
            os.path.join(site_root, ".ddev", "config.yaml"))
        # Another container runner (docker compose, Lando, ...) when DDEV is
        # not in use: the tools run where the site's PHP and paths are.
        self.exec_prefix, self.exec_down = (None, "")
        if site_root and not self.ddev:
            self.exec_prefix, self.exec_down = self._exec_runner(site_root)
        self.container = self.ddev or bool(self.exec_prefix)
        self.container_root = CONTAINER_ROOT if self.ddev else (
            (setting("DRUPAL_QA_CONTAINER_ROOT") or "/app").rstrip("/") or "/")

    def wait_synced(self, host_path, timeout=20):
        """Wait until the container sees the host's content of host_path.

        DDEV with Mutagen copies host edits into the container with a delay,
        so a check run right after a write can find an old file or none.
        True once the container has the same SHA-1, False after timeout.
        """
        if not self.ddev:
            return True
        try:
            with open(host_path, "rb") as fh:
                want = hashlib.sha1(fh.read()).hexdigest()
        except OSError:
            return True
        deadline = time.time() + timeout
        while True:
            _, out, _ = run(["ddev", "exec", "sha1sum %s 2>/dev/null || true" % shlex.quote(self.tpath(host_path))],
                            cwd=self.site_root, timeout=30)
            if out.split()[:1] == [want]:
                return True
            if time.time() > deadline:
                return False
            time.sleep(0.5)

    def ddev_hint(self):
        """Why a host run may fail when the site's container is not up."""
        if self.exec_down:
            return (" (DRUPAL_QA_EXEC did not answer (%s), so this ran on the host, where "
                    "container-only paths and symlinks do not resolve: start the stack)" % self.exec_down)
        if not self.ddev_down:
            return ""
        return (" (the site's DDEV project is not running, so this ran on the host, where "
                "container-only paths and symlinks do not resolve: ddev start)")

    @classmethod
    def _exec_runner(cls, site_root):
        """(prefix, "") when DRUPAL_QA_EXEC answers, (None, why) when it does not."""
        value = setting("DRUPAL_QA_EXEC")
        if not value:
            return None, ""
        key = (site_root, value)
        if key not in cls._exec_cache:
            try:
                prefix = shlex.split(value)
            except ValueError as e:
                cls._exec_cache[key] = (None, "not a valid command: %s" % e)
                return cls._exec_cache[key]
            rc, out, err = run(prefix + ["sh", "-c", "true"], cwd=site_root, timeout=60)
            cls._exec_cache[key] = (prefix, "") if rc == 0 else (
                None, failure_text(err + "\n" + out, 200) or "exit %d" % rc)
        return cls._exec_cache[key]

    def container_argv(self, command, workdir=None):
        """argv that runs a shell command in the site's container."""
        if self.ddev:
            return ["ddev", "exec"] + (["-d", workdir] if workdir else []) + [command]
        if workdir:
            command = "cd %s && %s" % (shlex.quote(workdir), command)
        return self.exec_prefix + ["sh", "-c", command]

    @property
    def root(self):
        return self.site_root or self.ext_root

    @property
    def key(self):
        return self.root

    @classmethod
    def _ddev_running(cls, site_root):
        if site_root in cls._ddev_cache:
            return cls._ddev_cache[site_root]
        ok = False
        if shutil.which("ddev") and os.path.isfile(os.path.join(site_root, ".ddev", "config.yaml")):
            rc, out, _ = run(["ddev", "describe", "-j"], cwd=site_root, timeout=60)
            if rc == 0:
                try:
                    raw = json.loads(out.strip().splitlines()[-1]).get("raw", {})
                    ok = (raw.get("status") == "running" and
                          os.path.realpath(raw.get("approot", "")) == os.path.realpath(site_root))
                except (ValueError, IndexError, AttributeError):
                    ok = False
        cls._ddev_cache[site_root] = ok
        return ok

    def tpath(self, host_path):
        """Path of a host file as the tool runner sees it."""
        if self.container:
            return self.container_root + "/" + os.path.relpath(host_path, self.site_root)
        return host_path

    def core_dir(self):
        if not self.site_root:
            return None
        return os.path.normpath(os.path.join(self.site_root, self.docroot, "core"))

    def exec(self, argv, timeout=300, cwd=None):
        """Run a command with the project's runner, from cwd (default: root)."""
        if self.container:
            workdir = self.tpath(cwd) if cwd else self.container_root
            return run(self.container_argv(shlex.join(argv), workdir),
                       cwd=self.site_root, timeout=timeout)
        return run(argv, cwd=cwd or self.root, timeout=timeout)

    def write_temp(self, name, content, stable=False):
        """Write a throwaway file where the runner can read it. Never in a repo.

        A stable file keeps its name across runs (and is not removed), so
        tools that cache by config path, such as PHPStan, can reuse the cache.
        """
        if self.container:
            path = "/tmp/claude-qa-%s" % name if stable else "/tmp/claude-qa-%s-%s" % (os.getpid(), name)
            run(self.container_argv("cat > " + shlex.quote(path)), cwd=self.site_root,
                timeout=60, stdin=content)
            return path
        if stable:
            path = os.path.join(tempfile.gettempdir(), "claude-qa-" + name)
            with open(path, "w") as fh:
                fh.write(content)
            return path
        fd, path = tempfile.mkstemp(prefix="claude-qa-", suffix="-" + name)
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
        return path

    def remove_temp(self, path):
        if self.container:
            run(self.container_argv("rm -f " + shlex.quote(path)), cwd=self.site_root, timeout=60)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass

    _tool_cache = {}

    def php_tool(self, name):
        """Command prefix for a Composer binary, or None."""
        key = (self.root, self.container, "php", name)
        if key not in Project._tool_cache:
            Project._tool_cache[key] = self._php_tool(name)
        return Project._tool_cache[key]

    def _php_tool(self, name):
        if self.container:
            rc, _, _ = self.exec(["test", "-x", "vendor/bin/" + name], timeout=60)
            return ["vendor/bin/" + name] if rc == 0 else None
        for base in filter(None, [self.site_root, self.ext_root]):
            p = os.path.join(base, "vendor", "bin", name)
            if os.access(p, os.X_OK):
                return [p]
        if shutil.which(name):
            return [shutil.which(name)]
        for d in ("~/.composer/vendor/bin", "~/.config/composer/vendor/bin"):
            p = os.path.join(os.path.expanduser(d), name)
            if os.access(p, os.X_OK):
                return [p]
        return None

    def vendor_file(self, rel):
        """Runner path of a file under vendor/, or None."""
        for base in filter(None, [self.site_root, self.ext_root]):
            if os.path.isfile(os.path.join(base, "vendor", rel)):
                return self.tpath(os.path.join(base, "vendor", rel))
        return None

    def node_tool(self, name):
        key = (self.root, self.container, "node", name)
        if key not in Project._tool_cache:
            Project._tool_cache[key] = self._node_tool(name)
        return Project._tool_cache[key]

    def _node_tool(self, name):
        core = self.core_dir()
        if not core:
            return None
        p = os.path.join(core, "node_modules", ".bin", name)
        if self.container:
            rc, _, _ = self.exec(["test", "-x", self.tpath(p)], timeout=60)
            return [self.tpath(p)] if rc == 0 else None
        return [p] if os.access(p, os.X_OK) and shutil.which("node") else None

    def drush(self):
        return self.php_tool("drush") if self.site_root else None


def detect(path):
    """Project for a file, or None when it is not part of a Drupal codebase."""
    path = os.path.realpath(path)
    start = os.path.dirname(path)
    for d in ancestors(start):
        web = _is_site_root(d)
        if web:
            return Project("drupal", site_root=d, docroot=web)
    for d in ancestors(start):
        if _is_drupal_extension_dir(d):
            # Climb to the outermost extension dir inside the same git repo.
            top = git_root(path) or d
            return Project("drupal", ext_root=top)
    return None


_CI_CACHE = {}


def ci_project(path):
    """drupal.org CI settings when the file's repo uses the CI templates.

    Returns {"root": repo root, "vars": variables from .gitlab-ci.yml}, or
    None for code that is not a drupal.org contrib project (site code).
    """
    root = git_root(path)
    if not root:
        return None
    if root not in _CI_CACHE:
        result = None
        try:
            with open(os.path.join(root, ".gitlab-ci.yml")) as fh:
                text = fh.read()
            if "include.drupalci.main.yml" in text:
                result = {"root": root, "vars": _ci_variables(text)}
        except OSError:
            pass
        _CI_CACHE[root] = result
    return _CI_CACHE[root]


def _ci_variables(text):
    """Top-level `variables:` of a .gitlab-ci.yml (plain string values)."""
    found, inside = {}, False
    for line in text.splitlines():
        if re.match(r"^variables:\s*$", line):
            inside = True
            continue
        if inside and re.match(r"^\S", line) and not line.startswith("#"):
            inside = False
        m = re.match(r"^  ([A-Z_][A-Z0-9_]*):\s*(.*?)\s*$", line) if inside else None
        if m:
            value = m.group(2)
            q = re.match(r"^(['\"])(.*)\1(\s+#.*)?$", value)
            if q:
                value = q.group(2)
            else:
                value = re.sub(r"\s+#.*$", "", value).strip()  # Trailing YAML comment.
            found[m.group(1)] = value
    return found


def ci_php_version():
    """PHP major.minor the CI toolchain is pinned to, or None."""
    try:
        with open(os.path.join(TOOLCHAIN, "composer.json")) as fh:
            full = json.load(fh).get("config", {}).get("platform", {}).get("php", "")
    except (OSError, ValueError, AttributeError):
        return None
    m = re.match(r"(\d+\.\d+)", str(full))
    return m.group(1) if m else None


_PHP_CI = {}


def php_ci():
    """PHP binary for the CI toolchain, or None when none is installed.

    DRUPAL_QA_PHP_CI wins as given. Otherwise the first candidate whose
    version matches the toolchain's pinned minor version: Homebrew's
    versioned formula (Apple silicon, then Intel), phpX.Y on $PATH, then
    plain php on $PATH.
    """
    if "bin" in _PHP_CI:
        return _PHP_CI["bin"]
    chosen = None
    explicit = os.environ.get("DRUPAL_QA_PHP_CI")
    want = ci_php_version()
    if explicit:
        chosen = explicit if os.access(explicit, os.X_OK) else None
    elif want:
        candidates = ["/opt/homebrew/opt/php@%s/bin/php" % want,
                      "/usr/local/opt/php@%s/bin/php" % want,
                      shutil.which("php" + want), shutil.which("php")]
        for c in candidates:
            if not c or not os.access(c, os.X_OK):
                continue
            rc, out, _ = run([c, "-r", "echo PHP_MAJOR_VERSION . '.' . PHP_MINOR_VERSION;"], timeout=20)
            if rc == 0 and out.strip() == want:
                chosen = c
                break
    _PHP_CI["bin"] = chosen
    return chosen


def ci_toolchain_problem():
    """Why the CI toolchain cannot run, or None when it can."""
    problems = []
    if not os.path.isfile(os.path.join(TOOLCHAIN, "vendor", "bin", "phpcs")):
        problems.append("toolchain not installed (composer install in %s)" % TOOLCHAIN)
    if not php_ci():
        if os.environ.get("DRUPAL_QA_PHP_CI"):
            problems.append("DRUPAL_QA_PHP_CI is not an executable: %s" % os.environ["DRUPAL_QA_PHP_CI"])
        else:
            problems.append("no PHP %s binary (install it, or set DRUPAL_QA_PHP_CI)" % (ci_php_version() or "?"))
    return "; ".join(problems) or None


def lintable(path):
    """A file of ours, in a language the gate checks (not vendor, contrib, core)."""
    if not os.path.isfile(path):
        return False
    if any(s in path for s in ("/vendor/", "/node_modules/", "/modules/contrib/",
                               "/themes/contrib/", "/profiles/contrib/", "/libraries/",
                               "/dist/", "/build/", "/sites/default/files/", "/.git/")):
        return False
    if re.search(r"/(web|docroot|html)/core/", path) or re.search(r"\.min\.(js|css)$", path):
        return False
    return ext_of(path) in SPELL_EXT


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------

class Report:
    def __init__(self):
        self.errors = []    # Blocking.
        self.warnings = []  # Must be justified, do not block.
        self.notrun = []    # Checks that could not run.
        self.ran = []

    def err(self, path, line, tool, msg):
        self.errors.append("%s:%s [%s] %s" % (path, line or 1, tool, msg))

    def warn(self, path, line, tool, msg):
        self.warnings.append("%s:%s [%s] %s" % (path, line or 1, tool, msg))

    def summary(self):
        """Counts for the metrics log: findings per tool, warnings, not run."""
        tools = {}
        for e in self.errors:
            m = re.search(r" \[([^\]]+)\] ", e)
            if m:
                tools[m.group(1)] = tools.get(m.group(1), 0) + 1
        return {"errors": tools, "warnings": len(self.warnings), "notrun": len(self.notrun),
                "notrun_tools": sorted({n.split(":")[0].split(" (")[0] for n in self.notrun})}

    def skip(self, tool, why):
        entry = "%s: %s" % (tool, why)
        if entry not in self.notrun:
            self.notrun.append(entry)

    def text(self, title):
        out = [title]
        if self.errors:
            out.append("\nERRORS (must be fixed; only changed lines count):")
            out += ["  " + e for e in self.errors[:80]]
            if len(self.errors) > 80:
                out.append("  ... and %d more" % (len(self.errors) - 80))
        if self.warnings:
            out.append("\nWARNINGS (fix, or tell the user why the code needs it):")
            out += ["  " + w for w in self.warnings[:40]]
        if self.notrun:
            out.append("\nNOT RUN (say so in your report; never call these checks clean):")
            out += ["  " + n for n in self.notrun]
        if self.ran:
            out.append("\nRan: " + ", ".join(sorted(set(self.ran))))
        return "\n".join(out)


def rel(project, path):
    return os.path.relpath(path, project.root)


# ---------------------------------------------------------------------------
# Per-file checks
# ---------------------------------------------------------------------------

def check_php_syntax(project, path, rep):
    if project.container:
        rc, out, err = project.exec(["php", "-l", project.tpath(path)], timeout=60)
    elif shutil.which("php"):
        rc, out, err = run(["php", "-l", path], timeout=60)
    else:
        rep.skip("php -l", "no PHP binary")
        return
    text = out + "\n" + err
    if rc == 0:
        rep.ran.append("php -l")
    elif "Parse error" in text or "Fatal error" in text:
        # Only a parse failure is a syntax error; "Could not open input file"
        # or a runner failure says nothing about the code.
        rep.ran.append("php -l")
        m = re.search(r"on line (\d+)", text)
        rep.err(rel(project, path), m.group(1) if m else 1, "php -l",
                next((l.strip() for l in text.splitlines() if "error" in l.lower()), "syntax error"))
    else:
        rep.skip("php -l", "could not run: " + failure_text(text) + project.ddev_hint())


def check_yaml_syntax(project, path, rep):
    autoload = project.vendor_file("autoload.php")
    if not autoload:
        rep.skip("YAML syntax", "no vendor/autoload.php with symfony/yaml")
        return
    if not project.container and not shutil.which("php"):
        rep.skip("YAML syntax", "no PHP binary")
        return
    # PARSE_CUSTOM_TAGS like Drupal's own parser (services use !tagged_iterator).
    code = ("require '%s'; "
            "try { Symfony\\Component\\Yaml\\Yaml::parseFile('%s', Symfony\\Component\\Yaml\\Yaml::PARSE_CUSTOM_TAGS); } "
            "catch (Throwable $e) { fwrite(STDERR, $e->getMessage()); exit(1); }"
            % (autoload, project.tpath(path)))
    rc, out, err = project.exec(["php", "-r", code], timeout=60)
    rep.ran.append("yaml")
    if rc != 0:
        m = re.search(r"line (\d+)", err)
        rep.err(rel(project, path), m.group(1) if m else 1, "yaml", err.strip()[:300] or "invalid YAML")


def check_twig_syntax(project, path, rep):
    drush = project.drush()
    if not drush or not project.ddev:
        rep.skip("Twig syntax", "needs a running DDEV site with Drush")
        return
    code = ("$t = \\Drupal::service('twig'); $f = '%s'; "
            "try { $t->parse($t->tokenize(new \\Twig\\Source(file_get_contents($f), basename($f), $f))); } "
            "catch (\\Twig\\Error\\Error $e) { echo 'TWIGERR:' . $e->getTemplateLine() . ':' . $e->getRawMessage(); }"
            % project.tpath(path))
    rc, out, err = project.exec(drush + ["php:eval", code], timeout=120)
    if rc != 0 and "TWIGERR" not in out:
        rep.skip("Twig syntax", "drush php:eval failed: " + (err.strip().splitlines() or ["?"])[-1][:200])
        return
    rep.ran.append("twig")
    m = re.search(r"TWIGERR:(-?\d+):(.*)", out, re.S)
    if m:
        rep.err(rel(project, path), max(int(m.group(1)), 1), "twig", m.group(2).strip()[:300])


def check_phpcs(project, path, changed, rep):
    ci = ci_project(path)
    if ci:
        if ci["vars"].get("SKIP_PHPCS") == "1":
            rep.ran.append("phpcs skipped (SKIP_PHPCS=1, as in CI)")
            return
        problem = ci_toolchain_problem()
        if problem:
            rep.skip("phpcs (CI toolchain)", problem)
            return
        # CI: the first of .phpcs.xml.dist, .phpcs.xml, phpcs.xml.dist,
        # phpcs.xml in the project root, else the template's default.
        std = next((os.path.join(ci["root"], n) for n in
                    (".phpcs.xml.dist", ".phpcs.xml", "phpcs.xml.dist", "phpcs.xml")
                    if os.path.isfile(os.path.join(ci["root"], n))),
                   os.path.join(CI_DIR, "phpcs.xml.dist"))
        argv = [php_ci(), os.path.join(TOOLCHAIN, "vendor", "bin", "phpcs"), "--report=json", "-q",
                "--standard=" + std] + shlex.split(ci["vars"].get("_PHPCS_EXTRA", "")) + [path]
        rc, out, err = run(argv, cwd=ci["root"], timeout=180)
        label = "phpcs (CI toolchain, %s)" % os.path.basename(std)
    else:
        tool = project.php_tool("phpcs")
        if not tool:
            rep.skip("phpcs", "not installed (composer require --dev drupal/coder)")
            return
        std = nearest(os.path.dirname(path), PHPCS_CONFIGS, project.root)
        standard = project.tpath(std) if std else "Drupal,DrupalPractice"
        argv = tool + ["--report=json", "-q", "--standard=" + standard,
                       "--extensions=" + PHPCS_EXTENSIONS, project.tpath(path)]
        rc, out, err = project.exec(argv, timeout=180)
        label = "phpcs (%s)" % (os.path.basename(std) if std else "Drupal,DrupalPractice")
    try:
        data = parse_json("{", out)
    except ValueError:
        rep.skip("phpcs", "could not run: " + failure_text(err + "\n" + out) + project.ddev_hint())
        return
    rep.ran.append(label)
    for fdata in data.get("files", {}).values():
        for m in fdata.get("messages", []):
            if counts(m.get("line"), changed):
                rep.err(rel(project, path), m.get("line"), "phpcs",
                        "%s (%s)%s" % (m.get("message"), m.get("source"),
                                       " [phpcbf can fix]" if m.get("fixable") else ""))


def _lint_config(project, path, names, core_default):
    """Project config when the tool can resolve it, else core's."""
    under_docroot = project.site_root and os.path.realpath(path).startswith(
        os.path.realpath(os.path.join(project.site_root, project.docroot)) + os.sep)
    own = nearest(os.path.dirname(path), names, project.root)
    if own and under_docroot and os.path.dirname(own) != os.path.join(project.site_root, project.docroot):
        return own
    core = project.core_dir()
    cfg = os.path.join(core, core_default) if core else None
    return cfg if cfg and os.path.isfile(cfg) else None


def _ci_tool_config(project, ci, filename, core_default):
    """The project's lint config with its core `extends` pointed at real core.

    In CI the project sits in web/modules/custom/<name>, so a config that
    extends ../../../core/... resolves there; anywhere else it would not.
    Returns a runner path, or core's default config.
    """
    core = project.core_dir()
    own = os.path.join(ci["root"], filename)
    if not os.path.isfile(own):
        return project.tpath(os.path.join(core, core_default))
    try:
        with open(own) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return project.tpath(os.path.join(core, core_default))

    def fix(entry):
        if isinstance(entry, str) and entry.startswith(".") and "core/" in entry:
            return project.tpath(os.path.join(core, entry.split("core/", 1)[1]))
        return entry

    ext = data.get("extends")
    data["extends"] = [fix(e) for e in ext] if isinstance(ext, list) else fix(ext)
    if data["extends"] is None:
        del data["extends"]
    key = hashlib.sha1((ci["root"] + filename).encode()).hexdigest()[:12]
    return project.write_temp("%s-%s" % (key, filename.lstrip(".")), json.dumps(data), stable=True)


def check_eslint(project, path, changed, rep):
    tool = project.node_tool("eslint")
    if not tool:
        rep.skip("eslint", "core's JS tools are not installed (yarn install in core/)")
        return
    ci = ci_project(path)
    if ci:
        if ci["vars"].get("SKIP_ESLINT") == "1":
            rep.ran.append("eslint skipped (SKIP_ESLINT=1, as in CI)")
            return
        # As drupal.org CI: .js and .yml, core's passing config unless the
        # project has its own, the project's .eslintignore, _ESLINT_EXTRA.
        cfg_t = _ci_tool_config(project, ci, ".eslintrc.json", ".eslintrc.passing.json")
        argv = tool + ["--no-eslintrc", "-c", cfg_t, "--resolve-plugins-relative-to",
                       project.tpath(project.core_dir()), "--ext", ".js,.yml",
                       "--ignore-pattern", "*.es6.js", "-f", "json"]
        if os.path.isfile(os.path.join(ci["root"], ".eslintignore")):
            argv += ["--ignore-path", project.tpath(os.path.join(ci["root"], ".eslintignore"))]
        argv += shlex.split(ci["vars"].get("_ESLINT_EXTRA", "--quiet")) + [project.tpath(path)]
        rc, out, err = project.exec(argv, timeout=180, cwd=ci["root"])
        label = "eslint (CI config)"
    else:
        if ext_of(path) not in JS_EXT:
            return
        cfg = _lint_config(project, path, ESLINT_CONFIGS, ".eslintrc.passing.json")
        if not cfg:
            rep.skip("eslint", "no ESLint config")
            return
        argv = tool + ["--no-eslintrc", "-c", project.tpath(cfg), "--resolve-plugins-relative-to",
                       project.tpath(project.core_dir()), "--no-ignore", "-f", "json", project.tpath(path)]
        rc, out, err = project.exec(argv, timeout=180)
        label = "eslint"
    try:
        data = parse_json("[", out)
    except ValueError:
        rep.skip("eslint", "could not run: " + (err or out).strip()[:300])
        return
    rep.ran.append(label)
    for f in data:
        for m in f.get("messages", []):
            if m.get("severity") == 2 and (m.get("fatal") or counts(m.get("line"), changed)):
                rep.err(rel(project, path), m.get("line"), "eslint",
                        "%s (%s)" % (m.get("message"), m.get("ruleId")))


def check_stylelint(project, path, changed, rep):
    tool = project.node_tool("stylelint")
    if not tool:
        rep.skip("stylelint", "core's JS tools are not installed (yarn install in core/)")
        return
    ci = ci_project(path)
    if ci:
        if ci["vars"].get("SKIP_STYLELINT") == "1":
            rep.ran.append("stylelint skipped (SKIP_STYLELINT=1, as in CI)")
            return
        cfg_t = _ci_tool_config(project, ci, ".stylelintrc.json", ".stylelintrc.json")
        argv = tool + ["--config", cfg_t, "--config-basedir", project.tpath(project.core_dir()),
                       "-f", "json"]
        if os.path.isfile(os.path.join(ci["root"], ".stylelintignore")):
            argv += ["--ignore-path", project.tpath(os.path.join(ci["root"], ".stylelintignore"))]
        argv += shlex.split(ci["vars"].get("_STYLELINT_EXTRA", "")) + [project.tpath(path)]
        rc, out, err = project.exec(argv, timeout=180, cwd=ci["root"])
        label = "stylelint (CI config)"
    else:
        cfg = _lint_config(project, path, STYLELINT_CONFIGS, ".stylelintrc.json")
        if not cfg:
            rep.skip("stylelint", "no Stylelint config")
            return
        argv = tool + ["--config", project.tpath(cfg), "--config-basedir",
                       project.tpath(project.core_dir()), "-f", "json", project.tpath(path)]
        rc, out, err = project.exec(argv, timeout=180)
        label = "stylelint"
    try:
        data = parse_json("[", out, err)  # Stylelint 16 reports on stderr.
    except ValueError:
        rep.skip("stylelint", "could not run: " + (err or out).strip()[:300])
        return
    rep.ran.append(label)
    for f in data:
        for w in f.get("warnings", []):
            if w.get("severity") == "error" and counts(w.get("line"), changed):
                rep.err(rel(project, path), w.get("line"), "stylelint", w.get("text"))


def check_scan(project, path, changed, rep):
    ext = ext_of(path)
    try:
        with open(path, errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return
    rep.ran.append("best-practice scan")
    is_test = "/tests/" in path
    for i, line in enumerate(lines, 1):
        if not counts(i, changed):
            continue
        stripped = line.strip()
        for exts, rx, msg, blocking in SCAN_RULES:
            if ext not in exts:
                continue
            if exts is PHP_EXT and stripped.startswith(("*", "//", "#", "/*")) and "ignore" not in rx and "phpstan" not in rx:
                continue
            if is_test and ("Debug output" in msg or "Superglobal" in msg):
                continue
            if re.search(rx, line):
                (rep.err if blocking else rep.warn)(rel(project, path), i, "practice", msg)
    if ext in PHP_EXT:
        text = "\n".join(lines)
        if "/src/" in path and not is_test:
            for i, line in enumerate(lines, 1):
                if counts(i, changed) and re.search(r"\\Drupal::(?!VERSION|CORE_|MAINTENANCE)", line) \
                        and not line.strip().startswith(("*", "//")):
                    rep.err(rel(project, path), i, "practice",
                            "\\Drupal:: in a class under src/. Inject the service through the constructor.")
        if re.search(r"->(getQuery|getAggregateQuery)\(", text) and "accessCheck(" not in text:
            for i, line in enumerate(lines, 1):
                if counts(i, changed) and re.search(r"->(getQuery|getAggregateQuery)\(", line):
                    rep.err(rel(project, path), i, "practice",
                            "Entity query without ->accessCheck(). Required since Drupal 10.")


def check_file(project, path, changed, rep):
    ext = ext_of(path)
    if not project.wait_synced(path):
        rep.skip("checks in DDEV", "%s: the container did not get the edit within 20s "
                 "(DDEV file sync); the commit gate checks it again" % rel(project, path))
        check_scan(project, path, changed, rep)
        return
    if ext in PHP_EXT:
        check_php_syntax(project, path, rep)
        check_phpcs(project, path, changed, rep)
    elif ext in YAML_EXT:
        check_yaml_syntax(project, path, rep)
        check_phpcs(project, path, changed, rep)
        if ci_project(path):
            check_eslint(project, path, changed, rep)  # drupal.org CI lints .yml too.
    elif ext in JS_EXT:
        check_eslint(project, path, changed, rep)
    elif ext in CSS_EXT:
        check_stylelint(project, path, changed, rep)
    elif ext in TWIG_EXT:
        check_twig_syntax(project, path, rep)
    check_scan(project, path, changed, rep)


# ---------------------------------------------------------------------------
# Batch checks: PHPStan and cspell
# ---------------------------------------------------------------------------

def _phpstan_config(project, path):
    cfg = nearest(os.path.dirname(path), PHPSTAN_CONFIGS, project.root)
    return cfg


def _outside_docroot_scan_dirs(project, files):
    """src/ and tests/src/ of extensions edited outside the site's docroot.

    A git worktree of a module kept next to the site (for example
    worktrees/<module>-<issue>) is not discovered by phpstan-drupal, which
    loads the module from the docroot instead. Scanning the worktree's own
    folders lets PHPStan find what the worktree adds (new classes,
    constants). Members added to a class that also exists in the docroot
    copy can still resolve against that copy.
    """
    if not project.site_root:
        return []
    docroot = os.path.realpath(os.path.join(project.site_root, project.docroot)) + os.sep
    dirs = []
    for f in files:
        ext = extension_root(f, project.root)
        if not ext or os.path.realpath(ext).startswith(docroot):
            continue
        for sub in ("src", os.path.join("tests", "src")):
            d = os.path.join(ext, sub)
            if os.path.isdir(d) and project.tpath(d) not in dirs:
                dirs.append(project.tpath(d))
    return dirs


def _phpstan_wrapper(project, cfg, scan_dirs=()):
    """Config text: the project's own config plus the Drupal extensions it lacks."""
    drupal_ext = project.vendor_file("mglaman/phpstan-drupal/extension.neon")
    if not cfg and not drupal_ext:
        return None
    installer = project.vendor_file("phpstan/extension-installer/composer.json")
    extras = [x for x in (
        drupal_ext,
        project.vendor_file("mglaman/phpstan-drupal/rules.neon"),
        project.vendor_file("phpstan/phpstan-deprecation-rules/rules.neon"),
        project.vendor_file("phpstan/phpstan-phpunit/extension.neon"),
        project.vendor_file("phpstan/phpstan-phpunit/rules.neon"),
    ) if x] if not installer else []
    own = ""
    if cfg:
        try:
            with open(cfg) as fh:
                own = fh.read()
        except OSError:
            pass
    includes = ([project.tpath(cfg)] if cfg else []) + [
        x for x in extras if x.split("/vendor/")[-1] not in own]
    lines = (["includes:"] + ["  - " + i for i in includes]) if includes else []
    params = []
    if not cfg:
        params += ["  level: %d" % SYNTH_PHPSTAN_LEVEL]
    if project.site_root and drupal_ext and "drupal_root" not in own:
        params += ["  drupal:", "    drupal_root: " + project.tpath(
            os.path.join(project.site_root, project.docroot))]
    if scan_dirs:
        params += ["  scanDirectories:"] + ["    - " + d for d in scan_dirs]
    if params:
        lines += ["parameters:"] + params
    return "\n".join(lines) + "\n"


def _phpstan_analyse(project, tool, wrapper, tpaths):
    argv = tool + ["analyse", "--no-progress", "--memory-limit=2G", "--error-format=json",
                   "-c", wrapper] + tpaths
    rc, out, err = project.exec(argv, timeout=540)
    try:
        return parse_json("{", out), None
    except ValueError:
        return None, failure_text(err + "\n" + out)


def _messages_by_file(data, tpath_to_host):
    """{host file: [message dicts]} from PHPStan's JSON."""
    result = {}
    files = data.get("files") or {}
    # PHP encodes an empty array as [], so a run without file errors sends
    # "files": [] instead of {}.
    if not isinstance(files, dict):
        files = {}
    for tpath, fdata in files.items():
        host = tpath_to_host.get(tpath) or next(
            (h for t, h in tpath_to_host.items() if tpath.endswith(t)), None)
        if host:
            result.setdefault(host, []).extend(fdata.get("messages", []))
    return result


def _stage_base_copies(project, files, bases, key):
    """Copy each file's base revision where the runner can read it.

    Returns {runner path of the copy: host file}. The copies keep their path
    relative to the project root and never land in a repository. The folder is
    stable per project and session, so PHPStan's result cache stays valid
    between turns; it is emptied before every use.
    """
    staged, members = {}, []
    sid = hashlib.sha1(CURRENT_SID.encode()).hexdigest()[:8]
    if project.container:
        tmp = "/tmp/claude-qa-base-%s-%s" % (key, sid)
    else:
        tmp = os.path.join(tempfile.gettempdir(), "claude-qa-base-%s-%s" % (key, sid))
    for f in files:
        base = bases.get(f)
        root = git_root(f)
        if not base or not root:
            continue
        rc, content, _ = run(["git", "-C", root, "show",
                              "%s:%s" % (base, os.path.relpath(f, root))], timeout=60)
        if rc != 0:
            continue  # New file: nothing to compare with.
        relpath = os.path.relpath(f, project.root)
        staged[tmp + "/" + relpath] = f
        members.append((relpath, content.encode()))
    if not members:
        return staged
    if project.container:
        # A tar stream on stdin: file contents never hit the command line.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for relpath, data in members:
                info = tarfile.TarInfo(relpath)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        q = shlex.quote(tmp)
        subprocess.run(project.container_argv("rm -rf %s && mkdir -p %s && tar -x -C %s" % (q, q, q)),
                       cwd=project.site_root, input=buf.getvalue(), capture_output=True, timeout=120)
    else:
        shutil.rmtree(tmp, ignore_errors=True)
        for relpath, data in members:
            dest = os.path.join(tmp, relpath)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(data)
    return staged


def check_phpstan(project, files, changed_map, rep, bases=None):
    """PHPStan errors on changed lines that the base revision did not have.

    The base revision is analysed in the same environment, so findings that
    come from the environment (a worktree whose module is also installed as
    contrib, a different PHPStan version) cancel out, as with a baseline.
    """
    bases = bases or {}
    php_files = [f for f in files if ext_of(f) in PHP_EXT]
    if not php_files:
        return
    tool = project.php_tool("phpstan")
    if not tool:
        rep.skip("phpstan", "not installed (composer require --dev phpstan/phpstan mglaman/phpstan-drupal)")
        return
    groups = {}
    for f in php_files:
        groups.setdefault(_phpstan_config(project, f), []).append(f)
    for cfg, group in groups.items():
        text = _phpstan_wrapper(project, cfg, _outside_docroot_scan_dirs(project, group))
        if text is None:
            rep.skip("phpstan", "no phpstan.neon and phpstan-drupal is not installed")
            continue
        # Stable names per project and config: PHPStan keeps its result cache
        # in tmpDir and reuses it when the config and files are unchanged.
        key = hashlib.sha1(("%s|%s" % (project.root, cfg)).encode()).hexdigest()[:12]
        if "tmpDir" not in text:
            cache_dir = ("/tmp" if project.container else tempfile.gettempdir()) + "/claude-qa-phpstan-cache-" + key
            text = text.replace("parameters:\n", "parameters:\n  tmpDir: %s\n" % cache_dir, 1) \
                if "parameters:\n" in text else text + "parameters:\n  tmpDir: %s\n" % cache_dir
        wrapper = project.write_temp("phpstan-%s.neon" % key, text, stable=True)
        staged, base_data = {}, None
        data, failure = _phpstan_analyse(project, tool, wrapper, [project.tpath(f) for f in group])
        if data is not None and any(bases.get(f) for f in group):
            staged = _stage_base_copies(project, group, bases, key)
            if staged:
                base_data = _phpstan_analyse(project, tool, wrapper, list(staged))[0]
        if data is None:
            rep.skip("phpstan", "could not run: " + failure + project.ddev_hint())
            continue
        label = os.path.basename(cfg) if cfg else "synthesized level %d" % SYNTH_PHPSTAN_LEVEL
        if ci_project(group[0]):
            # phpstan-drupal 2.4 (CI) finds Drupal only inside its own Composer
            # project, so a separate CI toolchain cannot run it: the site's
            # PHPStan runs instead, and its version may differ from CI's.
            label += ", site toolchain, not the CI one"
        rep.ran.append("phpstan (%s%s)" % (label, ", new errors only" if base_data else ""))
        for e in data.get("errors", []):
            rep.skip("phpstan", "analysis error: " + str(e)[:300])
        current = _messages_by_file(data, {project.tpath(f): f for f in group})
        before = _messages_by_file(base_data, staged) if base_data else {}
        for host, messages in current.items():
            known = {}
            for m in before.get(host, []):
                k = (m.get("identifier"), m.get("message"))
                known[k] = known.get(k, 0) + 1
            for m in messages:
                k = (m.get("identifier"), m.get("message"))
                if known.get(k):
                    known[k] -= 1
                    continue
                if counts(m.get("line"), changed_map.get(host)):
                    rep.err(rel(project, host), m.get("line"), "phpstan",
                            "%s (%s)" % (m.get("message"), m.get("identifier", "")))


def check_cspell(project, files, changed_map, rep):
    files = [f for f in files if ext_of(f) in SPELL_EXT]
    if not files:
        return
    tool = project.node_tool("cspell")
    if not tool:
        rep.skip("cspell", "core's JS tools are not installed (yarn install in core/)")
        return
    for root_key, group in _group_by_git_root(files).items():
        ci = ci_project(group[0])
        extra, cwd = [], None
        if ci:
            if ci["vars"].get("SKIP_CSPELL") == "1":
                rep.ran.append("cspell skipped (SKIP_CSPELL=1, as in CI)")
                continue
            conf = _cspell_ci_config(project, ci)
            extra = shlex.split(ci["vars"].get("_CSPELL_EXTRA", ""))
            cwd, label = ci["root"], "cspell (CI config)"
        else:
            own = nearest(os.path.dirname(group[0]), CSPELL_CONFIGS, root_key)
            conf = {"version": "0.2", "import": [project.tpath(own or os.path.join(project.core_dir(), ".cspell.json"))]}
            words = nearest(os.path.dirname(group[0]), (".cspell-project-words.txt",), root_key)
            conf["words"] = _machine_name_words(root_key)
            if words:
                conf["dictionaryDefinitions"] = [{"name": "project-words", "path": project.tpath(words),
                                                  "addWords": True}]
                conf["dictionaries"] = ["project-words"]
            label = "cspell"
        cfg = project.write_temp("cspell.json", json.dumps(conf))
        try:
            argv = tool + ["--no-progress", "--no-summary", "--no-must-find-files", "--no-gitignore",
                           "-c", cfg] + extra + [project.tpath(f) for f in group]
            rc, out, err = project.exec(argv, timeout=300, cwd=cwd)
        finally:
            project.remove_temp(cfg)
        if rc not in (0, 1):
            rep.skip("cspell", "could not run: " + (err or out).strip()[:300])
            continue
        rep.ran.append(label)
        by_tpath = {project.tpath(f): f for f in group}
        for line in (out + "\n" + err).splitlines():
            m = re.match(r"^(.*?):(\d+):(\d+) - (.*)$", line.strip())
            if not m:
                continue
            host = by_tpath.get(m.group(1)) or next(
                (h for t, h in by_tpath.items() if t.endswith(m.group(1).lstrip("."))), None)
            if host and counts(int(m.group(2)), changed_map.get(host)):
                rep.err(rel(project, host), m.group(2), "cspell", m.group(4))


def setting(name):
    """An environment value, else the project's settings `env` block, else None.

    Read from .claude/settings.local.json and .claude/settings.json too, so
    a project can turn a feature on for the hook without relying on how the
    agent passes its environment to hooks.
    """
    if os.environ.get(name) is not None:
        return os.environ[name]
    pdir = os.environ.get("CLAUDE_PROJECT_DIR")
    if not pdir:
        return None
    for fname in ("settings.local.json", "settings.json"):
        try:
            with open(os.path.join(pdir, ".claude", fname)) as fh:
                env = json.load(fh).get("env") or {}
            if name in env:
                return str(env[name])
        except (OSError, ValueError, AttributeError):
            pass
    return None


def extension_root(path, stop):
    """The nearest folder at or above path's folder with a *.info.yml file."""
    for d in ancestors(os.path.dirname(path), stop):
        try:
            if any(n.endswith(".info.yml") for n in os.listdir(d)):
                return d
        except OSError:
            pass
    return None


def check_tests(project, files, rep, budget):
    """Unit and Kernel tests of every extension that has edited files.

    Opt-in: DRUPAL_QA_TESTS=1. DRUPAL_QA_TEST_CMD replaces the runner, a
    shell command run from the project root where {tests} becomes one tests
    folder, relative to that root (for example `ddev worktree-test 123
    {tests}`). Without it, core's PHPUnit config runs through the project's
    runner (DDEV when it is up). One run per folder, all within budget
    seconds. Returns the seconds left.
    """
    dirs = []
    for f in files:
        ext = extension_root(f, project.root)
        for kind in ("Unit", "Kernel"):
            d = os.path.join(ext, "tests", "src", kind) if ext else None
            if d and os.path.isdir(d) and d not in dirs:
                dirs.append(d)
    if not dirs:
        return budget
    template = setting("DRUPAL_QA_TEST_CMD")
    phpunit = None
    if not template:
        phpunit = project.php_tool("phpunit")
        core_cfg = os.path.join(project.core_dir() or "", "phpunit.xml.dist")
        if not project.site_root or not phpunit or not os.path.isfile(core_cfg):
            rep.skip("phpunit", "needs a Drupal site with vendor/bin/phpunit and core/phpunit.xml.dist, "
                     "or DRUPAL_QA_TEST_CMD")
            return budget
    for d in dirs:
        relpath = os.path.relpath(d, project.root)
        if budget <= 5:
            rep.skip("phpunit %s" % relpath, "time budget used up (DRUPAL_QA_TESTS_TIMEOUT)")
            continue
        started = time.time()
        if template:
            cmd = template.replace("{tests}", shlex.quote(relpath))
            rc, out, err = run(["/bin/sh", "-c", cmd], cwd=project.root, timeout=int(budget))
            label = "phpunit (%s)" % template.split("{tests}")[0].strip()
        else:
            argv = phpunit + ["-c", project.tpath(os.path.join(project.core_dir(), "phpunit.xml.dist")),
                              project.tpath(d)]
            rc, out, err = project.exec(argv, timeout=int(budget))
            label = "phpunit (core config)"
        budget -= time.time() - started
        text = (out + "\n" + err).strip()
        if rc == 124:
            rep.skip("phpunit %s" % relpath, "timed out (DRUPAL_QA_TESTS_TIMEOUT)")
        elif rc == 127:
            rep.skip("phpunit %s" % relpath, "runner not found: " + err.strip()[:200])
        elif rc != 0 and "No tests executed" not in text:
            rep.ran.append(label)
            tail = "\n    ".join(text.splitlines()[-30:])
            rep.err(relpath, 1, "phpunit", "tests fail (exit %d):\n    %s" % (rc, tail))
        else:
            rep.ran.append(label)
    return budget


CSPELL_CI_WORDS = [
    "lando", "ddev", "endapply", "nightwatchjs", "testgroup", "testgroups", "backlinks", "mdhash",
    "uploaders", "vocabs", "curlopt", "returntransfer", "curle", "customrequest", "failonerror",
    "postfields", "followlocation", "colourdefinitionsniff", "seletorsingleline",
    "teamplatespacingaftercomment", "tforvalue", "trhowscommentindentation",
    "unecessaryfiledeclaration", "blocklisted", "flagwords", "mkdocs", "autorun", "runtests", "dcms",
    "browsertest", "chromedriver", "dockerhub", "drupalorg", "drush", "simpletest", "minwordlength",
    "iid", "xdg",
]
CSPELL_CI_DICTIONARIES = [
    "companies", "fonts", "html", "php", "softwareTerms", "misc", "typescript", "node", "css", "bash",
    "filetypes", "npm", "lorem-ipsum", "sql", "fullstack",
]


def _ci_list(value):
    value = re.sub(r"[\"' ]", "", value or "")
    return [v for v in value.split(",") if v]


def _cspell_ci_config(project, ci):
    """The cspell config drupal.org CI builds (gitlab_templates prepare-cspell.php)."""
    root, v = ci["root"], ci["vars"]
    own = os.path.join(root, ".cspell.json")
    with open(own if os.path.isfile(own) else os.path.join(CI_DIR, "cspell.json")) as fh:
        conf = json.load(fh)
    non_project = [project.docroot or "web", "vendor", "node_modules", ".git", "recipes"]
    ignore_files = ["*.patch", "*.svg", "*_ignore_*", "build.env", "get-file-via-curl.sh",
                    "_cspell_unrecognized_words.txt", "_cspell_updated_project_words.txt"]
    ignore_standard = ["**/.*.json", "package.json", "yarn.lock", "phpstan*", ".*ignore"]
    # CI_PROJECT_NAME up to the first "-": the issue fork suffix goes away.
    parts = os.path.basename(root).split("-")[0].split("_")
    for d, dirs, names in os.walk(root):
        rel_d = os.path.relpath(d, root)
        if rel_d.split(os.sep)[0] in non_project:
            dirs[:] = []
            continue
        for n in names:
            if n.endswith(".info.yml"):
                parts += n[:-len(".info.yml")].split("_")
            if n.split(".")[0].lower() in ("license", "copyright", "maintainers", "changelog", "composer"):
                ignore_standard.append("./" + os.path.normpath(os.path.join(rel_d, n)))
    conf["words"] = list(dict.fromkeys(w for w in (conf.get("words") or []) + _ci_list(v.get("_CSPELL_WORDS"))
                                       + parts + CSPELL_CI_WORDS if w))
    flags = _ci_list(v.get("_CSPELL_FLAGWORDS"))
    if flags:
        remove = {f[1:] for f in flags if f.startswith("-")}
        conf["flagWords"] = list(dict.fromkeys(
            [f for f in conf.get("flagWords") or [] if f not in remove]
            + [f for f in flags if not f.startswith("-")]))
    if v.get("_CSPELL_MINWORDLENGTH"):
        conf["minWordLength"] = v["_CSPELL_MINWORDLENGTH"]
    paths = non_project + ignore_files
    if v.get("_CSPELL_IGNORE_STANDARD_FILES", "") != "0":
        paths += ignore_standard
    conf["ignorePaths"] = list(dict.fromkeys((conf.get("ignorePaths") or []) + paths
                                             + _ci_list(v.get("_CSPELL_IGNORE_PATHS"))))
    core = project.core_dir()
    defs = [("drupal", os.path.join(core, "misc", "cspell", "drupal-dictionary.txt")),
            ("dictionary", os.path.join(core, "misc", "cspell", "dictionary.txt")),
            ("project-words", os.path.join(root, v.get("_CSPELL_DICTIONARY") or ".cspell-project-words.txt"))]
    defs = [{"name": n, "path": project.tpath(p)} for n, p in defs if os.path.isfile(p)]
    names = [d["name"] for d in defs]
    conf["dictionaries"] = list(dict.fromkeys((conf.get("dictionaries") or [])
                                              + CSPELL_CI_DICTIONARIES + names))
    conf["dictionaryDefinitions"] = defs + [d for d in conf.get("dictionaryDefinitions") or []
                                            if d.get("name") not in names]
    conf["globRoot"] = project.tpath(root)
    conf.pop("description", None)
    return conf


def _machine_name_words(root):
    words = {os.path.basename(root).lower()}
    for d, dirs, names in os.walk(root):
        dirs[:] = [x for x in dirs if x not in ("node_modules", "vendor", ".git", "dist", "build")]
        for n in names:
            if n.endswith(".info.yml"):
                machine = n[:-len(".info.yml")]
                words.add(machine)
                words.update(w for w in machine.split("_") if len(w) > 2)
    return sorted(words)


def _group_by_git_root(files):
    groups = {}
    for f in files:
        groups.setdefault(git_root(f) or os.path.dirname(f), []).append(f)
    return groups


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

def _state_file(session_id, kind):
    sid = re.sub(r"[^A-Za-z0-9_-]", "", session_id or "nosession")
    os.makedirs(STATE_DIR, exist_ok=True)
    return os.path.join(STATE_DIR, "%s.%s" % (sid, kind))


def _prune_state():
    try:
        cutoff = time.time() - 7 * 86400
        for n in os.listdir(STATE_DIR):
            p = os.path.join(STATE_DIR, n)
            if p != METRICS and os.path.getmtime(p) < cutoff:
                os.unlink(p)
    except OSError:
        pass


def record_edit(session_id, path):
    p = _state_file(session_id, "edits")
    existing = set()
    if os.path.isfile(p):
        with open(p) as fh:
            existing = set(fh.read().splitlines())
    if path not in existing:
        with open(p, "a") as fh:
            fh.write(path + "\n")


def session_edits(session_id):
    p = _state_file(session_id, "edits")
    if not os.path.isfile(p):
        return []
    with open(p) as fh:
        return [l for l in dict.fromkeys(fh.read().splitlines()) if l]


def notes_once(session_id, notes):
    """Only the not-run notes this session has not been told yet."""
    p = _state_file(session_id, "notes")
    seen = set()
    if os.path.isfile(p):
        with open(p) as fh:
            seen = set(fh.read().splitlines())
    new = [n for n in notes if hashlib.sha1(n.encode()).hexdigest() not in seen]
    with open(p, "a") as fh:
        for n in new:
            fh.write(hashlib.sha1(n.encode()).hexdigest() + "\n")
    return new


# ---------------------------------------------------------------------------
# Skills: ask for the relevant Drupal skills before code is written
# ---------------------------------------------------------------------------

CODE_EXT = PHP_EXT | YAML_EXT | JS_EXT | CSS_EXT | TWIG_EXT
SKILL_DIRS = ("~/.claude/skills", "~/.agents/skills")


def skills_for(path, content):
    """Skills that cover what this edit touches, most general first."""
    ext, p, base = ext_of(path), path.replace("\\", "/"), os.path.basename(path)
    wanted = ["drupal-expert"]
    if "/tests/" in p or base.endswith("Test.php"):
        wanted.append("drupal-automated-testing")
    if (ext in YAML_EXT and ("/config/" in p or base.endswith((".schema.yml", ".settings.yml")))) \
            or re.search(r"ConfigFormBase|configFactory|->config\(|ConfigEntityBase", content):
        wanted.append("drupal-configuration")
    # Cache metadata and deferred rendering, not render arrays in general:
    # '#type' and '#markup' appear in every form and would ask on each one.
    if ext in PHP_EXT and (re.search(r"/src/(Plugin/Block|Plugin/Field/FieldFormatter)/", p)
                           or re.search(r"['\"]#(cache|lazy_builder|create_placeholder)['\"]"
                                        r"|CacheableMetadata|addCacheableDependency|BubbleableMetadata", content)):
        wanted.append("drupal-render-pipeline")
    if ext in TWIG_EXT | JS_EXT | CSS_EXT:
        wanted.append("drupal-frontend-expert")
    if re.search(r"/src/(Form|Controller|Access|EventSubscriber)/", p) \
            or base.endswith((".routing.yml", ".permissions.yml")) \
            or re.search(r"\$request|->query->get|->request->get|Xss::|Markup::|\|raw", content):
        wanted.append("drupal-security")
    if "/src/Entity/" in p or re.search(r"ContentEntityBase|ConfigEntityBase|BaseFieldDefinition", content):
        wanted.append("entity")
    if re.search(r"Drupal\\\\ai\\\\|ai\.provider|AiProviderPluginManager", content):
        wanted.append("drupal-ai")
    if "flowdrop_ui_agents" in p:
        wanted.append("flowdrop-ui-agents")
    elif "flowdrop" in p:
        wanted.append("flowdrop")
    return [s for s in dict.fromkeys(wanted) if skill_exists(s)]


def skill_exists(name):
    dirs = [os.path.expanduser(d) for d in SKILL_DIRS]
    pdir = os.environ.get("CLAUDE_PROJECT_DIR")
    if pdir:
        dirs.append(os.path.join(pdir, ".claude", "skills"))
    return any(os.path.isfile(os.path.join(d, name, "SKILL.md")) for d in dirs)


def _read_set(sid, kind):
    p = _state_file(sid, kind)
    if not os.path.isfile(p):
        return set()
    with open(p) as fh:
        return set(l for l in fh.read().splitlines() if l)


def _add_to_set(sid, kind, items):
    with open(_state_file(sid, kind), "a") as fh:
        for i in items:
            fh.write(i + "\n")


def cmd_skill_used(data):
    """PostToolUse on Skill: remember which skills this session loaded."""
    name = str((data.get("tool_input") or {}).get("skill") or "").strip().lstrip("/")
    if name:
        _add_to_set(data.get("session_id"), "skills", [name, name.split(":")[-1]])
        EVENT.update(skill=name.split(":")[-1])
    return 0


def cmd_pre_edit(data):
    """PreToolUse on Write/Edit: stop once and ask for the relevant skills.

    Blocks the first attempt to write Drupal code while a skill that covers it
    has not been loaded. A second attempt goes through (the skill may not fit
    the change) and the skip is reported to the user at the end of the turn.
    """
    ti = data.get("tool_input") or {}
    path = os.path.realpath(ti.get("file_path") or "")
    if not path or ext_of(path) not in CODE_EXT:
        return 0
    if any(s in path for s in ("/vendor/", "/node_modules/", "/modules/contrib/",
                               "/themes/contrib/", "/core/")):
        return 0
    if not detect(path):
        return 0
    content = (ti.get("content") or ti.get("new_string") or "") + "\n".join(
        e.get("new_string", "") for e in ti.get("edits") or [] if isinstance(e, dict))
    sid = data.get("session_id")
    loaded = _read_set(sid, "skills")
    missing = [s for s in skills_for(path, content) if s not in loaded]
    if not missing:
        return 0
    asked = _read_set(sid, "skills-asked")
    new = [s for s in missing if s not in asked]
    if not new:
        # Asked before and still not loaded: let the edit through. Whether it
        # was really skipped is settled at the end of the turn (take_skipped_skills),
        # since the skill may still be loaded later.
        _add_to_set(sid, "skills-skipped", ["%s (%s)" % (s, os.path.basename(path)) for s in missing])
        return 0
    _add_to_set(sid, "skills-asked", new)
    EVENT.update(asked=new)
    sys.stderr.write(
        "Drupal QA: before writing %s, load the skills that cover it with the Skill tool: %s. "
        "Then retry the edit. If one clearly does not apply to this change, retry without it "
        "and tell the user why; the skip is reported at the end of the turn."
        % (os.path.basename(path), ", ".join(new)))
    return 2


def take_skipped_skills(sid):
    """Skills still not loaded after being asked for, not reported yet.

    Returns (entries for the user, skill names). Each skill counts once per
    session, and not at all once the session loads it.
    """
    loaded = _read_set(sid, "skills")
    skipped = {e for e in _read_set(sid, "skills-skipped") if e.split(" (")[0] not in loaded}
    reported = _read_set(sid, "skills-reported")
    new = sorted(skipped - reported)
    if new:
        _add_to_set(sid, "skills-reported", new)
    names = sorted({e.split(" (")[0] for e in new} - {e.split(" (")[0] for e in reported})
    return new, names


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def _project_hooks():
    """The hooks block of the session project's .claude/settings.json, as text."""
    pdir = os.environ.get("CLAUDE_PROJECT_DIR")
    if not pdir:
        return ""
    try:
        with open(os.path.join(pdir, ".claude", "settings.json")) as fh:
            return json.dumps(json.load(fh).get("hooks", {}))
    except (OSError, ValueError, AttributeError):
        return ""


def defer_to_project_copy(mode):
    """True when this is not the project's copy and the project runs mode itself.

    Decided per event: a project may register only some of the events (the
    skill prompts are left to the user-level hook), and the others still run
    here. The path is compared as invoked, without resolving symlinks, so a
    user-level hook that links to the project's copy still counts as the
    user-level one.
    """
    pdir = os.environ.get("CLAUDE_PROJECT_DIR")
    if not pdir:
        return False
    me = os.path.abspath(__file__)
    for d in {os.path.abspath(pdir), os.path.realpath(pdir)}:
        if me.startswith(d + os.sep):
            return False
    return re.search(r"drupal_qa\.py\\*\"?\s+%s\b" % re.escape(mode), _project_hooks()) is not None


def project_has_own_lint_hook(path):
    """True when the session's project lints edits with the older bash hook."""
    pdir = os.environ.get("CLAUDE_PROJECT_DIR")
    if not pdir or not os.path.realpath(path).startswith(os.path.realpath(pdir) + os.sep):
        return False
    try:
        with open(os.path.join(pdir, ".claude", "settings.json")) as fh:
            hooks = json.load(fh).get("hooks", {}).get("PostToolUse", [])
    except (OSError, ValueError, AttributeError):
        return False
    return "post-generation-lint" in json.dumps(hooks)


def cmd_post_edit(data):
    path = (data.get("tool_input") or {}).get("file_path") or ""
    if not path:
        return 0
    path = os.path.realpath(path)
    if not lintable(path):
        return 0
    project = detect(path)
    if not project:
        return 0
    sid = data.get("session_id")
    record_edit(sid, path)
    _prune_state()
    if project_has_own_lint_hook(path):
        return 0  # The project's own hook lints this edit; the Stop gate still covers it.
    rep = Report()
    check_file(project, path, changed_lines(path), rep)
    EVENT.update(rep.summary(), ext=ext_of(path), profile="contrib-ci" if ci_project(path) else "site")
    new_notes = notes_once(sid, rep.notrun)
    rep.notrun = new_notes
    if rep.errors:
        sys.stderr.write(rep.text("Drupal QA: %s does not pass the checks." % rel(project, path)))
        return 2
    if rep.warnings or rep.notrun:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": rep.text("Drupal QA: %s" % rel(project, path))}}))
    return 0


def run_batch(files, base_for):
    """Run every check over files grouped by project. Returns a Report."""
    rep = Report()
    projects = {}
    for f in files:
        p = detect(f)
        if p:
            projects.setdefault(p.key, (p, []))[1].append(f)
    for project, group in projects.values():
        changed_map = {f: changed_lines(f, base_for(f)) for f in group}
        group = [f for f in group if changed_map[f] is None or changed_map[f]]
        if not group:
            continue
        for f in group:
            check_file(project, f, changed_map[f], rep)
        check_phpstan(project, group, changed_map, rep, {f: base_for(f) for f in group})
        check_cspell(project, group, changed_map, rep)
    return rep


def cmd_stop(data):
    """Batch checks, plus a note to the user about skills that were skipped."""
    sid = data.get("session_id")
    rc, feedback, message = _stop_checks(data)
    skipped, names = take_skipped_skills(sid)
    if names:
        EVENT.update(skipped=names)
    if skipped:
        note = ("Drupal skills recommended before editing but not loaded this session: "
                + "; ".join(skipped))
        message = (message + "\n\n" + note) if message else note
    if feedback:
        sys.stderr.write(feedback)
    if message and rc == 0:
        print(json.dumps({"systemMessage": message}))
    return rc


def _stop_checks(data):
    """Returns (exit code, feedback for Claude, message for the user)."""
    sid = data.get("session_id")
    files = [f for f in session_edits(sid) if lintable(f)]
    if not files:
        return 0, "", ""
    rep = Report()
    projects = {}
    for f in files:
        p = detect(f)
        if p:
            projects.setdefault(p.key, (p, []))[1].append(f)
    digest = hashlib.sha1()
    for key, (project, group) in list(projects.items()):
        changed_map = {f: changed_lines(f) for f in group}
        group = [f for f in group if changed_map[f] is None or changed_map[f]]
        for f in group:
            with open(f, "rb") as fh:
                digest.update(f.encode() + b"\0" + fh.read())
        projects[key] = (project, group, changed_map)
    cache = _state_file(sid, "clean")
    if os.path.isfile(cache):
        with open(cache) as fh:
            if fh.read() == digest.hexdigest():
                EVENT.update(cached=True)
                return 0, "", ""  # Nothing changed since the last clean run.
    tests_on = (setting("DRUPAL_QA_TESTS") or "").lower() in ("1", "true", "yes")
    try:
        budget = float(setting("DRUPAL_QA_TESTS_TIMEOUT") or 300)
    except ValueError:
        budget = 300.0
    for project, group, changed_map in projects.values():
        if group:
            check_phpstan(project, group, changed_map, rep, {f: "HEAD" for f in group})
            check_cspell(project, group, changed_map, rep)
            if tests_on and not rep.errors:
                budget = check_tests(project, group, rep, budget)
    EVENT.update(rep.summary(), files=sum(len(g) for _, g, _ in projects.values()))
    if not rep.errors and not rep.notrun:
        with open(cache, "w") as fh:
            fh.write(digest.hexdigest())
    rep.notrun = notes_once(sid, rep.notrun)
    if rep.errors and not data.get("stop_hook_active"):
        return 2, rep.text("Drupal QA (PHPStan, cspell, tests) found problems in files you edited "
                           "this session. Fix them before finishing."), ""
    if rep.errors or rep.notrun:
        return 0, "", rep.text("Drupal QA after this turn:")
    return 0, "", ""


GIT_CMD = re.compile(r"(?:^|[;&|(]\s*|\s)git((?:\s+-[Cc]\s+\S+)*)\s+(commit|push)\b")


def _git_files(repo, action, command):
    if action == "commit":
        args = ["diff", "--cached", "--name-only", "--diff-filter=ACMR"]
        rc, out, _ = run(["git", "-C", repo] + args, timeout=60)
        names = out.split()
        if re.search(r"\scommit\b.*\s(-a|--all|-\w*a\w*)\b", command):
            rc, out2, _ = run(["git", "-C", repo, "diff", "--name-only", "--diff-filter=ACMR"], timeout=60)
            names += out2.split()
        return [os.path.join(repo, n) for n in dict.fromkeys(names)], "HEAD"
    base = None
    for ref in ("@{upstream}", "origin/HEAD"):
        rc, out, _ = run(["git", "-C", repo, "merge-base", "HEAD", ref], timeout=60)
        if rc == 0 and out.strip():
            base = out.strip()
            break
    if not base:
        for ref in ("origin/2.x", "origin/1.x", "origin/main", "origin/master", "origin/11.x"):
            rc, out, _ = run(["git", "-C", repo, "merge-base", "HEAD", ref], timeout=60)
            if rc == 0 and out.strip():
                base = out.strip()
                break
    if not base:
        return [], None
    rc, out, _ = run(["git", "-C", repo, "diff", "--name-only", "--diff-filter=ACMR", base, "HEAD"], timeout=60)
    return [os.path.join(repo, n) for n in out.split()], base


BASH_MAX_FILES = 25  # More files from one command: generated output, not hand edits.


def _bash_key(data):
    return "bash-" + re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("tool_use_id") or "last"))


def mark_bash_start(data):
    """Remember when a Bash command started, for post-bash."""
    try:
        with open(_state_file(data.get("session_id"), _bash_key(data)), "w") as fh:
            fh.write(repr(time.time()))
    except OSError:
        pass


def _files_changed_since(root, start):
    """Files of the repository at root, modified or added since start."""
    rc, out, _ = run(["git", "-C", root, "status", "--porcelain", "-z", "-uall"], timeout=60)
    if rc != 0:
        return []
    found, entries, i = [], out.split("\0"), 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, name = entry[:2], entry[3:]
        if status[0] in "RC":
            i += 1  # The original path of a rename or copy follows.
        if "D" in status:
            continue
        path = os.path.realpath(os.path.join(root, name))
        try:
            if os.path.getmtime(path) >= start:
                found.append(path)
        except OSError:
            pass
    return found


def cmd_post_bash(data):
    """PostToolUse on Bash: treat files the command changed as edits.

    Edits made with sed, heredocs or scripts never reach post-edit, so they
    would skip both the per-file checks and the Stop gate. Files modified
    while the command ran (by mtime) are checked and recorded here.
    """
    sid = data.get("session_id")
    marker = _state_file(sid, _bash_key(data))
    try:
        with open(marker) as fh:
            start = float(fh.read())
        os.unlink(marker)
    except (OSError, ValueError):
        return 0
    roots = set()
    for d in (data.get("cwd"), os.environ.get("CLAUDE_PROJECT_DIR")):
        if d and os.path.isdir(d):
            rc, out, _ = run(["git", "-C", d, "rev-parse", "--show-toplevel"], timeout=20)
            if rc == 0 and out.strip():
                roots.add(out.strip())
    files = []
    for root in roots:
        files += [f for f in _files_changed_since(root, start) if lintable(f)]
    files = [f for f in dict.fromkeys(files) if detect(f)]
    if not files:
        return 0
    rep = Report()
    if len(files) > BASH_MAX_FILES:
        rep.skip("checks on Bash output", "%d files changed by one command (generated output?); "
                 "not checked now, the pre-commit gate checks them" % len(files))
    else:
        for f in files:
            record_edit(sid, f)
            if not project_has_own_lint_hook(f):
                check_file(detect(f), f, changed_lines(f), rep)
    EVENT.update(rep.summary(), files=len(files))
    rep.notrun = notes_once(sid, rep.notrun)
    if rep.errors:
        sys.stderr.write(rep.text("Drupal QA: files that command changed do not pass the checks."))
        return 2
    if rep.warnings or rep.notrun:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": rep.text("Drupal QA (files that command changed):")}}))
    return 0


PASSED_TTL = 600  # Seconds a passed staged tree stays trusted by the git hook.


def _staged_tree(repo):
    """Hash of the staged content (the tree a commit would record), or None."""
    rc, out, _ = run(["git", "-C", repo, "write-tree"], timeout=60)
    return out.strip() if rc == 0 and out.strip() else None


def _passed_file():
    os.makedirs(STATE_DIR, exist_ok=True)
    return os.path.join(STATE_DIR, "passed-trees.json")


def remember_passed_tree(repo):
    """Note that the staged content of repo passed, so the git hook skips it."""
    tree = _staged_tree(repo)
    if not tree:
        return
    try:
        with open(_passed_file()) as fh:
            passed = json.load(fh)
    except (OSError, ValueError):
        passed = {}
    now = time.time()
    passed = {k: v for k, v in passed.items() if now - v[1] < PASSED_TTL}
    passed[repo] = [tree, now]
    try:
        with open(_passed_file(), "w") as fh:
            json.dump(passed, fh)
    except OSError:
        pass


def tree_recently_passed(repo, tree):
    try:
        with open(_passed_file()) as fh:
            entry = json.load(fh).get(repo)
    except (OSError, ValueError):
        return False
    return bool(entry) and entry[0] == tree and time.time() - entry[1] < PASSED_TTL


def cmd_git_pre_commit():
    """git's own pre-commit hook: the commit gate for every committer.

    Covers commits made by hand or by other agents, which never reach the
    Claude Code hooks. Skips content that the Claude Code pre-git hook
    passed moments ago. Exit 1 makes git abort the commit.
    """
    rc, out, _ = run(["git", "rev-parse", "--show-toplevel"], timeout=20)
    if rc != 0:
        return 0
    repo = out.strip()
    files, _ = _git_files(repo, "commit", "")
    files = [os.path.realpath(f) for f in files if lintable(os.path.realpath(f))]
    files = [f for f in files if detect(f)]
    if not files:
        return 0
    tree = _staged_tree(repo)
    if tree and tree_recently_passed(repo, tree):
        EVENT.update(cached=True)
        return 0
    rep = run_batch(files, lambda f: "HEAD")
    EVENT.update(rep.summary(), files=len(files))
    if rep.errors:
        sys.stderr.write(rep.text("Drupal QA: the staged files do not pass the checks. Fix them, "
                                  "or skip this hook once with git commit --no-verify.") + "\n")
        return 1
    if rep.warnings or rep.notrun:
        sys.stderr.write(rep.text("Drupal QA:") + "\n")
    return 0


GIT_HOOK_MARK = "# drupal-qa gate"


def cmd_install_git_hook(target):
    """Install git's pre-commit hook in the repository at target."""
    rc, out, _ = run(["git", "-C", target, "rev-parse", "--show-toplevel"], timeout=20)
    if rc != 0:
        print("Not a git repository: %s" % target)
        return 1
    repo = out.strip()
    rc, out, _ = run(["git", "-C", repo, "rev-parse", "--git-path", "hooks"], timeout=20)
    hooks_dir = os.path.join(repo, out.strip()) if rc == 0 else os.path.join(repo, ".git", "hooks")
    hook = os.path.join(hooks_dir, "pre-commit")
    me = os.path.abspath(__file__)
    real_repo = os.path.realpath(repo) + os.sep
    if os.path.realpath(me).startswith(real_repo):
        # Inside the repository: resolve from the checkout being committed,
        # so every worktree runs its own copy.
        script = '"$(git rev-parse --show-toplevel)/%s"' % os.path.relpath(os.path.realpath(me), real_repo)
    else:
        script = shlex.quote(me)
    line = "python3 -I %s git-pre-commit || exit 1" % script
    if os.path.isfile(hook):
        with open(hook) as fh:
            current = fh.read()
        if GIT_HOOK_MARK not in current:
            print("%s exists and is not ours. Add these lines to it:\n%s\n%s" % (hook, GIT_HOOK_MARK, line))
            return 1
    os.makedirs(hooks_dir, exist_ok=True)
    with open(hook, "w") as fh:
        fh.write("#!/bin/sh\n%s\n# Skip once with: git commit --no-verify\n%s\n" % (GIT_HOOK_MARK, line))
    os.chmod(hook, 0o755)
    print("Installed %s" % hook)
    return 0


def cmd_pre_git(data):
    mark_bash_start(data)
    command = (data.get("tool_input") or {}).get("command") or ""
    m = GIT_CMD.search(command)
    if not m:
        return 0
    cwd = data.get("cwd") or os.getcwd()
    cflag = re.findall(r"-C\s+(\S+)", m.group(1) or "")
    if cflag:
        cwd = os.path.join(cwd, os.path.expanduser(cflag[-1].strip("'\"")))
    else:
        cd = re.findall(r"\bcd\s+(\S+)\s*&&", command[:m.start()])
        if cd:
            cwd = os.path.join(cwd, os.path.expanduser(cd[-1].strip("'\"")))
    rc, out, _ = run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], timeout=20)
    if rc != 0:
        return 0
    repo = out.strip()
    files, base = _git_files(repo, m.group(2), command)
    files = [os.path.realpath(f) for f in files if lintable(os.path.realpath(f))]
    if base is None and detect(os.path.join(repo, "composer.json")):
        sys.stderr.write("Drupal QA: could not find the push base (no upstream or origin/HEAD) "
                         "for %s. Not pushing unchecked code; set an upstream first." % repo)
        return 2
    if not files or base is None:
        return 0
    rep = run_batch(files, lambda f: base)
    EVENT.update(rep.summary(), action=m.group(2), files=len(files))
    if rep.errors:
        sys.stderr.write(rep.text("Drupal QA blocked `git %s`: the %s files do not pass the checks."
                                  % (m.group(2), "staged" if m.group(2) == "commit" else "pushed")))
        return 2
    if m.group(2) == "commit" and not re.search(r"\scommit\b.*\s(-a|--all|-\w*a\w*)\b", command):
        remember_passed_tree(repo)
    if rep.warnings or rep.notrun:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": rep.text("Drupal QA before `git %s`:" % m.group(2))}}))
    return 0


# ---------------------------------------------------------------------------
# Metrics, report and CI version sync
# ---------------------------------------------------------------------------

EVENT = {}  # Filled by the command that ran; logged by main().


def log_event(event, rc, secs):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        entry = dict(EVENT, ts=int(time.time()), event=event, sid=CURRENT_SID[:8],
                     blocked=rc == 2, secs=round(secs, 2))
        with open(METRICS, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def cmd_report(days):
    """What the gates did over the last days: blocks, findings, skills, time."""
    cutoff = time.time() - days * 86400
    events = []
    try:
        with open(METRICS) as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("ts", 0) >= cutoff:
                    events.append(e)
    except OSError:
        pass
    if not events:
        print("No Drupal QA events in the last %d days." % days)
        return 0
    out = ["Drupal QA, last %d days: %d events in %d sessions" % (
        days, len(events), len({e.get("sid") for e in events}))]
    for name in ("pre-edit", "post-edit", "post-bash", "stop", "pre-git", "git-pre-commit", "skill-used"):
        evs = [e for e in events if e.get("event") == name]
        if not evs:
            continue
        blocked = sum(1 for e in evs if e.get("blocked"))
        secs = sorted(e.get("secs", 0) for e in evs)
        out.append("  %-10s runs %4d  blocked %4d  median %.1fs  max %.1fs" % (
            name, len(evs), blocked, secs[len(secs) // 2], secs[-1]))
    tools = {}
    for e in events:
        for tool, n in (e.get("errors") or {}).items():
            tools[tool] = tools.get(tool, 0) + n
    if tools:
        out.append("Findings that blocked, by tool: " + ", ".join(
            "%s %d" % kv for kv in sorted(tools.items(), key=lambda kv: -kv[1])))
    notrun = {}
    for e in events:
        for tool in e.get("notrun_tools") or []:
            notrun[tool] = notrun.get(tool, 0) + 1
    if notrun:
        out.append("Checks that could not run, by tool (runs): " + ", ".join(
            "%s %d" % kv for kv in sorted(notrun.items(), key=lambda kv: -kv[1])))
    asked, skipped, loaded = {}, {}, {}
    for e in events:
        for s in e.get("asked") or []:
            asked[s] = asked.get(s, 0) + 1
        for s in e.get("skipped") or []:
            skipped[s] = skipped.get(s, 0) + 1
        if e.get("skill"):
            loaded[e["skill"]] = loaded.get(e["skill"], 0) + 1
    if asked or loaded:
        out.append("Skills asked: %s" % (", ".join("%s %d" % kv for kv in sorted(asked.items())) or "-"))
        out.append("Skills loaded: %s" % (", ".join("%s %d" % kv for kv in sorted(loaded.items())) or "-"))
        out.append("Skills skipped after asking: %s" % (
            ", ".join("%s %d" % kv for kv in sorted(skipped.items())) or "-"))
    agents = {}
    for e in events:
        if e.get("agent_type") and (e.get("asked") or e.get("skipped")):
            agents[e["agent_type"]] = agents.get(e["agent_type"], 0) + 1
    if agents:
        out.append("Skill prompts inside subagents, by agent type: " + ", ".join(
            "%s %d" % kv for kv in sorted(agents.items())))
    profiles = {}
    for e in events:
        if e.get("profile"):
            profiles[e["profile"]] = profiles.get(e["profile"], 0) + 1
    if profiles:
        out.append("Edits by profile: " + ", ".join("%s %d" % kv for kv in sorted(profiles.items())))
    print("\n".join(out))
    return 0


def cmd_sync_ci(source):
    """Pin the CI toolchain to the versions a drupal.org `composer` job installed.

    source: the job's URL on git.drupalcode.org, or a saved job log. Rewrites
    toolchain/composer.json and runs composer update.
    """
    import urllib.request
    if os.path.isfile(source):
        with open(source, errors="replace") as fh:
            log = fh.read()
    elif not source.startswith("http"):
        print("Give the composer job's full URL (https://git.drupalcode.org/project/<name>/-/jobs/<id>) "
              "or a saved job log.")
        return 1
    else:
        url = source.rstrip("/")
        if not url.endswith("/raw"):
            url += "/raw"
        with urllib.request.urlopen(url, timeout=60) as resp:
            log = resp.read().decode("utf-8", "replace")
    found = dict(re.findall(r"- Installing (\S+) \(v?([0-9][^)\s]*)\)", log))
    pins = {p: found[p] for p in CI_PACKAGES if p in found}
    php = re.search(r"PHP (\d+\.\d+\.\d+) \(cli\)", log)
    if "phpstan/phpstan" not in pins or "drupal/coder" not in pins:
        print("No PHPStan/coder install lines in that log: give the `composer` job of a pipeline.")
        return 1
    path = os.path.join(TOOLCHAIN, "composer.json")
    with open(path) as fh:
        composer = json.load(fh)
    before = dict(composer.get("require", {}))
    composer["require"] = dict(sorted(pins.items()))
    if php:
        composer.setdefault("config", {}).setdefault("platform", {})["php"] = php.group(1)
    with open(path, "w") as fh:
        json.dump(composer, fh, indent=4)
        fh.write("\n")
    for p in sorted(set(before) | set(pins)):
        if before.get(p) != pins.get(p):
            print("%-36s %s -> %s" % (p, before.get(p, "-"), pins.get(p, "-")))
    _PHP_CI.clear()  # The pinned PHP version may have changed.
    php = php_ci()
    if not php:
        print("Pins written, but no PHP %s binary to run composer update with (set DRUPAL_QA_PHP_CI)."
              % (ci_php_version() or "?"))
        return 1
    rc, out, err = run([php, shutil.which("composer") or "composer", "update", "--no-interaction",
                        "--no-progress"], cwd=TOOLCHAIN, timeout=600)
    print((out + err).strip()[-1500:])
    return rc


def main():
    global CURRENT_SID
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "check":
        # Manual run: drupal_qa.py check <file>... (every line counts).
        files = [os.path.realpath(f) for f in sys.argv[2:] if lintable(os.path.realpath(f))]
        rep = run_batch(files, lambda f: None)
        print(rep.text("Drupal QA (manual, every line):"))
        return 1 if rep.errors else 0
    if mode == "report":
        return cmd_report(int(sys.argv[2]) if len(sys.argv) > 2 else 14)
    if mode == "git-pre-commit":
        start = time.time()
        try:
            rc = cmd_git_pre_commit()
        except Exception as e:  # A broken gate must say so, not pass silently.
            sys.stderr.write("Drupal QA pre-commit crashed (%s: %s). Checks did NOT run.\n"
                             % (type(e).__name__, e))
            rc = 1
        if EVENT:
            log_event(mode, rc, time.time() - start)
        return rc
    if mode == "install-git-hook":
        return cmd_install_git_hook(sys.argv[2] if len(sys.argv) > 2 else os.getcwd())
    if mode == "sync-ci":
        if len(sys.argv) < 3:
            sys.stderr.write("usage: drupal_qa.py sync-ci <composer job URL or saved log>\n")
            return 1
        return cmd_sync_ci(sys.argv[2])
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    CURRENT_SID = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id") or ""))
    handler = {"post-edit": cmd_post_edit, "stop": cmd_stop, "pre-git": cmd_pre_git,
               "post-bash": cmd_post_bash, "pre-edit": cmd_pre_edit,
               "skill-used": cmd_skill_used}.get(mode)
    if not handler:
        sys.stderr.write("usage: drupal_qa.py post-edit|post-bash|stop|pre-git|pre-edit|skill-used"
                         "|git-pre-commit|install-git-hook [repo]"
                         "|check <files>|report [days]|sync-ci <job>\n")
        return 0
    if defer_to_project_copy(mode):
        return 0  # The project's own copy of this gate handles the event.
    start = time.time()
    try:
        rc = handler(data)
    except Exception as e:  # A broken gate must say so, not pass silently.
        sys.stderr.write("Drupal QA hook crashed (%s: %s). Checks did NOT run; tell the user."
                         % (type(e).__name__, e))
        EVENT.update(crashed="%s: %s" % (type(e).__name__, e))
        rc = 2 if mode == "pre-git" else 0
    if EVENT:
        if data.get("agent_type"):
            EVENT["agent_type"] = str(data["agent_type"])[:60]  # Set inside a subagent.
        log_event(mode, rc, time.time() - start)
    return rc


if __name__ == "__main__":
    sys.exit(main())
