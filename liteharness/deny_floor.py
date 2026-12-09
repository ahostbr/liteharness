"""The deny floor: shell commands that no profile, standing rule or flag can run.

ONE RULE SET, TWO RUNTIMES. Canonical: liteharness-oss `liteharness/deny_floor.py`
(the Claude Code PreToolUse hook). LiteTUI vendors a byte-identical copy at
`src/litetui/deny_floor.py` (its tool-policy deny gate), because neither runtime
can import the other: LiteTUI's venv has no liteharness and the hook's Python
has no litetui. Edit the canonical file, then run LiteTUI's
`scripts/sync_deny_floor.py`; a LiteTUI test fails while the two differ.

Why it exists (2026-09-26 16:45): an AUTONOMOUS seat ran
`$home='...'; Remove-Item $home -Recurse -Force -ErrorAction SilentlyContinue`.
$HOME is read-only in PowerShell, the assignment failed without stopping the
script, and the user's profile folder was deleted. The command WAS classified
as destructive; the profile allowed it anyway. This floor sits below every
profile.

Four rules, all about what the command TARGETS, never about how it is spelled:

  home-variable-delete    any delete whose target is a home-directory variable
                          ($home, $HOME, ~, $env:USERPROFILE, %USERPROFILE%,
                          $env:HOME, ...). A string classifier cannot know what
                          such a variable holds at run time, so the literal is
                          refused whatever the script claims to assign it.
  protected-root-delete   a RECURSIVE delete whose resolved target is, or
                          contains, a drive root, a user profile root, the
                          profile's .claude/.codex/.liteharness/.litesuite, a
                          git repository root (a `.git` DIRECTORY; a worktree's
                          `.git` file is not one), or a folder containing the
                          workspace (the workspace itself only when it is a repo).
  owner-launcher          every parser-recognized executable `run` / `run.bat`
                          launcher is refused, without private path identity.
                          This includes bare, relative and absolute spellings,
                          nonexistent files and another checkout's launcher;
                          resolution, PATH, PATHEXT and environment/configuration
                          claims do not narrow the refusal. Existing reader and
                          proven literal-data exclusions remain: mentioning a
                          launcher is not necessarily executing it. This is a
                          bounded command recognizer, not a sandbox for arbitrary
                          scripts, variables, aliases or custom launcher names.
                          Agents use `liteharness spawn` for managed seats.
  jobs-file               writing a LiteTUI data root's `jobs.json`: the file
                          whose rows LiteTUI fires at their RECORDED level, so
                          since T1082 a written row is authority (T1085; Dijkstra
                          f0ae21c1 P1). The target is a file named jobs.json whose
                          folder holds `src/litetui` (a checkout: the default data
                          root), or `.litetui-data.json` (the marker every data root
                          gets on launch, check_data_version; the user's LiteGUI root
                          is not a checkout), or is $LITETUI_DATA_ROOT. A redirect,
                          tee / Out-File / Set-Content / Add-Content / New-Item, a
                          copy ONTO it, any move or rename of it, a delete, an
                          editor, sed -i or `python -c` are writes; a pure reader
                          (cat, type, Get-Content, rg, a copy FROM it, ...)
                          is not. `write_refusal` judges a Write/Edit tool's path
                          by this rule ALONE. LiteTUI passes `jobs=False`: there the
                          rule is seat-dependent (its seat_authority), because the
                          user's own seat may write its schedule. Literal Git reads of the protected schedule are allowed;
                          redirects and native output options defeat that exemption. Relocated Git writers
                          with uncertain targets are refused conservatively. Windows
                          aliases of the name (`jobs.json::$DATA`, `:x`, a trailing
                          dot or space) are the same file (canonical_name, A1).
                          The recognizer takes the file's name as a keyword
                          (`name`, default `jobs.json`), so a caller can ask the
                          same question of another file in a data root; `refusal`
                          asks it of `jobs.json` only. A second keyword
                          (`under`, default none: the file sits directly in the
                          data root) asks it of a file at any depth below one
                          named folder of the data root. A third keyword
                          (`more`, default empty: nothing added) names the
                          recognitions a caller adds, from MORE: a copy or
                          move INTO the folder, a stream suffix on a folder of
                          a path word, the file's short name, a `key=value`
                          word, a linking copy of it, Git pathspec magic, and
                          the path inside a .NET call (T0306-S).

Relative targets resolve against the folder the command is IN at that point:
`cd ~; Remove-Item * -Recurse` is judged as a delete of the profile, because a
cd / chdir / pushd / Set-Location / sl / Push-Location earlier in the same
command moves the base the later targets resolve against.

Ceiling (deliberate): a target, or a cd, held in an arbitrary variable or
expression (`$x`, `$tmp`, `([Environment]::GetFolderPath('UserProfile'))`) is
not resolvable here and is not refused; a delete run from inside a script file
is out of reach; a `find` narrowed by an -o chain or a regex alternation is
taken at its word; a command substitution whose OUTPUT runs as a command
(`$(ls ~) | xargs rm -rf`) is not followed. This is a floor under the danger table, not a sandbox.
The same ceiling holds for the launcher: a path built in a variable, a
`Start-Process -WorkingDirectory` that moves the base, a script that calls
run.bat itself, a renamed copy in the same folder (run.bat opens with
`cd /d "%~dp0"`), a reader's own exec feature (a git `!` alias,
-c core.pager/core.editor, rebase -x; sed's `e`; vim/less `!`) that runs a
path the reader rule excuses, or a spelling that does not resolve here (an admin share
`\\\\host\\C$\\...`, an 8.3 short name) is not seen. Command-position recognition
is intentionally limited to direct launches and the shell wrappers below;
arguments and quoted prose are not treated as executable paths. D3 additionally
recognizes leading complete non-nested PowerShell block comments, simple literal
assignment/return command positions, Start-Process/saps with -Wait/-NoNewWindow/
-PassThru/-FilePath, and finite nohup/time/timeout/exec/command/env wrapper forms
(including literal environment assignments and cmd /v:on|off /e:on|off). Unknown
options, sudo, non-leading/nested block comments and computed values remain
outside this grammar; command -v/-V and option operands are not launches.
Complete literal
PowerShell here-strings in standalone output / terminal Add-Content, Set-Content
or Out-File expressions are data for the launcher rule only when the caller
proves the interpreter with shell="powershell". Unknown / other shells retain
full scanning; syntax or a command's shell argument is not proof. Expandable strings,
execution sinks and ambiguous expression contexts remain scanned; this is a
small conservative allowlist, not a shell parser or a general quotation filter.
Under proven PowerShell, pipes in plain quoted arguments to known data cmdlets
or proven native argv consumers are likewise data, not launch boundaries.
Quoted command heads, execution sinks, unproven heads and richer quoted syntax
retain the existing scan; unknown shells never gain this argument exemption.
The jobs-file ceiling is the same shape: a path in a variable, a write from
inside a script file or through a reader's own exec feature, an 8.3 short name,
an admin share or a \\\\?\\ prefix, a link made to jobs.json BEFORE this rule was
live, a data root known only to another process's environment, and writers that
are neither hooked agents nor LiteTUI seats (a Codex CLI seat, a plain
subprocess). A data root whose LiteTUI never ran carries no marker, and no
jobs.json either. `jobs.json.lock` is not protected (holding it can stall a
save, never schedule anything). Known over-blocks, fail-safe and only for a
protected jobs.json: `python -m json.tool jobs.json`, `sed -n p jobs.json`, an
editor opened on it, robocopy naming it, and any worktree or test root that
carries the marker (tests write it in-process, never through an agent's tool).
"""
from __future__ import annotations

import fnmatch
import os
import re
import unicodedata
from functools import wraps
from pathlib import Path


class UnresolvablePath(ValueError):
    """A literal path cannot be checked; callers must refuse, not skip it."""

    def __init__(self, path, error):
        self.reason = _say("unresolvable-path",
                           f"cannot resolve path {str(path)!r}: {str(error)!r}",
                           "Supply a valid, resolvable literal path instead.")
        super().__init__(self.reason)


def _path_refusal(check):
    """Translate only path-check failures at the sentence-returning floor doors."""
    @wraps(check)
    def guarded(*args, **kwargs):
        try:
            return check(*args, **kwargs)
        except UnresolvablePath as error:
            return error.reason
    return guarded


def _check_path_text(text: str, *, allow_globs: bool = False) -> None:
    if "\x00" in text:
        raise UnresolvablePath(text, "embedded null character in path")
    # The '?' in Windows' extended-length namespace is not a filename glob.
    checked = text[4:] if text.replace("/", "\\").startswith("\\\\?\\") else text
    forbidden = '<>"|' + ("" if allow_globs else "?*")
    if os.name == "nt" and any(ch in forbidden or ord(ch) < 32 for ch in checked):
        raise UnresolvablePath(text, "invalid Windows path character")


def resolve_path(path: Path, *, expanduser: bool = False) -> Path:
    """Resolve a literal or raise UnresolvablePath (never a lexical safe fallback).

    Missing paths remain valid with pathlib's non-strict resolution. Malformed
    literals and filesystem failures cannot establish a safe target. Shared by
    the seat guard, which also translates this exception into a refusal.
    """
    try:
        expanded = path.expanduser() if expanduser else path
        _check_path_text(str(expanded))
        return expanded.resolve()
    except UnresolvablePath:
        raise
    except (OSError, ValueError, RuntimeError) as error:
        raise UnresolvablePath(path, error) from error


HOME_VARIABLES = frozenset({
    "~", "$home", "${home}", "$env:home", "${env:home}",
    "$env:userprofile", "${env:userprofile}", "$userprofile", "${userprofile}",
    "%userprofile%", "%home%", "%homedrive%%homepath%",
})
HARNESS_DIRS = (".claude", ".codex", ".liteharness", ".litesuite")
#: Launcher recognition is identity-free: no environment/config may hide a launcher.

#: A delete verb at a word boundary. `find` counts only with -delete / -exec rm.
_VERB = re.compile(
    r"(?i)(?<![\w.$-])(remove-item|rimraf|rmdir|rm|rd|del|erase|ri|find)"
    r"(?:\.exe)?(?![\w.:\\-])")
#: A shell word: quoted runs may hold spaces, `"$HOME"/*` stays one word, and an
#: unbalanced quote (the end of a `-c "..."` string) is a word of its own.
_TOKEN = re.compile(r"""(?:"[^"]*"|'[^']*'|[^\s"'])+|["']""")
_CMD_VERBS = frozenset({"rd", "rmdir", "del", "erase"})  # take cmd.exe /s /q flags
#: PowerShell Remove-Item parameters whose value is a PATTERN that narrows what
#: is deleted, never a target (review 10cfe750). Prefixes of 3+ letters count.
_PATTERN_PARAMS = ("include", "exclude", "filter")
#: A find predicate that narrows what is deleted. Without one, `find X -delete`
#: (even with `-type f`) empties X, so it is judged as a recursive delete of X.
_FIND_FILTERS = frozenset({
    "-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex",
    "-iregex", "-newer", "-mtime", "-mmin", "-atime", "-amin", "-ctime", "-cmin",
    "-size", "-empty", "-user", "-group", "-perm", "-links", "-inum", "-samefile",
})
#: ...except a name/path/regex test whose pattern is only wildcards: `-name '*'`
#: matches everything, so it narrows nothing (review a93de8a9 R2).
_PATTERN_TESTS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename",
                            "-iwholename", "-regex", "-iregex"})


#: Folders a name pattern must not be aimed at (review 1daaa224 S2).
_PROTECTED_NAMES = (*HARNESS_DIRS, ".git")


def _find_filtered(words: list[str]) -> bool:
    """Does this find expression (lower-case, unquoted words) narrow its matches?

    Not narrowing: a negated test (`! -name x` keeps everything else, S1); a
    pattern of wildcards only (R2); a name or path pattern whose LAST segment
    matches a protected folder's name (`-name .claude`, `-name '.c*'` S2;
    `-path '*/.claude'` F-B)."""
    for i, word in enumerate(words):
        if i and words[i - 1] in ("!", "-not"):
            continue
        if word in _PATTERN_TESTS:
            pattern = words[i + 1] if i + 1 < len(words) else ""
            if re.fullmatch(r"[*?.+]*", pattern):
                continue
            last = re.split(r"[\\/]", pattern)[-1]
            if word not in ("-regex", "-iregex") and any(
                    fnmatch.fnmatchcase(name, last) for name in _PROTECTED_NAMES):
                continue
            return True
        if word in _FIND_FILTERS:
            return True
    return False



#: A change of directory; the words after it name the new base.
_CD = re.compile(
    r"(?i)(?<![\w.$-])(?:cd|chdir|pushd|set-location|sl|push-location)(?![\w.:\\-])")
#: `git` STARTING a command, right before the verb, on the same line. `\s+`
#: here crossed a newline, so a line ending in "git" excused the delete on the
#: next line (review 2be2a62c N1: "ls .git\nrm -rf ~" was allowed).
_GIT_VERB = re.compile(r"(?i)(?:^|[;&|\n(])[ \t]*git[ \t]+\Z")  # \Z: `$` matches before a final \n
_GLOB = re.compile(r"[*?]")
_MSYS = re.compile(r"^/([a-z])(/.*)?$", re.IGNORECASE)

#: The last segment of LiteTUI's launcher as a shell word ends it.
_LAUNCH = re.compile(r"(?i)run(?:\.bat)?(?=$|[\s\"'`;&|)}])")
#: The path in front of it: the longest run of path characters.
_PATH_TAIL = re.compile(r"[\w.~$%:\\/-]*\Z")
#: Words that pass a command on rather than being it (`cmd /d /c type x`).
_WRAPPERS = frozenset({
    "cmd", "cmd.exe", "/c", "/d", "/k", "/s", "/q", "call",
    "powershell", "powershell.exe", "pwsh", "pwsh.exe", "-c", "-command",
    "-nop", "-noprofile", "-noninteractive", "bash", "sh",
    # T0105 round 2: more shells and evaluators, PowerShell's -File and its cmdlets
    # that evaluate a string or start a job. Each puts the next word in command position.
    "zsh", "ksh", "dash", "ash", "fish", "-file", "-f",
    "invoke-expression", "iex", "start-job", "sajb",
})
#: PowerShell host options that take the next word as their value.
_WRAPPER_VALUES = frozenset({"-executionpolicy", "-ep", "-windowstyle", "-w",
                             "-workingdirectory", "-wd", "-version", "-inputformat",
                             "-outputformat"})
