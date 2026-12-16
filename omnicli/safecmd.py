"""
Validation, sandboxing and shell-free execution of `verify` commands.

Verify commands are written by the lead AI, and an AI can be steered by text it reads (prompt
injection). With settings `verify_policy` = "strict" (default):

1. ONE parser (parse_command) turns the command into pipelines of argv lists. The validator and the
   executor both use it, so what is checked is exactly what runs.
2. Each argv must match an ALLOWED FORM (no denylists):
     python/python3  [-B|-u|-q|-s|-E] -m <test module | project module> ...  |  <project .py> ...
     node            --test [paths]  |  <project .js|.mjs|.cjs> ...
     npm/pnpm/yarn/bun  test | run <script>      deno test      go test|vet|build (no @version)
     cargo test|check|build|clippy|fmt     mvn/gradle/swift/dotnet: test-type goals
     npx             a known test tool ALREADY installed in node_modules/.bin (nothing downloaded)
     read-only checks (test, grep, diff, cmp, ls, wc, head, tail, sort, uniq, cat, true, false),
     test runners on PATH (pytest, jest, vitest, mocha, ruff, eslint, tsc, rspec, phpunit), make
   joined only by && / || / pipes into read-only tools; redirects only to /dev/null and 2>&1;
   a leading ! per pipeline; no ; ` $, sub-shells, groups, background &, VAR=x prefixes.
   Every argument piece (also after = : , and short options like -I) may not start with / (except
   /dev/null) or ~, and may not contain '..' (Go's ./... excepted); launcher arguments may not be
   URLs or scheme-prefixed (data:, npm:, ...).
3. run_verify_command() executes the argvs itself - NO SHELL - so nothing is expanded after
   validation (no globs, braces, variables). Each process runs fail-closed under an OS sandbox:
   - macOS (sandbox-exec): no network; reading files inside $HOME is denied except the project
     and toolchain folders (and .cargo/config.toml + project .omnicli stay unreadable); programs
     inside $HOME (other than the project and toolchains) can't be started, nor
     security/osascript/curl/ssh/...; writes only to the project, temp folders and tool caches.
   - Linux (bubblewrap bwrap): --unshare-all --die-with-parent; ephemeral --tmpfs $HOME and /tmp;
     read-only / plus project toolchain paths (with secret dotfile literals including ~/.cargo/config.toml
     masked by /dev/null); writable project directory with .git and .omnicli remounted read-only.

`verify_policy` = "trust" skips steps 1-2 and runs the text with /bin/sh (still sandboxed unless
`verify_sandbox` = false) - an explicit, user-chosen trade-off.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Tuple

from omnicli import runtime_proc, security

TEST_MODULES = {"unittest", "pytest", "py_compile", "compileall", "doctest"}
# modules that install, serve, fetch or execute code from their arguments: refused even at plan time
# (at run time anything that isn't a test module must also exist in the project)
RISKY_MODULES = {"pip", "ensurepip", "venv", "virtualenv", "http", "urllib", "smtplib", "smtpd", "ftplib",
                 "telnetlib", "socketserver", "xmlrpc", "webbrowser", "pydoc", "timeit", "cProfile", "profile",
                 "trace", "pdb", "code", "runpy", "site", "zipapp", "asyncio", "idlelib", "turtledemo",
                 "pipx", "uv", "poetry", "twine", "build", "setuptools", "distutils", "sqlite3",
                 "tarfile", "zipfile", "lib2to3", "fileinput", "shutil", "ctypes", "test",
                 "antigravity", "marshal", "pickle", "shelve"}
_PY_FLAGS = {"-B", "-u", "-q", "-s", "-E"}
_PKG_RUNNERS = {"npm", "pnpm", "yarn", "bun"}
_SUBCOMMANDS = {
    "deno": {"test"}, "go": {"test", "vet", "build"}, "cargo": {"test", "check", "build", "clippy", "fmt"},
    "mvn": {"test", "verify", "compile", "package"}, "gradle": {"test", "check", "build"},
    "swift": {"test", "build"}, "dotnet": {"test", "build"},
}
_FREE_ARGS = {  # programs with explicit flag/path checks
    "test", "[", "grep", "diff", "cmp", "ls", "wc", "head", "tail", "sort", "uniq", "cat", "true", "false",
    "pytest", "jest", "vitest", "mocha", "ruff", "mypy", "flake8", "eslint", "tsc", "rspec", "phpunit", "make",
}
_LAUNCHERS = {"python", "python3", "node", "npx", "deno", "go", "cargo"} | _PKG_RUNNERS
ALLOWED_PROGRAMS = {"python", "python3", "node", "npx"} | _PKG_RUNNERS | set(_SUBCOMMANDS) | _FREE_ARGS
PIPE_PROGRAMS = {"grep", "head", "tail", "wc", "sort", "uniq", "diff", "cmp", "cat", "test"}
NPX_TOOLS = {"jest", "vitest", "mocha", "tsc", "eslint", "prettier", "playwright"}
_DEV_NULL = "/dev/null"
_WORD = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]*$")
_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_MAX_OUTPUT_BYTES = 1_000_000

_PKG_FORBIDDEN_FLAGS = {
    "--script-shell", "--shell", "--userconfig", "--globalconfig", "--preload", "--require", "-r", "--eval", "-e",
    "--exec", "--node-options", "-c", "--config",
}
_MAKE_FORBIDDEN_FLAGS = {
    "-f", "--file", "--makefile", "-e", "--environment-overrides", "-E", "--eval",
    "-C", "--directory", "-I", "--include-dir", "-W", "--what-if", "--assume-new", "--new-file",
}
_GO_FORBIDDEN_FLAGS = {
    "-exec", "--exec", "-toolexec", "--toolexec", "-vettool", "--vettool",
    "-modfile", "--modfile", "-overlay", "--overlay", "-C", "-pkgdir", "--pkgdir",
    "-o", "--output",
}
_BUILD_TOOL_FORBIDDEN_FLAGS = {
    "-f", "--file", "-s", "--settings", "-gs", "--global-settings", "-t", "--toolchains",
    "-I", "--init-script", "-g", "--gradle-user-home", "-p", "--project-dir",
    "--include-build", "-b", "--build-file", "-c", "--settings-file",
    "--package-path", "--scratch-path", "--config-path",
}
_DOTNET_FORBIDDEN_FLAGS = {
    "-s", "--settings", "--run-settings", "--test-adapter-path", "-a",
    "--logger", "-l", "-o", "--output", "-p", "--property", "--artifacts-path",
    "-e", "--environment",
}
_DENO_FORBIDDEN_FLAGS = {
    "-A", "-W", "-N", "-E", "-S", "-R",
    "--allow-all", "--allow-run", "--allow-write", "--allow-net", "--allow-ffi",
    "--allow-env", "--allow-sys", "--allow-read", "--allow-scripts", "--allow-import",
    "--eval", "--preload", "--config", "-c", "--import-map",
}
_CARGO_FORBIDDEN_FLAGS = {"--config", "--manifest-path", "--target-dir", "-Z"}
_STREAM_UTILITY_TOOLS = {"test", "[", "grep", "diff", "cmp", "ls", "wc", "head", "tail", "sort", "uniq", "cat", "true", "false"}
_RUNNER_FORBIDDEN_FLAGS = {
    "-p", "-c", "-d", "--config", "--config-file", "--configuration", "--rootdir", "--confcutdir", "--basetemp", "--import-mode",
    "--override-ini", "--plugin", "--plugins", "--require", "--bootstrap", "--python-executable", "--init-script",
    "--prepend", "--globalsetup", "--globalteardown", "--setupfiles", "--setupfilesafterenv", "--testenvironment",
    "--resolver", "--preset", "--reporter", "--reporters", "--ui", "--rulesdir", "--rules-dir",
    "--fix", "--fix-dry-run", "--write", "-w", "--compress-program", "--files0-from",
    "--files-from", "--exclude-from", "--eval", "--preload", "--node-option", "--file", "-f", "--format", "--project",
    "--output-file", "--outputfile", "--out", "--install-types",
}
_UTILITY_FORBIDDEN_FLAGS = {
    "--compress-program", "--files0-from", "--files-from", "--exclude-from",
    "--from-file", "--to-file",
}
_SAFE_LONG_FLAG_ALLOWLIST = frozenset({
    "--exclude", "--include", "--color", "--check", "--count", "--quiet",
    "--silent", "--recursive", "--verbose", "--version", "--help", "--cov", "--files",
})
_SCHEME_EMBED_RE = re.compile(r"(?:^|[=:,])(?:https?|file|data|npm|npx|jsr|git|ssh|ftp):", re.IGNORECASE)


class Seg:
    """One command in a pipeline."""
    def __init__(self):
        self.argv: List[str] = []
        self.out_null = False      # >/dev/null
        self.err_null = False      # 2>/dev/null
        self.err_to_out = False    # 2>&1


class Pipeline:
    def __init__(self):
        self.negate = False
        self.segs: List[Seg] = [Seg()]


def parse_command(cmd: str) -> Tuple[Optional[List[Tuple[str, Pipeline]]], str]:
    """[(joiner, pipeline), ...] with joiner '' for the first, '&&' or '||' after; or (None, reason)."""
    text = (cmd or "").strip()
    if not text:
        return None, "empty command"
    for bad, why in (("\x00", "null bytes"), ("\n", "multiple lines"), ("\r", "multiple lines"),
                     ("`", "backticks"), ("$", "shell variables or $(...)"), (";", "';'")):
        if bad in text:
            return None, f"uses {why}"
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens: List[str] = list(lex)
    except ValueError as ex:
        return None, f"can't be parsed ({ex})"
    chain: List[Tuple[str, Pipeline]] = [("", Pipeline())]
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        pipe = chain[-1][1]
        seg = pipe.segs[-1]
        if tok in ("&&", "||"):
            chain.append((tok, Pipeline()))
        elif tok == "|":
            pipe.segs.append(Seg())
        elif tok in (">", ">>", "&>"):
            fd = seg.argv.pop() if seg.argv and seg.argv[-1] in ("1", "2") and tok != "&>" else "1"
            if i + 1 >= len(tokens) or tokens[i + 1] != _DEV_NULL:
                return None, "writes output to a file (only >/dev/null is allowed)"
            if tok == "&>":
                seg.out_null = seg.err_null = True
            elif fd == "2":
                seg.err_null = True
            else:
                seg.out_null = True
            i += 1
        elif tok == ">&":
            fd = seg.argv.pop() if seg.argv and seg.argv[-1] in ("1", "2") else "1"
            if fd != "2" or i + 1 >= len(tokens) or tokens[i + 1] != "1":
                return None, "unsupported redirect (only 2>&1)"
            seg.err_to_out = True
            i += 1
        elif tok and all(ch in "();<>|&" for ch in tok):
            return None, f"uses '{tok}'"
        elif tok == "!" and not seg.argv and len(pipe.segs) == 1 and not pipe.negate:
            pipe.negate = True
        else:
            seg.argv.append(tok)
        i += 1
    for _j, pipe in chain:
        if any(not s.argv for s in pipe.segs):
            return None, "has an empty part"
    return chain, ""


def _path_problem(arg: str, launcher: bool) -> Optional[str]:
    if arg == _DEV_NULL:
        return None
    if arg.startswith("@") and len(arg) > 1:
        sub = _path_problem(arg[1:], launcher=True)
        return sub or f"refers to response file '{arg}'"
    check = arg[:-3] if arg.endswith("...") else arg  # Go's recursive package pattern: ./... or pkg/...
    if ".." in check:
        return f"refers to '{arg}' (no '..' allowed)"
    if "://" in arg or (launcher and (_SCHEME.match(arg) or _SCHEME_EMBED_RE.search(arg))) or _SCHEME_EMBED_RE.search(arg):
        return f"refers to a URL or scheme ('{arg}')"
    pieces = [arg]
    if arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
        pieces.append(arg[2:])  # -I/etc, -o/tmp/x
        for i in range(1, len(arg)):
            if arg[i] == "/" or arg[i:].startswith("~"):
                pieces.append(arg[i:])
    for sep in ("=", ":", ","):
        pieces += [p for piece in list(pieces) for p in piece.split(sep)]
    for piece in pieces:
        if (piece.startswith("/") and piece != _DEV_NULL) or piece.startswith("~"):
            return f"refers to '{arg}', outside the project"
    return None


def _forbidden_flag(args: List[str], forbidden: set, *, skip_jvm_props: bool = False) -> Optional[str]:
    long_banned = {f.lower() for f in forbidden if f.startswith("--")}
    short_banned = {f for f in forbidden if f.startswith("-") and not f.startswith("--")}
    for a in args:
        if not a.startswith("-"):
            continue
        raw_head = a.split("=", 1)[0].split(":", 1)[0]
        if raw_head.startswith("--"):
            low_head = raw_head.lower()
            if low_head in long_banned:
                return f"uses disallowed option '{a}'"
            if len(low_head) >= 3 and low_head not in _SAFE_LONG_FLAG_ALLOWLIST:
                if any(b.startswith(low_head) for b in long_banned):
                    return f"uses disallowed option '{a}'"
            continue
        if len(raw_head) > 1 and raw_head[1:].isdigit():
            continue
        if raw_head in short_banned:
            return f"uses disallowed option '{a}'"
        if skip_jvm_props and raw_head.startswith("-D"):
            low_prop = a.lower()
            if any(bad in low_prop for bad in ("jvmargs", "executable", "java.options", "javaagent", "script", "shell")):
                return f"uses disallowed JVM property '{a}'"
            continue
        if len(raw_head) > 2:
            # Inspect bundled short options (e.g. -2f, -sf, -qp, -uo), continuing past digits
            for ch in raw_head[1:]:
                if ch.isdigit():
                    continue
                if not ch.isalpha():
                    break
                opt = "-" + ch
                if opt in short_banned:
                    return f"uses disallowed option '{a}'"
    return None


def _check_project_args(args: List[str], project: Optional[Path]) -> Optional[str]:
    for a in args:
        if a in ("", _DEV_NULL):
            continue
        candidates: List[str] = []
        if a.startswith("-"):
            for sep in ("=", ":"):
                if sep in a:
                    val = a.split(sep, 1)[1]
                    if val and val != _DEV_NULL:
                        candidates.extend(p for p in val.split(",") if p and p != _DEV_NULL)
            if not a.startswith("--") and "=" not in a and ":" not in a and len(a) > 2:
                for i in range(2, len(a)):
                    suf = a[i:]
                    if suf and suf != _DEV_NULL:
                        candidates.append(suf)
            if not candidates:
                continue
        elif "," in a:
            candidates.extend(p for p in a.split(",") if p and p != _DEV_NULL)
        else:
            candidates.append(a)
        for cand_str in candidates:
            rel_check = cand_str[:-3] if cand_str.endswith("/...") else cand_str
            norm_parts = Path(rel_check.replace("\\", "/")).parts
            if norm_parts and norm_parts[0].lower() in {".git", ".omnicli"}:
                return f"accesses protected directory '{a}'"
            if project is not None:
                cand = project / rel_check
                if os.path.lexists(str(cand)) or security.has_symlink_component(rel_check, root=project):
                    if not security.is_within(project, cand, allow_root=True, reject_symlinks=True):
                        return f"refers to '{a}', which escapes project boundaries"
    return None


def _project_has_module(project: Path, module: str) -> bool:
    top = module.split(".")[0]
    for base in (project, project / "src"):
        mod_file = base / f"{top}.py"
        if os.path.lexists(str(mod_file)):
            if security.is_within(project, mod_file, reject_symlinks=True) and mod_file.is_file():
                return True
        mod_dir = base / top
        if os.path.lexists(str(mod_dir)):
            if security.is_within(project, mod_dir, reject_symlinks=True) and mod_dir.is_dir():
                return True
    return False


def _inside(project: Path, rel: str) -> bool:
    try:
        target = security.resolve_within(project, rel, allow_root=False, reject_symlinks=True)
        return target.is_file()
    except (security.SecurityError, OSError):
        return False


def _check_argv(prog: str, args: List[str], project: Optional[Path]) -> Optional[str]:
    if prog in ("python", "python3"):
        i = 0
        while i < len(args) and args[i] in _PY_FLAGS:
            i += 1
        if i >= len(args):
            return "python needs -m <module> or a script"
        if args[i] == "-m":
            if i + 1 >= len(args) or not _MODULE.match(args[i + 1]):
                return "python -m needs a module name"
            module = args[i + 1]
            top = module.split(".")[0]
            if top in RISKY_MODULES:
                return f"runs module '{module}', which can install, serve or execute code"
            if top not in TEST_MODULES and project is not None and not _project_has_module(project, module):
                return f"runs module '{module}', which is neither a test module nor part of the project"
            trailing = args[i + 2:]
            bad_flag = _forbidden_flag(trailing, _RUNNER_FORBIDDEN_FLAGS | {"-o"})
            if bad_flag:
                return bad_flag
            return _check_project_args(trailing, project)
        elif args[i].startswith("-"):
            return f"uses python option '{args[i]}' (only -m <module> or a script file is allowed)"
        elif not args[i].endswith(".py"):
            return f"runs '{args[i]}' with python (only .py files in the project)"
        elif project is not None and not _inside(project, args[i]):
            return f"runs '{args[i]}', which isn't a file in the project"
        return _check_project_args(args[i:], project)
    if prog == "node":
        if not args:
            return "node needs --test or a script"
        if args[0] == "--test":
            extra = [a for a in args[1:] if a.startswith("-")]
            if extra:
                return f"uses node option '{extra[0]}' after --test (only test file paths)"
            return _check_project_args(args[1:], project)
        if args[0].startswith("-"):
            return f"uses node option '{args[0]}' (only --test or a script file is allowed)"
        if not args[0].endswith((".js", ".mjs", ".cjs")):
            return f"runs '{args[0]}' with node (only .js files in the project)"
        if project is not None and not _inside(project, args[0]):
            return f"runs '{args[0]}', which isn't a file in the project"
        return _check_project_args(args, project)
    if prog in _PKG_RUNNERS:
        if not args:
            return f"{prog} needs 'test' or 'run <script>'"
        bad_flag = _forbidden_flag(args[1:], _PKG_FORBIDDEN_FLAGS)
        if bad_flag:
            return bad_flag
        if any("=" in a for a in args[1:] if a.startswith("--") and not a.startswith("--watch=")):
            return f"{prog} disallowed flag assignment"
        if args[0] in ("test", "t"):
            return _check_project_args(args[1:], project)
        if args[0] in ("run", "run-script") and len(args) > 1 and _WORD.match(args[1]):
            return _check_project_args(args[2:], project)
        return f"runs '{prog} {args[0]}' (only '{prog} test' or '{prog} run <script>' is allowed)"
    if prog == "npx":
        if not args or args[0] not in NPX_TOOLS:
            return "npx may only run a known test tool"
        tool = args[0]
        if project is not None:
            tool_bin = project / "node_modules" / ".bin" / tool
            if not os.path.lexists(str(tool_bin)) or not security.is_within(project, tool_bin, reject_symlinks=False):
                return f"npx {tool} isn't installed in the project (it would be downloaded)"
        if tool == "playwright" and (len(args) < 2 or args[1] != "test"):
            return "npx playwright may only run 'test'"
        trailing = args[1:]
        bad_flag = _forbidden_flag(
            trailing,
            _RUNNER_FORBIDDEN_FLAGS | _PKG_FORBIDDEN_FLAGS | {"-r", "-y", "--yes", "--call", "-p", "--package", "--ignore-existing", "-o", "--output"},
        )
        if bad_flag:
            return bad_flag
        return _check_project_args(trailing, project)
    if prog in _SUBCOMMANDS:
        if not args or args[0] not in _SUBCOMMANDS[prog]:
            return f"runs '{prog} {args[0] if args else ''}' (allowed: {', '.join(sorted(_SUBCOMMANDS[prog]))})"
        trailing = args[1:]
        if prog == "go":
            if any("@" in a for a in args):
                return "fetches a Go module version (@)"
            bad_flag = _forbidden_flag(trailing, _GO_FORBIDDEN_FLAGS)
            if bad_flag:
                return bad_flag
        elif prog == "deno":
            bad_flag = _forbidden_flag(trailing, _DENO_FORBIDDEN_FLAGS)
            if bad_flag:
                return bad_flag
        elif prog == "cargo":
            bad_flag = _forbidden_flag(trailing, _CARGO_FORBIDDEN_FLAGS)
            if bad_flag:
                return bad_flag
        elif prog in ("mvn", "gradle", "swift"):
            if prog == "mvn" and any(":" in a and not a.startswith("-D") for a in trailing):
                return "runs explicit Maven plugin goal"
            bad_flag = _forbidden_flag(trailing, _BUILD_TOOL_FORBIDDEN_FLAGS, skip_jvm_props=(prog in ("mvn", "gradle")))
            if bad_flag:
                return bad_flag
        elif prog == "dotnet":
            bad_flag = _forbidden_flag(trailing, _DOTNET_FORBIDDEN_FLAGS)
            if bad_flag:
                return bad_flag
        return _check_project_args(trailing, project)
    if prog == "make":
        if any("=" in a for a in args):
            return "make variable overrides are not allowed"
        bad_flag = _forbidden_flag(args, _MAKE_FORBIDDEN_FLAGS)
        if bad_flag:
            return bad_flag
        return _check_project_args(args, project)
    if prog in _STREAM_UTILITY_TOOLS:
        banned = set(_UTILITY_FORBIDDEN_FLAGS)
        if prog == "sort":
            banned |= {"-o", "--output"}
        elif prog == "grep":
            banned |= {"-f", "--file"}
        bad_flag = _forbidden_flag(args, banned)
        if bad_flag:
            return bad_flag
        return _check_project_args(args, project)
    if prog == "ruff" and args and args[0] == "format" and "--check" not in args:
        return "modifies source files via 'ruff format' without --check"
    extra_ban = {"-o", "--output"}
    if prog in ("jest", "vitest", "mocha", "eslint", "rspec"):
        extra_ban.add("-r")
    if prog == "mocha":
        extra_ban.add("-n")
    bad_flag = _forbidden_flag(args, _RUNNER_FORBIDDEN_FLAGS | extra_ban)
    if bad_flag:
        return bad_flag
    return _check_project_args(args, project)


def check_verify_command(cmd: str, project_dir=None) -> Tuple[bool, str]:
    """(True, "") if the command may run, else (False, reason). With project_dir, also check that the
    modules/scripts/tools it runs really belong to the project (done right before running)."""
    project = Path(project_dir) if project_dir else None
    chain, why = parse_command(cmd)
    if chain is None:
        return False, why
    for _joiner, pipe in chain:
        for n, seg in enumerate(pipe.segs):
            prog, args = seg.argv[0], seg.argv[1:]
            if "=" in prog:
                return False, "sets environment variables"
            if "/" in prog:
                return False, f"runs '{prog}' by path (only known test tools may run)"
            if prog not in ALLOWED_PROGRAMS:
                return False, f"runs '{prog}', which isn't a known test tool"
            if n > 0 and prog not in PIPE_PROGRAMS:
                return False, f"pipes into '{prog}'"
            for arg in args:
                problem = _path_problem(arg, prog in _LAUNCHERS)
                if problem:
                    return False, problem
            problem = _check_argv(prog, args, project)
            if problem:
                return False, problem
    return True, ""


def verify_allowed(cmd: str, policy: str = "strict", project_dir=None) -> Tuple[bool, str]:
    if str(policy or "strict").lower() == "trust":
        return True, ""
    return check_verify_command(cmd, project_dir)


# --------------------------------------------------------------------------- sandbox

_HOME_TOOLCHAIN_READ = ["Library/Python", ".pyenv", ".nvm", ".cargo",
                        ".rustup", "go", ".local/lib", ".deno", ".bun", ".gradle", ".m2", "Library/pnpm",
                        ".volta", ".asdf"]
_HOME_TOOLCHAIN_EXEC = ["Library/Python", ".pyenv", ".nvm", ".cargo/bin", ".rustup", "go/bin", ".deno/bin", ".bun/bin",
                        ".volta", ".asdf", "Library/pnpm"]
_DENIED_TOOLS = [
    "/usr/bin/security", "/usr/bin/osascript", "/usr/bin/open", "/usr/bin/curl", "/usr/bin/ssh",
    "/usr/bin/scp", "/usr/bin/sftp", "/usr/bin/nc", "/usr/bin/ftp", "/usr/bin/git",
    "/usr/bin/pbpaste", "/usr/bin/defaults",
    "/opt/homebrew/bin/git", "/opt/homebrew/bin/curl", "/usr/local/bin/git", "/usr/local/bin/curl",
]
_HOME_SECRET_SUBPATHS = [".ssh", ".aws", ".gnupg", ".kube", ".omnicli"]
_HOME_SECRET_LITERALS = [
    ".cargo/config.toml", ".cargo/credentials", ".cargo/credentials.toml", ".m2/settings.xml",
    ".gradle/gradle.properties", ".npmrc", ".netrc", ".pypirc", ".git-credentials",
]


def _sb_quote(path) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def sandbox_prefix(project_dir, ephemeral_tmp: Optional[Path] = None) -> Optional[List[str]]:
    """OS sandbox argv prefix (macOS sandbox-exec or Linux bwrap), or None if unavailable."""
    project = Path(os.path.realpath(str(Path(project_dir).expanduser())))
    home = Path(os.path.realpath(str(Path.home())))
    if project == home or project in home.parents:
        return None
    if sys.platform == "darwin":
        if not shutil.which("sandbox-exec"):
            return None
        sub = lambda paths: " ".join(f"(subpath {_sb_quote(p)})" for p in paths)
        lit = lambda paths: " ".join(f"(literal {_sb_quote(p)})" for p in paths)
        readable = [project] + [home / p for p in _HOME_TOOLCHAIN_READ]
        if ephemeral_tmp is not None:
            readable.append(Path(os.path.realpath(str(ephemeral_tmp))))
        runnable = [project] + [home / p for p in _HOME_TOOLCHAIN_EXEC]
        writable = [project, Path("/dev")]
        if ephemeral_tmp is not None:
            writable.append(Path(os.path.realpath(str(ephemeral_tmp))))
        else:
            writable.extend([Path("/private/var/folders"), Path("/private") / "tmp"])
        denied_tools = lit(_DENIED_TOOLS)
        denied_home_subs = sub([home / p for p in _HOME_SECRET_SUBPATHS])
        denied_home_lits = lit([home / p for p in _HOME_SECRET_LITERALS])
        protected_proj = sub([project / ".git", project / ".omnicli"])
        omnicli_proj = lit([]) if False else sub([project / ".omnicli"])
        profile = (
            "(version 1)(allow default)(deny network*)"
            f"(deny file-read-data (subpath {_sb_quote(home)}))"
            f"(deny file-read-metadata {denied_home_subs})"
            f"(allow file-read-data {sub(readable)})"
            f"(deny file-read-data {denied_home_subs} {denied_home_lits} {omnicli_proj})"
            f"(deny process-exec (subpath {_sb_quote(home)}) {denied_tools})"
            f"(allow process-exec {sub(runnable)})"
            f"(deny process-exec {protected_proj})"
            f"(deny file-write* (require-not (require-any {sub(writable)})))"
            f"(deny file-write* {protected_proj})"
        )
        return ["sandbox-exec", "-p", profile]
    if sys.platform.startswith("linux"):
        bwrap = shutil.which("bwrap")
        if not bwrap:
            return None
        cmd = [
            bwrap, "--unshare-all", "--die-with-parent",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", str(home),
        ]
        def _safe_real_exists(p: Path) -> bool:
            try:
                return (not os.path.islink(str(p))) and p.exists()
            except OSError:
                return False

        for sub_rel in _HOME_TOOLCHAIN_READ:
            src = home / sub_rel
            if _safe_real_exists(src):
                cmd.extend(["--ro-bind", str(src), str(src)])
        for lit_rel in _HOME_SECRET_LITERALS:
            dst = home / lit_rel
            if os.path.lexists(str(dst)) and (os.path.islink(str(dst)) or dst.exists()):
                cmd.extend(["--ro-bind", "/dev/null", str(dst)])
        cmd.extend(["--tmpfs", "/tmp", "--tmpfs", "/var/tmp"])
        if ephemeral_tmp is not None:
            etmp = Path(os.path.realpath(str(ephemeral_tmp)))
            cmd.extend(["--bind", str(etmp), str(etmp)])
        cmd.extend(["--bind", str(project), str(project)])
        for guard in (project / ".git", project / ".omnicli"):
            if _safe_real_exists(guard):
                cmd.extend(["--ro-bind", str(guard), str(guard)])
        cmd.append("--")
        return cmd
    return None


def sandbox_argv(cmd: str, project_dir) -> Optional[List[str]]:
    """Shell form for verify_policy=trust: ["sandbox-exec", ..., "/bin/sh", "-c", cmd] or None."""
    prefix = sandbox_prefix(project_dir)
    return prefix + ["/bin/sh", "-c", cmd] if prefix else None


# --------------------------------------------------------------------------- execution (no shell)

def _kill_proc_group(p: subprocess.Popen) -> None:
    runtime_proc.terminate_process_group(p, grace=0.5, force_kill=True)


def _run_pipeline(pipe: Pipeline, cwd: Path, env, prefix: Optional[List[str]], deadline: float) -> Tuple[int, str, bool]:
    """Run one pipeline (a | b | c) without a shell using selector I/O, pipefail, and monotonic deadline."""
    search_path = (env or {}).get("PATH")

    def _resolve(prog: str) -> Optional[str]:
        exe = shutil.which(prog, path=search_path)
        if not exe and env is None:
            exe = shutil.which(prog)
        return exe

    specs = [
        runtime_proc.PipelineSegmentSpec(
            argv=seg.argv,
            out_null=seg.out_null,
            err_null=seg.err_null,
            err_to_out=seg.err_to_out,
        )
        for seg in pipe.segs
    ]
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 124, "verify command timed out", True
    res = runtime_proc.run_pipeline_monitored(
        specs,
        cwd=cwd,
        env=env,
        timeout=remaining,
        max_output_bytes=_MAX_OUTPUT_BYTES,
        resolve_executable=_resolve,
        prefix=prefix,
    )
    if res.timed_out:
        return 124, "verify command timed out", True
    combined = (res.stdout + res.stderr)[:_MAX_OUTPUT_BYTES]
    return res.exit_code, combined, False


def _sandbox_prefix_compat(cwd: Path, tmp_dir: Optional[Path]) -> Optional[List[str]]:
    try:
        return sandbox_prefix(cwd, ephemeral_tmp=tmp_dir)
    except TypeError:
        return sandbox_prefix(cwd)


def run_verify_command(cmd: str, cwd, env=None, timeout: float = 600, policy: str = "strict",
                       sandbox: bool = True) -> Tuple[int, str]:
    """Run a verify command. strict: validated argvs executed WITHOUT a shell (fail-closed sandbox).
    trust: the raw text via /bin/sh (still sandboxed unless sandbox=False). Returns (exit code, output)."""
    cwd = Path(cwd)
    base_env = dict(env) if env is not None else security.filtered_env()
    deadline = time.monotonic() + float(timeout)
    with tempfile.TemporaryDirectory(prefix="omnicli-vfy-") as tmp_str:
        tmp_path = Path(os.path.realpath(tmp_str))
        if sandbox:
            base_env["TMPDIR"] = str(tmp_path)
            base_env["TEMP"] = str(tmp_path)
            base_env["TMP"] = str(tmp_path)
            base_env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
            base_env["PIP_CACHE_DIR"] = str(tmp_path / "pip-cache")
            base_env["NPM_CONFIG_CACHE"] = str(tmp_path / "npm-cache")
            prefix = _sandbox_prefix_compat(cwd, tmp_path)
            if prefix is None:
                return 126, (
                    "not run: verification sandbox (verify_sandbox=true) is unavailable on this host; "
                    "run in an isolated container and set verify_sandbox=false to explicitly opt out"
                )
        else:
            prefix = None

        if str(policy or "strict").lower() == "trust":
            argv = (prefix or []) + ["/bin/sh", "-c", cmd]
            res = runtime_proc.run_monitored(
                argv,
                cwd=cwd,
                env=base_env,
                timeout=max(0.05, deadline - time.monotonic()),
                max_output_bytes=_MAX_OUTPUT_BYTES,
            )
            if res.timed_out:
                return 124, "verify command timed out"
            if res.error:
                return res.exit_code, res.error
            return res.exit_code, (res.stdout + res.stderr)[:_MAX_OUTPUT_BYTES]
        ok, why = check_verify_command(cmd, cwd)
        if not ok:
            return 126, f"not run: the command {why}"
        chain, why = parse_command(cmd)
        if chain is None:
            return 126, f"not run: the command {why}"
        status, output = 0, []
        for joiner, pipe in chain:
            if (joiner == "&&" and status != 0) or (joiner == "||" and status == 0):
                continue
            status, out, timed_out = _run_pipeline(pipe, cwd, base_env, prefix, deadline)
            output.append(out)
            if timed_out:
                status = 124
                break
            if pipe.negate:
                status = 0 if status != 0 else 1
        return status, "".join(output)[:_MAX_OUTPUT_BYTES]