#: Commands that read or inspect a file without running it.
_READERS = frozenset({
    "cat", "type", "gc", "get-content", "more", "less", "head", "tail", "bat",
    "grep", "egrep", "rg", "findstr", "select-string", "sls", "wc", "git",
    "diff", "fc", "code", "notepad", "vim", "vi", "nano", "ls",
    "dir", "get-item", "gi", "get-childitem", "gci", "test-path", "stat", "file",
    "xxd", "od", "sha256sum", "get-filehash",
    # Copies and moves carry the file; they never run it.
    "copy", "cp", "copy-item", "xcopy", "robocopy", "move", "mv", "move-item",
    # Output heads print their argument and never run it: agents echo file
    # names in status lines all the time.
    "echo", "write-output", "write-host", "printf",
})
#: Readers (and sed) with an exec feature of their own: an option value (`git -c
#: core.pager=`, `rg --pre`), a `+cmd` / `-c` / `-S` / `!` (less, vim, nano), a
#: subcommand (`git bisect run`) or sed's `e`. They excuse the launcher path only
#: in a READ position (T0105); the other readers have no such feature.
_EXEC_READERS = frozenset({"git", "vim", "vi", "nano", "less", "more", "bat", "rg", "sed"})
#: git verbs whose operands are paths and revisions. Not a list of the verbs that
#: run something (bisect run, submodule foreach, rebase -x, difftool): every verb
#: not listed here is not read.
_GIT_READ_VERBS = frozenset({
    "add", "rm", "mv", "restore", "checkout", "reset", "commit", "diff", "show", "log",
    "blame", "annotate", "status", "ls-files", "ls-tree", "cat-file", "grep", "shortlog",
    "whatchanged", "check-ignore", "hash-object", "rev-parse", "rev-list", "diff-tree",
    "diff-files", "diff-index", "update-index",
})
#: git options before the verb that take the next word as their value.
_GIT_VALUE_OPTIONS = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace",
                                "--exec-path", "--config-env", "--super-prefix"})
#: Heads that run their argument as a command (T0105 round 2). Each entry is
#: (options that take a value, value-less flags, positionals before the command,
#: whether NAME=value words are skipped). An option not listed is unknown, and
#: unknown means the launcher IS the wrapped command: refuse when unsure.
_RUNNER_SPECS = {
    "xargs": ("-n -i -l -p -d -s -e -a --max-args --max-procs --delimiter --arg-file "
              "--max-lines --max-chars --eof", "-0 -t -r -x -o --null --verbose "
              "--no-run-if-empty --open-tty --exit --interactive --show-limits", 0, False),
    "nice": ("-n --adjustment", "", 0, False),
    "ionice": ("-c -n -p -u --class --classdata --pid --uid", "-t --ignore", 0, False),
    "setsid": ("", "-c -f -w --ctty --fork --wait", 0, False),
    "stdbuf": ("-i -o -e --input --output --error", "", 0, False),
    "sudo": ("-u -g -p -c -r -t -d --user --group --prompt --chdir",
             "-n -b -s -i -k -e -h -a --non-interactive --background --shell --login", 0, False),
    "doas": ("-u -c", "-n -s", 0, False),
    "watch": ("-n --interval", "-t -b -e -c -x -p -g -q --no-title", 0, False),
    "chronic": ("", "-e -v", 0, False),
    "unbuffer": ("", "-p", 0, False),
    "flock": ("-w --timeout", "-s -x -u -n -o --shared --exclusive --unlock --nonblock --close",
              1, False),
    "strace": ("-o -e -p -s -u -a -b", "-f -ff -t -tt -ttt -T -v -x -xx -y -yy -c -C -d -i -r "
               "-q -qq -n -z", 0, False),
    "taskset": ("-c --cpu-list", "-a --all-tasks", 1, False),
    "chrt": ("", "-b -f -i -o -r -d -m -v --batch --fifo --idle --other --rr --max --verbose",
             1, False),
    "cpulimit": ("-l -p -e --limit --pid --exe", "-i -z -b -v --include-children --lazy "
                 "--background --verbose", 0, False),
    "timeout": ("-s -k --signal --kill-after", "-f -p -v --foreground --preserve-status "
                "--verbose", 1, False),
    "env": ("-u -c --unset --chdir", "-i -0 -v --ignore-environment --null --debug", 0, True),
    "exec": ("-a", "-c -l", 0, False),
    "nohup": ("", "", 0, False),
    "busybox": ("", "", 0, False),
    "eval": ("", "", 0, False), "source": ("", "", 0, False), ".": ("", "", 0, False),
}
_RUNNER_SPECS["ltrace"] = _RUNNER_SPECS["strace"]
#: Heads whose every argument is the program they start, or whose operands this
#: scan cannot tell apart (start's title, wmic's verbs). The launcher after one is
#: a launch.
_PURE_RUNNERS = frozenset({
    "start", "wmic", "invoke-wmimethod", "invoke-cimmethod", "schtasks", "at", "runas",
    "conhost", "wt", "explorer", "rundll32", "mshta", "cscript", "wscript", "forfiles",
    "script", "parallel", "pcalua",
})
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
#: Value-less flags (and options that only READ their operand) that may stand right
#: before the path: any other option word there may take the path as its value
#: (`vim -c`, `-S`, `less +`, `rg --pre`).
_PLAIN_FLAGS = {
    "vim": frozenset("-R -p -o -O -d -b -n -m -M -Z -r -e -E -y -v -N -X".split()),
    "less": frozenset("-N -n -S -i -I -R -r -M -m -F -X -e -E -s -w -W".split()),
    "nano": frozenset("-l -m -c -w -i -B -E -S -A -D -L -v".split()),
    "more": frozenset("-s -d -f -u".split()),
    "bat": frozenset("-n -p -A -P --number --plain --show-all --no-paging".split()),
    "rg": frozenset("--files -n -N -i -I -l -L -c -w -F -S -s -u -uu -v -o -q -H --hidden "
                    "--no-heading --heading --no-filename --count --files-with-matches "
                    "--no-ignore".split()),
    # sed -f reads the path as a script file (a bare operand, 8bee16c); it is not run.
    "sed": frozenset("-n -s -E -r -z -u --quiet --silent -f --file".split()),
}
_PLAIN_FLAGS["vi"] = _PLAIN_FLAGS["vim"]
#: Characters that make quoted text a program or an assignment, not a file name.
_EXEC_MARKER = re.compile(r"[!+=]")

#: The schedule file as a shell word ends it (T1085).
#: ...with any Windows alias of it (Dijkstra 69c7c209 A1): a stream suffix
#: (`::$DATA`, `:x`) and trailing dots name the same file. A trailing space is
#: a separator unquoted, and inside quotes the path tail stops before it anyway.
_JOBS_NAME = "jobs.json"


def _jobs_word(name: str) -> re.Pattern:
    """`name` as the shell word described above; `re` caches the compiled pattern."""
    return re.compile(r"(?i)" + re.escape(name) + r"(?::[^\s\"'`;&|)<>,]*)?\.*(?=$|[\s\"'`;&|)<>,])")


#: A redirect straight onto the path in front of it: `> jobs.json`, `2>>"x\jobs.json"`.
_REDIRECT_ONTO = re.compile(r"(?<![<>=-])>{1,2}\s*[\"']?\Z")
#: Heads that only READ the schedule file. Not the T1054 reader set: an editor,
#: sed/awk (-i) and a copy or move can WRITE it. An output head passes only when
#: no redirect lands on the file, which is checked first.
_JOBS_READERS = frozenset({
    "cat", "type", "gc", "get-content", "more", "less", "head", "tail", "bat",
    "grep", "egrep", "rg", "findstr", "select-string", "sls", "wc",
    "diff", "fc", "ls", "dir", "get-item", "gi", "get-childitem", "gci", "test-path",
    "stat", "file", "xxd", "od", "sha256sum", "get-filehash",
    "echo", "write-output", "write-host", "printf",
})
#: Copies read their SOURCE: only a copy whose destination is the file writes it.
_JOBS_COPIES = frozenset({"cp", "copy", "copy-item", "cpi", "xcopy"})

#: The recognitions a caller may add with `more` (T0306-S). Each is OFF unless
#: named, so with `more` empty no verdict differs from the rule without it, and
#: each only ever adds a refusal.
COPY_INTO = "copy-into"      # A: `cp other/NAME DIR/` writes DIR/NAME
DOLLAR_PATH = "dollar-path"  # G: `DIR::$INDEX_ALLOCATION/NAME` opens DIR/NAME
SHORT_NAME = "short-name"    # H: `rm DIR/SETTIN~1.JSO`, resolved on disk
KEY_VALUE = "key-value"      # J: `dd of=DIR/NAME`
LINK_COPY = "link-copy"      # K: `cp -l DIR/NAME alias` makes a second name for it
PATHSPEC = "pathspec"        # N: `git checkout HEAD -- :/REL`, `:(top)REL`
CALL_PATH = "call-path"      # E: `[IO.File]::WriteAllText('DIR/NAME','x')`
MORE = frozenset({COPY_INTO, DOLLAR_PATH, SHORT_NAME, KEY_VALUE, LINK_COPY, PATHSPEC, CALL_PATH})
#: H: heads that write, move or delete the files they name (a finite list:
#: resolving a word on disk is paid for these only).
_WRITERS = frozenset({
    "rm", "del", "erase", "remove-item", "ri", "unlink", "shred", "truncate", "dd",
    "mv", "move", "move-item", "mi", "ren", "rename", "rename-item", "rni",
    "cp", "copy", "copy-item", "cpi", "xcopy", "ln", "install", "sed",
    "set-content", "sc", "add-content", "ac", "clear-content", "clc", "out-file",
    "tee", "tee-object", "new-item", "ni",
})

#: Recognize complete PowerShell here-strings, including expandable ones so
#: literal-looking text inside an expandable body cannot gain an exemption.
_HERE_STRING = re.compile(r"@(['\"])[ \t]*\r?\n.*?^\1@", re.MULTILINE | re.DOTALL)
#: Deliberately small grammar for terminal writer arguments: no expressions,
#: substitutions, redirects, continuation backticks or further pipelines.
_DATA_WRITER = re.compile(
    r"\|[ \t]*(?:Add-Content|Set-Content|Out-File)"
    r"(?:[ \t]+(?:[\w./:\\-]+|'[^'\r\n]*'|\"[^\"$`\r\n]*\"))*[ \t]*",
    re.IGNORECASE)


def _literal_here_data(command: str) -> list[tuple[int, int]]:
    """Owner-launcher-only exemption for provably inert literal expressions.

    This is not a PowerShell parser. Fail closed outside standalone expressions
    and the three terminal writers. Prefixes containing expression/quote/shell
    syntax remain scanned, including scriptblock/interpreter arguments. Earlier
    accepted data expressions are masked only for this prefix check; deletion
    and cd matching still see the original command, as before.
    """
    # PowerShell recognizes smart single quotes and bare CR line breaks. Our
    # ASCII / LF grammar could swallow an earlier real terminator and commands
    # after it. Do not widen the grammar: any such syntax anywhere restores
    # the original full scan, including when it occurs outside a here-string.
    if any(quote in command for quote in "\u2018\u2019\u201a\u201b") or re.search(r"\r(?!\n)", command):
        return []
    spans = []
    prefix_view = command
    for match in _HERE_STRING.finditer(command):
        if match.group(1) != "'":
            continue
        prefix = prefix_view[:match.start()]
        # Restrict preceding code to simple top-level statements, never an
        # enclosing expression or a continuation from an invocation.
        if not re.fullmatch(r"[\w\s./:\\;-]*", prefix):
            continue
        if re.split(r"[;\n]", prefix)[-1].strip():
            continue
        end = match.end()
        boundary = re.search(r"[;\r\n]", command[end:])
        stop = end + boundary.start() if boundary else len(command)
        suffix = command[end:stop].strip(" \t")
        if suffix and not _DATA_WRITER.fullmatch(suffix):
            continue
        # PowerShell may continue a pipeline on the following line. A newline
        # alone therefore does not prove the string's value remains inert.
        if stop < len(command) and command[stop] != ";":
            following = command[stop:].lstrip()
            # Comments can hide a continued pipeline. Do not try to parse
            # comments (especially block comments); leave the body scanned.
            if following.startswith(("|", "#", "<#")):
                continue
        spans.append((match.start(), end))
        prefix_view = prefix_view[:match.start()] + " " * (stop - match.start()) + prefix_view[stop:]
    return spans



def canonical_name(name: str) -> str:
    """The file name Windows OPENS for `name` (its last path segment), lower-cased.

    A stream suffix (`::$DATA` is the default stream, `:x` a named one) and
    trailing dots and spaces are not part of it: measured with open() by
    Dijkstra (69c7c209 A1), `jobs.json::$DATA`, `jobs.json.` and "jobs.json "
    each overwrote jobs.json. A drive-relative `C:name` keeps its name. The ONE
    definition: is_jobs_file, the shell target and LiteTUI's seat all use it (the
    gate pre-filters on the substring, which this can never escape: the result is
    a prefix of the lowered segment)."""
    segments = re.split(r"[\\/]", name)
    last = segments[-1]
    if len(segments) == 1 and re.match(r"[A-Za-z]:", last):
        last = last[2:]
    return last.split(":", 1)[0].rstrip(" .").lower()


def dealias(path: str, *, allow_globs: bool = True) -> str:
    """`path` with its last segment reduced to the file Windows opens (case kept),
    so a stream suffix never reaches path resolution (a `$DATA` reads as a variable).
    Validate before reduction; direct tool paths pass allow_globs=False."""
    _check_path_text(path, allow_globs=allow_globs)
    head, sep, last = path.replace("/", "\\").rpartition("\\")
    drive = ""
    if not sep and re.match(r"[A-Za-z]:", last):
        drive, last = last[:2], last[2:]
    return head + sep + drive + last.split(":", 1)[0].rstrip(" .")


def is_jobs_file(path, name: str = _JOBS_NAME, under: str | None = None) -> bool:
    """Is `path` a LiteTUI data root's jobs.json (T1085)? Its name, and a folder
    that holds src/litetui (a checkout, the default root), or the
    .litetui-data.json marker every data root gets on launch, or that IS
    $LITETUI_DATA_ROOT. With `under`, the file instead sits at any depth below
    the folder of that name directly inside a data root; the folder's name is
    compared as a file's is (canonical_name)."""
    if path is None:
        return False
    path = Path(path)
    if canonical_name(path.name) != name.lower():
        return False
    if under is None:
        return _is_data_root(path.parent)
    below = canonical_name(under)
    return any(canonical_name(folder.name) == below and _is_data_root(folder.parent)
               for folder in path.parents)


def _is_data_root(folder: Path) -> bool:
    if (folder / "src" / "litetui").is_dir() or (folder / ".litetui-data.json").is_file():
        return True
    root = os.environ.get("LITETUI_DATA_ROOT")
    if not root:
        return False
    root_path = resolve_path(Path(root), expanduser=True)
    return os.path.normcase(str(root_path)) == os.path.normcase(str(folder))


def _jobs_say(target: Path) -> str:
    return _say("jobs-file",
                f"it writes {target}, a LiteTUI data root's schedule file: since T1082 "
                "a job's recorded level IS its authority, so a written row runs at that "
                "level in the user's own LiteTUI",
                "Schedule with /cron or LiteTUI's schedule tools instead.")


def _more_adds(ask, more: frozenset):
    """`more` only ever adds a refusal (T0306-S, fix round 1): the question is
    asked without it first, and that answer stands, a refusal or an exception
    exactly as without `more`. Only when it allows is the question asked again
    with `more`. Legacy ValueError/OSError readings give no answer, but a failed
    literal path proof (UnresolvablePath) keeps develop's fail-closed contract."""
    answer = ask(frozenset())
    if answer or not more:
        return answer
    try:
        return ask(more)
    except UnresolvablePath:
        raise
    except (ValueError, OSError):
        return None


@_path_refusal
def write_refusal(path, workspace, home=None, *, name: str = _JOBS_NAME,
                  under: str | None = None, more: frozenset = frozenset()) -> str | None:
    """The jobs-file refusal for a Write/Edit tool's `file_path`, or None. This
    rule ALONE: a tool write never meets the delete or launcher rules."""
    return _more_adds(lambda m: _write_refusal(path, workspace, home, name, under, m), more)


def _write_refusal(path, workspace, home, name, under, more) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    target = _resolve(dealias(path, allow_globs=False), Path(workspace),
                      Path(home) if home is not None else Path.home(),
                      streams=DOLLAR_PATH in more)
    return _jobs_say(target) if is_jobs_file(target, name, under) else None


def shell_commands(command: str, shell: str | None = None, *, _depth: int = 0) -> list[dict]:
    """Bounded literal argv/control view, shared by the floor and prompt policy.

    Quotes protect separators, not executable substitutions. Bash backslashes,
    PowerShell backticks/doubled single quotes and cmd carets are distinct. An
    unknown interpreter is the conservative union of those interpretations.
    This does not resolve variables, aliases, scripts or eval into runtime effects.
    Each token retains its source span; redirections are separate from argv.
    """
    if shell not in {"bash", "powershell", "cmd"}:
        result = []
        for dialect in ("bash", "powershell", "cmd"):
            result.extend(shell_commands(command, dialect, _depth=_depth))
        return result
    if _depth >= 16:
        # Keep an opaque, incomplete span at the bound; never erase commands.
        return [{"words": [("__opaque__", 0, 0), (command, 0, len(command))], "redirects": [],
                 "raw": command, "shell": shell, "complete": False}]
    result = []
    heredoc = False
    here_inputs = []
    words = []
    redirects = []
    extras = []
    token = ""
    start = None
    quote = ""
    pending = None
    segment_start = 0

    def flush(stop):
        nonlocal token, start, pending
        if start is not None:
            word = (token, start, stop)
            if pending is not None:
                redirects.append((pending, word))
                pending = None
            else:
                words.append(word)
        token, start = "", None

    def finish(stop):
        nonlocal words, redirects, extras, segment_start, pending, here_inputs
        flush(stop)
        if words or redirects:
            result.append({"words": words, "redirects": redirects,
                           "raw": command[segment_start:stop], "shell": shell,
                           "complete": not quote and pending is None, "heredoc": heredoc,
                           "here_inputs": here_inputs, "separator": command[stop:stop + 1]})
        result.extend(extras)
        words, redirects, extras, pending, here_inputs = [], [], [], None, []
        segment_start = stop + 1

    i = 0
    while i < len(command):
        ch = command[i]
        # Single quotes are ordinary characters in cmd.exe.
        if quote == "'":
            if ch == "'":
                if shell == "powershell" and command[i:i + 2] == "''":
                    token += "'"
                    i += 2
                    continue
                quote = ""
            else:
                token += ch
            i += 1
            continue
        escape = (shell == "bash" and ch == "\\" and
                  (not quote or (i + 1 < len(command) and command[i + 1] in '$`"\\\n')))
        escape |= shell == "powershell" and ch == "`"
        escape |= shell == "cmd" and ch == "^" and not quote
        if escape and i + 1 < len(command):
            if start is None:
                start = i
            if command[i + 1] != "\n":
                token += command[i + 1]
            i += 2
            continue
        # Bash ANSI-C quotes are literal decoded strings, not variables.
        if shell == "bash" and command[i:i + 2] == "$'" and not quote:
            if start is None:
                start = i
            j = i + 2
            value = ""
            while j < len(command) and command[j] != "'":
                if command[j] == "\\" and j + 1 < len(command):
                    m = re.match(r"\\(?:x[0-9a-fA-F]{1,2}|[0-7]{1,3}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})", command[j:])
                    if m:
                        digits = m.group(0)[2:] if m.group(0)[1] in "xuU" else m.group(0)[1:]
                        try:
                            value += chr(int(digits, 16 if m.group(0)[1] in "xuU" else 8))
                        except ValueError:
                            value += m.group(0)
                        j += len(m.group(0))
                        continue
                    value += {"n": "\n", "r": "\r", "t": "\t"}.get(command[j + 1], command[j + 1])
                    j += 2
                    continue
                value += command[j]
                j += 1
            token += value
            if j == len(command):
                quote = "'"
            i = min(j + 1, len(command))
            continue
        if ch == '"' or (ch == "'" and shell != "cmd"):
            if start is None:
                start = i
            if not quote:
                quote = ch
            elif quote == ch:
                quote = ""
            else:
                token += ch
            i += 1
            continue
        # Executable substitutions, including inside double quotes. Find their
        # matching boundary with this dialect's quotes/escapes, not raw split.
        process_substitution = shell == "bash" and not quote and command[i:i + 2] in {"<(", ">("}
        substitution = (command[i:i + 2] == "$(" and shell != "cmd") or process_substitution
        backtick = ch == "`" and shell == "bash"
        if substitution or backtick:
            begin = i + (2 if substitution else 1)
            j, level, inner_quote = begin, 1, ""
            while j < len(command):
                c = command[j]
                if ((shell == "bash" and c == "\\" and inner_quote != "'")
                        or (shell == "powershell" and c == "`")):
                    j += 2
                    continue
                if inner_quote:
                    if c == inner_quote:
                        inner_quote = ""
                elif c in "\"'":
                    inner_quote = c
                elif backtick and c == "`":
                    break
                elif substitution and c == "(":
                    level += 1
                elif substitution and c == ")":
                    level -= 1
                    if level == 0:
                        break
                j += 1
            extras.extend(shell_commands(command[begin:j], shell, _depth=_depth + 1))
            if start is None:
                start = i
            token += command[i:min(j + 1, len(command))]
            i = min(j + 1, len(command))
            continue
        if not quote and ch == "#" and shell != "cmd" and start is None:
            finish(i)
            newline = command.find("\n", i)
            if newline < 0:
                break
            i = newline + 1
            segment_start = i
            continue
        if not quote and shell == "powershell" and ch == "{" and re.fullmatch(r"\s*&\s*", command[segment_start:i]):
            # Literal invoked scriptblock. Data scriptblocks passed to an output
            # command do not gain executable meaning from their spelling.
            level, j = 1, i + 1
            inner_quote = ""
            while j < len(command):
                c = command[j]
                if c == "`":
                    j += 2
                    continue
                if inner_quote:
                    if c == inner_quote:
                        inner_quote = ""
                elif c in "\"'":
                    inner_quote = c
                elif c == "{":
                    level += 1
                elif c == "}":
                    level -= 1
                    if not level:
                        break
                j += 1
            extras.extend(shell_commands(command[i + 1:j], shell, _depth=_depth + 1))
            i = min(j + 1, len(command))
            continue
        if not quote and ch in "(){}" and (shell != "powershell" or ch in "()"):
            finish(i)
            i += 1
            segment_start = i
            continue
        if not quote and ch in ("|&\n\r" if shell == "cmd" else ";|&\n\r"):
            # PowerShell's invocation operator is not a separator.
            if ch == "&" and shell == "powershell" and not words and start is None:
                i += 1
                continue
            finish(i)
            i += 1
            while i < len(command) and command[i] == ch and ch in "|&":
                i += 1
            segment_start = i
            continue
        if not quote and shell == "bash" and command[i:i + 2] == "<<":
            # Recognize the operator in the current lexical context, never a
            # quoted outer -c payload. The actual argv here identifies its sink.
            match = re.match(r"<<(-?)[ \t]*(['\"])([A-Za-z_][A-Za-z_0-9]*)\2", command[i:])
            newline = command.find("\n", i)
            if match and newline >= 0:
                ending = re.search(r"(?m)^" + (r"\t*" if match.group(1) else "") + re.escape(match.group(3)) + r"(?:\r?$)", command[newline + 1:])
                if ending:
                    flush(i)
                    body_start = newline + 1
                    body_stop = body_start + ending.start()
                    stop = body_start + ending.end()
                    here_inputs.append(command[body_start:body_stop])
                    heredoc = True
                    command = command[:body_start] + " " * (stop - body_start) + command[stop:]
                    i += len(match.group(0))
                    continue
        if not quote and ch in "<>":
            # A numeric file descriptor adjacent to > is not an argv operand.
            if start is not None and token.isdecimal() and command[start:i] == token:
                token, start = "", None
            flush(i)
            j = i + 1
            while j < len(command) and command[j] == ch:
                j += 1
            # Descriptor duplication does not open a file. Bash >&file does.
            op = command[i:j]
            if j < len(command) and command[j] == "&":
                j += 1
                m = re.match(r"(?:[0-9]+|-)(?=$|[\s;&|])", command[j:])
                if m:
                    i = j + len(m.group(0))
                    continue
                op += "&"
            pending = op
            i = j
            continue
        if not quote and ch.isspace():
            flush(i)
        else:
            if start is None:
                start = i
            token += ch
        i += 1
    finish(len(command))
    # Input redirections can precede argv and a pipe consumer can occur AFTER
    # the << operator. Resolve literal stdin execution only after full parsing.
    def stdin_head(part):
        argv = [word[0] for word in part["words"]]
        while argv and re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", argv[0]):
            argv = argv[1:]
        while argv and argv[0].lower() in {"env", "sudo", "command"}:
            argv = argv[1:]
            while argv and (argv[0].startswith("-") or "=" in argv[0]):
                takes_value = argv[0] in {"-u", "-g", "--user", "--group", "--unset"}
                argv = argv[2:] if takes_value else argv[1:]
        head = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe") if argv else ""
        # A literal command/script argument takes precedence over stdin code.
        args = argv[1:]
        consumes = head in {"bash", "sh", "python", "python3", "node"}
        if any(arg in {"-c", "-e", "-m", "--command", "--eval"} for arg in args):
            consumes = False
        if any(not arg.startswith("-") for arg in args if arg != "-"):
            consumes = False
        return head, consumes

    here_commands = []
    for n, part in enumerate(result):
        for body in part.get("here_inputs", []):
            consumer = part
            head, consumes = stdin_head(consumer)
            # Only literal cat passthrough is proved here, not arbitrary pipeline
            # transformations. A following literal interpreter is the code sink.
            if head == "cat" and part.get("separator") == "|" and n + 1 < len(result):
                consumer = result[n + 1]
                head, consumes = stdin_head(consumer)
            if consumes:
                if head in {"bash", "sh"}:
                    here_commands.extend(shell_commands(body, "bash", _depth=_depth + 1))
                else:
                    here_commands.append({"words": [(head, 0, 0), ("-e" if head == "node" else "-c", 0, 0), (body, 0, 0)],
                                          "redirects": [], "raw": body, "shell": shell, "complete": True})
    result.extend(here_commands)
    # Only actual shell heads may give -c/-Command//c executable meaning.
    expanded = []
    for part in result:
        argv = [word[0] for word in part["words"]]
        if not argv:
            expanded.append(part)
            continue
        head = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
        dialect = {"bash": "bash", "sh": "bash", "pwsh": "powershell",
                   "powershell": "powershell", "cmd": "cmd"}.get(head)
        option = None
        if dialect:
            n = 1
            while n < len(argv):
                word = argv[n].lower()
                wanted = {"bash": {"-c"}, "powershell": {"-c", "-command"}, "cmd": {"/c", "/k"}}[dialect]
                if word in wanted:
                    option = n
                    break
                if word == "--" or not word.startswith("/" if dialect == "cmd" else "-"):
                    break
                if dialect == "powershell" and word in {"-file", "-f", "-encodedcommand", "-enc"}:
                    break
                if dialect == "powershell" and word in {"-executionpolicy", "-ep", "-workingdirectory"}:
                    n += 1
                n += 1
        if dialect and option is not None and option + 1 < len(argv):
            payload = argv[option + 1] if dialect == "bash" else " ".join(argv[option + 1:])
            expanded.extend(shell_commands(payload, dialect, _depth=_depth + 1))
            # Outer redirection still writes in the caller's cwd.
            if part["redirects"]:
                expanded.append({**part, "words": []})
        else:
            expanded.append(part)
    return expanded


def _git_read_words(args: list[str], redirects=()) -> bool:
    """Finite literal Git readers; an output option/redirect defeats the waiver."""
    if redirects or any(re.search(r"[$`()<>]", word) for word in args):
        return False
    i = 0
    while i < len(args):
        if args[i] == "--no-pager":
            i += 1
        elif args[i] in {"-C", "--git-dir", "--work-tree"}:
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("-"):
                return False
            i += 2
        elif (args[i].startswith("-C") and len(args[i]) > 2
              or any(args[i].startswith(option + "=") and args[i] != option + "="
                     for option in ("--git-dir", "--work-tree"))):
            i += 1
        else:
            break
    if i == len(args):
        return False
    verb, operands = args[i], args[i + 1:]
    # These options can execute configured helpers rather than just read Git
    # objects. Global config/pager/exec-path switches never pass the finite
    # prefix grammar above; reject their operand-position spellings as well.
    if any(word.startswith(("--out", "-o")) or word.partition("=")[0] in {
        "--ext-diff", "--textconv", "--config", "--config-env", "--exec-path",
        "--paginate", "--pager", "--difftool", "--gui", "--extcmd"
    } for word in operands):
        return False
    if verb == "worktree":
        return (operands[:1] == ["list"]
                and all(word in {"--porcelain", "-z", "-v", "--verbose"}
                        for word in operands[1:]))
    if verb == "merge-base":
        return (len(operands) == 3 and operands[0] == "--is-ancestor"
                and all(re.fullmatch(r"[0-9a-fA-F]{40}", oid) for oid in operands[1:]))
    if verb == "branch":
        if operands == ["--show-current"]:
            return True
        # Otherwise --list is required. Other operations write refs/config;
        # do not infer a read from one option mixed with a write.
        return ("--list" in operands and all(
            not word.startswith("-") or word in {
                "--list", "-l", "--all", "-a", "--remotes", "-r", "--verbose", "-v", "-vv"
            } for word in operands))
    return verb in {
        "show", "diff", "status", "log", "blame", "ls-files", "ls-tree", "rev-parse", "check-ignore"
    }


def jobs_git_refusal(command, workspace, home=None, *, shell=None,
                     name: str = _JOBS_NAME, under: str | None = None,
                     more: frozenset = frozenset()) -> str | None:
    """Protected schedule Git writes; actual command heads alone get read waivers.

    Relocated writes retain the conservative guard. This is literal syntax
    classification, not proof about aliases, variables or a script's effects.
    Like jobs_write_target, raises UnresolvablePath when a literal cannot be checked.
    """
    return _more_adds(lambda m: _jobs_git_refusal(command, workspace, home, shell, name, under, m), more)


def _jobs_git_refusal(command, workspace, home, shell, name, under, more) -> str | None:
    if not isinstance(command, str):
        command = " ".join(map(str, command or ()))
    if "\x00" in command:
        raise UnresolvablePath("<shell command>", "embedded null character in command")
    home = Path(home) if home is not None else Path.home()
    base = Path(workspace)
    parts = shell_commands(command, shell)
    env_assignment = any(re.match(
        r'(?i)^(?:(?:set|export)\s+)?(?:\$env:)?(?:GIT_DIR|GIT_WORK_TREE|GIT_INDEX_FILE)\s*=',
        " ".join(w[0] for w in part["words"])) for part in parts)
    for part in parts:
        words = [w[0] for w in part["words"]]
        while words and re.match(r"(?i)^(?:GIT_DIR|GIT_WORK_TREE|GIT_INDEX_FILE)=", words[0]):
            words = words[1:]
        if not words or words[0].replace("\\", "/").rsplit("/", 1)[-1].lower() not in {"git", "git.exe"}:
            continue
        args = words[1:]
        if part["complete"] and _git_read_words(args, part["redirects"]):
            continue
        # Only a Git writer uses inherited relocation paths. A malformed Git
        # environment must not refuse unrelated commands or literal readers.
        inherited_relocation = False
        for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            value = os.environ.get(variable)
            target = _resolve(value, base, home) if value else None
            if target is not None and any(is_jobs_file(folder / name, name)
                                          for folder in (target, *target.parents)):
                inherited_relocation = True
                break
        relocating = (env_assignment or inherited_relocation
                      or any(word.startswith(("-C", "--git-dir", "--work-tree"))
                             for word in args)
                      or any(re.search(r"(?i)core\.worktree|GIT_DIR|GIT_WORK_TREE|GIT_INDEX_FILE", word)
                             for word in args))
        # Shell redirects are NOT Git operands. Non-Git reason routing stays
        # with jobs_write_target/T1085, even when the payload happens to say git.
        targets = args + [word[0] for op, word in part["redirects"] if op.startswith(">")]
        for word in targets:
            path = word.partition("=")[2] if "=" in word else word
            if not _jobs_word(name).search(path):
                continue
            if relocating:
                return _say("jobs-file", "a relocated Git write names jobs.json; "
                            "its schedule target cannot be proven outside a data root",
                            "Read schedules with a file-read tool instead.")
            paths = [path]
            if ":" in path and not re.match(r"^[A-Za-z]:", path):
                paths = [path.partition(":")[2]]
                if PATHSPEC in more and (magic := _pathspec(path, base)):
                    paths.append(magic)
            for path in paths:
                target = _resolve(dealias(path), base, home, streams=DOLLAR_PATH in more)
                if target is not None and is_jobs_file(target, name, under):
                    return _jobs_say(target)
        if relocating:
            return _say("jobs-file", "a repo-relocating Git write may change a LiteTUI "
                        "schedule outside the shell cwd; its target is not proven safe",
                        "Use a normal working directory and literal non-schedule paths instead.")
    return None


def _pathspec(word: str, base: Path) -> str | None:
    """N (T0306-S): the path a Git pathspec with magic names, or None.

    `:/REL`, `:(top)REL` (and any long magic list holding `top`) are REL from the
    repository root, the nearest folder above `base` that holds `.git`; other
    long magic (`:(icase)REL`) is REL from `base`. An exclude (`:!`, `:^`,
    `:(exclude)`) names nothing written."""
    if not word.startswith(":"):
        return None   # `HEAD:REL` names a revision's file, not a pathspec
    long = re.match(r":\(([^)]*)\)(.*)\Z", word, re.S)
    short = re.match(r":([/!^]*):?(.*)\Z", word, re.S)
    magic = {m.strip() for m in long.group(1).split(",")} if long else set(short.group(1))
    rest = (long or short).group(2)
    if magic & {"exclude", "!", "^"}:
        return None
    folder = Path(os.path.abspath(base))
    if magic & {"top", "/"}:
        folder = next((f for f in (folder, *folder.parents) if (f / ".git").exists()), folder)
    return str(folder / rest)


#: `$name = @'<newline>...<newline>'@`: a LITERAL here-string assigned to a plain variable.
_HERE_ASSIGNMENT = re.compile(r"\$[A-Za-z_]\w*[ \t]*=[ \t]*@'[ \t]*\r?\n.*\r?\n'@", re.DOTALL)


def _literal_here_assignment(command: str, word) -> bool:
    """Is this PowerShell head word exactly a single-quoted here-string assigned to a
    variable? Its body is data (no expansion), so CALL_PATH (E) does not read the
    text as a .NET call's quoted path; a brief that merely NAMES jobs.json is not a
    write of it (test_readonly_compound_shell, 66956315). Expandable `@"..."@` bodies
    and the smart-quote / bare-CR spellings _literal_here_data fails closed on stay
    scanned. Writes elsewhere in the command, and every other recognition, still see
    the whole command."""
    raw = command[word[1]:word[2]] if len(word) > 2 and word[2] > word[1] else ""
    if any(q in raw for q in "‘’‚‛") or re.search(r"\r(?!\n)", raw):
        return False
    return bool(_HERE_ASSIGNMENT.fullmatch(raw))


def jobs_write_target(command, workspace, home=None, *, shell=None,
                      name: str = _JOBS_NAME, under: str | None = None,
                      more: frozenset = frozenset()) -> Path | None:
    """Protected schedule write target, using real argv and control boundaries.

    Raises UnresolvablePath for invalid literals; callers must refuse the call.
    None means no recognized target, NOT a failed path check.
    """
    return _more_adds(lambda m: _jobs_write_target(command, workspace, home, shell, name, under, m), more)


def _jobs_write_target(command, workspace, home, shell, name, under, more) -> Path | None:
    if not isinstance(command, str):
        command = " ".join(map(str, command or ()))
    if "\x00" in command:
        raise UnresolvablePath("<shell command>", "embedded null character in command")
    home = Path(home) if home is not None else Path.home()
    streams = DOLLAR_PATH in more
    copy_error = None
    # Unknown shells are independent interpretations, not three consecutive cwd changes.
    dialects = (shell,) if shell in {"bash", "powershell", "cmd"} else ("bash", "powershell", "cmd")
    for dialect in dialects:
        base = Path(workspace)
        for part in shell_commands(command, dialect):
            words = [w[0] for w in part["words"]]
            head = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower() if words else ""
            for op, word in part["redirects"]:
                if op.startswith(">"):
                    if dialect == "bash" and word[0].startswith(">(") and word[0].endswith(")"):
                        continue  # computed fd, not a path; its inner commands are scanned below
                    target = _resolve(dealias(word[0]), base, home, streams=streams)
                    if is_jobs_file(target, name, under):
                        return target
            if head in {"cd", "chdir", "pushd", "set-location", "sl", "push-location"}:
                args = [word for word in words[1:] if word.lower() not in {"/d", "-path", "-literalpath"}]
                if args:
                    base = _resolve(args[0], base, home, streams=streams)
                continue
            if not words or head in _JOBS_READERS:
                continue
            args = words[1:]
            target_base = base
            if head in {"git", "git.exe"}:
                if part["complete"] and _git_read_words(args, part["redirects"]):
                    continue
                for n, word in enumerate(args[:-1]):
                    if word == "-C":
                        target_base = _resolve(args[n + 1], target_base, home, streams=streams)
                    elif word.startswith("-C") and len(word) > 2:
                        target_base = _resolve(word[2:], target_base, home, streams=streams)
            scan = list(enumerate(args))
            if (CALL_PATH in more and re.search(r"[\\/]", words[0])
                    and not (dialect == "powershell" and _literal_here_assignment(command, part["words"][0]))):
                # E: `(` ends a segment, so a .NET call's quoted path is the HEAD word of its own.
                scan.insert(0, (None, words[0]))
            # A command behind a wrapper head (`env cp ...`, `timeout 20 cp ...`), for A and H.
            inner, inner_args, chdir = _unwrapped(words) if more else (head, args, None)
            for n, word in scan:
                path = word
                param = ""
                if word.startswith("-") and ":" in word:
                    param, _, path = word.partition(":")
                elif word.startswith("-") and "=" in word:
                    _, _, path = word.partition("=")
                paths = [path]
                if (KEY_VALUE in more and "=" in word and not word.startswith("-")
                        and not (head == "dd" and word.lower().startswith("if="))):
                    paths.append(word.partition("=")[2])   # J: `of=FILE`; dd's `if=` is its input
                if (PATHSPEC in more and head in {"git", "git.exe"} and target_base is not None
                        and (magic := _pathspec(word, target_base))):
                    paths.append(magic)   # N, from the folder a `cd` moved to
                # Literal paths retain spaces. Embedded interpreter code keeps
                # the historical finite path scan (no inner-language execution).
                raws = []
                for path in paths:
                    for match in _jobs_word(name).finditer(path):
                        if match.end() == len(path) and match.start() >= 0:
                            raws.append(path)
                            continue
                        prefix = _PATH_TAIL.search(path[:match.start()]).group(0)
                        if prefix and prefix[-1] not in "\\/":
                            continue
                        raws.append(prefix + name)
                    if SHORT_NAME in more and inner in _WRITERS and re.search(r"~\d", canonical_name(path)):
                        raws.append(path)   # H: resolved on disk, an existing file's long name
                for raw in raws:
                    target = _resolve(dealias(raw), target_base, home, streams=streams)
                    if not is_jobs_file(target, name, under):
                        continue
                    if head in _JOBS_COPIES:
                        previous = args[n - 1].lower() if n else ""
                        named_source = param.lower() in {"-path", "-literalpath"} or previous in {"-path", "-literalpath"}
                        named_dest = param.lower().startswith("-d") or previous.startswith("-d")
                        has_named_dest = any(a.lower().startswith("-destination") for a in args)
                        destination = named_dest or (not named_source and not has_named_dest and n == len(args) - 1)
                        # K: a linking copy of the file gives it a second name, written through later.
                        # GNU's cp is reached from every shell here (fix 2, R7), so asked in each.
                        linked = (LINK_COPY in more and head == "cp"
                                  and _gnu_options("cp", args)["link"])
                        if not destination and not linked:
                            continue
                    return target
            if COPY_INTO in more:
                copy_base = target_base if chdir is None else _resolve(chdir, target_base, home, streams=streams)
                # An unknown base (after `cd $X`) still answers for an absolute destination.
                try:
                    if target := _copied_into(part["shell"], inner, inner_args, copy_base, home, name, under, streams):
                        return target
                except UnresolvablePath as error:
                    # Another dialect may identify the write. If none does,
                    # the failed proof still refuses; it never becomes ALLOW.
                    copy_error = error
    if copy_error is not None:
        raise copy_error
    return None


#: Wrapper heads that run the command after their own words (T0306-S, fixes 1
#: and 2): the short option letters and the long options that take a value
#: (GNU coreutils 8.32, sudo 1.9, GNU time, bash's `time` keyword). Options are
#: read as getopt reads them (`env -iu X`, `timeout -vk 5`). `env` and `sudo`
#: also take NAME=VALUE words, `env -` is `env -i`, `timeout` takes a duration.
_RUNNERS = {
    "env": ("uCS", {"unset", "chdir", "split-string"}),
    "command": ("", set()),
    "exec": ("a", set()),
    "nice": ("n", {"adjustment"}),
    "timeout": ("ks", {"kill-after", "signal"}),
    "nohup": ("", set()),
    "stdbuf": ("ioe", {"input", "output", "error"}),
    "sudo": ("ugCDhprtTU", {"user", "group", "close-from", "chdir", "host", "prompt", "role", "type",
                            "command-timeout", "other-user"}),
    "time": ("fo", {"format", "output"}),
}
#: The options that move the folder the wrapped command runs in.
_CHDIRS = {("env", "C"), ("env", "chdir"), ("sudo", "D"), ("sudo", "chdir")}


def _unwrapped(words: list[str]):
    """(head, args, folder or None) of the command behind any wrapper heads.
    `env -S STRING` (a command in one string) and `command -v` (no run) leave
    nothing."""
    chdir = None
    while words:
        head = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
        if head not in _RUNNERS:
            break
        letters, longs = _RUNNERS[head]
        i = 1
        while i < len(words):
            word = words[i]
            i += 1
            if word == "--":
                break
            if head in ("env", "sudo") and re.fullmatch(r"[A-Za-z_]\w*=.*", word, re.S):
                continue
            if word == "-" and head == "env":
                continue
            if not word.startswith("-") or word == "-":
                i -= 1
                break
            option, value = None, None
            if word.startswith("--"):
                given, eq, value = word[2:].partition("=")
                names = [n for n in longs if n == given] or [n for n in longs if n.startswith(given)]
                if len(names) == 1:
                    option = names[0]
                    if not eq:
                        value = words[i] if i < len(words) else None
                        i += 1
            else:
                if head == "command" and set(word[1:]) & {"v", "V"}:
                    return "", [], chdir
                for j, letter in enumerate(word[1:], 2):
                    if letter in letters:
                        option, value = letter, word[j:] or (words[i] if i < len(words) else None)
                        i += not word[j:]
                        break
            if option is not None and (head, option) in _CHDIRS:
                chdir = value
        if head == "timeout" and i < len(words):
            i += 1   # the duration
        words = words[i:]
    if not words:
        return "", [], chdir
    return words[0].replace("\\", "/").rsplit("/", 1)[-1].lower(), words[1:], chdir


#: A's GNU heads, from their `--help` in GNU coreutils 8.32 (Git for Windows):
#: each long option and whether it takes a value ("" none, "=" required, "?"
#: only as `--name=VALUE`), and the short options that take one.
_GNU_INTO = {
    "cp": ({"archive": "", "attributes-only": "", "backup": "?", "copy-contents": "", "force": "",
            "interactive": "", "link": "", "dereference": "", "no-clobber": "", "no-dereference": "",
            "preserve": "?", "no-preserve": "=", "parents": "", "recursive": "", "reflink": "?",
            "remove-destination": "", "sparse": "=", "strip-trailing-slashes": "", "symbolic-link": "",
            "suffix": "=", "target-directory": "=", "no-target-directory": "", "update": "", "verbose": "",
            "one-file-system": "", "context": "?", "help": "", "version": ""}, "St"),
    "mv": ({"backup": "?", "force": "", "interactive": "", "no-clobber": "", "strip-trailing-slashes": "",
            "suffix": "=", "target-directory": "=", "no-target-directory": "", "update": "", "verbose": "",
            "context": "", "help": "", "version": ""}, "St"),
    "ln": ({"backup": "?", "directory": "", "force": "", "interactive": "", "logical": "",
            "no-dereference": "", "physical": "", "relative": "", "symbolic": "", "suffix": "=",
            "target-directory": "=", "no-target-directory": "", "verbose": "", "help": "", "version": ""}, "St"),
    "install": ({"backup": "?", "compare": "", "directory": "", "group": "=", "mode": "=", "owner": "=",
                 "preserve-timestamps": "", "strip": "", "strip-program": "=", "suffix": "=",
                 "target-directory": "=", "no-target-directory": "", "verbose": "", "preserve-context": "",
                 "context": "?", "help": "", "version": ""}, "gmoSt"),
}
#: The same options by their short letter (cp's `-a` is an archive copy, recursive too).
_GNU_SHORT = {"t": "target-directory", "T": "no-target-directory", "l": "link", "d": "directory",
              "r": "recursive", "R": "recursive", "a": "archive"}


def _gnu_options(head: str, args: list[str]) -> dict:
    """GNU getopt's reading of a copy head's words: options anywhere before `--`,
    a short cluster with an attached value (`-tDIR`, `-vtDIR`), a long option by
    any unambiguous prefix (`--target=DIR`, `--li`), its value after `=` or as the
    next word. An unknown or ambiguous option is skipped (GNU would stop: nothing
    is written)."""
    longs, short_values = _GNU_INTO[head]
    seen = {"target-directory": None, "no-target-directory": False, "link": False, "directory": False,
            "recursive": False}
    operands, i = [], 0

    def apply(option, value):
        if option == "archive":
            option = "recursive"
        if option == "target-directory":
            seen[option] = value
        elif option in seen and (option not in ("link", "recursive") or head == "cp") and (
                option != "directory" or head == "install"):
            seen[option] = True

    while i < len(args):
        word = args[i]
        i += 1
        if word == "--":
            operands += args[i:]
            break
        if word.startswith("--"):
            given, eq, value = word[2:].partition("=")
            names = [n for n in longs if n == given] or [n for n in longs if n.startswith(given)]
            if len(names) != 1:
                continue
            if longs[names[0]] == "=" and not eq:
                value = args[i] if i < len(args) else None
                i += 1
            apply(names[0], value)
        elif word.startswith("-") and word != "-":
            for j, letter in enumerate(word[1:], 2):
                if letter in short_values:
                    value = word[j:] or (args[i] if i < len(args) else None)
                    i += not word[j:]
                    apply(_GNU_SHORT.get(letter, letter), value)
                    break
                apply(_GNU_SHORT.get(letter, letter), None)
        else:
            operands.append(word)
    return {"target": seen["target-directory"], "no_target": seen["no-target-directory"],
            "link": seen["link"], "directory": seen["directory"], "recursive": seen["recursive"],
            "operands": operands}


#: A's PowerShell heads (Copy-Item, Move-Item and their aliases) and cmd's.
_PS_INTO = frozenset({"copy-item", "cpi", "copy", "cp", "move-item", "mi", "move", "mv"})
_CMD_INTO = frozenset({"copy", "xcopy", "move"})
#: cmd's switches (`/Y`, `/-Y`, `/V`), which are not paths.
_SWITCH = re.compile(r"/-?[A-Za-z?][\w:-]*\Z")
#: Copy-Item's and Move-Item's parameters (PowerShell 7) and the common ones,
#: each with what its value is: "source", "dest", "value" (consumed, not a
#: path written), or "" (a switch). Aliases are matched whole, names by any
#: unambiguous prefix, as PowerShell binds them.
_PS_PARAMS = {
    "path": "source", "literalpath": "source", "destination": "dest", "credential": "value",
    "exclude": "value", "filter": "value", "include": "value", "fromsession": "value", "tosession": "value",
    "container": "", "force": "", "passthru": "", "recurse": "", "whatif": "", "confirm": "",
    "erroraction": "value", "warningaction": "value", "informationaction": "value", "errorvariable": "value",
    "warningvariable": "value", "informationvariable": "value", "outvariable": "value", "outbuffer": "value",
    "pipelinevariable": "value", "progressaction": "value", "verbose": "", "debug": "",
}
_PS_ALIASES = {"pspath": "literalpath", "lp": "literalpath", "ea": "erroraction", "wa": "warningaction",
               "infa": "informationaction", "ev": "errorvariable", "wv": "warningvariable",
               "iv": "informationvariable", "ov": "outvariable", "ob": "outbuffer", "pv": "pipelinevariable",
               "proga": "progressaction", "wi": "whatif", "cf": "confirm", "vb": "verbose", "db": "debug"}


def _meanings(shell, head) -> list[str]:
    """The grammars `head` may run under in a part of that shell (fix 2, R7): its
    alias in that shell (PowerShell's cp, mv, copy, move, cpi, mi), and the
    executable of that name, reached from every shell on Windows (GNU's cp, mv,
    ln, install from Git's usr\\bin; System32's xcopy). The union only adds
    refusals; PATH is not predicted.

    The PowerShell reading is asked for every name in `_PS_INTO` in EVERY shell
    (fix 3 R12, fix 4 R18). `shell_commands` cuts the body of `if (...) { Copy-Item
    A B }` into a part whose head is `Copy-Item` but whose shell is the one asked
    (bash, cmd, none); behind a nested `pwsh -c '...'` the body is cut only in
    PowerShell's dialect, where the head is `{` or `if`, and the one part headed
    `copy` is the cmd dialect's. Which dialect surfaced the statement must not
    decide its meaning. Equal to round 0, which read these names as PowerShell's."""
    bare = head.removesuffix(".exe")
    found = ["gnu"] if bare in _GNU_INTO else []
    if head in _PS_INTO:
        found.append("powershell")
    if (shell == "cmd" and bare in _CMD_INTO) or bare == "xcopy":
        found.append("cmd")
    return found


def _comma_joined(args):
    """PowerShell reads `a, b`, `a ,b` and `a , b` as ONE array argument (fix 3,
    R11): join the words on either side of a comma before they are bound."""
    joined = []
    for word in args:
        if joined and (joined[-1].endswith(",") or word.startswith(",")):
            joined[-1] += word
        else:
            joined.append(word)
    return joined


#: The dashes PowerShell's tokenizer takes for a parameter's `-` (fix 5, R28): en
#: dash, em dash, horizontal bar (a command pasted from a web page carries them).
_PS_DASHES = str.maketrans("\u2013\u2014\u2015", "---")


def _ps_binding(args):
    """[(destination, sources), ...]: the readings of Copy-Item's and Move-Item's words
    (_ps_bound). Two spellings are the same word list once the splitter is done, so
    both are bound and each reading is asked (the union, as _meanings; only adds
    refusals; fix 5):

    - an EMPTY word is `""` or `''`, an argument (R26), or what a backtick-newline
      leaves between two words, no argument (fix 4, R20): kept, and dropped;
    - a word `-P:` is `-P: value`, the next word its value (R27), or `-P:''`, an
      empty value with the next word free: both.

    So at most 4 readings, and 1 when neither is in the words. A leading U+2013,
    U+2014 or U+2015 is PowerShell's dash (R28), in this reading only."""
    args = [word[:1].translate(_PS_DASHES) + word[1:] for word in args]
    empty = (True, False) if "" in args else (False,)
    colon = (True, False) if any(w.startswith("-") and w.endswith(":") for w in args) else (False,)
    readings = []
    for keep in empty:
        for takes_next in colon:
            reading = _ps_bound(args if keep else [word for word in args if word], takes_next)
            if reading not in readings:
                readings.append(reading)
    return readings


def _ps_bound(args, colon_takes_next):
    """(destination, sources) as PowerShell binds the words: a parameter's value is
    consumed by it; the first free positional is -Path, the next -Destination; a
    comma array is split into its paths."""
    args = _comma_joined(args)
    named, positional, i = {"source": [], "dest": []}, [], 0
    while i < len(args):
        word = args[i]
        i += 1
        if not word.startswith("-") or word == "-":
            positional.append(word)
            continue
        given, colon, value = word[1:].partition(":")
        given = given.lower()
        param = _PS_ALIASES.get(given) or (given if given in _PS_PARAMS else None)
        if param is None:
            names = [p for p in _PS_PARAMS if p.startswith(given)] if given else []
            param = names[0] if len(names) == 1 else None
        kind = _PS_PARAMS.get(param, "")
        if (kind and not colon) or (colon_takes_next and colon and not value):
            value = args[i] if i < len(args) else None
            i += 1
        if kind in ("source", "dest") and value is not None:
            named[kind].append(value)
    slots = [kind for kind in ("source", "dest") if not named[kind]]
    for kind, word in zip(slots, positional):
        named[kind].append(word)
    sources = [piece for source in named["source"] for piece in source.split(",")]
    return (named["dest"][-1] if named["dest"] else None), sources


def _copied_into(shell, head, args, base, home, name, under, streams) -> Path | None:
    """A (T0306-S): the protected file a copy, move or link writes into a FOLDER,
    under every grammar `head` may run with in that shell (_meanings):

    - "gnu", `cp mv ln install`: GNU getopt (_gnu_options); `-t`/`--target-directory`
      names the folder, else the last operand; `install -d` copies nothing; `ln`
      with one operand links into the current folder.
    - "powershell", Copy-Item and Move-Item: PowerShell's binding (_ps_binding).
    - "cmd", `copy xcopy move`: the words that are not switches, the last the
      destination (one word: the current folder); `copy A+B` copies both.

    By name: that folder / a source's last segment (a source glob counts when it
    matches the name); the sources' names are tested first, so only a match
    looks at the disk. From a FOLDER source (fix 2, R8): `cp -r SRC/. DIR`,
    `cp -rT SRC DIR`, `cp -r SRC NEW`, cmd's `copy SRC DIR` and `xcopy SRC DIR`
    put SRC's files in DIR itself: judged on disk, refused when SRC holds the
    name."""
    bare = head.removesuffix(".exe")
    path_error = None
    for grammar in _meanings(shell, head):
        tree = False
        if grammar == "gnu":
            gnu = _gnu_options(bare, args)
            operands = gnu["operands"]
            if gnu["directory"]:
                continue
            if gnu["target"] is not None:
                readings = [(gnu["target"], operands)]
            elif len(operands) >= 2:
                readings = [(operands[-1], operands[:-1])]
            else:
                readings = [(".", operands)] if bare == "ln" and operands else []
            tree = gnu["recursive"]
            by_name = not gnu["no_target"]   # with -T the destination is the copy itself
        elif grammar == "powershell":
            readings = _ps_binding(args)
            by_name = True
        else:
            words = [w for w in args if not _SWITCH.fullmatch(w)]
            words = [piece for w in words for piece in (w.split("+") if bare == "copy" else [w])]
            readings = [(words[-1], words[:-1]) if len(words) >= 2 else (".", words)]
            tree = bare in ("copy", "xcopy")
            by_name = True
        for dest, sources in readings:
            if dest is None:
                continue
            try:   # legacy reading errors stay local; failed path proofs must propagate
                if by_name and (target := _named_into(dest, sources, base, home, name, under, streams)):
                    return target
                if tree and (target := _tree_into(grammar, dest, sources, base, home, name, under, streams,
                                                  no_target=grammar == "gnu" and gnu["no_target"])):
                    return target
            except UnresolvablePath as error:
                path_error = error
            except (ValueError, OSError):
                continue
    if path_error is not None:
        raise path_error
    return None


def _named_into(dest, sources, base, home, name, under, streams) -> Path | None:
    wanted = name.lower()
    if not any(last == wanted or (re.search(r"[*?[]", last) and fnmatch.fnmatchcase(wanted, last))
               for last in (canonical_name(source) for source in sources)):
        return None
    folder = _resolve(dest, base, home, streams=streams)   # not dealias: it would cut `.` to nothing
    if folder is None or not (dest.endswith(("/", "\\")) or folder.is_dir()):
        return None
    return folder / name if is_jobs_file(folder / name, name, under) else None


def _tree_into(grammar, dest, sources, base, home, name, under, streams, *, no_target) -> Path | None:
    """A folder source's files landing in a protected folder, judged on disk. A
    source that begins with two slashes (a UNC or `\\\\?\\` path) is never looked at
    (fix 3, R13): the test would touch the network before the destination is
    known, so a folder copied FROM there is a stated limit. Windows reads either
    slash as a separator and a quote left on the word (cmd keeps a single quote) is
    no part of the path, so the test is made on the word with one layer of quotes
    removed and the slashes unified (fix 4, R21)."""
    folder = None
    for source in sources:
        bare = source[1:-1] if len(source) > 1 and source[0] == source[-1] and source[0] in "'\"" else source
        if bare.replace("/", "\\").startswith("\\\\"):
            continue
        src = _resolve(source, base, home, streams=streams)
        if src is None or not src.is_dir() or not (src / name).exists():
            continue
        if folder is None:
            folder = _resolve(dest, base, home, streams=streams)
            if folder is None:
                return None
        # GNU puts SRC itself inside an existing folder, except `SRC/.` and -T.
        inside = (grammar == "gnu" and not no_target and folder.is_dir()
                  and not re.search(r"(?:^|[\\/])\.[\\/]?\Z", source))
        landing = folder / src.name if inside else folder
        if is_jobs_file(landing / name, name, under):
            return landing / name
    return None


@_path_refusal
def refusal(command, workspace, home=None, *, jobs=True, shell: str | None = None,
            more: frozenset = frozenset()) -> str | None:
    """Refusal sentence, or None. Only a trusted runtime may prove `shell`.

    Omitted / unknown shell retains the original full scan. Never infer this
    context from command syntax or an agent-supplied argument. `more` (T0306-S)
    adds recognitions to the jobs-file rule, and DOLLAR_PATH to the delete rules;
    a refusal without it stands as it is, text and all.
    """
    return _more_adds(lambda m: _refusal(command, workspace, home, jobs, shell, m), more)


def _refusal(command, workspace, home, jobs, shell, more) -> str | None:
    if not isinstance(command, str):
        command = " ".join(map(str, command or ()))
    if "\x00" in command:
        raise UnresolvablePath("<shell command>", "embedded null character in command")
    workspace = Path(workspace)
    home = Path(home) if home is not None else Path.home()
    streams = DOLLAR_PATH in more
    if jobs and (reason := _jobs_git_refusal(command, workspace, home, shell, _JOBS_NAME, None, more)):
        return reason
    if jobs and (target := _jobs_write_target(command, workspace, home, shell, _JOBS_NAME, None, more)):
        return _jobs_say(target)
    base: Path | None = workspace   # where relative targets resolve; None = unknown
    literal_data = _literal_here_data(command) if shell == "powershell" else []
    launcher_base: Path | None = workspace  # data cd text must not move a real launch
    # D1's fail-closed branch is confined to a whole interpreter/code shape.
    # Broader expressions still use the ordinary bounded command-position scan.
    code = _INTERPRETER_CODE.fullmatch(command)
    code_launches = _CODE_LAUNCH.finditer(command, code.start('token'), code.end('token')) if code else []
    steps = sorted([*((m.start(), m) for m in _CD.finditer(command)),
                    *((m.start(), m) for m in _VERB.finditer(command)),
                    *((m.start(), m) for m in _LAUNCH.finditer(command)),
                    *((m.start(), m) for m in _ESCAPED_LAUNCH.finditer(command)),
                    *((m.start(), m) for m in code_launches)],
                   key=lambda step: step[0])
    for _, match in steps:
        in_data = any(start <= match.start() < end for start, end in literal_data)
        if match.re is _CD:
            base = _cd_target(command[match.end():], base, home, streams=streams)
            if not in_data:
                launcher_base = _cd_target(command[match.end():], launcher_base, home)
            continue
        if match.re in (_LAUNCH, _CODE_LAUNCH, _ESCAPED_LAUNCH):
            if in_data:
                continue
            if _owner_launch(command, match, launcher_base, home, shell=shell):
                return _say("owner-launcher",
                            "it executes an owner-capable run/run.bat launcher; private "
                            "launcher identity is unavailable, so every recognized "
                            "executable spelling is denied, including other absolute paths",
                            "Launch a seat with `liteharness spawn` instead.")
            continue
        if _GIT_VERB.search(command[:match.start()]):
            continue  # `git rm` works on the index and tracked files, not a tree
        verb = match.group(1).lower()
        recursive, targets, deletes = _arguments(verb, command[match.end():])
        if not deletes:
            continue
        if verb != "find":
            targets += _pipeline_source(command[:match.start()])
        for raw in targets:
            if _normal(raw) in HOME_VARIABLES:
                return _say("home-variable-delete",
                            f"it deletes {raw!r}, a home-directory variable whose value "
                            "the host cannot see")
            if not recursive:
                continue
            resolved = _resolve(raw, base, home, streams=streams)
            why = resolved and _protected(resolved, workspace, home)
            if why:
                return _say("protected-root-delete",
                            f"it recursively deletes {resolved}, {why}")
    return None


def _say(rule: str, what: str,
         instead: str = "Delete a specific folder by its literal path instead.") -> str:
    return (f"DENY FLOOR [{rule}]: {what}. No tool profile, standing rule or "
            f"rewording can run this; do not retry it in another form. {instead}")


#: Anchored argv shape, not a quote scanner: exactly one quoted code token.
_INTERPRETER_CODE = re.compile(
    r'[ \t]*(?P<head>python(?:\.exe)?[ \t]+-c|node(?:\.exe)?[ \t]+-e)'
    r'[ \t]+(?P<token>"[^"\r\n]*"|\'[^\'\r\n]*\')[ \t]*', re.IGNORECASE)
#: Only this anchored code context also recognizes indexing/call adjacency.
_CODE_LAUNCH = re.compile(r'(?i)(?<![\w])run(?:\.bat)?(?![\w])')
#: `run` / `run.bat` ending in an ESCAPED QUOTE (`\"` or `\'`): the `run` in
#: `system(\"run\")` of a bash-quoted program. _LAUNCH needs a quote, space or
#: operator right after the name, so it never sees this spelling; only
#: _script_head_launch can make it a launch. A backslash followed by anything else
#: (`run\sub`: a directory) ends no token and is not matched.
_ESCAPED_LAUNCH = re.compile(r'(?i)run(?:\.bat)?(?=\\["\'])')


def _launcher_quoted_argument(command: str, start: int) -> bool:
    """Only an anchored, unambiguous whole command can be quoted data.

    No partial spans, compound commands or executing reader options. Single
    quotes are not quoting in cmd, so their bodies exclude every operator and
    expansion even when ASCII double quotes toggle cmd's quote state. Unknown
    syntax restores matching; this is not a parser or general quote filter.
    """
    forbidden = "^`$\\!%\r\n" + "\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f" + "\u00ab\u00bb\u2039\u203a\uff02\uff07"
    if any(ch in forbidden or (ch != "\t" and unicodedata.category(ch) in ("Pi", "Pf", "Cc", "Cf"))
           for ch in command):
        return False
    code = _INTERPRETER_CODE.fullmatch(command)
    shape = code or re.fullmatch(
        r'[ \t]*(?:git[ \t]+(?:commit[ \t]+(?:(?:-a|--amend)[ \t]+)*(?:-m|-am|--message)|'
        r'tag[ \t]+(?:-m|--message))|echo|printf|Write-Output|Write-Host)'
        r'[ \t]+(?P<token>"[^"\'\t]*"|\'[^\'\t]*\')[ \t]*',
        command, re.IGNORECASE)
    if shape is None:
        return False
    token = shape.group('token')
    body = token[1:-1]
    if token[0] == '"' and "'" in body:
        return False
    if token[0] == "'" and any(ch in body for ch in '&|<>'):
        return False
    if code:
        # D1: this is the one place CODE is let through: exactly one print /
        # console.log call, no nested call, indexing, assignment, concatenation
        # or statement separator can turn a bare identifier into execution.
        # Anything richer mentioning the launcher is refused, not excused as
        # data. Function names are case-sensitive; executable heads are not.
        if any(ch in body for ch in ';=+[]'):
            return False
        function = r'print' if code.group('head').lower().startswith('python') else r'console\.log'
        if not re.fullmatch(function + r'[ \t]*\([^()]*\)', body):
            return False
    return shape.start('token') < start < shape.end('token') - 1


#: F1: bounded block positions, including grouping parens nested after { or ?.
#: Call-paren objects, ${variables}, quoted braces, paths and general word+brace
#: spellings remain data. Prefix-consuming arms always end AT the boundary.
_OWNER_BOUNDARY = re.compile(
    r"[;&|\r\n()`]|^\{|(?<=[\s&.|%;)?{])\{|(?<=^\()\{|"
    r"(?<=[\s&.|%;({?]\()\{|"
    r"(?<![\w.$/\\-])(?:try|do|else|finally|catch|begin|process|end|trap)\{|"
    r"(?<![\w.$/\\-])(?:function|filter)[ \t]+[A-Za-z_][\w-]*\{",
    re.IGNORECASE)
#: Narrow switch-label shapes directly inside an ALREADY accepted brace: digits,
#: quoted strings (quote doubling), default, or a brace-free scriptblock label,
#: with leading whitespace/CRLF. No scanner: sibling clauses, escaped quotes,
#: variable/expression/here-string labels and comments remain outside grammar.
#: These labels are the only accepted word/quote/} brace predecessors.
_SWITCH_LABEL_BOUNDARY = re.compile(
    r"\{\s*(?:\d+|'(?:[^'{}\r\n]|'')*'|\"(?:[^\"{}\r\n]|\"\")*\"|default|\{[^{}\r\n]*\})\{",
    re.IGNORECASE)
_EXECUTION_SINKS = frozenset({
    "start-process", "saps", "start", "invoke-item", "ii", "invoke-expression", "iex",
    "invoke-command", "icm", "start-job", "sajb", "start-threadjob", "call", "cmd",
    "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "bash", "sh",
})


#: Heads whose single-quoted argument is PATTERN TEXT. Not the whole _READERS
#: set: awk and sed run their quoted script, an editor opens it. None of these
#: executes an argument except rg's `--pre` / `--hostname-bin`, refused below.
_PATTERN_HEADS = frozenset({"rg", "grep", "egrep", "findstr", "select-string", "sls"})
#: PowerShell cmdlets: resolved by PowerShell itself, never a file found on PATH.
_PATTERN_CMDLETS = frozenset({"select-string", "sls"})
#: Known PowerShell data consumers; other heads need native argv proof below.
#: No parameter-specific exception: their plain quoted arguments remain data.
_LITERAL_ARGUMENT_CMDLETS = _PATTERN_CMDLETS | frozenset({
    "where-object", "where", "?", "select-object", "select", "measure-object", "measure",
    "write-output", "echo", "write-host", "get-childitem", "gci", "get-item", "gi",
    "get-content", "gc", "get-filehash", "test-path",
})
#: Options that make a pattern head RUN a program named by an argument.
_PATTERN_EXEC_OPTIONS = ("--pre", "--hostname-bin")
#: Heads whose quoted argument is a PROGRAM they run: awk system() and pipes, sed `e`.
_SCRIPT_HEADS = frozenset({"awk", "gawk", "mawk", "nawk", "sed", "gsed"})
#: A script head spelled anywhere (path, .exe, after a wrapper): the unproven-shell scan.
_SCRIPT_HEAD_WORD = re.compile(
    r"(?i)(?<![\w.\-])(?:[\w:.~\-]*[/\\])?(?:awk|gawk|mawk|nawk|sed|gsed)(?:\.exe)?(?![\w.\-])")
#: Syntax this small scan does not model; any of it restores the original scan.
_PATTERN_UNMODELLED = re.compile(
    "[`#\r‘’‚‛“”„]|\\$\\(|@['\"({]|--%")


def _is_windows() -> bool:
    return os.name == "nt"


def _native_head(name: str) -> bool:
    """Does `name` resolve, on PATH, to a file that takes its argv as given?

    Reads PATH (and PATHEXT on Windows), executes nothing. Fail-closed: a file or a
    PATH entry can only REMOVE an exemption, never create one, and any error, or a
    name that does not resolve, is "not native" so the original scan runs.
    Windows: only an extension PATHEXT lists counts. A `.cmd`/`.bat`/other listed
    file, or a `.ps1`, in the same or an earlier PATH directory withdraws it (cmd
    re-parses the quoted text); a listed `.exe`/`.com` keeps it. An `.exe` PATHEXT
    omits is not a command name, so it neither keeps nor blocks; an unset PATHEXT, or
    one that lists none, withdraws (no default list is assumed).
    POSIX: any executable file keeps it, a `#!` wrapper included (argv is passed
    intact). PowerShell cmdlets are named, not resolved.
    """
    if name in _PATTERN_CMDLETS:
        return True
    try:
        folders = [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
        if not _is_windows():
            return any((folder / name).is_file() and os.access(folder / name, os.X_OK)
                       for folder in folders)
        raw = os.environ.get("PATHEXT")
        if raw is None:
            return False
        listed = {ext.strip().lower() for ext in raw.split(";") if ext.strip()}
        native = tuple(ext for ext in (".exe", ".com") if ext in listed)
        others = (listed - set(native)) | {".ps1"}
        if not native:
            return False
        for folder in folders:
            if any((folder / (name + ext)).is_file() for ext in others):
                return False
            if any((folder / (name + ext)).is_file() for ext in native):
                return True
    except (OSError, ValueError):
        pass
    return False


def _scan_statements(command: str):
    """Statements of a PowerShell command line, with each word DECODED.

    Returns None where the syntax is not modelled (the caller restores the original
    scan): backtick, comment, CR, here-string, `$(`, `@(`, `--%`, smart quotes, an
    unterminated single quote, an unterminated or `$`-expanding double quote.
    Bare text, single-quoted text (`''` is one quote) and double-quoted text are
    joined as PowerShell joins them, so `--pre`, `'--pre'`, `"--pre"` and `--p"re"`
    are one word. A statement ends at `; | & ( ) { }` or a newline OUTSIDE quotes, so
    a `;` or `|` inside a quoted script never ends one. Each statement is
    {"head": its first word, lower-cased, or NUL when it needed a quote (`'rg' x` is a
    string expression); "words"; "tainted": a decoded word starts an executing
    option; "args": (start, end, quote) for each quoted part after the head}.
    """
    if _PATTERN_UNMODELLED.search(command):
        return None
    statements = []
    state = {"head": None, "word": "", "quoted": False, "tainted": False, "words": [], "args": []}

    def end_word():
        word = state["word"]
        if state["quoted"] or word:
            if state["head"] is None:
                # `'rg' x` is a string expression, not an rg invocation.
                state["head"] = "\0" if state["quoted"] else word.lower()
            state["tainted"] |= word.lower().startswith(_PATTERN_EXEC_OPTIONS)
            state["words"].append(word.lower())
        state.update(word="", quoted=False)

    def end_statement():
        end_word()
        if state["head"] is not None:
            statements.append({key: state[key] for key in ("head", "words", "tainted", "args")})
        state.update(head=None, word="", quoted=False, tainted=False, words=[], args=[])

    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "'":
            j, body = i + 1, ""
            while True:
                k = command.find("'", j)
                if k < 0:
                    return None
                body += command[j:k]
                if command[k + 1:k + 2] == "'":
                    body += "'"
                    j = k + 2
                    continue
                break
            if state["head"] is not None:   # an argument; argv0 is never excused
                state["args"].append((i, k + 1, "'"))
            state["word"] += body
            state["quoted"] = True
            i = k + 1
        elif ch == '"':
            k = command.find('"', i + 1)
            if k < 0 or "$" in command[i + 1:k] or command[k + 1:k + 2] == '"':
                return None
            if state["head"] is not None:
                state["args"].append((i, k + 1, '"'))
            state["word"] += command[i + 1:k]
            state["quoted"] = True
            i = k + 1
        else:
            if ch in ";|&\n(){}":
                end_statement()
            elif ch.isspace():
                end_word()
            else:
                state["word"] += ch
            i += 1
    end_statement()
    return statements


def _pattern_literal_spans(command: str, shell: str | None = "powershell") -> list[tuple[int, int]]:
    """Single-quoted PowerShell literals that are ARGUMENTS of a pattern-search head.

    Owner-launcher only, and only under a proven PowerShell: `'subprocess\\.(run|Popen)'`
    is verbatim text handed to rg, yet a `(`, `;`, `|` or `&` inside it was read as
    a statement boundary, which emptied the command position and made `run` a launch.
    Only a literal after a bare pattern head is excused, in a statement with no
    preprocessor option, and only when that head resolves to a native program
    (_native_head). Boundaries OUTSIDE quotes still split statements, so
    `rg 'x' f; run.bat` is refused. Not a PowerShell parser: see _scan_statements.
    """
    statements = _scan_statements(command) if shell == "powershell" else None
    spans: list[tuple[int, int]] = []
    native: dict[str, bool] = {}
    for statement in statements or ():
        head = statement["head"]
        if head not in _PATTERN_HEADS or statement["tainted"]:
            continue
        quoted = [(a, b) for a, b, quote in statement["args"] if quote == "'"]
        if quoted and native.setdefault(head, _native_head(head)):
            spans.extend(quoted)
    return spans


def _plain_literal_argument_spans(command: str) -> list[tuple[int, int]]:
    """Plain PowerShell argument text, including pipes that are not syntax.

    Use only with a proven PowerShell. Keep the existing fail-closed treatment
    of richer strings: no expansion, escapes, nested quotes or other executable
    punctuation. The statement scanner never excuses quoted argv0; a dot-source
    head and known runners/evaluators likewise cannot make their arguments data.
    Only named data cmdlets or proven native argv consumers qualify: unknown
    heads and batch wrappers may reparse a pipe even under PowerShell.
    """
    executing = (_EXECUTION_SINKS | _WRAPPERS | _EXEC_READERS | _SCRIPT_HEADS
                 | _PURE_RUNNERS | _RUNNER_SPECS.keys()
                 | {"\0", "command", "time", "python", "python3", "node"})
    spans = []
    native: dict[str, bool] = {}
    for statement in _scan_statements(command) or ():
        head = statement["head"]
        if head in executing or not statement["args"]:
            continue
        if head not in _LITERAL_ARGUMENT_CMDLETS:
            if not re.fullmatch(r"[\w-]+", head):
                continue  # paths, explicit extensions and quoted heads are unproven
            if head not in native:
                native[head] = _native_head(head)
            if not native[head]:
                continue
        for start, end, _ in statement["args"]:
            if re.fullmatch(r"[\w \t./:|=-]*", command[start + 1:end - 1]):
                spans.append((start, end))
    return spans


def _script_head_launch(command: str, start: int, shell: str | None) -> bool:
    """Is the launcher name at `start` inside the quoted PROGRAM of awk/sed (and kin)?

    Their quoted script runs commands (`system("run")`, `print | "run"`, sed `e run`),
    so the name inside it is a launch, never data. Proven PowerShell: exact, from
    _scan_statements, so a bare operand stays a file name (`awk -f run.bat f`,
    `awk '{print}' run.bat`) and a `;` or `|` inside the quotes cannot end the
    statement and hide the head. Any other shell, or syntax the scan does not
    model, cannot be tokenised safely: a script head spelled ANYWHERE before the
    name, with a quote between them, is a launch. That reading refuses more
    (`rg 'sed' 'x' run.bat`), never less: it does not depend on where statements end.
    """
    statements = _scan_statements(command) if shell == "powershell" else None
    if statements is not None:
        for statement in statements:
            if not any(a < start < b for a, b, _ in statement["args"]):
                continue
            words = _owner_command_position(statement["words"])
            if not words:
                continue
            first = words[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
            if first in _SCRIPT_HEADS:
                return True
            # A whole payload passed as one word (`bash -c 'awk ...'`): read it as text.
            if re.search(r"\s", words[0]) and _SCRIPT_HEAD_WORD.match(words[0].lstrip()):
                return True
        return False
    return any(re.search(r"[\"']", command[m.end():start])
              for m in _SCRIPT_HEAD_WORD.finditer(command[:start]))


def _owner_command_position(words: list[str]) -> list[str]:
    """Peel only literal, finite launcher wrappers; unknown operands stay put.

    In particular command -v/-V inspect names, env -u consumes a name, and
    timeout consumes a duration. None may turn an option operand into argv0.
    """
    while words:
        head = words[0]
        option_next = words[1:2] != [] and words[1].startswith("-")
        if (head in _WRAPPERS or re.fullmatch(r"[a-z_][\w]*=[^$`]*", head)
                or (head in {"nohup", "exec"} and not option_next)):
            words = words[1:]
        elif head in _WRAPPER_VALUES:
            words = words[2:]
        elif head == "command":
            if words[1:2] in (["-v"], ["-V"]):
                return words
            words = words[2:] if words[1:2] == ["--"] else words[1:]
        elif head == "time":
            words = words[2:] if words[1:2] == ["-p"] else words[1:]
        elif head == "env":
            rest = words[1:]
            while rest and (rest[0] in {"-i", "--ignore-environment", "--"}
                            or re.fullmatch(r"[a-z_][\w]*=[^$`]*", rest[0])):
                rest = rest[1:]
            # An env option with a value or a string (-u X, -S) is read by the table.
            words = _peel_runner(words) if rest[:1] and rest[0].startswith("-") else rest
        elif head == "timeout":
            rest = words[1:]
            if rest and re.fullmatch(r"--signal=[a-z0-9]+", rest[0]):
                rest = rest[1:]
            if not rest or not re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", rest[0]):
                peeled = _peel_runner(words)
                if peeled is None:
                    return words
                words = peeled
            else:
                words = rest[1:]
        else:
            peeled = _peel_runner(words)
            if peeled is None:
                return words
            words = peeled
        if head in {"cmd", "cmd.exe"}:
            while words and re.fullmatch(r"/[ve]:(?:on|off)", words[0]):
                words = words[1:]
    return words


def _peel_runner(words: list[str]) -> list[str] | None:
    """The command a runner head runs, or None when `words[0]` is not a runner.

    [] means the launcher itself is that command (or the options in front of it
    are unknown, which is treated the same way). T0105 round 2.
    """
    head = words[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
    if head in _PURE_RUNNERS:
        return []
    if head in _FIND_EXEC:   # `find . -exec cat {} \; -exec run.bat \;`: the segment starts here
        return words[1:]
    if head == "find":
        clause = None
        for i, word in enumerate(words):
            if word in _FIND_EXEC:
                clause = i
            elif clause is not None and word in {";", "\\;", "+"}:
                clause = None
        return None if clause is None else words[clause + 1:]
    spec = _RUNNER_SPECS.get(head)
    if spec is None:
        return None
    values, flags, positionals, assigns = spec[0].split(), spec[1].split(), spec[2], spec[3]
    rest, i = words[1:], 0
    while i < len(rest):
        word = rest[i]
        if word == "--":
            i += 1
            break
        if word in {"--help", "--version"}:
            return [word]   # prints and exits: nothing is run
        if assigns and re.fullmatch(r"[a-z_][\w]*=[^$`]*", word):
            i += 1
        elif word.startswith("-") and len(word) > 1:
            if word in values:
                if i + 1 >= len(rest):
                    return [word]   # the launcher name is this option's VALUE (`sudo -u run`)
                i += 2
            elif (word in flags or word.partition("=")[0] in values
                  or (not word.startswith("--") and word[:2] in values)
                  or re.fullmatch(r"-\d+", word)):
                i += 1   # a flag, `--signal=KILL`, `-n5`, `-oL`, nice's `-10`
            else:
                return []
        else:
            break
    if len(rest) - i < positionals:
        return ["<operand>"]   # the launcher name fills a positional (timeout's duration, flock's file)
    return rest[i + positionals:]


def _owner_launch(command: str, match: re.Match, base: Path | None, home: Path,
                  *, shell: str | None = None) -> bool:
    """Recognize executable run/run.bat without caller-controlled identity.

    Deliberately conservative: another absolute run.bat is denied too. Existing
    parser/data guards remain; no existence, PATH or configuration can grant
    an exception. This bounded command recognizer is not a shell sandbox.
    """
    start = match.start()
    if _launcher_quoted_argument(command, start):
        return False
    # Leading non-nested comments can precede argv0. Only a trusted PowerShell
    # context may excuse a match IN the comment; unknown shells keep scanning.
    comments = re.match(r"[ \t]*(?:<#(?:(?!<#|#>).)*#>[ \t]*)+", command, re.DOTALL)
    if comments:
        if start < comments.end() and shell == "powershell":
            return False
        if start >= comments.end():
            command = " " * comments.end() + command[comments.end():]
    prefix = _PATH_TAIL.search(command[:start]).group(0)
    prefix_length = len(prefix)
    if prefix.startswith("-"):   # -FilePath:.\run.bat names the path after the colon
        if ":" not in prefix:
            return False
        prefix = prefix.partition(":")[2]
    if prefix and prefix[-1] not in "\\/":
        return False   # `rerun`, `myrun.bat`: another name
    # awk/sed RUN their quoted program: the exact name inside it is a launch, not data.
    if _script_head_launch(command, start, shell):
        return True
    if match.re is _ESCAPED_LAUNCH:
        return False   # found only to feed the check above; never a launch by itself
    if match.re is _CODE_LAUNCH:
        # No new general brace boundary: only anchored richer interpreter CODE
        # mentioning the launcher takes this D1 branch, without identity narrowing.
        return True
    # The head is judged PER SEGMENT: `echo x & run.bat` runs run.bat. A `(`
    # or backtick opens a substitution that EXECUTES (`echo $(run.bat)`,
    # echo `run.bat`), so it starts a segment too. A `)` ends one: in
    # `if 1==2 (echo a) else run.bat` the command is `else`'s, not echo's (P1).
    boundaries = []
    # Proven PowerShell only: boundaries inside pattern literals or plain quoted
    # arguments are data. Unknown shells keep scanning (CMD does not quote with ').
    literals = (_pattern_literal_spans(command) + _plain_literal_argument_spans(command)
                if shell == "powershell" else [])
    openings = [*((m.end() - 1, None) for m in _OWNER_BOUNDARY.finditer(command[:start])
                  if not any(a < m.end() - 1 < b for a, b in literals)),
                *((m.end() - 1, m.start()) for m in _SWITCH_LABEL_BOUNDARY.finditer(command[:start]))]
    for boundary, enclosing in sorted(openings, key=lambda opening: opening[0]):
        # Label candidates are syntax-only shapes, not authoritative shell
        # parsing. Require their enclosing brace to have been accepted already;
        # foo{10{run}, a'1'{run} and ${1}{run} must not gain a boundary.
        if enclosing is not None and enclosing not in boundaries:
            continue
        boundaries.append(boundary)
    boundary = boundaries[-1] if boundaries else -1
    segment = command[boundary + 1:start]
    # Judge the whole source token, not the truncated prefix before `run`.
    # X=run is an assignment value; X=run run has a distinct argv0 token.
    # Unlike $x=run in PowerShell, this unprefixed NAME=word never executes
    # its RHS as a command in any supported shell. Substitutions retain their
    # own boundary and are still scanned separately.
    tokens = list(re.finditer(r"(?:[^\s\"'`;&|]+|\"[^\"]*\"|'[^']*')+",
                              command[boundary + 1:]))
    token_index = next((i for i, token in enumerate(tokens)
                        if token.start() <= start - boundary - 1 < token.end()), None)
    if token_index is not None and re.match(r"[A-Za-z_][\w]*=", tokens[token_index].group()):
        preceding = [_unquote(token.group()).lower() for token in tokens[:token_index]]
        if not _owner_command_position(preceding):
            return False
    # A clearly quoted function / array argument is data, not argv0. Bare
    # words after an identifier+( remain ambiguous and are scanned fail-closed.
    function_head = re.search(r"[\w.-]+\Z", command[:boundary]) if boundary > 0 else None
    execution_sink = function_head is not None and function_head.group().lower() in _EXECUTION_SINKS
    if not execution_sink and boundary >= 0 and command[boundary] == "(" and boundary > 0 and (
            command[boundary - 1].isalnum() or command[boundary - 1] in "_@.") and (
            re.fullmatch(r"[ \t]*[\"']", command[boundary + 1:start])) and (
            command[start:].startswith(match.group() + command[start - 1])):
        return False
    before = segment[:-prefix_length] if prefix_length else segment
    expression = re.match(r"[ \t]*(?:\$[A-Za-z_][\w]*[ \t]*=[ \t]*|return[ \t]+)", before, re.IGNORECASE)
    if expression:
        before = before[expression.end():]
        if before.lstrip().startswith(("'", '"')):
            return False   # assignment/return of a string is not a command
    # Literal PowerShell argument arrays launching cmd: only /c (optionally
    # preceded by /d) places the following launcher at cmd's executable head.
    # Do not peel echo/type, arbitrary switches, variables, or string operands.
    cmd_wrapper = re.fullmatch(
        r"[ \t]*(?:start-process|saps)[ \t]+(?:-filepath[ \t]+)?"
        r"(?:cmd(?:\.exe)?|'cmd(?:\.exe)?'|\"cmd(?:\.exe)?\")[ \t]+"
        r"-argumentlist[ \t]+(?:(?:/d|'/d'|\"/d\")[ \t]*,[ \t]*)?"
        r"(?:/c|'/c'|\"/c\")[ \t]*,[ \t]*[\"']?", before, re.IGNORECASE)
    if cmd_wrapper:
        before = ""
    raw_before = before
    before = before.strip(" \t\"'")
    before = re.sub(r"\d?[<>]{1,2}&?[^\s<>&|]+", "", before)
    position = re.findall(r"[^\s\"'`]+", before.lower())
    if position[-1:] == ["-filepath:"]:
        position[-1] = "-filepath"
    position = [w.lstrip("@^") for w in position if w.lstrip("@^")]
    position = _owner_command_position(position)
    if position[:1] and position[0] in _READERS | _EXEC_READERS:
        if position[0] not in _EXEC_READERS:
            return False
        # A bare `{run}` / `{ run }` is brace data in a pattern (T0291A cost corpus),
        # not a path in an option value.
        braced = (not prefix and match.group().lower() == "run"
                  and raw_before.rstrip().endswith("{")
                  and re.match(r"\s*\}", command[match.end():]) is not None)
        # ...and so is a quoted literal handed to a native pattern-search head under
        # a proven PowerShell (`rg 'it''s (run)'`), checked by _pattern_literal_spans.
        pattern_text = any(a < start < b for a, b in literals)
        return not (braced or pattern_text or _read_position(position, raw_before))
    # Narrow command positions: direct invocations and cmd's bounded if
    # conditions. Do not turn a later subcommand/argument into argv0.
    if position and position[0] in ("&", "do", "else"):
        position.pop(0)
    if position[:1] == ["if"]:
        condition = position[1:]
        if condition[:1] == ["not"]:
            condition = condition[1:]
        if ((len(condition) == 2 and condition[0] in ("exist", "defined", "errorlevel"))
                or (len(condition) == 1 and "==" in condition[0])):
            position = []
    if position and not (
            (position[0] in ("start-process", "saps")
             and all(w in {"-wait", "-nonewwindow", "-passthru", "-filepath"}
                     for w in position[1:])
             and ("-filepath" not in position[1:] or position[-1] == "-filepath"))
            or (position[0] in ("invoke-item", "ii") and not position[1:])):
        return False
    return True


def _read_position(position: list[str], raw: str) -> bool:
    """Is the launcher path an operand this exec-capable reader READS (T0105)?

    `raw` is the segment text in front of the path. Only a path that starts its
    own word, outside any option value, qualifies; anything doubtful is not a read.
    """
    quote, opened = "", 0
    for i, ch in enumerate(raw):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote, opened = ch, i
    if quote:
        if _EXEC_MARKER.search(raw[opened + 1:]):
            return False   # vim -c "!path", git -c "alias.x=!path": the quote holds a program
        raw = raw[:opened]
    # Glued to `=`, `!`, `+`, `-x` or an escaped space, the path is an option value.
    if not raw[-1:].isspace() or raw.endswith("\\ "):
        return False
    words = raw.split()
    prev = words[-1].strip("\"'") if words else ""
    head = position[0]
    if (head != "git" and prev != "--" and prev not in _PLAIN_FLAGS.get(head, ())
            and (prev.startswith(("-", "+")) or "!" in prev or "=" in prev)):
        return False   # the word before it is an option that may take it as its value
    if head == "git":
        # Only the verb decides: its options before the path are flags or glued
        # (`--output=`, `-c k=v`), and the glue was refused above.
        # Re-tokenise with quotes kept whole: `-C "C:\Program Files\x"` is one word.
        words = [w.strip("\"'").lower() for w in re.findall(r"\"[^\"]*\"|'[^']*'|\S+", raw)]
        args, verb, i = words[words.index("git") + 1:] if "git" in words else [], None, 0
        while i < len(args):
            if args[i] in _GIT_VALUE_OPTIONS:
                i += 2
            elif args[i].startswith("-"):
                i += 1
            else:
                verb = args[i]
                break
        return verb in _GIT_READ_VERBS
    return True


def _unquote(word: str) -> str:
    return word.replace('"', "").replace("'", "").strip()


def _outside_quotes(word: str, chars: str) -> list[int]:
    """Indexes of `chars` in `word` that are not inside quotes."""
    quote, hits = "", []
    for i, ch in enumerate(word):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in chars:
            hits.append(i)
    return hits


def _separator(word: str) -> int:
    """Index of the first `;`, `|` or `&` outside quotes, or -1."""
    hits = _outside_quotes(word, ";|&")
    return hits[0] if hits else -1


def _pieces(word: str) -> list[str]:
    """A PowerShell comma array is ONE shell word: `'C:\\tmp\\x','C:\\data\\b'`
    (review 400014dd F-A). Split it on commas outside quotes, so every path in
    it is judged; a word with no comma comes back whole.

    Unquoted braces go first (review 10cfe750 F-C): bash brace expansion runs
    before tilde and parameter expansion, so `rm -rf {x,~}` deletes ~ and
    `~{,}` is "~ ~". Dropping the braces over-approximates concatenation
    (`/data/{a,b}` is judged as "/data/a" and "b"), which only ever
    refuses more. `${HOME}` becomes `$HOME`, still a home variable."""
    braces = set(_outside_quotes(word, "{}"))
    word = "".join(ch for i, ch in enumerate(word) if i not in braces)
    pieces, start = [], 0
    for i in _outside_quotes(word, ","):
        pieces.append(word[start:i])
        start = i + 1
    return pieces + [word[start:]]


def _arguments(verb: str, rest: str):
    """(recursive, targets, deletes) for the words after one delete verb."""
    recursive = verb == "rimraf"
    deletes = verb != "find"
    find_words, in_paths = [], True
    pattern_next = False   # the word after -Include/-Exclude/-Filter
    targets: list[str] = []
    for token in _TOKEN.findall(rest.split("\n", 1)[0]):
        if token.startswith("\\;"):
            break  # the end of a find -exec
        cut = _separator(token)
        stop = cut >= 0
        if stop:
            token = token[:cut]
        if token[:1] in (")", "}"):
            break
        token = token.rstrip(")")
        if token.count("}") > token.count("{"):
            token = token.rstrip("}")
        if pattern_next:
            pattern_next = False   # a pattern that only narrows, never a target
            if stop:
                break
            continue
        for piece in _pieces(token):
            low = _unquote(piece).lower()
            if not low or low in ("--", "{}"):
                pass
            elif verb == "find":
                in_paths = in_paths and not (low.startswith("-") or low in ("(", "!"))
                if in_paths:
                    targets.append(piece)
                else:
                    find_words.append(low)
                    if low in ("-delete", "rm", "rmdir", "remove-item", "rimraf"):
                        deletes = True
            elif low.startswith("-"):
                name, _, value = low.partition(":")
                if (name == "--recursive" or ("recurse".startswith(name[1:]) and len(name) > 1)
                        or (re.fullmatch(r"-[a-z]*r[a-z]*", name) and len(name) <= 4)):
                    recursive = True
                if _pattern_param(name):
                    pattern_next = not value   # -Include *.log: the NEXT word is a pattern
                elif value and value not in ("$true", "$false"):
                    targets.append(piece.partition(":")[2])
            elif verb in _CMD_VERBS and re.fullmatch(r"/[a-z]", low):
                recursive = recursive or low == "/s"
            else:
                targets.append(piece)
        if stop:
            break
    if verb == "find":
        recursive = not _find_filtered(find_words)
    return recursive, targets, deletes


def _pipeline_source(before: str) -> list[str]:
    """`gci $home | Remove-Item -Recurse`: the pipe's head names the target."""
    tail = before.rstrip()
    xargs = re.search(r"\|\s*xargs(?:\s+-\S+)*$", tail)
    if xargs:
        tail = tail[:xargs.start()]
    elif tail.endswith("|"):
        tail = tail[:-1]
    else:
        return []
    # Inside an enclosing script block (`& { gci ~ | ri -r }`) the head starts
    # after its UNMATCHED opener. A matched pair is part of the head: cutting at
    # every `{` turned `ls {x,~} | xargs rm -rf` into a head with no paths.
    opened = []
    for i in _outside_quotes(tail, "{()}"):
        if tail[i] in "{(":
            opened.append(i)
        elif opened:
            opened.pop()
    if opened:
        tail = tail[opened[-1] + 1:]
    head = re.split(r"[;\n]|&&|\|\|", tail)[-1].split("|")[0]
    # Grouped by shell word: every piece of one comma array is one argument.
    # A parenthesised head keeps its brackets on its words: `(gci ~) | ri -r`
    # read "~)" (review 0f435720 X3), so they are stripped as _arguments does.
    groups = [[_unquote(p).strip("()").rstrip("}") for p in _pieces(w)]
              for w in _TOKEN.findall(head)]
    words = [p for group in groups for p in group]
    if words[:1] == ["find"] and _find_filtered([w.lower() for w in words]):
        # A filtered listing names only what matched, not its root -- except a
        # home-variable root, refused whatever narrows it (review a93de8a9 R1:
        # `find $HOME -type d -name .claude | xargs rm -rf` deletes ~/.claude).
        return [w for w in words[1:] if not w.startswith("-") and _normal(w) in HOME_VARIABLES]
    paths, pending, narrowed = [], "", False
    for group in groups[1:]:
        flag = group[0].lower().partition(":")[0]
        if pending:   # the pattern(s) after -Include/-Exclude/-Filter
            narrowed = narrowed or _pattern_narrows(pending, group)
            pending = ""
        elif flag.startswith("-"):
            param = _pattern_param(flag)
            if param and ":" in group[0]:   # -Filter:a,b
                value = [group[0].partition(":")[2], *group[1:]]
                narrowed = narrowed or _pattern_narrows(param, value)
            else:
                pending = param
        else:
            paths += [w for w in group if w and not w.startswith("-")]
    if narrowed and not paths:
        return []   # `gci -Filter *.log | ri`: only what matched, not the folder
    # A listing with no path lists the current folder (review 2be2a62c N2:
    # `cd ~; ls | xargs rm -rf`); "." resolves against the tracked base. Empty
    # words (a lone quote) are dropped first, so "." still applies to them.
    return paths or ["."]


def _pattern_param(flag: str) -> str:
    """"include"/"exclude"/"filter" for that parameter (3+ letter prefix), else ""."""
    return next((p for p in _PATTERN_PARAMS if len(flag) >= 4 and p.startswith(flag[1:])), "")


def _pattern_narrows(param: str, pieces: list[str]) -> bool:
    """Does this -Include/-Exclude/-Filter value narrow what a listing returns?

    Never for -Exclude: it is a NEGATION and lists everything else, folders
    included (review 0f435720 X2). Otherwise only when EVERY piece is a real
    pattern: wildcards-only narrows nothing, and a piece that matches a
    protected folder's name aims AT it (X1, the S2 test)."""
    if param == "exclude":
        return False
    for piece in pieces:
        low = piece.lower()
        if re.fullmatch(r"[*?.]*", low) or any(
                fnmatch.fnmatchcase(name, low) for name in _PROTECTED_NAMES):
            return False
    return True


def _normal(raw: str) -> str:
    """Lower-case, unquoted, with trailing separators and globs removed."""
    text = _unquote(raw).lower()
    while True:
        text = text.rstrip("/\\")
        head, sep, last = text.replace("\\", "/").rpartition("/")
        if sep and _GLOB.search(last):
            text = text[:len(head)]
            continue
        return text


def _cd_target(rest: str, base: Path | None, home: Path, *, streams: bool = False) -> Path | None:
    """The base after `cd <rest>`: the first word that is not a flag. A bare
    `cd` goes home (bash); `-` or a variable leaves the base unknown."""
    for token in _TOKEN.findall(rest.split("\n", 1)[0]):
        cut = _separator(token)
        word = _unquote(token[:cut] if cut >= 0 else token)
        low = word.lower()
        if low.startswith("-") and ":" in word:
            word = low = word.partition(":")[2]   # -Path:C:\x names the folder (N3)
        if word and not (low.startswith("-") or re.fullmatch(r"/[a-z]", low)):
            return _resolve(word, base, home, streams=streams)
        if word == "-":
            return None
        if cut >= 0:
            break
    return resolve_path(home)


def _resolve(raw: str, base: Path | None, home: Path, *, streams: bool = False) -> Path | None:
    """The folder a target names, or None when a variable (or an unknown base
    under a relative target) hides it. With `streams` (G, T0306-S), a word
    holding a `$` first has every segment cut at its first colon (the drive's
    excepted): `DIR::$INDEX_ALLOCATION` and `DIR:$I30:$INDEX_ALLOCATION` open DIR
    itself, so that `$` is no variable. A `$` left after the cut still is one.
    Only a word the default leaves unanswered changes."""
    if "\x00" in raw:
        raise UnresolvablePath(raw, "embedded null character in path")
    if not _unquote(raw):
        return None  # a lone quote is no path; "" used to become "/", a drive root
    parts = re.split(r"[\\/]", _unquote(raw))
    while len(parts) > 1 and parts[-1] == "":
        parts.pop()  # trailing separators
    while parts and _GLOB.search(parts[-1]):
        parts.pop()  # `dir/*` empties dir: judge it as dir
    if not parts:
        return resolve_path(base) if base is not None else None
    text = "/".join(parts) if parts != [""] else "/"
    low = text.lower()
    for name in sorted(HOME_VARIABLES, key=len, reverse=True):
        if low == name or low.startswith(name + "/"):
            text = str(home) + text[len(name):]
            break
    if streams and "$" in text:
        drive = text[:2] if re.match(r"[A-Za-z]:", text) else ""
        text = drive + "".join(part.split(":", 1)[0] for part in re.split(r"([\\/])", text[len(drive):]))
    if re.search(r"\$|%\w+%", text):
        return None  # an arbitrary variable: not resolvable from the string
    msys = _MSYS.match(text)
    if os.name == "nt" and msys:
        text = f"{msys.group(1)}:/{(msys.group(2) or '/').lstrip('/')}"
    if os.name == "nt" and re.fullmatch(r"[a-z]:", text, re.IGNORECASE):
        text += "/"
    path = Path(text)
    if not path.is_absolute():
        if base is None:
            return None
        path = base / path
    return resolve_path(path)


def _contains(outer: Path, inner: Path) -> bool:
    """`inner` is `outer` or lies under it (case-insensitive on Windows)."""
    a, b = os.path.normcase(str(outer)), os.path.normcase(str(inner))
    return b == a or b.startswith(a.rstrip("\\/") + os.sep)


def _protected(target: Path, workspace: Path, home: Path) -> str | None:
    home = resolve_path(home)
    if target.parent == target:
        return "a drive root"
    if _contains(target, home):
        return "the user profile root (or a folder containing it)"
    if os.path.normcase(str(target.parent)) == os.path.normcase(str(home.parent)):
        return "a user profile root"
    for name in HARNESS_DIRS:
        if _contains(target, home / name):
            return f"~/{name} (or a folder containing it)"
    workspace = resolve_path(workspace)
    if _contains(target, workspace) and not _contains(workspace, target):
        return "a folder containing the workspace"
    if (target / ".git").is_dir():
        return "a git repository root"
    return None
