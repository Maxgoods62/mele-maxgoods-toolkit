"""Runs in-game test suites (YAML or JSON) against LE1 through one long-lived mele-mcp server, and writes a report.

  scenario.py PATH [PATH...] [--only IDS] [--from ID] [--dry-run] [--out DIR] [--unattended]
              [--require-install DLC=SHA256 ...]
  scenario.py --restore-saves [BACKUP_DIR] [--out DIR]
  scenario.py --selftest

PATH is a suite file (.yaml, .yml, .json) or a folder of them, run in name order (files starting with _ and README* are
skipped). The game must run, with MeleBridge 3 or later and the DebugLogger and Kismet Logger ASIs. Server settings as
in mcp_call.py: the environment, then tools/mele-mcp/build.env (MELE_DOTNET, MELE_DLL or MELE_OUT, MELE_SCENARIO_OUT).
The report goes to <out>\\<suite>\\<yyyymmdd-hhmmss>\\. --dry-run validates the suite offline and prints the plan;
--selftest checks the runner's own logic offline. --require-install stops the run before any file when the installed
DLC folder does not hash to SHA256 (e2e_install.dlc_files). Exit codes: 0 no FAIL, ERROR or ABORTED; 1 a FAIL or ERROR;
2 a usage, suite or prerequisite error; 3 ABORTED; 4 a save restore pending or failed. The format and the guards:
docs/scenarios.md. The sibling modules e2e_win, e2e_install and e2e_report are imported only when a run needs them.
"""
import argparse
import contextlib
import datetime
import fnmatch
import glob
import hashlib
import importlib
import io
import json
import math
import ntpath
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback

try:
    import yaml
except ImportError:  # .json suites still load
    yaml = None

BUILD_ENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "build.env")
TOOLS = {"live_status", "live_keep_ticking", "live_find", "live_get", "live_set", "live_call", "live_describe",
         "live_console", "live_watch", "game_plot", "game_screenshot", "game_kismet_log", "game_log", "game_status",
         "le_status", "game_remote_event", "game_cycle"}
REQUIRED = ["live_status", "live_keep_ticking", "live_console", "live_find", "live_get", "live_set", "live_call",
            "game_plot", "game_screenshot", "le_status"]
# Tools that Session.call may send again when the server died or fell silent after the call was sent, so it may have
# run: they only read (game_plot without a value), or set keep_ticking to the same value again. A console command, a
# live_call (QuickSave, CheckActivate, FinalizeParty...) or a game_cycle sent twice would run twice.
REPLAY_SAFE = {"live_status", "live_find", "live_get", "live_describe", "live_watch", "game_plot", "game_screenshot",
               "game_kismet_log", "game_log", "game_status", "le_status", "live_keep_ticking"}
# The game of every run: a suite's game may only be LE1. Every tool of TOOLS but those in NO_GAME requires game, so
# Runner.call adds it to each call that lacks it.
GAME = "LE1"
NO_GAME = {"le_status"}
CONSOLE_DENY = {"biosavegame", "quicksavegame", "quicksave", "quickload", "loadgame", "bioloadgame", "autosave",
                "cleanduplicateplayersaves", "dumpsavegame", "exit", "quit", "disconnect", "exec"}
# Any function with Save or Saving in its name (QuickSave, AutoSave, TryAutoSaving, BioSaveGame, SaveProfile,
# DumpSaveGame, CleanDuplicatePlayerSaves...), and the loads.
CALL_DENY = re.compile(r"^(ConsoleCommand|QuickLoad|BioLoadGame|LoadGame\w*|NewCharacterProfile|\w*Sav(e|ing)\w*)$", re.I)
# Read-only queries the pattern above would catch. BioWorldInfo.IsAbleToSave returns whether the game allows a save now,
# and why not (sReason), without saving.
CALL_ALLOW = {"isabletosave"}
BRIDGE3 = "MeleBridge 3 or later is not installed: tools/mele-bridge/build.sh --install with the game closed"
FLUSH = "getall BioWorldInfo bHasPathNodes"
# Seconds DebugLogger.log gets to show FLUSH's answer when a run starts (Runner.check_logs).
LOG_PROBE = 5
# Objects one live_find returns. A finder that matches more fails its step (Runner.live_objects).
FIND_LIMIT = 500
ENTRY = re.compile(r"^\[([\d:.]+) (\w+)\] ")
# The prefix DebugLogger puts before a script's LogInternal line: a log regex also matches the words after it (message).
LOG_INTERNAL = re.compile(r"^LogInternal\(\) from \S+ \S+: ")
CLOCK = re.compile(r"(\d{1,2}):(\d{2}):(\d{2}(?:\.\d+)?)")
GETALL = re.compile(r"^appLogErrorf: (?:\d+\) \S+ \S+\.\w+ =|\t\d+: )")
SYNC_LOAD = re.compile(r"Loading package synchronously: (\S+)$")
SAVE_LOAD = re.compile(r"Loading (\S+) on device Id")
LOAD_FAIL = re.compile(r"(Unable to load .* on device Id.*|Failed to load game\..*)$")
SAVED = re.compile(r"Saved (\S+) on device")
CANT_SAVE = re.compile(r"(Can't Save: .*|Unable to save.*)$")
KISMET = re.compile(r"^\[(\d+\.\d+)\] (\S+) (\S+)(?: (.+))?$")
LOADING = re.compile(r"did not take the request in time|did not answer|not found|protocol check", re.I)
VAR = re.compile(r"\$\{([^}]+)\}")
IDENT = re.compile(r"[a-z0-9_-]+")
BUILTINS = {"map", "world", "pc", "player", "gvt", "gui", "run_dir", "stamp", "file", "check", "career"}
# say: a plain sentence for the person who reads the summary; copied into the results, otherwise ignored.
COMMON = {"name", "optional", "save_as", "say"}
SOURCES = {"status", "get", "call", "count", "plot", "distance", "kismet", "log", "elapsed", "all", "any"}
EXPECT_OPS = {"eq", "ne", "min", "max", "lt", "gt", "in", "contains", "regex", "null", "len"}
FINDER = {"class", "tag", "name_contains", "path_contains", "where", "alive"}
TOP = {"suite", "id", "title", "say", "game", "out", "include", "career", "saves", "cold_start", "skip", "rows",
       "restore", "vars", "macros", "setup", "checks", "teardown"}
CHECK_KEYS = {"id", "title", "say", "row", "skip", "needs", "steps", "cleanup"}
# Key names of the key step, as e2e_win.KEYS has them. F5 and F9 are quicksave and quickload: refused.
KEY_NAMES = {"esc", "enter", "space", "tab", "backspace", "up", "down", "left", "right"} | \
    {chr(c) for c in range(ord("a"), ord("z") + 1)} | set("0123456789") | {f"f{n}" for n in range(1, 13)}
REFUSED_KEYS = {"f5": "quicksave", "f9": "quickload"}
# Seconds between two FLUSH commands sent to read the log (fresh_log): DebugLogger writes info lines out every 5 s.
FLUSH_EVERY = 1.0
# kind: (argument keys, the key a scalar value stands for, required keys)
KINDS = {
    "use": ({"macro", "with"}, "macro", {"macro"}),
    "console": ({"command", "expect_lines", "forbid_lines", "timeout"}, "command", {"command"}),
    "load": ({"slot", "save", "map", "timeout"}, None, {"map"}),
    "quickload": ({"map", "timeout"}, None, {"map"}),
    "at": ({"map", "start", "allow_party", "timeout"}, None, {"map", "start"}),
    "wait_loaded": ({"map", "expect_load", "allow_party", "settle", "load_grace", "timeout"}, None, set()),
    "plot": ({"bool", "int", "float"}, None, set()),
    "assert_plot": ({"bool", "int", "float"}, None, set()),
    "assert": (SOURCES | {"expect", "warn"}, None, set()),
    "wait_until": (SOURCES | {"expect", "warn", "timeout", "stable", "poll"}, None, set()),
    "sleep": ({"seconds"}, "seconds", {"seconds"}),
    "mark": ({"name"}, "name", {"name"}),
    "key": ({"key", "hold_ms", "times", "gap_ms"}, "key", {"key"}),
    "live_get": ({"object", "property", "depth", "expect", "warn"}, None, {"object", "property"}),
    "live_set": ({"object", "property", "value"}, None, {"object", "property", "value"}),
    "live_call": ({"object", "function", "args", "expect", "timeout"}, None, {"object", "function"}),
    "count": ({"find", "expect"}, None, {"find"}),
    "distance": ({"a", "b", "axis", "expect"}, None, {"a", "b"}),
    "teleport": ({"object", "to", "near", "offset", "ahead"}, None, set()),
    "raise_event": ({"object", "name", "class", "path_contains", "originator", "instigator", "pick"}, None, set()),
    "squad_pick": ({"members", "open", "event", "expect_spawn", "timeout"}, None, {"members"}),
    "snapshot": ({"name", "object", "props"}, None, {"name", "object", "props"}),
    "compare": ({"snapshot", "ignore", "tol", "objects", "props"}, None, set()),
    "quicksave": ({"timeout"}, None, set()),
    "screenshot": ({"name", "review", "max_width"}, "name", {"name"}),
    "assert_log": ({"since", "errors", "regex", "ignore", "expect", "warn", "order", "only"}, None, set()),
    "compare_log": ({"with", "since", "mode", "ignore"}, None, {"with"}),
    "assert_kismet": ({"since", "contains", "expect", "order"}, None, set()),
    "prompt": ({"text", "until", "timeout"}, "text", {"text"}),
    "watch": ({"functions", "seconds", "object_contains", "expect"}, None, {"functions"}),
    "keep_ticking": ({"on"}, "on", {"on"}),
    "game_cycle": ({"commands", "wait_for_map", "settle", "timeout"}, None, set()),
    "close_game": ({"timeout", "force"}, None, set()),
    "backup_saves": (set(), None, set()), "restore_saves": (set(), None, set()), "status": (set(), None, set()),
}
SAVE_AS = {"live_get", "live_call", "count", "distance", "snapshot", "assert_log", "watch", "status", "squad_pick",
           "key", "assert", "wait_until"}
CAREER_KINDS = {"quickload", "quicksave", "backup_saves", "restore_saves"}


class SuiteError(Exception):
    """A usage, suite or prerequisite problem: exit 2."""


class NotInstalled(SuiteError):
    """--require-install: the installed DLC is not the build under test, so nothing runs (exit 2)."""


class RestorePending(Exception):
    """A save backup still waits to be restored: exit 4."""


class GuardError(Exception):
    """A guard refused a command, call, tool or path."""


class StepFail(Exception):
    """A step or an assertion failed."""


class ToolError(Exception):
    """The server answered isError, or could not answer at all."""


class ServerDead(Exception):
    """The server's stdout closed, or no answer came before the deadline."""


class NotSent(ServerDead):
    """The server's stdin was closed before the request was written: the server cannot have run it."""


class Aborted(Exception):
    """The run must stop: exit 3."""


class SkipCheck(Exception):
    """The check becomes SKIP (a prompt in an --unattended run)."""


def settings():
    """The MELE_* variables of build.env, overridden by the environment. bash reads the file, as for deploy.sh, so
    quotes and comments mean the same for both."""
    found = {}
    if os.path.isfile(BUILD_ENV):
        try:
            out = subprocess.run(["bash", "-c", 'set -a; . "$1" > /dev/null || exit; exec env -0', "bash", BUILD_ENV],
                                 stdout=subprocess.PIPE, check=True).stdout
        except (OSError, subprocess.CalledProcessError):
            raise SystemExit(f"cannot read {os.path.normpath(BUILD_ENV)} with bash")
        for item in out.decode("utf-8", "replace").split("\0"):
            key, sep, value = item.partition("=")
            if sep and key.startswith("MELE_"):
                found[key] = value
    found.update((k, v) for k, v in os.environ.items() if k.startswith("MELE_"))
    return found


def default_out():
    """%LOCALAPPDATA%\\mele-mcp\\server, deploy.sh's folder when MELE_OUT is not set."""
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                              "[Console]::OutputEncoding = [Text.Encoding]::UTF8; $env:LOCALAPPDATA"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        local = out.decode("utf-8", "replace").strip()
    except OSError:
        local = ""
    if not local:
        raise SystemExit("cannot find %LOCALAPPDATA%: set MELE_DLL or MELE_OUT (or put MELE_OUT in build.env)")
    return local + r"\mele-mcp\server"


# ---- small helpers ----

def now_iso():
    return datetime.datetime.now().isoformat(timespec="milliseconds")


def short(value, n=160):
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= n else text[:n] + " ..."


def sh(args, timeout=60):
    """A command's stdout as text; raises OSError or CalledProcessError when it fails."""
    out = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True).stdout
    return out.decode("utf-8", "replace").strip()


def to_win(path):
    """A Windows path for a Windows path, /mnt/<drive>/..., or (through wslpath -w) any other WSL path."""
    if re.match(r"^[A-Za-z]:([\\/]|$)|^\\\\", path):
        return path.replace("/", "\\")
    m = re.match(r"^/mnt/([A-Za-z])(/.*)?$", path)
    if m:
        return m.group(1).upper() + ":" + (m.group(2) or "\\").replace("/", "\\")
    try:
        return sh(["wslpath", "-w", path])
    except (OSError, subprocess.SubprocessError):
        return path


def to_wsl(path):
    """A WSL path for a drive path (C:\\x is /mnt/c/x), a UNC path (through wslpath -u) or a WSL path."""
    m = re.match(r"^([A-Za-z]):[\\/]?(.*)$", path)
    if m:
        return "/mnt/" + m.group(1).lower() + "/" + m.group(2).replace("\\", "/")
    try:
        return sh(["wslpath", "-u", path]) if path.startswith("\\\\") else path
    except (OSError, subprocess.SubprocessError):
        return path


def e2e_module(name):
    """A sibling module of this script (e2e_win, e2e_install, e2e_report), imported when a run first needs it: python3 -I
    leaves this folder off sys.path, and an engine-1 run works without them."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    return importlib.import_module(name)


# The calls into the sibling modules. Runner keeps post_key and window_shot as attributes, and the rest are looked up
# here at call time, so --selftest swaps each for a fake.

def tasklist_rows():
    """Every process, from tasklist.exe with no filter (e2e_win.full_tasklist)."""
    return e2e_module("e2e_win").full_tasklist()


def win_post_key(key, hold_ms):
    return e2e_module("e2e_win").post_key(key, hold_ms=hold_ms)


def win_window_shot(path, max_width):
    return e2e_module("e2e_win").window_shot(path, max_width=max_width)


def installed_dlc_sha(dlc, le=None):
    """The dlc_files hash of an installed DLC folder (e2e_install)."""
    mod = e2e_module("e2e_install")
    return mod.dlc_files(mod.dlc_dir(dlc, le))["sha256"]


def plain_summary(run_dir, res):
    """summary.md, the plain-words page of a run (e2e_report)."""
    return e2e_module("e2e_report").write_summary(run_dir, res)


def le1_running():
    """Whether MassEffect1.exe runs, read from the whole task list (e2e_win.full_tasklist). A failed read counts as
    running, as in build.sh. Without e2e_win, the filtered tasklist of engine 1 answers."""
    try:
        rows = tasklist_rows()
    except ImportError:
        return le1_running_filtered()
    except Exception:  # e2e_win.EnvError: tasklist failed, or a list without svchost.exe is not trusted
        return True
    return any(str(r.get("image", "")).casefold() == "masseffect1.exe" for r in rows)


def le1_running_filtered():
    try:
        return "masseffect1.exe" in sh(["tasklist.exe", "/FO", "CSV", "/NH", "/FI", "IMAGENAME eq MassEffect1.exe"],
                                       30).lower()
    except (OSError, subprocess.SubprocessError):
        return True


def parse_require(items):
    """{DLC: sha256} from the --require-install DLC=SHA256 values; SuiteError on a malformed one."""
    out = {}
    for item in items or []:
        dlc, sep, want = str(item).partition("=")
        dlc, want = dlc.strip(), want.strip()
        if not sep or not re.fullmatch(r"[A-Za-z0-9_.-]+", dlc) or not re.fullmatch(r"[0-9a-fA-F]{64}", want):
            raise SuiteError(f"--require-install {item}: use DLC_FOLDER=SHA256 (64 hex digits)")
        out[dlc] = want.lower()
    return out


def documents():
    """The user's Documents folder, as a WSL path."""
    return to_wsl(sh(["powershell.exe", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                      "[Environment]::GetFolderPath('MyDocuments')"]))


def assert_writable(path, install):
    """Refuses a path under the game install (normalised, case-folded); every file the runner writes passes here."""
    if not install:
        raise GuardError("the game install folder is unknown, so the runner writes nothing")
    p, root = (ntpath.normpath(to_win(x)).casefold().rstrip("\\") for x in (path, install))
    if p == root or p.startswith(root + "\\"):
        raise GuardError(f"{path} is inside the game install")


def console_guard(command, career=None):
    """Refuses save, load and quit commands ('a | b' checks both parts); career allows nextframedefer loadgame <career>_*."""
    for part in str(command).split("|"):
        words = part.split()
        while words and words[0].lower() in ("nextframedefer", "defer"):
            words = words[1:]
        first = words[0].lower() if words else ""
        if career and first == "loadgame" and len(words) > 1 and words[1].lower().startswith(career.lower() + "_"):
            continue
        if "save" in first or first in CONSOLE_DENY:
            raise GuardError(f"console command refused: {part.strip()}")


def function_guard(function):
    if CALL_DENY.match(str(function)) and str(function).lower() not in CALL_ALLOW:
        raise GuardError(f"live_call {function} refused: it would bypass the console guard")


def plotval(v):
    """'True'/'False' and numeric text as a bool or a number (plot values come back as text)."""
    if isinstance(v, str):
        t = v.strip()
        if t.lower() in ("true", "false"):
            return t.lower() == "true"
        for cast in (int, float):
            try:
                return cast(t)
            except ValueError:
                pass
    return v


def equal(a, b, tol=1e-4):
    """Equality for checks: strings without case, numbers within tol, None the same as 'None', lists and dicts deep."""
    a, b = plotval(a), plotval(b)
    if a in (None, "None") or b in (None, "None"):
        return a in (None, "None") and b in (None, "None")
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= tol
    if isinstance(a, str) and isinstance(b, str):
        return a.casefold() == b.casefold()
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(equal(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(equal(a[k], b[k], tol) for k in a)
    return a == b


def check_expect(value, expect, tol=1e-4):
    """(ok, the expectation as text): a scalar means equality, a mapping any of EXPECT_OPS (all must hold)."""
    if not isinstance(expect, dict):
        return equal(value, expect, tol), f"== {short(expect)}"
    v = plotval(value)
    number = isinstance(v, (int, float)) and not isinstance(v, bool)
    for op, want in expect.items():
        op = "null" if op is None else op  # YAML reads a 'null:' key as None
        if op == "eq":
            ok = equal(v, want, tol)
        elif op == "ne":
            ok = not equal(v, want, tol)
        elif op in ("min", "max", "lt", "gt"):
            ok = number and {"min": v >= want - tol, "max": v <= want + tol, "lt": v < want, "gt": v > want}[op]
        elif op == "in":
            ok = any(equal(v, w, tol) for w in want)
        elif op == "contains":
            ok = (str(want).casefold() in v.casefold()) if isinstance(v, str) else \
                isinstance(v, list) and any(equal(x, want, tol) for x in v)
        elif op == "regex":
            ok = v is not None and re.search(want, v if isinstance(v, str) else json.dumps(v), re.I) is not None
        elif op == "null":
            ok = (v in (None, "None")) == bool(want)
        elif op == "len":
            n = len(v) if isinstance(v, (list, str, dict)) else -1
            ok = check_expect(n, want)[0]
        else:
            raise StepFail(f"unknown expect key {op}")
        if not ok:
            return False, f"{op} {short(want)}"
    return True, " ".join(f"{k} {short(w)}" for k, w in expect.items())


def dig(value, path):
    """value[a][b][0] for 'a.b[0]'; None when a step is missing."""
    for key, idx in re.findall(r"([^.\[\]]+)|\[(\d+)\]", path or ""):
        try:
            value = value[int(idx)] if idx else value[key]
        except (KeyError, IndexError, TypeError, ValueError):
            return None
    return value


def vec(v):
    """(x, y, z) from [x, y, z] or {X, Y, Z}."""
    try:
        p = tuple(float(v[k]) for k in ("X", "Y", "Z")) if isinstance(v, dict) else tuple(float(x) for x in v)
    except (KeyError, TypeError, ValueError):
        p = ()
    if len(p) != 3:
        raise StepFail(f"not a location: {short(v)}")
    return p


def timed_entries(lines):
    """DebugLogger entries, (time, level, text): a timestamped line plus the untimed lines after it. time is the
    'HH:MM:SS.mmm' of the line's prefix, the game's local wall clock."""
    out = []
    for line in lines:
        m = ENTRY.match(line)
        if m:
            out.append([m.group(1), m.group(2), line[m.end():]])
        elif line.strip() and out:
            out[-1][2] += "\n" + line.strip()
    return [tuple(e) for e in out]


def entries(lines):
    """DebugLogger entries, (level, text)."""
    return [(level, text) for _, level, text in timed_entries(lines)]


def message(text):
    """An entry's first line without DebugLogger's 'LogInternal() from <class> <object>: ' prefix: the mod's own words."""
    line = text.split("\n")[0]
    m = LOG_INTERNAL.match(line)
    return line[m.end():] if m else line


def log_match(rx, text):
    """Whether a log regex (any case) matches an entry: its whole text, or its message, so '^...$' can anchor the words
    a mod logs."""
    return re.search(rx, text, re.I) is not None or re.search(rx, message(text), re.I) is not None


def clock(value):
    """Seconds since midnight of 'HH:MM:SS.mmm'; StepFail for anything else."""
    m = CLOCK.fullmatch(value.strip()) if isinstance(value, str) else None
    if not m:
        raise StepFail(f"not a time of day (HH:MM:SS.mmm): {short(value, 80)}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def span(start, end):
    """Seconds from one time of day to another. Across midnight the clock starts again at 0, so the result is taken
    within half a day either way: 23:59:59.5 to 00:00:01.0 is 1.5 s."""
    d = end - start
    if d < -43200:
        d += 86400
    elif d > 43200:
        d -= 86400
    return d


def band_text(warn):
    return " ".join(f"{k} {short(w)}" for k, w in warn.items()) if isinstance(warn, dict) else f"== {short(warn)}"


def is_problem(level, text):
    """Errors, warnings and Accessed None, but not getall answers (the flush included), which log as errors."""
    return not GETALL.search(text) and (level in ("error", "critical", "warning") or "Accessed None" in text)


def normalise(text):
    """An entry for compare_log: first line, object numbers and addresses blanked, spaces collapsed."""
    line = re.sub(r"0x[0-9a-fA-F]+", "0x?", re.sub(r"_\d+\b", "_N", text.split("\n")[0]))
    return re.sub(r"\s+", " ", line).strip()


def load_problems(st, want, allow_party, ticking=True):
    """What keeps a live_status reply from counting as loaded; empty when it does (docs/scenarios.md, wait_loaded).
    ticking: keep_ticking must be on (not after a keep_ticking: off step)."""
    why = []
    if want and str(st.get("map") or "").casefold() != str(want).casefold():
        why.append(f"map is {st.get('map')}")
    if not st.get("begunPlay"):
        why.append("the world has not begun play")
    if not st.get("pawn"):
        why.append("no pawn")
    streaming = st.get("streaming") or {}
    if streaming.get("pending"):
        why.append(f"{streaming['pending']} streaming levels pending ({', '.join(streaming.get('pendingNames') or [])})")
    movie = st.get("loadingMovie")
    if movie and (movie.get("playing") or movie.get("state") != "LMS_NotPlaying"):
        why.append(f"loading movie {movie.get('state')}")
    party = st.get("partySelectOpen") is True
    if party and not allow_party:
        why.append("the squad screen is open")
    if st.get("bPlayersOnly") and not (party and allow_party):
        why.append("the world is paused (bPlayersOnly)")
    if ticking and st.get("keepTicking") is False:
        why.append("keep_ticking is off")
    return why


def restore_command(pending=None, backup=None):
    """The --restore-saves command line for a backup folder, or for the one a PENDING file names."""
    if pending:
        try:
            backup = read_pending(pending)
        except RestorePending:
            pass
    return "python3 -I scenario.py --restore-saves" + (f" '{to_win(backup)}'" if backup else "")


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def file_stat(path):
    try:
        s = os.stat(path)
        return s.st_mtime_ns, s.st_size
    except OSError:
        return None


# ---- saves (D1): backup before the first save, restore with the game closed ----

def save_folder():
    """LE1's save folder, Documents\\BioWare\\Mass Effect Legendary Edition\\Save\\ME1, as a WSL path."""
    return os.path.join(documents(), "BioWare", "Mass Effect Legendary Edition", "Save", "ME1")


def pending_dir():
    """The one per-user folder of PENDING files, %LOCALAPPDATA%\\mele-mcp\\scenario-pending, as a WSL path."""
    return to_wsl(ntpath.join(ntpath.dirname(default_out()), "scenario-pending"))


def pending_file(save_root):
    """The PENDING file of a save folder. Every run uses the same Save\\ME1, whatever its suite or report root, so
    there is one PENDING per save folder, in one per-user place, named after the folder."""
    win = ntpath.normpath(to_win(save_root))
    key = hashlib.sha256(win.casefold().encode("utf-8")).hexdigest()[:12]
    return os.path.join(pending_dir(), f"{ntpath.basename(win)}-{key}.PENDING")


def same_path(a, b):
    return ntpath.normpath(to_win(a)).casefold().rstrip("\\") == ntpath.normpath(to_win(b)).casefold().rstrip("\\")


def read_pending(path):
    """The backup folder (a WSL path) a PENDING file names; None when there is no such file. One that names no
    folder (empty or unreadable) raises RestorePending: nothing then says which backup is due."""
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
    except (OSError, ValueError):  # ValueError: not UTF-8
        text = ""
    if not text or "\n" in text:
        raise RestorePending(f"{to_win(path)} names no backup folder: restore the newest save-backup folder of your "
                             "suites by name, game closed (python3 -I scenario.py --restore-saves '<folder>'), then "
                             "delete that file")
    return to_wsl(text)


def write_pending(path, backup):
    """Writes a PENDING file to a temp file, then moves it in place (as SaveFiles and CatalogBuilder.WriteAtomic do):
    a crash leaves the old file or the new one, never an empty one."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(to_win(backup) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def drop_pending(backup, pending):
    """Deletes the PENDING files that name this backup, once it is back: the save folder's (pending), and the one an
    older scenario.py kept next to the backup folder. One that names another backup, or none, stays. Returns warnings.
    It runs with signals held, so pending is found before (pending_file runs powershell.exe, which a Ctrl-C ends,
    and whose SystemExit would skip the report)."""
    warns = []
    for path in (pending, os.path.join(os.path.dirname(backup.rstrip("/")), "PENDING")):
        if not path:
            continue
        try:
            named = read_pending(path)
        except RestorePending:
            warns.append(f"{to_win(path)} names no backup folder: kept; delete it once no other backup is due")
            continue
        if named is None:
            continue
        if not same_path(named, backup):
            warns.append(f"{to_win(path)} names another backup, {to_win(named)}: kept")
            continue
        try:
            os.remove(path)
        except OSError as e:
            warns.append(f"{to_win(path)} not deleted ({e}): delete it, its backup is back")
    return warns


class HoldSignals:
    """Holds Ctrl-C, SIGTERM and SIGHUP while a save restore moves files. A restore is not atomic (a changed file moves
    out, then its backup copies in), so an interrupt between the two leaves a half-restored folder. release() then
    acts on a held signal as its own handler would have."""

    def __enter__(self):
        self.got, self.old = None, {}
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            old = signal.getsignal(sig)
            if old is None:  # a handler set outside Python could not be put back: left alone
                continue
            try:
                signal.signal(sig, self.hold)
                self.old[sig] = old
            except (ValueError, OSError):  # not the main thread
                pass
        return self

    def hold(self, signum, frame):
        self.got = self.got or signum

    def __exit__(self, *exc):
        for sig, handler in self.old.items():
            signal.signal(sig, handler)
        return False

    def release(self):
        """After the with block: Ctrl-C and a first SIGTERM or SIGHUP raise KeyboardInterrupt now, a second one kills
        (on_signal), and an outer HoldSignals keeps holding it."""
        sig, self.got = self.got, None
        handler = self.old.get(sig)
        if callable(handler):
            handler(sig, None)
        elif sig is not None and handler == signal.SIG_DFL:
            signal.raise_signal(sig)


def backup_saves(save_root, career, dest):
    """Copies the career folder, PROFILE/GamerProfile.pcsav and Launcher_Profile* into dest, checks every copy, and
    writes manifest.json there. Returns the manifest."""
    if not os.path.isdir(os.path.join(save_root, career)):
        raise SuiteError(f"no career folder {career} in {save_root}")
    rels = [os.path.relpath(os.path.join(d, n), save_root) for d, _, ns in os.walk(os.path.join(save_root, career))
            for n in ns]
    rels += [r for r in (os.path.join("PROFILE", "GamerProfile.pcsav"),) if os.path.isfile(os.path.join(save_root, r))]
    rels += [n for n in os.listdir(save_root) if n.startswith("Launcher_Profile")
             and os.path.isfile(os.path.join(save_root, n))]
    files = []
    for rel in sorted(rels):
        src, dst = os.path.join(save_root, rel), os.path.join(dest, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        st = os.stat(src)
        files.append({"rel": rel.replace(os.sep, "/"), "size": st.st_size, "mtime": st.st_mtime, "sha256": sha(src)})
    bad = [e["rel"] for e in files if sha(os.path.join(dest, e["rel"])) != e["sha256"]]
    if bad:
        raise SuiteError(f"the save backup in {dest} differs from the originals: {bad}")
    manifest = {"created": now_iso(), "save_root": to_win(save_root), "career": career, "files": files,
                "top_level": sorted(os.listdir(save_root))}
    with open(os.path.join(dest, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1)
    return manifest


def restore_saves(backup):
    """Puts a backup back, the game closed: files added or changed since the backup (by the run, or by play when the
    restore came later) move to <backup>/displaced/<stamp>/ (nothing is deleted), manifest files that are missing or
    differ are copied back. Returns what happened, with 'ok'."""
    if le1_running():
        raise GuardError("close the game first: saves are restored only while LE1 is closed")
    with open(os.path.join(backup, "manifest.json"), encoding="utf-8") as f:
        man = json.load(f)
    root = to_wsl(man["save_root"])
    away = os.path.join(backup, "displaced", time.strftime("%Y%m%d-%H%M%S"))
    known = {e["rel"] for e in man["files"]}
    moved, copied, warns = [], [], []

    def displace(rel):
        dst = os.path.join(away, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(os.path.join(root, rel), dst)
        moved.append(rel)

    for d, _, names in os.walk(os.path.join(root, man["career"])):
        for n in names:
            rel = os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
            if rel not in known:
                displace(rel)
    for n in sorted(os.listdir(root)):
        if n not in man["top_level"]:
            displace(n)
            warns.append(f"moved out {n}: it appeared in the save folder after the backup of {man['created']}")
    for e in man["files"]:
        dst = os.path.join(root, e["rel"])
        if not os.path.isfile(dst) or sha(dst) != e["sha256"]:
            if os.path.exists(dst):
                displace(e["rel"])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(backup, e["rel"]), dst)
            copied.append(e["rel"])
    bad = [e["rel"] for e in man["files"] if not os.path.isfile(os.path.join(root, e["rel"]))
           or sha(os.path.join(root, e["rel"])) != e["sha256"]]
    return {"backup": to_win(backup), "save_root": man["save_root"], "restored": copied, "displaced": moved,
            "warns": warns, "mismatch": bad, "ok": not bad}


# ---- the MCP session ----

def replay_safe(tool, args):
    """Whether a call the server may have run can go again: a read, or keep_ticking (REPLAY_SAFE)."""
    return tool in REPLAY_SAFE and not (tool == "game_plot" and "value" in args)


class Session:
    """One long-lived mele-mcp server over stdio (like mcp_smoke.py). A server found dead before a send is replaced
    first; one that dies or falls silent after it is replaced before the next call, and the call goes again only when
    it never reached the server or is replay_safe."""

    def __init__(self, s, record):
        self.dotnet = s.get("MELE_DOTNET") or "dotnet.exe"
        self.dll = s.get("MELE_DLL") or (s.get("MELE_OUT") or default_out()).rstrip("\\") + r"\MeleMcp.dll"
        self.env = dict(os.environ)
        # WSL hands only the variables WSLENV names to a Windows process: every MELE_* setting but this script's.
        passed = sorted(k for k, v in s.items() if v and k not in ("MELE_DOTNET", "MELE_DLL", "MELE_OUT",
                                                                    "MELE_SCENARIO_OUT"))
        self.env.update((k, s[k]) for k in passed)
        self.env["WSLENV"] = ":".join(passed)
        # spent: this server died or fell silent with a call sent, so the next call goes to a new one
        self.record, self.proc, self.n, self.buf, self.spent = record, None, 0, b"", False
        self.start()

    def start(self):
        try:
            self.proc = subprocess.Popen([self.dotnet, self.dll], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, env=self.env)
        except FileNotFoundError:
            raise SuiteError(f"{self.dotnet} not found: set MELE_DOTNET to the Windows dotnet.exe (or put it in build.env)")
        except OSError as e:
            raise SuiteError(f"cannot start {self.dotnet}: {e}")
        self.buf = b""
        try:
            init = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "scenario", "version": "1"}}, 60)
            self.server = init.get("serverInfo")
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.tools = {t["name"] for t in self.rpc("tools/list", {}, 30).get("tools", [])}
        except (ServerDead, ToolError, KeyError) as e:
            raise SuiteError(f"no mele-mcp server at {self.dll} ({e}): run deploy.sh, or set MELE_DLL or MELE_OUT")
        self.spent = False

    def send(self, msg):
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):  # its stdin is closed: it can read no part of this line
            raise NotSent("server closed stdin")

    def readline(self, deadline):
        while b"\n" not in self.buf:
            left = deadline - time.time()
            if left <= 0:
                raise ServerDead("no answer before the deadline")
            if select.select([self.proc.stdout], [], [], left)[0]:
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk:
                    raise ServerDead("server closed stdout")
                self.buf += chunk
        line, _, self.buf = self.buf.partition(b"\n")
        return line

    def rpc(self, method, params, timeout):
        self.n += 1
        self.send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        deadline = time.time() + timeout
        while True:
            try:
                msg = json.loads(self.readline(deadline))
            except ValueError:  # dotnet.exe's own text, e.g. for a missing DLL
                if method == "initialize":
                    raise ServerDead("not a JSON-RPC answer")
                continue
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise ToolError(f"JSON-RPC error: {msg['error']}")
                return msg["result"]

    def close(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                try:  # gone before a new server starts, so two never talk to the bridge at once
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass

    def call(self, tool, args, timeout=None):
        """The tool's reply, parsed as JSON (raw text if it is not); isError raises ToolError with the text."""
        if tool not in TOOLS:
            raise GuardError(f"tool {tool} is not on the runner's allowlist")
        if timeout is None:
            timeout = args.get("timeoutSeconds", 240) * 2 + 150 if tool == "game_cycle" else \
                float(args.get("timeoutSeconds", args.get("seconds", 10)))
        entry, t0 = {"t": now_iso(), "tool": tool, "args": args}, time.time()
        try:
            for attempt in (1, 2):
                if self.spent or self.proc is None or self.proc.poll() is not None:
                    # Dead, or given up on, before this send: a new server cannot have seen the call.
                    self.close()
                    try:  # e.g. deploy.sh is publishing: a step FAILs, and the finally paths still run
                        self.start()
                    except SuiteError as again:
                        raise ToolError(f"mele-mcp could not restart: {again}")
                try:
                    result = self.rpc("tools/call", {"name": tool, "arguments": args}, timeout + 30)
                    break
                except ServerDead as e:
                    self.spent = True
                    if attempt == 2:
                        raise ToolError(f"mele-mcp: {e}")
                    if not isinstance(e, NotSent) and not replay_safe(tool, args):
                        raise ToolError(f"mele-mcp: {e} after {tool} was sent, so it may have run: not sent again "
                                        "(only reads are)")
            text = "".join(b.get("text", "") for b in result.get("content", []))
            try:
                value = json.loads(text)
            except ValueError:
                value = text
            if result.get("isError"):
                raise ToolError(text)
            entry.update(ok=True, result=value)
            return value
        except ToolError as e:
            entry.update(ok=False, error=str(e))
            raise
        finally:
            entry["ms"] = int((time.time() - t0) * 1000)
            self.record({k: v if len(json.dumps(v, default=str)) <= 4000 else json.dumps(v, default=str)[:4000]
                         for k, v in entry.items()})


# ---- suite files ----

def read_doc(path):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if path.lower().endswith(".json"):
            return json.loads(text)
        if yaml is None:
            raise SuiteError(f"{path}: PyYAML is not installed (python3-yaml); .json suites still load")
        return yaml.safe_load(text)
    except (OSError, ValueError) as e:
        raise SuiteError(f"{path}: {e}")
    except Exception as e:  # yaml.YAMLError
        raise SuiteError(f"{path}: {e}")


def load_file(path, seen=None):
    """A suite file with its includes' vars and macros merged in (later wins, the file's own last)."""
    doc = read_doc(path)
    if not isinstance(doc, dict):
        raise SuiteError(f"{path}: the top level is a mapping")
    seen = (seen or set()) | {os.path.abspath(path)}
    vars_, macros = {}, {}
    for inc in doc.get("include") or []:
        p = os.path.join(os.path.dirname(path), inc)
        if os.path.abspath(p) in seen:
            raise SuiteError(f"{path}: {inc} includes itself")
        sub = load_file(p, seen)
        vars_.update(sub["vars"])
        macros.update(sub["macros"])
    vars_.update(doc.get("vars") or {})
    macros.update(doc.get("macros") or {})
    stem = os.path.splitext(os.path.basename(path))[0]
    return {"path": path, "doc": doc, "id": str(doc.get("id") or stem), "vars": vars_, "macros": macros}


def suite_paths(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += sorted(os.path.join(p, n) for n in os.listdir(p) if n.lower().endswith((".yaml", ".yml", ".json"))
                          and not n.startswith("_") and not n.upper().startswith("README")
                          and n.lower() not in ("e2e.yaml", "e2e.yml"))  # e2e.py's settings, not a suite
        elif os.path.isfile(p):
            out.append(p)
        else:
            raise SuiteError(f"{p}: no such file or folder")
    if not out:
        raise SuiteError("no suite files found")
    return out


def split_step(step):
    """(kind, args, common keys) of a step; raises SuiteError when it has not exactly one kind key."""
    if not isinstance(step, dict):
        raise SuiteError(f"a step is a mapping with one kind key, not {short(step, 60)}")
    kinds = [k for k in step if k in KINDS]
    other = [k for k in step if k not in KINDS and k not in COMMON]
    if len(kinds) != 1 or other:
        raise SuiteError(f"a step needs exactly one kind key ({', '.join(map(str, kinds + other)) or 'none'} given)")
    kind, value = kinds[0], step[kinds[0]]
    keys, scalar, _ = KINDS[kind]
    common = {k: v for k, v in step.items() if k in COMMON}
    if value is None:
        args = {}
    elif isinstance(value, dict) and kind not in ("keep_ticking", "sleep", "mark"):
        args = dict(value)
        for k in ("save_as", "optional", "say"):  # also taken inside the mapping
            if k in args and k not in keys:
                common[k] = args.pop(k)
    elif scalar and not isinstance(value, (dict, list)):
        args = {scalar: value}
    else:
        raise SuiteError(f"{kind} takes {'a mapping' if not scalar else 'a scalar' if kind in ('keep_ticking', 'sleep', 'mark') else 'a scalar or a mapping'}")
    return kind, args, common


def flatten(steps, macros, scope=None, depth=0):
    """[(step, scope)] with each use replaced by its macro's steps; scope holds the use's 'with' values."""
    out = []
    for step in steps or []:
        if isinstance(step, dict) and "use" in step:
            u = step["use"]
            name, given = (u, {}) if not isinstance(u, dict) else (u.get("macro"), u.get("with") or {})
            if name not in macros:
                raise SuiteError(f"unknown macro {name}")
            if depth > 10:
                raise SuiteError(f"macro {name}: macros use each other in a loop")
            out += flatten(macros[name], macros, {**(scope or {}), **given}, depth + 1)
        else:
            out.append((step, scope or {}))
    return out


def all_steps(f):
    """(where, steps) of every step list of a file, macros last."""
    doc = f["doc"]
    lists = [("setup", doc.get("setup")), ("teardown", doc.get("teardown"))]
    for c in doc.get("checks") or []:
        if isinstance(c, dict):
            lists += [(f"{c.get('id')}.steps", c.get("steps")), (f"{c.get('id')}.cleanup", c.get("cleanup"))]
    return lists + [(f"macros.{m}", body) for m, body in f["macros"].items()]


def walk(value):
    """Every string inside a value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)
    elif isinstance(value, dict):
        for v in value.values():
            yield from walk(v)


def condition_errors(cond):
    if not isinstance(cond, dict):
        return ["a condition is a mapping with one source key"]
    src = [k for k in cond if k in SOURCES]
    if len(src) != 1:
        return [f"a condition needs exactly one of {', '.join(sorted(SOURCES))}"]
    errs = expect_errors(cond.get("expect")) + expect_errors(cond.get("warn"))
    if src[0] in ("all", "any"):
        if not isinstance(cond[src[0]], list):
            return [f"{src[0]} takes a list of conditions"]
        for c in cond[src[0]]:
            errs += condition_errors(c)
    if src[0] == "elapsed":
        e = cond["elapsed"]
        if not isinstance(e, dict) or set(e) != {"from", "to"}:
            return errs + ["elapsed takes {from, to}"]
        errs += moment_errors(e["from"], "from") + moment_errors(e["to"], "to")
        if "expect" not in cond:
            errs.append("elapsed needs expect (seconds, e.g. {min: 10, max: 30})")
    return errs


def moment_errors(end, which):
    """An end of elapsed: '${press}' (a key step's save_as), 'HH:MM:SS.mmm', or {log: regex, since} (also
    {log: {regex, since}})."""
    # YAML reads an unquoted 12:00:00.000 as a number (base 60), hence 'quoted'
    hint = [f"elapsed: {which} is '${{<a key step's save_as>}}', a quoted 'HH:MM:SS.mmm' or {{log: regex, since}}"]
    if isinstance(end, str):
        return [] if "${" in end or CLOCK.fullmatch(end.strip()) else hint
    if not isinstance(end, dict):
        return hint
    if "at_local" in end:
        return []
    log = end.get("log")
    if set(end) - {"log", "since"} or log is None:
        return hint
    if isinstance(log, dict):
        return [] if isinstance(log.get("regex"), str) and not set(log) - {"regex", "since"} and "since" not in end \
            else hint
    return [] if isinstance(log, str) else hint


def expect_errors(expect):
    if isinstance(expect, dict):
        bad = [k for k in expect if k is not None and k not in EXPECT_OPS]
        return [f"unknown expect key {', '.join(map(str, bad))}"] if bad else []
    return []


def step_errors(step):
    """Syntax errors of one step (no file context)."""
    try:
        kind, a, common = split_step(step)
    except SuiteError as e:
        return [str(e)]
    keys, _, required = KINDS[kind]
    errs = [f"{kind}: unknown argument {k}" for k in a if k not in keys]
    errs += [f"{kind}: {k} is required" for k in sorted(required - set(a))]
    if common.get("save_as") and kind not in SAVE_AS:
        errs.append(f"{kind} has no value for save_as")
    if "say" in common and not isinstance(common["say"], str):
        errs.append("say is a sentence in plain words (a string)")
    errs += expect_errors(a.get("expect")) + expect_errors(a.get("warn"))
    check = {
        "load": ("slot" in a) != ("save" in a), "teleport": sum(k in a for k in ("to", "near", "ahead")) == 1,
        "raise_event": ("object" in a or "name" in a) and a.get("pick", "one") in ("one", "all"),
        "assert_kismet": "contains" in a or "order" in a,
        "compare": "snapshot" in a or ("objects" in a and "props" in a),
        "keep_ticking": a.get("on") in (True, False, "on", "off"),
        "wait_loaded": a.get("expect_load", True) in (True, False, "auto"),
        "distance": a.get("axis", "xyz") in ("xyz", "xy", "z"),
        "compare_log": a.get("mode", "no_extra") in ("no_extra", "same"),
        "squad_pick": isinstance(a.get("members"), list) and 1 <= len(a["members"]) <= 2
        and a.get("open", "console") in ("console", "none", "event") and (a.get("open") != "event" or "event" in a),
        "sleep": isinstance(a.get("seconds"), (int, float)) or "${" in str(a.get("seconds")),
        "game_cycle": isinstance(a.get("commands", []), list),
    }
    if not check.get(kind, True):
        errs.append(f"{kind}: bad arguments {short(a, 100)} (docs/scenarios.md)")
    if kind in ("plot", "assert_plot"):
        for k, ids in a.items():
            if not isinstance(ids, dict) or not all(re.fullmatch(r"\d+", str(i)) for i in ids):
                errs.append(f"{kind}: {k} takes {{id: value}}")
    if kind in ("assert", "wait_until"):
        errs += condition_errors({k: v for k, v in a.items() if k not in ("timeout", "stable", "poll")})
    if kind == "key":
        errs += key_errors(a)
    if kind == "assert_log" and ("order" in a or "only" in a):
        order = a.get("order", [])
        if not isinstance(order, list) or not all(isinstance(x, str) for x in order) or "order" in a and not order:
            errs.append("assert_log: order is a list of regexes")
        if "only" in a and not isinstance(a["only"], str):
            errs.append("assert_log: only is one regex")
        if any(k in a for k in ("regex", "expect", "warn")):
            errs.append("assert_log: order and only go without regex, expect and warn (count in another assert_log)")
    if kind == "prompt" and a.get("until") is not None:
        errs += condition_errors(a["until"])
    if kind == "count" and isinstance(a.get("find"), dict):
        errs += finder_errors(a["find"].get("find", a["find"]))
    return errs


def key_errors(a):
    errs, key = [], a.get("key")
    name = str(key).strip().lower() if isinstance(key, (str, int)) and not isinstance(key, bool) else None
    if name is None:
        errs.append(f"key: {short(key, 40)} is not a key name (quote it)")
    elif name in REFUSED_KEYS:
        errs.append(f"key: {name} is refused: it is {REFUSED_KEYS[name]}")
    elif "${" not in name and name not in KEY_NAMES:
        errs.append(f"key: unknown key {name} (esc, enter, space, tab, backspace, arrows up down left right, a-z, 0-9, "
                    "f1-f12 but f5 and f9)")
    for k, low, high in (("hold_ms", 1, 5000), ("times", 1, 50), ("gap_ms", 0, 60000)):
        v = a.get(k)
        if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and low <= v <= high):
            errs.append(f"key: {k} is a whole number from {low} to {high}")
    return errs


def finder_errors(f):
    if not isinstance(f, dict):
        return ["a finder is a mapping"]
    errs = [f"unknown finder key {k}" for k in f if k not in FINDER]
    if not any(f.get(k) for k in ("class", "name_contains", "path_contains")):
        errs.append("a finder needs class, name_contains or path_contains")
    return errs


def context_errors(step, scope, f, names, marks, snaps):
    """Guards and references of one runnable step in its file: what --dry-run can check offline."""
    kind, a, common = split_step(step)
    doc, errs = f["doc"], []
    career = doc.get("career")
    for text in walk(a):
        for ref in VAR.findall(text):
            head = re.match(r"[A-Za-z_]\w*", ref.strip())
            if not head or (head.group(0) not in names and head.group(0) not in scope):
                errs.append(f"unknown variable ${{{ref}}}")
    try:
        if kind == "console":
            console_guard(VAR.sub("x", str(a.get("command", ""))))
        if kind == "live_call":
            function_guard(a.get("function"))
        if kind == "game_cycle":
            for c in a.get("commands") or []:
                console_guard(VAR.sub("x", str(c)), career)
    except GuardError as e:
        errs.append(str(e))
    if kind in ("game_cycle", "close_game") and not doc.get("cold_start"):
        errs.append(f"{kind} runs only in a cold_start file")
    if (kind in CAREER_KINDS or kind == "load" and "save" in a) and not career:
        errs.append(f"{kind} needs career: in the file")
    if kind == "load" and career and "save" in a and "${" not in str(a["save"]) \
            and not str(a["save"]).lower().startswith(career.lower() + "_"):
        errs.append(f"load: save {a['save']} is not in career {career}")
    if kind == "quicksave" and not doc.get("saves"):
        errs.append("quicksave needs saves: true in the file")
    conds = conditions(a) if kind in ("assert", "wait_until", "prompt") else []
    sinces = [a.get("since")] + [dig(c, f"{k}.since") for c in conds for k in ("kismet", "log")]
    sinces += [dig(c, f"elapsed.{end}.{at}since") for c in conds for end in ("from", "to") for at in ("", "log.")]
    for since in sinces:
        if since is not None and since not in ("file", "check", "step", "load") and since not in marks:
            errs.append(f"since: {since}: no such mark (file, check, step, load or mark:<name>)")
    if kind == "compare" and "snapshot" in a and a["snapshot"] not in snaps:
        errs.append(f"compare: no snapshot named {a['snapshot']}")
    if kind == "compare_log" and a["with"] not in names and a["with"] not in scope:
        errs.append(f"compare_log: {a['with']} is not set by any save_as")
    for b in ([a.get("find")] if kind == "count" else []) + [c.get("count") for c in conds]:
        if isinstance(b, str) and "${" not in b and b not in scope and \
                not (isinstance(f["vars"].get(b), dict) and "find" in f["vars"][b]):
            errs.append(f"{b} is not a finder variable")
    return errs


def conditions(a):
    """The condition mappings in a step's arguments: the step itself (assert, wait_until), prompt.until, all/any."""
    out, todo = [], [a, a.get("until")]
    while todo:
        c = todo.pop()
        if isinstance(c, dict) and any(k in c for k in SOURCES):
            out.append(c)
            todo += [x for k in ("all", "any") if isinstance(c.get(k), list) for x in c[k]]
    return out


def validate(f):
    """Every error of a suite file: shape, steps, references and the guards --dry-run can check."""
    doc, errs = f["doc"], []

    def err(text):
        errs.append(f"{f['path']}: {text}")

    for k in doc:
        if k not in TOP:
            err(f"unknown top-level key {k}")
    if not IDENT.fullmatch(str(doc.get("suite", ""))):
        err("suite: required, [a-z0-9_-]+")
    if not doc.get("title"):
        err("title: required")
    if "say" in doc and not isinstance(doc["say"], str):
        err("say: a sentence in plain words (a string)")
    if doc.get("game", GAME) != GAME:
        err(f"game: only {GAME}")
    for kind, ids in (doc.get("restore") or {}).items():
        if kind not in ("bool", "int", "float") or not all(isinstance(i, int) for i in ids or []):
            err(f"restore: {kind} takes a list of plot ids (bool, int or float)")
    for name, v in f["vars"].items():
        if isinstance(v, dict) and "find" in v:
            errs += [f"{f['path']}: vars.{name}: {e}" for e in finder_errors(v["find"])]
    checks = doc.get("checks")
    if not isinstance(checks, list) or not checks:
        err("checks: a non-empty list")
        checks = []
    ids = [c.get("id") if isinstance(c, dict) else None for c in checks]
    for c in checks:
        if not isinstance(c, dict) or not IDENT.fullmatch(str(c.get("id", ""))):
            err(f"check {short(c, 40)}: id required, [a-z0-9_-]+")
            continue
        if ids.count(c["id"]) > 1:
            err(f"check {c['id']}: the id is used twice")
        for k in c:
            if k not in CHECK_KEYS:
                err(f"check {c['id']}: unknown key {k}")
        if not set(c.get("needs") or []) <= {"user"}:
            err(f"check {c['id']}: needs takes [user]")
        if "say" in c and not isinstance(c["say"], str):
            err(f"check {c['id']}: say is a sentence in plain words (a string)")
    names, marks, snaps = set(BUILTINS) | set(f["vars"]), set(), set()
    lists = all_steps(f)
    for where, steps in lists:
        if steps is not None and not isinstance(steps, list):
            err(f"{where}: a list of steps")
            continue
        for i, step in enumerate(steps or [], 1):
            errors = step_errors(step)
            for e in errors:
                err(f"{where}[{i}]: {e}")
            if errors:
                continue
            kind, a, common = split_step(step)
            if common.get("save_as"):
                names.add(common["save_as"])
            if kind == "mark":
                marks.add(f"mark:{a['name']}")
            if kind == "snapshot":
                snaps.add(a["name"])
    # all_steps puts the macros last: drop them by position, since a check may be named "macros".
    for where, steps in lists[:len(lists) - len(f["macros"])]:
        if not isinstance(steps, list):
            continue
        try:
            flat = flatten(steps, f["macros"])
        except SuiteError as e:
            err(f"{where}: {e}")
            continue
        for i, (step, scope) in enumerate(flat, 1):
            try:
                errs += [f"{f['path']}: {where} step {i}: {e}" for e in context_errors(step, scope, f, names, marks, snaps)]
            except SuiteError:
                pass  # reported by the syntax pass
    return errs


def load_all(paths):
    files = [load_file(p) for p in suite_paths(paths)]
    errs = [e for f in files for e in validate(f)]
    if errs:
        raise SuiteError(f"{len(errs)} problem(s) in the suite:\n  " + "\n  ".join(errs))
    return files


def select_checks(files, only, start):
    """[(file, [checks])] after --only and --from; a file with no check left is dropped."""
    pats = [p.strip().casefold() for p in (only or "").split(",") if p.strip()]
    started, out = not start, []
    for f in files:
        chosen = []
        for c in f["doc"]["checks"]:
            keys = (f["id"].casefold(), f"{f['id']}/{c['id']}".casefold())
            if not started and any(fnmatch.fnmatchcase(k, start.casefold()) for k in keys):
                started = True
            if started and (not pats or any(fnmatch.fnmatchcase(k, p) for k in keys for p in pats)):
                chosen.append(c)
        if chosen:
            out.append((f, chosen))
    if start and not started:
        raise SuiteError(f"--from {start}: no file or check matches")
    if not out:
        raise SuiteError("no check selected")
    if len({f["doc"]["suite"] for f, _ in out}) != 1:
        raise SuiteError("every file of a run must have the same suite")
    run = [f for f, _ in out if not f["doc"].get("skip")]
    cold = [i for i, f in enumerate(run) if f["doc"].get("cold_start")]
    if cold and cold != [len(run) - 1]:
        raise SuiteError("a cold_start file must be the last file selected, and only one")
    return out


def dry_run(selected, required=None):
    files = len(selected)
    print(f"suite {selected[0][0]['doc']['suite']}: {files} file(s), {sum(len(c) for _, c in selected)} check(s) "
          "(dry run: validated offline, nothing sent)")
    for dlc, want in (required or {}).items():
        print(f"install check before the first file: {dlc} must hash to {want}")
    for f, checks in selected:
        doc = f["doc"]
        flags = [k for k in ("saves", "cold_start") if doc.get(k)] + ([f"career {doc['career']}"] if doc.get("career") else [])
        flags += [f"restore {k} {v}" for k, v in (doc.get("restore") or {}).items() if v]
        print(f"\n{f['id']}  {doc['title']}" + (f"  [{', '.join(flags)}]" if flags else ""))
        if doc.get("say"):
            print(f"  say: {doc['say']}")
        if doc.get("skip"):
            print(f"  SKIP (whole file, nothing runs): {doc['skip']}")
        parts = [("setup", None, doc.get("setup"))] + [(c["id"], c, c.get("steps")) for c in checks] + \
                [("teardown", None, doc.get("teardown"))]
        for label, c, steps in parts:
            if not steps and not c:
                continue
            head = f"  {label}" + (f"  {c.get('title', '')}" if c else "")
            if c and c.get("skip"):
                head += f"  SKIP: {c['skip']}"
            elif c and "user" in (c.get("needs") or []):
                head += "  (needs a person: SKIP with --unattended)"
            print(head)
            if c and c.get("say"):
                print(f"    say: {c['say']}")
            for i, (step, _) in enumerate(flatten(steps, f["macros"]), 1):
                kind, a, common = split_step(step)
                print(f"    {i:2} {kind} {short(a, 110) if a else ''}" + (f"  # {common['name']}" if common.get("name") else ""))
                if common.get("say"):
                    print(f"          say: {common['say']}")
            if c and c.get("cleanup"):
                print(f"    cleanup: {len(flatten(c['cleanup'], f['macros']))} step(s)")
    return 0


# ---- logs ----

class Offset(int):
    """A byte offset in a log, with the generation of the file it was taken in (Logs.gen)."""

    def __new__(cls, value, gen):
        o = super().__new__(cls, value)
        o.gen = gen
        return o


class Logs:
    """DebugLogger.log and KismetLogger.log of the game, read by byte offset through /mnt (never written). Each game
    session writes them again from the start. A log whose first bytes changed is a new file, a new generation, and an
    Offset of an older one reads from 0, even when the new file is already longer than it (a plain int offset counts
    as the current generation)."""

    HEAD = 512
    ASIS = ("DebugLogger", "Kismet Logger")

    def __init__(self, game_dir=None, paths=None):
        base = to_wsl(game_dir.rstrip("\\") + "\\Binaries\\Win64\\Logs") if game_dir else ""
        self.paths = paths or (os.path.join(base, "DebugLogger.log"), os.path.join(base, "KismetLogger.log"))
        self.head, self.gen = [None, None], [0, 0]

    def same_file(self, which, f):
        """Counts a new generation when the open log does not start with the bytes it started with before."""
        head, old = f.read(self.HEAD), self.head[which]
        if old is not None and head[:len(old)] != old:
            self.gen[which] += 1
        self.head[which] = head

    def require(self, which):
        """Fails the step when log 0 (debug) or 1 (kismet) cannot be opened. lines() reads such a log as an empty one,
        which is right for a poll, but a check that counts lines would pass on it."""
        try:
            with open(self.paths[which], "rb"):
                pass
        except OSError as e:
            raise StepFail(f"cannot read {self.paths[which]} ({e.strerror or e}): is the {self.ASIS[which]} ASI "
                           "installed?")

    def offsets(self):
        out = []
        for which, path in enumerate(self.paths):
            try:
                with open(path, "rb") as f:
                    self.same_file(which, f)
                    out.append(Offset(os.fstat(f.fileno()).st_size, self.gen[which]))
            except OSError:
                out.append(Offset(0, self.gen[which]))
        return tuple(out)

    def lines(self, which, start, end=None):
        """(whole lines from start to end or the end of log 0 (debug) or 1 (kismet), the offset after them). A start
        of an older generation, or past the end, means the next game session rewrote the log, so it reads from 0."""
        try:
            with open(self.paths[which], "rb") as f:
                self.same_file(which, f)
                size = os.fstat(f.fileno()).st_size
                start = 0 if getattr(start, "gen", self.gen[which]) != self.gen[which] or start > size else start
                f.seek(start)
                data = f.read(max(0, min(size, end if end is not None else size) - start))
        except OSError:
            return [], start
        cut = data.rfind(b"\n") + 1
        return data[:cut].decode("utf-8", "replace").splitlines(), Offset(start + cut, self.gen[which])


# ---- the runner ----

class Runner:
    """Runs selected suite files step by step (docs/scenarios.md). Every k_<kind> method is one step kind."""

    def __init__(self, session, unattended=False):
        self.s, self.unattended = session, unattended
        self.vars, self.scope, self.macros, self.cache, self.marks, self.snapshots = {}, {}, {}, {}, {}, {}
        self.file, self.check_id, self.cur, self.rec, self.st, self.st_t = None, "", None, {}, None, 0
        # trigger: the mark for the wait_loaded right after the running step; trigger_in: the one the step before left
        self.logs, self.scan_at, self.trigger, self.trigger_in, self.expect_save = None, [0, 0], None, None, None
        # A save load is expected only while load_window is open: from a load step's command to the end of that step,
        # or from a game_cycle to the end of the wait_loaded right after it (run_step), or of its list when that
        # wait_loaded does not run (run_list). loads counts the save loads and game boots the steps started: plot
        # values read before one belong to another plot table (write_restore).
        self.load_window, self.load_aborted, self.loads = False, False, 0
        self.warns, self.notes, self.shot_n, self.review = [], set(), 0, False
        self.install = self.run_dir = self.run_win = self.backup = self.saves_root = self.progress = None
        # The save backup (docs/scenarios.md, Saves), in its folder self.backup: None (none taken), "held" (taken or
        # reused: a PENDING names it, and the saves may differ from it), "restored" (back and checked, PENDING gone, so
        # a save now would stay), "failed" (a restore stopped or did not check out: PENDING kept, saves half back).
        self.backup_state = None
        # The save folder's PENDING file, found with the backup: the restore that deletes it holds signals and spawns
        # no process (drop_pending).
        self.pending = None
        # The game: "up" (a stop is a crash), "down" (close_game or game_cycle at work), "closed" (close_game saw it go;
        # a game_cycle brings it back). ticking_off: a keep_ticking: off step holds until the end of its check, so
        # wait_loaded leaves it off (end_ticking_off).
        self.game_state, self.ticking_off, self.alive_t = "up", False, time.time()
        self.stamp, self.bridge, self.saves = time.strftime("%Y%m%d-%H%M%S"), None, {}
        self.suite = self.suite_root = self.calls_file = None
        self.game = GAME
        # The game window (e2e_win) and the server, as attributes so --selftest can swap them for fakes.
        self.post_key, self.window_shot, self.new_session = win_post_key, win_window_shot, Session
        # flushed_t: when the last FLUSH went (fresh_log); install_check: what --require-install found
        self.flushed_t, self.install_check = 0.0, None

    # -- tools, variables, objects --

    def call(self, tool, args=None, timeout=None):
        args = {k: v for k, v in (args or {}).items() if v is not None or k == "value"}
        if tool not in NO_GAME and "game" not in args:  # the server has no default game; a given one stays
            args["game"] = self.game
        if tool == "game_remote_event" and re.match(r"(Live|Poll)_NPC_", str(args.get("eventName", "")), re.I):
            raise GuardError("Live_NPC_* and Poll_NPC_* events hung LE1 once")
        if tool == "game_cycle" and (not (self.file and self.file["doc"].get("cold_start")) or args.get("mod")
                                     or args.get("loadSlot") is not None):
            raise GuardError("game_cycle runs only in a cold_start file, without mod or loadSlot")
        if tool == "game_screenshot":
            assert_writable(args.get("path", ""), self.install)
        try:
            return self.s.call(tool, args, timeout)
        except ToolError as e:
            if "is not running" in str(e) and self.game_state == "up" and not le1_running():
                raise Aborted("the game closed or crashed")
            raise

    def status(self):
        st = self.call("live_status", {"timeoutSeconds": 3})
        self.st, self.st_t = st, time.time()
        self.bridge = self.bridge or st.get("bridge")
        return st

    def builtin(self, name):
        if name in ("map", "world", "pc", "player"):
            if self.st is None or time.time() - self.st_t > 2:
                self.status()
            v = self.st.get("pawn" if name == "player" else name)
            if v is None:
                raise StepFail(f"${{{name}}} is not known now (live_status has no {name})")
            return v
        if name == "gvt":
            key = ("gvt", self.builtin("map"))
            if key not in self.cache:
                objs = self.call("live_find", {"className": "BioGlobalVariableTable", "limit": 5}).get("objects") or []
                if not objs:
                    raise StepFail("no BioGlobalVariableTable")
                self.cache[key] = objs[0]["path"]
            return self.cache[key]
        if name == "gui":
            pc = self.builtin("pc")
            if ("gui", pc) not in self.cache:
                self.cache[("gui", pc)] = self.call("live_call", {"objectPath": pc, "function": "GetScaleFormManager",
                                                                  "args": []}).get("return")
            return self.cache[("gui", pc)]
        return {"run_dir": self.run_win, "stamp": self.stamp, "file": self.file and self.file["id"],
                "check": self.check_id, "career": self.file and self.file["doc"].get("career") or ""}[name]

    def lookup(self, ref, depth=0):
        m = re.match(r"^\s*([A-Za-z_]\w*)(.*?)\s*$", ref)
        name = m.group(1) if m else ref
        if name in self.scope:
            v = self.interp(self.scope[name], depth + 1)
        elif name in self.vars:
            v = self.interp(self.vars[name], depth + 1)
        elif name in BUILTINS:
            v = self.builtin(name)
        else:
            raise StepFail(f"unknown variable {name}")
        if isinstance(v, dict) and set(v) == {"find"}:
            v = self.find_one(v["find"], name)
        if m and m.group(2):
            got = dig(v, m.group(2))
            if got is None:
                raise StepFail(f"${{{ref}}}: nothing at {m.group(2)} in {short(v, 80)}")
            v = got
        return v

    def interp(self, value, depth=0):
        """${name} replaced in every string; a string that is only ${name} keeps the value's type."""
        if depth > 8:
            raise StepFail("variables refer to each other in a loop")
        if isinstance(value, str):
            whole = VAR.fullmatch(value.strip())
            if whole:
                return self.lookup(whole.group(1), depth)
            return VAR.sub(lambda m: (lambda v: v if isinstance(v, str) else json.dumps(v) if isinstance(v, (dict, list))
                                      else str(v))(self.lookup(m.group(1), depth)), value)
        if isinstance(value, list):
            return [self.interp(v, depth) for v in value]
        if isinstance(value, dict):
            return {k: self.interp(v, depth) for k, v in value.items()}
        return value

    def soft(self, value):
        """value with only the cheap ${} filled in (plain variables, known built-ins), for the report."""
        def one(m):
            name = re.match(r"\s*([A-Za-z_]\w*)", m.group(1))
            v = self.scope.get(name.group(1), self.vars.get(name.group(1))) if name else None
            return v if isinstance(v, str) and "${" not in v else m.group(0)
        if isinstance(value, str):
            return VAR.sub(one, value)
        return [self.soft(v) for v in value] if isinstance(value, list) else \
            {k: self.soft(v) for k, v in value.items()} if isinstance(value, dict) else value

    def get(self, obj, prop, depth=None):
        return self.call("live_get", {"objectPath": obj, "property": prop, "depth": depth}).get("value")

    def finder(self, spec):
        """A finder mapping from an inline mapping, {find: ...}, ${var} or a finder variable's bare name."""
        if isinstance(spec, str):
            name = VAR.fullmatch(spec).group(1).strip() if VAR.fullmatch(spec) else spec
            v = self.scope.get(name, self.vars.get(name))
            if not (isinstance(v, dict) and "find" in v):
                raise StepFail(f"{spec} is not a finder variable")
            spec = v
        return self.interp(spec.get("find", spec) if isinstance(spec, dict) else spec)

    def live_objects(self, cls, name, path):
        """Every live object live_find matches by class, name and path. More matches than one call returns fail the
        step: a part of the matches is no base for a count, a pick or 'no such object'."""
        reply = self.call("live_find", {"className": cls, "name": name, "path": path, "limit": FIND_LIMIT})
        found = reply.get("objects") or []
        if (reply.get("total") or 0) > len(found):
            raise StepFail(f"{reply['total']} live objects match class {cls}, name {name}, path {path}: more than the "
                           f"{len(found)} live_find returned. Narrow it with name_contains or path_contains")
        return found

    def find_all(self, spec):
        """Paths of the live objects a finder matches: class/name/path through live_find, then tag, where and alive."""
        f = self.finder(spec)
        found = self.live_objects(f.get("class"), f.get("name_contains"), f.get("path_contains"))
        keep = []
        for o in found:
            path = o["path"]
            try:
                if f.get("tag") is not None and not equal(self.get(path, "Tag"), f["tag"]):
                    continue
                if not all(check_expect(self.get(path, p), want)[0] for p, want in (f.get("where") or {}).items()):
                    continue
                if f.get("alive", True):
                    try:
                        if self.get(path, "bDeleteMe") is True:
                            continue
                    except ToolError as e:
                        if "no property 'bDeleteMe'" not in str(e):  # not an actor: alive
                            raise
            except ToolError as e:
                # Gone since live_find, or without the filtered property: no match. Anything else (a timeout, a dead
                # pipe) fails the step, so a count of 0 is never a guess.
                if "no object at " in str(e) or "no property '" in str(e):
                    continue
                raise
            keep.append(path)
        return keep

    def find_one(self, spec, label):
        paths = self.find_all(spec)
        if len(paths) != 1:
            raise StepFail(f"{label}: {len(paths)} live objects match, need exactly one ({short(paths, 120)})")
        return paths[0]

    def obj(self, spec):
        """An object path from a path, ${var}, a variable's bare name, player, a finder, or a chain X>Prop>Prop."""
        spec = self.interp(spec)
        if isinstance(spec, dict):
            if "find" in spec:
                return self.find_one(spec, "finder")
            raise StepFail(f"not an object: {short(spec)}")
        head, *hops = [p.strip() for p in str(spec).split(">")]
        if head == "player":
            head = self.builtin("player")
        elif re.fullmatch(r"[A-Za-z_]\w*", head) and (head in self.vars or head in self.scope):
            head = self.lookup(head)
        return self.hop(head, hops)

    def hop(self, obj, props):
        for prop in props:
            if not isinstance(obj, str) or obj in ("", "None"):
                raise StepFail(f"not an object before >{prop}: {short(obj)}")
            obj = self.get(obj, prop)
        if not isinstance(obj, str) or obj in ("", "None"):
            raise StepFail(f"not an object: {short(obj)}")
        return obj

    def read(self, obj_spec, prop, depth=None):
        """A property through a chain ('a>b>c'); a '[*]' segment maps the rest over a dynamic array."""
        return self.chain(self.obj(obj_spec), [p.strip() for p in str(self.interp(prop)).split(">")], depth)

    def chain(self, obj, segs, depth=None):
        seg, rest = segs[0], segs[1:]
        if "[*]" in seg:
            head, _, tail = seg.partition("[*]")
            items = self.get(obj, head, 2)
            if not isinstance(items, list):
                raise StepFail(f"{head} is not an array: {short(items)}")
            return [self.follow(dig(it, tail.lstrip(".")) if tail else it, rest, depth) for it in items]
        return self.follow(self.get(obj, seg, None if rest else depth), rest, depth)

    def follow(self, value, rest, depth):
        if not rest:
            return value
        if value in (None, "", "None"):
            return None
        if not isinstance(value, str):
            raise StepFail(f"not an object before >{rest[0]}: {short(value)}")
        return self.chain(value, rest, depth)

    def loc(self, spec):
        spec = self.interp(spec)
        if isinstance(spec, (list, tuple)) or isinstance(spec, dict) and "X" in spec:
            return vec(spec)
        return vec(self.get(self.obj(spec), "Location"))

    # -- marks, logs, scanning --

    def open_logs(self, le):
        """The game's two logs, from le_status's reply. Without an LE1 folder there is no log to read, and the run
        stops."""
        if not le.get("le1GamePath"):
            raise SuiteError("le_status found no LE1 folder (le1GamePath), so the game's logs cannot be read: set "
                             "MELE_LE_DIR")
        self.logs = Logs(le["le1GamePath"])

    def check_logs(self):
        """Stops the run unless DebugLogger.log shows the answer of a console command sent now. A log that is missing,
        or that an earlier session left behind a DebugLogger since removed, gets no new line, and every check on no
        lines would pass (assert_log, compare_log, the save-load guard). A missing KismetLogger.log is a warning:
        the steps that read it fail (Logs.require)."""
        path, at = self.logs.paths[0], self.logs.offsets()[0]
        self.call("live_console", {"command": FLUSH, "timeoutSeconds": 10})
        end = time.time() + LOG_PROBE
        while not any(GETALL.search(text) for _, text in entries(self.logs.lines(0, at)[0])):
            if time.time() > end:
                state = "took no line" if os.path.isfile(path) else "does not exist"
                raise SuiteError(f"{path} {state} for a console command sent now, so every log check would pass on "
                                 "nothing: install the DebugLogger ASI (docs/scenarios.md, Prerequisites)")
            time.sleep(0.25)
        if not os.path.isfile(self.logs.paths[1]):
            self.warn(f"no {self.logs.paths[1]}: assert_kismet and kismet conditions will fail, and a Kismet autosave "
                      "is not flagged (the Kismet Logger ASI is a prerequisite)")

    def flush_mark(self):
        """Log offsets after a forced DebugLogger flush, so no older line can land after them."""
        try:
            self.flushed_t = time.time()
            self.call("live_console", {"command": FLUSH, "timeoutSeconds": 10})
        except ToolError as e:
            self.note(f"log flush failed ({short(str(e), 80)}): a mark may be early")
        return self.logs.offsets()

    def fresh_log(self):
        """Before a read of info lines: DebugLogger writes them out only every 5 s, or with a warning, and the FLUSH
        answer logs as an error. Sent at most once every FLUSH_EVERY seconds, so a fast poll does not flood the
        console."""
        if time.time() - self.flushed_t < FLUSH_EVERY:
            return
        self.flushed_t = time.time()
        try:
            self.call("live_console", {"command": FLUSH, "timeoutSeconds": 3})
        except ToolError as e:
            self.note(f"log flush failed ({short(str(e), 80)}): the last info lines may not be read yet")

    def mark_at(self, since):
        if since not in self.marks:
            raise StepFail(f"no mark {since} yet")
        return self.marks[since]

    def log_entries(self, since, errors=True, regex=None, ignore=None, timed=False):
        """DebugLogger entries since a mark, (level, text) or with timed (time, level, text). Regexes match the whole
        text or the message (log_match)."""
        self.logs.require(0)
        found = []
        for t, level, text in timed_entries(self.logs.lines(0, self.mark_at(since)[0])[0]):
            if GETALL.search(text) or errors and not is_problem(level, text):
                continue
            if any(log_match(rx, text) for rx in ignore or []) or regex and not log_match(regex, text):
                continue
            found.append((t, level, text) if timed else (level, text))
        return found

    def kismet_lines(self, since):
        self.logs.require(1)
        return self.logs.lines(1, self.mark_at(since)[1])[0]

    def warn(self, text):
        if self.cur is not None and text not in self.cur["warns"]:
            self.cur["warns"].append(text)
        if text not in self.warns:
            self.warns.append(text)

    def note(self, text):
        if text not in self.notes:
            self.notes.add(text)
            self.warn(text)

    def scan(self):
        """After every step and on every poll: abort on a save load nobody asked for or a dead game; flag saves."""
        if self.logs is None:
            return
        self.scan_logs()
        if self.game_state == "up" and time.time() - self.alive_t > 5:
            self.alive_t = time.time()
            if not le1_running():
                raise Aborted("the game closed or crashed")

    def scan_logs(self):
        """The log lines since the last scan: a save load outside load_window aborts; a save the runner did not ask
        for, and a Kismet autosave, are WARN."""
        lines, self.scan_at[0] = self.logs.lines(0, self.scan_at[0])
        for line in lines:
            m = SAVE_LOAD.search(line)
            if m and not self.load_window:
                self.load_aborted = True
                raise Aborted(f"a save loaded that the runner did not ask for (Shepard died?): {m.group(1)}")
            m = SAVED.search(line)
            if m and not self.expect_save:
                fate = "check Save\\ME1 for a new career folder" if self.backup_state is None else \
                    "not undone: the save backup was restored before it" if self.backup_state == "restored" else \
                    "restored with the backup"
                self.warn(f"autosave or save the runner did not ask for: {m.group(1)}; {fate}")
        lines, self.scan_at[1] = self.logs.lines(1, self.scan_at[1])
        for line in lines:
            m = KISMET.match(line)
            if m and m.group(2) == "BioSeqAct_AutoSave":
                self.warn(f"Kismet activated an autosave: {m.group(3)}")

    def close_load_window(self):
        """Ends the time a save load is expected. The log so far is scanned first, the window still open, so the
        expected load's own lines never abort; after that a save load aborts (docs/scenarios.md, Guards). Never
        raises: it runs in the finally of run_step and run_list."""
        if not self.load_window:
            return
        try:
            if self.logs:
                self.scan_logs()
        except Exception as e:  # the runner's own bug: the window still closes
            self.warn(f"log scan at the end of a load failed: {type(e).__name__}: {e}")
        self.load_window = False

    def sleep(self, seconds):
        end = time.time() + float(seconds)
        while True:
            self.scan()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(1.0, left))

    def fail(self, text, seen=None, expected=None):
        self.rec["seen"], self.rec["expected"] = short(seen), short(expected)
        raise StepFail(text)

    def expect(self, value, expect, what):
        ok, text = check_expect(value, self.interp(expect))
        self.rec["seen"], self.rec["expected"] = short(value), text
        if not ok:
            raise StepFail(f"{what}: {short(value)}, expected {text}")
        return value

    def band(self, value, warn, what):
        """The warn band of a step whose expect passed: a value outside it makes the step WARN (run_step keeps that
        status), with the value seen."""
        if warn is None:
            return
        warn = self.interp(warn)
        if check_expect(value, warn)[0]:
            return
        self.rec.update(status="WARN", seen=short(value),
                        expected=f"{self.rec.get('expected') or ''}; warn band {band_text(warn)}".lstrip("; "),
                        detail=f"{what} {short(value)} is outside the warning band {band_text(warn)}")

    def plain(self, text):
        """A say sentence with ${name} filled from the macro's with-values and plain variables; no live call, so
        anything else stays as written."""
        def one(m):
            v = self.scope.get(m.group(1).strip(), self.vars.get(m.group(1).strip()))
            return str(v) if isinstance(v, (str, int, float)) and "${" not in str(v) else m.group(0)
        return VAR.sub(one, str(text or ""))

    # -- conditions --

    def measure(self, cond):
        src = next(k for k in cond if k in SOURCES)
        a = cond[src]
        if src == "status":
            return dig(self.status(), str(a))
        if src == "get":
            return self.read(a["object"], a["property"], a.get("depth"))
        if src == "call":
            return self.do_call(a).get("return")
        if src == "count":
            return len(self.find_all(a))
        if src == "plot":
            (kind, pid), = a.items()
            return plotval(self.plot_read(kind, [self.interp(pid)])[int(self.interp(pid))])
        if src == "distance":
            return self.distance(a)
        if src == "kismet":
            text = str(self.interp(a["contains"])).casefold()
            return sum(text in line.casefold() for line in self.kismet_lines(a.get("since", "check")))
        if src == "log":
            if not a.get("errors_only", False):
                self.fresh_log()
            return len(self.log_entries(a.get("since", "check"), a.get("errors_only", False), self.interp(a["regex"])))
        if src == "elapsed":
            return self.elapsed(a)
        results = (self.holds(c)[0] for c in a)
        return all(results) if src == "all" else any(results)

    def elapsed(self, a):
        """Seconds from a['from'] to a['to'], across midnight (span)."""
        (t0, w0), (t1, w1) = self.moment(a["from"], "from"), self.moment(a["to"], "to")
        d = round(span(t0, t1), 3)
        self.rec["detail"] = f"from {w0} to {w1}: {d:g} s"
        return d

    def moment(self, end, which):
        """(seconds since midnight, what it is) of an end of elapsed: a value with at_local (a key step's save_as),
        'HH:MM:SS.mmm', or {log: regex, since}: the first DebugLogger entry since the mark that matches."""
        if isinstance(end, dict) and "log" in end:
            log = end["log"]
            rx, since = (log.get("regex"), log.get("since", "check")) if isinstance(log, dict) else \
                (log, end.get("since", "check"))
            rx = str(self.interp(rx))
            self.fresh_log()
            hit = next(iter(self.log_entries(since, False, rx, timed=True)), None)
            if hit is None:
                raise StepFail(f"elapsed {which}: no log line matches {rx} since {since}")
            return clock(hit[0]), f"the log line at {hit[0]} ({short(message(hit[2]), 80)})"
        v = self.interp(end)
        if isinstance(v, dict):
            v = v.get("at_local", v.get("at"))
        return clock(v), str(v)

    def holds(self, cond):
        """(ok, value, the expectation as text)."""
        v = self.measure(cond)
        if "expect" in cond:
            ok, text = check_expect(v, self.interp(cond["expect"]))
        else:
            ok, text = bool(v) and v not in ("None", "False"), "true"
        return ok, v, text

    def holds_safe(self, cond):
        try:
            return self.holds(cond)[0]
        except (StepFail, ToolError):
            return False

    # -- running --

    def progress_line(self, label, i, n, rec):
        line = (f"{time.strftime('%H:%M:%S')} {label} {i}/{n} {rec['kind']} {rec['name']} {rec['status']} "
                f"({rec['ms'] / 1000:.1f} s) {short(rec['detail'], 160)}").replace("\n", " | ")
        print(line, flush=True)
        if self.progress:
            self.progress.write(line + "\n")
            self.progress.flush()

    def run_list(self, steps, label, records, soft=False):
        """Runs steps (macros inlined); stops at the first failing non-optional one unless soft (cleanup: WARN)."""
        flat = flatten(steps, self.macros)
        self.trigger = None  # one an earlier list left for a wait_loaded that never ran
        try:
            for i, (step, scope) in enumerate(flat, 1):
                nxt = flat[i][0] if i < len(flat) else None
                waits = isinstance(nxt, dict) and "wait_loaded" in nxt
                # The mark taken before a step (game_cycle moves it into the new log) is for the wait_loaded right
                # after it alone: a step that fails, or is not followed by one, leaves it to no later step.
                self.trigger_in, self.trigger = self.trigger, self.flush_mark() if waits else None
                try:
                    ok = self.run_step(step, scope, i, len(flat), label, records, soft, waits)
                except SkipCheck:
                    if not soft:
                        raise
                    continue  # a prompt in cleanup or teardown under --unattended: that step is SKIP, the rest runs
                if not ok and not soft:
                    return False
            return True
        finally:
            # A game_cycle keeps the load window open for the wait_loaded after it (run_step). When the list stops
            # before that step runs (the game_cycle failed), the load it expected ends here, not in the next list.
            self.close_load_window()

    def run_step(self, step, scope, i, n, label, records, soft=False, waits=False):
        """One step; waits: the next step is a wait_loaded."""
        kind, a, common = split_step(step)
        self.scope = scope
        rec = self.rec = {"i": i, "kind": kind, "name": common.get("name") or "", "say": self.plain(common.get("say")),
                          "status": "ok", "t": now_iso(), "ms": 0, "args": self.soft(a), "seen": None,
                          "expected": None, "detail": ""}
        records.append(rec)
        self.marks["step"] = self.logs.offsets() if self.logs else (0, 0)
        t0 = time.time()
        try:
            value = getattr(self, "k_" + kind)(a)
            if common.get("save_as"):
                self.vars[common["save_as"]] = value
            self.scan()
        except GuardError as e:
            rec["status"], rec["detail"] = "FAIL", f"refused: {e}"
        except (StepFail, ToolError) as e:
            # A screenshot is evidence, not a check: a minimized window must not stop the steps after it.
            lenient = common.get("optional") or soft or kind == "screenshot"
            rec["status"], rec["detail"] = "WARN" if lenient else "FAIL", str(e)
        except (Aborted, SkipCheck, KeyboardInterrupt) as e:
            rec["status"], rec["detail"] = "SKIP" if isinstance(e, SkipCheck) else "ABORTED", str(e) or "Ctrl-C"
            raise
        except (SuiteError, RestorePending):
            raise
        except Exception as e:  # the runner's own bug: ERROR, never a crash of the whole run
            rec["status"], rec["detail"] = "ERROR", f"runner error: {type(e).__name__}: {e}"
        finally:
            rec["ms"] = int((time.time() - t0) * 1000)
            # A load step's expected load ends with the step, passed or not; a game_cycle's ends with the wait_loaded
            # right after it, or with the list when the list stops first (run_list).
            if not (kind == "game_cycle" and waits):
                self.close_load_window()
            self.progress_line(label, i, n, rec)
            self.scope = {}
        if rec["status"] == "WARN":
            self.warn(f"{label} step {i} {kind}: {short(rec['detail'], 120)}")
        return rec["status"] in ("ok", "WARN")

    def run_check(self, f, c):
        res = self.cur = {"id": c["id"], "title": c.get("title", ""), "say": self.plain(c.get("say")),
                          "row": c.get("row", ""), "status": "PASS", "reason": "", "warns": [], "duration": 0,
                          "steps": [], "cleanup": [], "shots": []}
        self.check_id, self.review, self.trigger = c["id"], False, None
        self.close_load_window()  # no check starts with a load still expected
        self.end_ticking_off(f"{f['id']}/{c['id']}")  # nor with a keep_ticking: off of the check before
        if c.get("skip"):
            res.update(status="SKIP", reason=str(c["skip"]))
            return res
        if "user" in (c.get("needs") or []) and self.unattended:
            res.update(status="SKIP", reason="needs a person")
            return res
        t0, label = time.time(), f"{f['id']}/{c['id']}"
        self.marks["check"] = self.flush_mark()
        try:
            if not self.run_list(c.get("steps"), label, res["steps"]):
                bad = next(r for r in res["steps"] if r["status"] in ("FAIL", "ERROR"))
                res.update(status=bad["status"], reason=f"step {bad['i']} {bad['kind']}: {bad['detail']}")
            elif self.review:
                res["status"] = "REVIEW"
        except SkipCheck as e:
            res.update(status="SKIP", reason=str(e))
        except (Aborted, KeyboardInterrupt) as e:
            res.update(status="ABORTED", reason=str(e) or "Ctrl-C", duration=round(time.time() - t0, 1))
            raise
        if c.get("cleanup"):
            self.run_list(c["cleanup"], label + ":cleanup", res["cleanup"], soft=True)
        res["duration"] = round(time.time() - t0, 1)
        return res

    def run_file(self, f, checks):
        self.file, doc = f, f["doc"]
        self.vars, self.macros, self.snapshots = dict(f["vars"]), f["macros"], {}
        fres = self.cur = {"id": f["id"], "title": doc["title"], "say": self.plain(doc.get("say")), "status": "PASS",
                           "skip": doc.get("skip"), "setup": [], "teardown": [], "checks": [], "warns": [], "shots": []}
        if doc.get("skip"):
            fres["status"] = "SKIP"
            fres["checks"] = [{"id": c["id"], "title": c.get("title", ""), "say": self.plain(c.get("say")),
                               "row": c.get("row", ""), "status": "SKIP", "reason": str(doc["skip"]), "warns": [],
                               "duration": 0, "steps": [], "shots": []} for c in checks]
            return fres
        self.marks = {"file": self.flush_mark()}
        self.check_id, restore, loads = "setup", [], self.loads
        self.end_ticking_off(f"{f['id']}/setup")  # a keep_ticking: off of the file before ends here

        def none_ran(status, reason):
            fres["checks"] = [{"id": c["id"], "title": c.get("title", ""), "say": self.plain(c.get("say")),
                               "row": c.get("row", ""), "status": status, "reason": reason, "warns": [], "duration": 0,
                               "steps": [], "shots": []} for c in checks]
        try:
            try:
                ready = self.run_list(doc.get("setup"), f"{f['id']}/setup", fres["setup"])
            except SkipCheck as e:  # a prompt in setup under --unattended
                ready = None
                none_ran("SKIP", f"setup: {e}")
            if ready is False:
                bad = next(r for r in fres["setup"] if r["status"] in ("FAIL", "ERROR"))
                none_ran("ERROR", f"setup step {bad['i']} {bad['kind']}: {bad['detail']}")
            elif ready:
                try:
                    loads = self.loads  # the plot table the values come from
                    self.read_restore(doc.get("restore") or {}, f["id"], restore)
                except (StepFail, ToolError) as e:
                    none_ran("ERROR", f"no check ran: the restore plot values could not be read ({e})")
                else:
                    for c in checks:
                        fres["checks"].append(self.run_check(f, c))
            self.cur, self.check_id = fres, "teardown"
            self.end_ticking_off(f"{f['id']}/teardown")
            self.run_list(doc.get("teardown"), f"{f['id']}/teardown", fres["teardown"], soft=True)
        except BaseException as e:
            if self.cur is not fres and self.cur not in fres["checks"]:
                if self.cur.get("status") == "PASS" and not isinstance(e, (Aborted, KeyboardInterrupt)):
                    self.cur.update(status="ERROR", reason=f"stopped: {type(e).__name__}: {e}")
                fres["checks"].append(self.cur)
            raise
        finally:
            self.cur = fres
            self.write_restore(restore, loads)
            try:
                self.copy_slices(f["id"])
            except OSError as e:
                self.warn(f"log slices of {f['id']} not copied: {e}")
            order = ["ABORTED", "ERROR", "FAIL", "REVIEW", "PASS", "SKIP"]
            fres["status"] = min((c["status"] for c in fres["checks"]), key=order.index, default="SKIP")
        return fres

    def read_restore(self, restore, fid, out):
        """Appends {file, kind, id, value} to out for each plot id in restore."""
        for kind, ids in restore.items():
            if ids:
                out += [{"file": fid, "kind": kind, "id": i, "value": v} for i, v in self.plot_read(kind, ids).items()]
        return out

    def write_restore(self, values, loads):
        """Writes the restore plot values back, unless a save load since they were read (loads: self.loads then)
        replaced the plot table, or the game is gone. Never raises: it runs in a finally."""
        for r in values:
            try:
                why = None
                if self.load_aborted:
                    why = "an unexpected load replaced the plot table"
                elif self.game_state == "closed" or not le1_running():
                    why = "the game is not running"
                elif self.loads != loads:
                    why = "a save loaded after setup (load, quickload or game_cycle), so the plot table is that save's"
                    self.note(f"plot values of {r['file']} not restored: {why}")
                if why:
                    r["restored"] = "skipped: " + why
                else:
                    self.call("game_plot", {"kind": r["kind"], "ids": [r["id"]], "value": str(r["value"])})
                    r["restored"] = "ok"
            except Exception as e:
                r["restored"] = f"failed: {type(e).__name__}: {e}"
            self.saves.setdefault("plot_restore", []).append(r)

    def copy_slices(self, fid):
        if not (self.logs and self.run_dir and "file" in self.marks):
            return
        os.makedirs(os.path.join(self.run_dir, "logs"), exist_ok=True)
        for which, name in ((0, "DebugLogger"), (1, "KismetLogger")):
            lines = self.logs.lines(which, self.marks["file"][which])[0]
            with open(os.path.join(self.run_dir, "logs", f"{fid}.{name}.log"), "w", encoding="utf-8") as out:
                out.write("\n".join(lines) + ("\n" if lines else ""))

    def backup_now(self, career):
        """backup_saves at the start of a run with a file that may save, or for a backup_saves step with no backup
        held; PENDING marks it until it is restored. Every run shares Save\\ME1, so there is one PENDING per save
        folder (pending_file), and no new backup is taken while it exists. One of the same career is reused: it still
        holds the saves from before any run touched them, and a new backup would copy the saves the earlier run
        changed. One of another career, or one that names no folder, stops the run."""
        if not career:
            raise SuiteError("a file with saves: true needs career:")
        self.saves_root = save_folder()
        self.pending = pending = pending_file(self.saves_root)
        dest = read_pending(pending)
        old = glob.glob(os.path.join(os.path.dirname(self.suite_root), "*", "save-backup", "PENDING"))
        if dest is None and old:
            raise RestorePending(f"an older scenario.py left {to_win(old[0])}: restore that backup first, game "
                                 f"closed: {restore_command(old[0])}")
        if dest is not None:
            try:
                with open(os.path.join(dest, "manifest.json"), encoding="utf-8") as f:
                    man = json.load(f)
            except (OSError, ValueError) as e:
                raise RestorePending(f"{to_win(pending)} names {to_win(dest)}, which has no readable manifest.json "
                                     f"({e}): restore the right backup by name, game closed, then delete that file")
            if str(man.get("career", "")).lower() != str(career).lower():
                raise RestorePending(f"the pending backup is of career {man.get('career')}, not {career}: restore it "
                                     f"first, game closed: {restore_command(pending)}")
            self.hold_backup(dest, len(man["files"]), True)
            print(f"saves: reusing the pending backup {to_win(dest)} (taken before the first run)", flush=True)
            return
        dest = os.path.join(self.suite_root, "save-backup", self.stamp)
        n = 1
        while os.path.exists(dest):  # a backup_saves step after restore_saves: a folder of its own
            n += 1
            dest = os.path.join(self.suite_root, "save-backup", f"{self.stamp}-{n}")
        assert_writable(dest, self.install)
        assert_writable(self.saves_root, self.install)
        assert_writable(pending, self.install)
        man = backup_saves(self.saves_root, career, dest)
        write_pending(pending, dest)
        self.hold_backup(dest, len(man["files"]), False)
        print(f"saves backed up to {to_win(dest)} ({len(man['files'])} files)", flush=True)

    def hold_backup(self, dest, files, reused):
        """The way into the held state: the run's restore now owes dest. A restored backup's record moves to
        saves.earlier."""
        if self.backup_state is not None:
            self.saves.setdefault("earlier", []).append({k: self.saves.get(k) for k in ("backup", "files", "reused",
                                                                                         "restored")})
        self.saves.pop("reused", None)
        self.saves.update(backup=to_win(dest), files=files, restored=None, **({"reused": True} if reused else {}))
        self.backup, self.backup_state = dest, "held"

    def restore_now(self):
        """restore_saves of this run's backup (game closed), with Ctrl-C, SIGTERM and SIGHUP held until it ends. Every
        file checked out: restored, and the PENDING that names it goes. Else failed: PENDING stays."""
        held = HoldSignals()
        try:
            with held:
                try:
                    result = restore_saves(self.backup)
                except GuardError:  # the game runs: nothing was touched
                    raise
                except BaseException:
                    self.backup_state = "failed"
                    raise
                self.backup_state = "restored" if result["ok"] else "failed"
                self.saves.update(restored=result)
                for w in result["warns"]:
                    self.warn(w)
                if result["ok"]:
                    for w in drop_pending(self.backup, self.pending):
                        self.warn(w)
        finally:
            held.release()
        return result

    # -- step kinds --

    def k_use(self, a):  # flatten() inlines macros; a use reaching here has no macro
        raise StepFail(f"unknown macro {a.get('macro')}")

    def k_console(self, a):
        cmd = str(self.interp(a["command"]))
        console_guard(cmd)
        lines = self.call("live_console", {"command": cmd, "timeoutSeconds": a.get("timeout", 10)}).get("lines") or []
        for rx in a.get("expect_lines") or []:
            if not any(re.search(rx, line, re.I) for line in lines):
                self.fail(f"no line matches {rx}", lines[-5:], rx)
        for rx in a.get("forbid_lines") or []:
            bad = [line for line in lines if re.search(rx, line, re.I)]
            if bad:
                self.fail(f"a line matches {rx}: {bad[0]}", bad[:5], f"no {rx}")
        self.rec["detail"] = " | ".join(lines[-3:])
        return lines

    def trigger_load(self, cmd, window):
        """flush_mark, then the load command through the bridge console; a reply lost to the load is fine. window: a
        save loads, so it is expected until the step ends, and it brings its own plot table."""
        mark = self.flush_mark()
        if window:
            self.load_window, self.loads = True, self.loads + 1
        try:
            self.call("live_console", {"command": cmd, "timeoutSeconds": 10})
        except ToolError as e:
            if not LOADING.search(str(e)):
                raise
            self.rec["detail"] = "the console's answer was lost to the load"
        return mark

    def career(self):
        career = self.file["doc"].get("career")
        if not career:
            raise GuardError("the file has no career")
        return career

    def k_load(self, a):
        if "slot" in a:
            cmd = f"BioLoadGame {int(self.interp(a['slot']))}"
        else:
            name, career = str(self.interp(a["save"])), self.career()
            if not name.casefold().startswith(career.casefold() + "_"):
                raise GuardError(f"save {name} is not in career {career}")
            cmd = f"nextframedefer loadgame {name} DevId=-1"
        mark = self.trigger_load(cmd, True)
        return self.wait_loaded({"map": a["map"], "timeout": a.get("timeout", 240)}, mark)

    def career_guard(self):
        """CurrentGame's m_sCharacterID must be the file's career, and this run must hold a backup."""
        career = self.career()
        if self.backup_state != "held":
            raise GuardError({None: "no save backup in this run",
                              "restored": "the save backup was restored, so a save now would stay: take a new one "
                                          "with a backup_saves step first",
                              "failed": "the save restore failed, so the saves are half back: "
                                        + restore_command(backup=self.backup)}[self.backup_state])
        game = self.get(self.builtin("world"), "CurrentGame")
        cid = self.get(game, "m_sCharacterID") if game else None
        if str(cid or "").casefold() != career.casefold():
            raise GuardError(f"career is '{cid or ''}', not {career}")
        return game

    def k_quickload(self, a):
        self.career_guard()
        mark = self.trigger_load("QuickLoad", True)
        return self.wait_loaded({"map": a["map"], "timeout": a.get("timeout", 240)}, mark)

    def k_at(self, a):
        where, start = self.interp(a["map"]), self.interp(a["start"])
        console_guard(f"at {where} {start}")
        mark = self.trigger_load(f"at {where} {start}", False)
        return self.wait_loaded({"map": where, "allow_party": a.get("allow_party", False),
                                 "timeout": a.get("timeout", 240)}, mark)

    def k_wait_loaded(self, a):
        return self.wait_loaded(a, self.trigger_in or self.marks["step"])

    def wait_load_start(self, mark, want, until):
        while True:
            for line in self.logs.lines(0, mark[0])[0]:
                m = LOAD_FAIL.search(line)
                if m:
                    self.fail(f"the game says: {m.group(1)}", m.group(1), "a load")
                m = SYNC_LOAD.search(line)
                if m and (m.group(1).casefold() == str(want).casefold() if want else
                          m.group(1).upper().startswith("BIOA_") and not re.search(r"_LOC(_\w*)?$", m.group(1), re.I)):
                    return m.group(1)
            if time.time() >= until:
                return None
            self.sleep(0.5)

    def wait_loaded(self, a, mark):
        """The load started (its log line), then live_status is ok on two polls, settle, and once more."""
        want, expect = self.interp(a.get("map")), a.get("expect_load", True)
        allow, settle = a.get("allow_party", False), float(a.get("settle", 3))
        timeout = float(a.get("timeout", 240))
        deadline = time.time() + timeout
        if expect is not False:
            until = deadline if expect is True else min(deadline, time.time() + float(a.get("load_grace", 10)))
            started = self.wait_load_start(mark, want, until)
            if started is None and expect is True:
                self.fail(f"no 'Loading package synchronously: {want or 'BIOA_*'}' line after the trigger", None,
                          want or "a map load")
            want = want or started  # the map whose load started: the old map does not count as loaded
        streak, settled, last, why, revived, unknown = 0, False, None, [], False, False
        while True:
            if expect is not False and not want:  # a travel that starts after load_grace
                want = self.wait_load_start(mark, None, 0)
                if want:
                    streak, settled = 0, False
            try:
                st = self.call("live_status", {"timeoutSeconds": 2})
                last, why = st, load_problems(st, want, allow, not self.ticking_off)
                if st.get("loadingMovie") is None:
                    unknown = True
                    self.note("loading movie unknown (no SFXLoadMovieManager): 5 s added to the settle of such waits")
                if st.get("keepTicking") is False and not revived and not self.ticking_off:
                    self.keep_ticking_on(10)
                    revived = True
                    self.note("keep_ticking was off during a wait; turned on again")
            except ToolError as e:
                if "unknown op" in str(e):
                    raise SuiteError(BRIDGE3)
                st, why = None, [f"loading ({short(str(e), 80)})"]
            if not why:
                streak += 1
                if settled or streak >= 2 and allow and st.get("partySelectOpen"):
                    break
                if streak >= 2:
                    self.sleep(settle + (5 if unknown else 0))
                    settled = True
                    continue
            else:
                streak, settled = 0, False
            if time.time() >= deadline:
                self.fail(f"not loaded after {timeout:g} s: {'; '.join(why)}",
                          {k: last.get(k) for k in ("map", "begunPlay", "pawn", "streaming", "loadingMovie",
                                                    "partySelectOpen", "bPlayersOnly")} if last else None, "loaded")
            self.sleep(1)
        self.marks["load"] = mark  # the load window closes with the step (run_step)
        self.cache.clear()
        self.st, self.st_t = st, time.time()
        self.rec["detail"] = f"{st.get('map')} loaded"
        return st

    def plot_read(self, kind, ids):
        r = self.call("game_plot", {"kind": kind, "ids": [int(i) for i in ids]})
        vals = {int(v["id"]): v["value"] for v in r.get("values") or []}
        missing = [i for i in ids if int(i) not in vals]
        if missing:
            raise StepFail(f"game_plot did not read {kind} {missing}: {r.get('note') or ''}")
        return vals

    def k_plot(self, a):
        for kind, items in a.items():
            for pid, value in (items or {}).items():
                value = self.interp(value)
                text = ("True" if value else "False") if isinstance(value, bool) else str(value)
                self.call("game_plot", {"kind": kind, "ids": [int(pid)], "value": text})
                back = self.plot_read(kind, [pid])[int(pid)]
                if not equal(back, value):
                    self.fail(f"{kind} {pid} reads {back} after the set (post-load Kismet?)", back, value)
        self.rec["detail"] = short(a)

    def k_assert_plot(self, a):
        seen = {}
        for kind, items in a.items():
            vals = self.plot_read(kind, list(items))
            for pid, want in items.items():
                seen[f"{kind} {pid}"] = vals[int(pid)]
                ok, text = check_expect(vals[int(pid)], self.interp(want))
                if not ok:
                    self.fail(f"{kind} {pid} is {vals[int(pid)]}, expected {text}", seen, a)
        self.rec["seen"] = short(seen)
        return seen

    def k_assert(self, a):
        ok, v, text = self.holds(a)
        self.rec["seen"], self.rec["expected"] = short(v), text
        if not ok:
            raise StepFail(f"{short(v)}, expected {text}")
        self.band(v, a.get("warn"), "the value")
        return v

    def k_wait_until(self, a):
        cond = {k: v for k, v in a.items() if k not in ("timeout", "stable", "poll", "warn")}
        timeout, stable, poll = float(a.get("timeout", 30)), float(a.get("stable", 0)), float(a.get("poll", 1))
        deadline, since, v, text = time.time() + timeout, None, None, ""
        while True:
            try:
                ok, v, text = self.holds(cond)
            except (StepFail, ToolError) as e:
                ok, v = False, f"error: {e}"
            now = time.time()
            since = (since or now) if ok else None
            if ok and now - since >= stable:
                self.rec["seen"], self.rec["expected"] = short(v), text
                self.band(v, a.get("warn"), "the final value")
                return v
            if now >= deadline:
                self.fail(f"not true within {timeout:g} s (last {short(v, 100)}, expected {text})", v, text)
            self.sleep(poll)

    def k_sleep(self, a):
        self.sleep(float(self.interp(a["seconds"])))

    def k_mark(self, a):
        self.marks["mark:" + str(a["name"])] = self.flush_mark()

    def k_key(self, a):
        """Presses a key in the game window (e2e_win.post_key: no mouse, no focus change), times times, gap_ms
        apart. Returns the last press, whose at_local an elapsed can start from."""
        key = str(self.interp(a["key"])).strip().lower()
        if key in REFUSED_KEYS:
            raise GuardError(f"key {key} refused: it is {REFUSED_KEYS[key]}")
        if key not in KEY_NAMES:
            raise StepFail(f"unknown key {key}")
        hold, times, gap = int(a.get("hold_ms", 60)), int(a.get("times", 1)), float(a.get("gap_ms", 400)) / 1000
        pressed, sent = [], None
        for n in range(times):
            if n:  # gap_ms from the start of one press to the next: each send takes about 0.4 s itself
                self.sleep(max(0.0, gap - (time.monotonic() - sent)))
            sent = time.monotonic()
            try:
                pressed.append(self.post_key(key, hold))
            except ValueError as e:  # e2e_win refuses the name
                raise GuardError(f"key {key} refused: {e}")
            except Exception as e:  # e2e_win.EnvError (no game, no window), or no e2e_win
                raise StepFail(f"the key {key} did not reach the game ({type(e).__name__}: {e})")
        last = pressed[-1] if isinstance(pressed[-1], dict) else {"key": key}
        self.rec["detail"] = f"{key} pressed {times}x at " + ", ".join(str((p or {}).get("at_local")) for p in pressed)
        return last

    def k_live_get(self, a):
        v = self.read(a["object"], a["property"], a.get("depth"))
        if "expect" in a:
            self.expect(v, a["expect"], a["property"])
        else:
            self.rec["seen"] = short(v)
        self.band(v, a.get("warn"), a["property"])
        return v

    def k_live_set(self, a):
        hops = [p.strip() for p in str(self.interp(a["property"])).split(">")]
        obj, value = self.hop(self.obj(a["object"]), hops[:-1]), self.interp(a["value"])
        back = self.call("live_set", {"objectPath": obj, "property": hops[-1], "value": value}).get("value")
        if not equal(back, value):
            self.fail(f"{hops[-1]} reads {short(back)} after the set", back, value)
        self.rec["detail"] = f"{obj}.{hops[-1]} = {short(back)}"

    def do_call(self, a):
        fn = str(self.interp(a["function"]))
        function_guard(fn)
        return self.call("live_call", {"objectPath": self.obj(a["object"]), "function": fn,
                                       "args": self.interp(a.get("args") or []), "timeoutSeconds": a.get("timeout", 5)})

    def k_live_call(self, a):
        r = self.do_call(a)
        if "expect" in a:
            self.expect(r.get("return"), a["expect"], f"{a['function']} returned")
        self.rec["detail"] = short(r)
        return r

    def k_count(self, a):
        paths = self.find_all(a["find"])
        want = self.interp(a["expect"]) if "expect" in a else None
        if isinstance(want, list):
            # A list (an earlier count's save_as) means the same objects, in any order: the step names what came and
            # what went, which a number alone cannot.
            new, gone = sorted(set(paths) - set(map(str, want))), sorted(set(map(str, want)) - set(paths))
            self.rec["seen"], self.rec["expected"] = short(paths), f"the same {len(want)} objects"
            if new or gone:
                raise StepFail(f"matching live objects: {len(paths)}, expected the same {len(want)} as before; "
                               f"new: {short(new)}; gone: {short(gone)}")
        elif "expect" in a:
            self.expect(len(paths), want, "matching live objects")
        self.rec["detail"] = short(paths)
        return paths

    def distance(self, a):
        p, q = self.loc(a["a"]), self.loc(a["b"])
        d = [p[i] - q[i] for i in range(3)]
        axis = a.get("axis", "xyz")
        return abs(d[2]) if axis == "z" else math.hypot(d[0], d[1]) if axis == "xy" else math.sqrt(sum(x * x for x in d))

    def k_distance(self, a):
        v = round(self.distance(a), 1)
        return self.expect(v, a["expect"], "distance") if "expect" in a else v

    def k_teleport(self, a):
        who = self.obj(a.get("object", "player"))
        if "ahead" in a:
            x, y, z = vec(self.get(who, "Location"))
            yaw = float((self.get(who, "Rotation") or {}).get("Yaw", 0)) * 2 * math.pi / 65536
            d = float(self.interp(a["ahead"]))
            tries = [(x + math.cos(yaw) * d * k, y + math.sin(yaw) * d * k, z) for k in (1, 0.75, 0.5)]
        else:
            base = vec(self.interp(a["to"])) if "to" in a else \
                tuple(p + o for p, o in zip(self.loc(a["near"]), vec(self.interp(a.get("offset", [0, 0, 0])))))
            tries = [(base[0], base[1], base[2] + 50 * k) for k in range(3)]
        for x, y, z in tries:
            r = self.call("live_call", {"objectPath": who, "function": "SetLocation",
                                        "args": [{"X": x, "Y": y, "Z": z}]})
            if r.get("return") is True:
                self.rec["detail"] = f"{who} at {x:.0f} {y:.0f} {z:.0f}"
                return [x, y, z]
        self.fail("SetLocation returned false at every try", tries, True)

    def k_raise_event(self, a):
        if a.get("object"):
            events = [self.obj(a["object"])]
        else:
            name = str(self.interp(a["name"]))
            found = self.live_objects(a.get("class", "SeqEvent_RemoteEvent"), None,
                                      self.interp(a.get("path_contains", "${map}.TheWorld")))
            events = []
            for o in found:
                try:
                    if equal(self.get(o["path"], "EventName"), name):
                        events.append(o["path"])
                except ToolError as e:
                    # Gone since live_find, or an object without EventName: no match. Anything else (a timeout, a dead
                    # pipe) fails the step, as in find_all, so "no event matches" is never a guess.
                    if "no object at " in str(e) or "no property '" in str(e):
                        continue
                    raise
        if a.get("pick", "one") == "one" and len(events) != 1:
            self.fail(f"{len(events)} events match (pick: one needs exactly 1)", events[:5], 1)
        if not events:
            self.fail("no event matches (pick: all needs at least 1)", [], {"min": 1})
        orig, inst = self.interp(a.get("originator", "${world}")), self.interp(a.get("instigator", "${player}"))
        for e in events:
            r = self.call("live_call", {"objectPath": e, "function": "CheckActivate", "args": [orig, inst, False]})
            if r.get("return") is not True:
                self.fail(f"CheckActivate returned {r.get('return')} on {e}", r.get("return"), True)
        self.rec["detail"] = ", ".join(events)
        return events

    def wait_status(self, test, timeout, failure):
        """The first live_status reply (polled every 0.5 s) that passes test; else FAIL with failure."""
        deadline = time.time() + timeout
        while True:
            try:
                st = self.status()
                if test(st):
                    return st
            except ToolError:
                st = None
            if time.time() >= deadline:
                self.fail(f"{failure} (after {timeout:g} s)", st and {k: st.get(k) for k in (
                    "partySelectOpen", "partySelect", "bPlayersOnly")}, failure)
            self.sleep(0.5)

    def k_squad_pick(self, a):
        """Opens the squad screen if needed, waits for its init, checks the picks as the movie would, sets them and
        calls FinalizeParty, as a click on Accept does."""
        st, timeout = self.status(), float(a.get("timeout", 30))
        if st.get("partySelectOpen") is not True:
            if a.get("open", "console") == "console":
                self.call("live_console", {"command": "ce Hench_PickSquad", "timeoutSeconds": 10})
            elif a.get("open") == "event":
                self.k_raise_event(a["event"])
            else:
                self.fail("the squad screen is not open (open: none)", False, True)
        st = self.wait_status(lambda s: s.get("partySelectOpen") is True, min(20, timeout), "the squad screen did not open")
        # init: membersAvailable > 0 on two polls 0.5 s apart; no such variable for 2 s: 'init unverified'
        opened, seen, init = time.time(), [], "verified"
        while True:
            ps = st.get("partySelect") or {}
            seen.append(ps.get("membersAvailable"))
            if len(seen) > 1 and all(isinstance(x, int) and x > 0 for x in seen[-2:]):
                break
            if ps.get("varPath") is None and time.time() - opened >= 2:
                init = "unverified"
                self.note("squad screen init unverified (no nMembersAvailable in the movie): waited 2 s")
                break
            if time.time() - opened > 15:
                self.fail("the squad screen did not initialise (membersAvailable stayed 0)", seen[-3:], "> 0")
            self.sleep(0.5)
            st = self.wait_status(lambda s: s.get("partySelectOpen") is True, 5, "the squad screen closed by itself")
        handler = ps.get("handler")
        if handler and "PartySelection" not in str(ps.get("handlerClass") or "PartySelection"):
            self.fail(f"the panel's handler is a {ps.get('handlerClass')}", ps.get("handlerClass"),
                      "a BioSFHandler_PartySelection")
        if not handler:
            for o in self.call("live_find", {"className": "BioSFHandler_PartySelection", "limit": 50}).get("objects") or []:
                panel = self.get(o["path"], "oPanel")
                if panel not in (None, "None") and (not ps.get("panel") or equal(panel, ps["panel"])):
                    handler = o["path"]
        if not handler:
            self.fail("no BioSFHandler_PartySelection for the open panel", ps, "a handler")
        cards = self.get(handler, "lstMemberInfo", 2) or []
        forced = self.get(handler, "nmForcedHenchman")
        forced = None if forced in (None, "", "None") else forced
        picks = []
        for m in self.interp(a["members"]):
            i = m if isinstance(m, int) else next((k for k, c in enumerate(cards) if equal(c.get("Tag"), m)), None)
            if i is None or not 0 <= i < len(cards):
                self.fail(f"no card {m} on the squad screen", [c.get("Tag") for c in cards], m)
            picks.append(i)
        gvt = self.builtin("gvt")

        def flag(label):
            return self.call("live_call", {"objectPath": gvt, "function": "GetBoolByName", "args": [label]}).get("return")
        available = [k for k, c in enumerate(cards) if equal(c.get("Tag"), forced) or flag(c.get("AvailableLabel")) is True]
        if len(picks) != min(2, len(available)) or len(set(picks)) != len(picks):
            self.fail(f"pick {min(2, len(available))} different members", picks, available)
        if any(i not in available for i in picks):
            self.fail("a pick is not available", picks, available)
        if forced and not any(equal(cards[i].get("Tag"), forced) for i in picks):
            self.fail(f"the forced member {forced} is not picked", [cards[i].get("Tag") for i in picks], forced)
        mark = self.flush_mark()
        self.call("live_set", {"objectPath": handler, "property": "m_nPartyMember1", "value": picks[0]})
        self.call("live_set", {"objectPath": handler, "property": "m_nPartyMember2",
                               "value": picks[1] if len(picks) > 1 else -1})
        self.call("live_call", {"objectPath": handler, "function": "FinalizeParty", "args": [True, 0, False]})
        self.wait_status(lambda s: s.get("partySelectOpen") is False, 10, "panel still open")
        for i in picks:
            if flag(cards[i].get("InPartyLabel")) is not True:
                self.fail(f"{cards[i].get('InPartyLabel')} is not true after the pick", False, True)
        if a.get("expect_spawn", True):
            self.wait_loaded({"expect_load": "auto", "map": self.st.get("map"), "settle": 3}, mark)
        self.rec["detail"] = f"picked {[cards[i].get('Tag') for i in picks]} on {handler} (init {init})"
        return {"handler": handler, "indexes": picks, "forced": forced, "init": init}

    def k_snapshot(self, a):
        values = {p: self.read(a["object"], p) for p in a["props"]}
        self.snapshots[a["name"]] = {"object": a["object"], "values": values}
        self.rec["seen"] = short(values)
        return values

    def k_compare(self, a):
        tol, ignore = float(a.get("tol", 1e-4)), a.get("ignore") or []
        if "snapshot" in a:
            snap = self.snapshots.get(a["snapshot"]) or self.fail(f"no snapshot {a['snapshot']} in this file")
            pairs = [(p, v, self.read(snap["object"], p)) for p, v in snap["values"].items() if p not in ignore]
        else:
            x, y = a["objects"]
            pairs = [(p, self.read(x, p), self.read(y, p)) for p in a["props"] if p not in ignore]
        diffs = [f"{p}: {short(u, 60)} vs {short(v, 60)}" for p, u, v in pairs if not equal(u, v, tol)]
        if diffs:
            self.fail("; ".join(diffs), [d for d in diffs], "equal")
        self.rec["detail"] = f"{len(pairs)} equal"

    def k_quicksave(self, a):
        """QuickSave in the career; done when the file is rewritten and stable, or the game says the save finished."""
        game, career = self.career_guard(), self.career()
        name = f"{career}_QuickSave"
        path = os.path.join(self.saves_root, career, name + ".pcsav")
        before, mark = file_stat(path), self.flush_mark()
        self.expect_save = name
        try:
            self.call("live_console", {"command": "QuickSave", "timeoutSeconds": 10})
            deadline, saw, held, held_t = time.time() + float(a.get("timeout", 60)), False, None, 0
            saving = False  # m_bSavingGame seen true since the command: the flags then belong to this save
            while True:
                for line in self.logs.lines(0, mark[0])[0]:
                    m = CANT_SAVE.search(line)
                    if m:
                        self.fail(f"the game says: {m.group(1)}", m.group(1), "a save")
                    m = SAVED.search(line)
                    saw = saw or bool(m and m.group(1).casefold() == name.casefold())
                now, stat = time.time(), file_stat(path)
                if stat and stat != before:
                    if stat == held and now - held_t >= 1:
                        break
                    if stat != held:
                        held, held_t = stat, now
                try:
                    busy = self.get(game, "m_bSavingGame")
                    saving = saving or busy is True
                    if saw and saving and busy is False and self.get(game, "m_bLastSaveSuccess") is True:
                        break
                except ToolError:
                    pass
                if now >= deadline:
                    self.fail("no save happened (a MessageBox open makes QuickSave return silently)" if not saw
                              and not held else "the save did not finish", {"line": saw, "file": held}, name)
                self.sleep(0.5)
            self.sleep(3)  # the profile write follows the save
            self.status()
            if not le1_running():
                raise Aborted("the game closed after the save")
        finally:
            self.expect_save = None
        self.rec["detail"] = f"{name} saved"

    def k_screenshot(self, a):
        """The game window by its class (e2e_win.window_shot), else the game_screenshot tool."""
        self.shot_n += 1
        name = re.sub(r"[^\w.-]+", "_", f"{self.shot_n:02d}-{self.file['id']}-{self.check_id}-{self.interp(a['name'])}")
        os.makedirs(os.path.join(self.run_dir, "shots"), exist_ok=True)
        win, width = f"{self.run_win}\\shots\\{name}.png", int(a.get("max_width", 1280))
        assert_writable(win, self.install)
        how, path = "window capture", os.path.join(self.run_dir, "shots", f"{name}.png")
        try:
            self.window_shot(path, width)
            if not os.path.isfile(path):
                raise StepFail("it wrote no file")
        except Exception as e:  # e2e_win.EnvError (minimized, no window), or no e2e_win
            how = f"game_screenshot, the window capture failed ({type(e).__name__}: {short(str(e), 100)})"
            self.call("game_screenshot", {"path": win, "maxWidth": width})
        self.cur["shots"].append(f"shots/{name}.png")
        self.review = self.review or bool(a.get("review"))
        self.rec["detail"] = f"shots/{name}.png by {how}"

    def k_assert_log(self, a):
        if "order" in a or "only" in a:
            return self.log_order(a)
        errors = a.get("errors", True)
        if not errors:
            self.fresh_log()
        found = self.log_entries(a.get("since", "check"), errors, self.interp(a.get("regex")), a.get("ignore"))
        self.rec["detail"] = "\n".join(f"[{lv}] {t.splitlines()[0]}" for lv, t in found[:12])
        self.expect(len(found), a.get("expect", {"max": 0}), "log entries")
        self.band(len(found), a.get("warn"), "log entries:")
        return sorted({normalise(t) for _, t in found})

    def log_order(self, a):
        """assert_log order: each regex matches an entry after the previous one's match, all since the mark. only: no
        other entry of that family (matching only) since the mark. Every entry counts, not only problems, unless
        errors: true. Returns the matched lines."""
        errors = a.get("errors", False)
        if not errors:
            self.fresh_log()
        pool = self.log_entries(a.get("since", "check"), errors, None, a.get("ignore"))
        order, only = [str(self.interp(rx)) for rx in a.get("order") or []], a.get("only")
        only = str(self.interp(only)) if only is not None else None
        family = [message(t) for _, t in pool if only and log_match(only, t)]
        hits, pos = [], 0
        for n, rx in enumerate(order, 1):
            at = next((i for i in range(pos, len(pool)) if log_match(rx, pool[i][1])), None)
            if at is None:
                where = "since the mark" if n == 1 else f"after the line that matched {n - 1}"
                self.fail(f"no log line matches order {n} ({rx}) {where}",
                          family[:8] if only else [message(pool[i][1]) for i in hits], order)
            hits.append(at)
            pos = at + 1
        lines = [message(pool[i][1]) for i in hits]
        if only:
            extra = [message(t) for i, (_, t) in enumerate(pool) if i not in hits and log_match(only, t)]
            if extra:
                self.fail(f"{len(extra)} more line(s) of the family {only}: {short(extra[0], 120)}", family[:8],
                          f"only the {len(order)} ordered line(s)")
        self.rec["seen"], self.rec["expected"] = short(lines), f"{len(order)} in order" + (f", only {only}" if only else "")
        self.rec["detail"] = "\n".join(lines[:12])
        return lines

    def k_compare_log(self, a):
        base = set(self.lookup(a["with"]) or [])
        now = {normalise(t) for _, t in self.log_entries(a.get("since", "load"), True, None, a.get("ignore"))}
        extra, missing = sorted(now - base), sorted(base - now)
        self.rec["detail"] = f"{len(now)} now, {len(base)} before"
        if extra or a.get("mode") == "same" and missing:
            self.fail(f"{len(extra)} new, {len(missing)} gone: {short(extra or missing, 200)}", extra, missing)

    def k_assert_kismet(self, a):
        lines = self.kismet_lines(a.get("since", "check"))
        if "order" in a:
            pos = 0
            for text in a["order"]:
                t = str(self.interp(text)).casefold()
                at = next((i for i in range(pos, len(lines)) if t in lines[i].casefold()), None)
                if at is None:
                    self.fail(f"'{text}' not found after the previous one", None, a["order"])
                pos = at + 1
            return len(lines)
        t = str(self.interp(a["contains"])).casefold()
        return self.expect(sum(t in line.casefold() for line in lines), a.get("expect", {"min": 1}),
                           f"Kismet lines with '{a['contains']}'")

    def k_prompt(self, a):
        until = a.get("until")
        if until is not None and self.holds_safe(until):
            self.rec["detail"] = "already true: no box"
            return
        if self.unattended:
            raise SkipCheck("needs a person")
        text = str(self.interp(a["text"]))
        env = dict(os.environ, SCN_TEXT=text)
        env["WSLENV"] = (env.get("WSLENV", "") + ":SCN_TEXT").strip(":")
        box = subprocess.Popen(["powershell.exe", "-NoProfile", "-Command", "Add-Type -AssemblyName PresentationFramework; "
                                "[void][System.Windows.MessageBox]::Show($env:SCN_TEXT,'scenario.py')"],
                               env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        timeout = float(a.get("timeout", 300))
        deadline = time.time() + timeout
        try:
            while time.time() < deadline:
                if until is not None and self.holds_safe(until) or until is None and box.poll() is not None:
                    return
                self.sleep(1)
            self.fail(f"not done within {timeout:g} s: {text}", None, "done")
        finally:
            if box.poll() is None:
                box.kill()

    def k_watch(self, a):
        r = self.call("live_watch", {"functions": self.interp(a["functions"]), "seconds": a.get("seconds", 10),
                                     "objectContains": self.interp(a.get("object_contains"))})
        events = r.get("events") or []
        self.expect(len(events), a.get("expect", {"min": 1}), "watched calls")
        return events

    def keep_ticking_on(self, within=120):
        end = time.time() + within
        while True:
            try:
                return self.call("live_keep_ticking", {"on": True, "timeoutSeconds": 5})
            except ToolError as e:
                if "unknown op" in str(e):
                    raise SuiteError(BRIDGE3)
                if time.time() > end:
                    raise
                time.sleep(2)

    def k_keep_ticking(self, a):
        on = a["on"] if isinstance(a["on"], bool) else str(a["on"]).lower() == "on"
        r = self.keep_ticking_on(30) if on else self.call("live_keep_ticking", {"on": False})
        # until keep_ticking: on, a game_cycle or the end of its check, wait_loaded leaves it off
        self.ticking_off = not on
        return r

    def end_ticking_off(self, what):
        """A keep_ticking: off lasts for its own check (or setup, or teardown): what comes next (what: its label) starts
        with keep_ticking on again, also when a step failed before the check's own keep_ticking: on. Otherwise every
        later wait_loaded would leave it off, and LE1 in the background holds bPlayersOnly."""
        if not self.ticking_off:
            return
        self.ticking_off = False
        if self.game_state != "up":  # a game that closed boots with it off, and game_cycle turns it on
            return
        try:
            self.keep_ticking_on(30)
        except ToolError as e:
            self.warn(f"keep_ticking not turned back on for {what} ({short(str(e), 120)}): a wait_loaded turns it on "
                      "when it sees it off")

    def k_game_cycle(self, a):
        """Closes and boots the game through M3 with no mod, then runs commands at the main menu."""
        career = self.file["doc"].get("career")
        cmds = [str(c) for c in self.interp(a.get("commands") or [])]
        for c in cmds:
            console_guard(c, career)
        # A save load is expected until the wait_loaded after this step ends; whatever loads brings a new plot table.
        self.load_window, self.game_state, self.loads, ready = True, "down", self.loads + 1, False
        try:
            timeout = int(a.get("timeout", 300))
            r = self.call("game_cycle", {"commands": cmds, "waitForMap": self.interp(a.get("wait_for_map")),
                                         "settleSeconds": a.get("settle", 8), "screenshot": False,
                                         "timeoutSeconds": timeout})
            self.rec["detail"] = " | ".join((r.get("steps") or [])[-3:])
            if not r.get("ready"):
                self.fail("the game did not come back: " + "; ".join((r.get("steps") or [])[-2:]), r.get("map"), "ready")
            ready = True
            self.scan_at, self.trigger = [0, 0], (0, 0)
            self.marks = {k: (0, 0) for k in self.marks}
            self.keep_ticking_on(120)
        finally:
            # Any attempt may have restarted the game, so what the runner knew of the old session goes on every exit
            # (Logs itself finds a log the new session wrote, even after a failed cycle).
            self.st, self.cache, self.ticking_off = None, {}, False
            self.game_state = "up" if ready or le1_running() else "closed"

    def k_close_game(self, a):
        """The only place 'exit' is sent: keep_ticking off, console exit, wait until LE1 is gone."""
        if not self.file["doc"].get("cold_start"):
            raise GuardError("close_game runs only in a cold_start file")
        self.game_state, closed = "down", False
        try:
            for tool, args in (("live_keep_ticking", {"on": False}),
                               ("live_console", {"command": "exit", "timeoutSeconds": 5})):
                try:
                    self.call(tool, args)
                except ToolError:
                    pass
            deadline, killed = time.time() + float(a.get("timeout", 60)), False
            while le1_running():
                if time.time() > deadline:
                    if not a.get("force") or killed:
                        self.fail("the game did not close", "running", "closed")
                    subprocess.run(["taskkill.exe", "/IM", "MassEffect1.exe", "/F"], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
                    deadline, killed = time.time() + 15, True
                time.sleep(1)
            closed = True
        finally:
            # A close that failed leaves the game up, and a later stop is a crash again.
            self.game_state = "closed" if closed or not le1_running() else "up"
        self.rec["detail"] = "killed" if killed else "closed"

    def k_backup_saves(self, a):
        if self.backup_state == "failed":
            raise StepFail("the last save restore failed, so no new backup is taken: "
                           + restore_command(backup=self.backup))
        if self.backup_state == "held":
            self.rec["detail"] = f"the run holds {to_win(self.backup)}"
            return
        self.backup_now(self.career())

    def k_restore_saves(self, a):
        if self.backup_state is None:
            raise StepFail("no backup in this run")
        if self.backup_state == "restored":
            self.rec["detail"] = f"{to_win(self.backup)} is back already; backup_saves takes a new one"
            return
        r = self.restore_now()
        self.rec["detail"] = f"{len(r['restored'])} restored, {len(r['displaced'])} displaced"
        if not r["ok"]:
            self.fail(f"restored files differ: {r['mismatch']}", r["mismatch"], [])

    def k_status(self, a):
        st = self.status()
        self.rec["detail"] = short({k: st.get(k) for k in ("map", "pawn", "bPlayersOnly", "keepTicking",
                                                           "partySelectOpen")})
        return st

    # -- the run --

    def go(self, selected, args, s):
        """The whole run: prerequisites, keep_ticking, files, then the finally part (docs/scenarios.md)."""
        if not le1_running():
            raise SuiteError("LE1 is not running: start it and load anything (the main menu is fine)")
        first = selected[0][0]["doc"]
        self.suite, self.game = first["suite"], first.get("game") or GAME
        saving = [f["doc"] for f, _ in selected if f["doc"].get("saves") and not f["doc"].get("skip")]
        if len({d.get("career") for d in saving}) > 1:
            raise SuiteError("every file with saves: true of one run must name the same career")
        root = args.out or first.get("out") or s.get("MELE_SCENARIO_OUT") or \
            ntpath.join(ntpath.dirname(default_out()), "scenarios")
        self.suite_root = os.path.join(to_wsl(root), self.suite)
        buffered, self.calls_file = [], None

        def record(entry):
            if self.calls_file:
                self.calls_file.write(json.dumps(entry, default=str) + "\n")
                self.calls_file.flush()
            else:
                buffered.append(entry)
        self.s = self.new_session(s, record)
        results, status, prereq = [], "PASS", None
        try:
            missing = [t for t in REQUIRED if t not in self.s.tools]
            if missing:
                raise SuiteError(f"the server has no {', '.join(missing)}: deploy mele-mcp first "
                                 "(tools/mele-mcp/scripts/deploy.sh)")
            le = self.call("le_status")
            self.install = le.get("legendaryEditionDir")
            self.open_logs(le)
            self.run_dir = os.path.join(self.suite_root, self.stamp)
            self.run_win = to_win(self.run_dir)
            assert_writable(self.run_dir, self.install)
            os.makedirs(self.run_dir, exist_ok=True)
            self.progress = open(os.path.join(self.run_dir, "progress.log"), "a", encoding="utf-8")
            self.calls_file = open(os.path.join(self.run_dir, "calls.jsonl"), "a", encoding="utf-8")
            for e in buffered:
                record(e)
            print(f"run folder: {self.run_win}", flush=True)
            self.check_install(parse_require(getattr(args, "require_install", None)))
            self.scan_at = list(self.logs.offsets())
            end = time.time() + 120
            while True:
                try:
                    self.status()
                    break
                except ToolError as e:
                    if "unknown op" in str(e):
                        raise SuiteError(BRIDGE3)
                    if time.time() > end:
                        raise SuiteError(f"live_status did not answer within 120 s: {e}")
                    time.sleep(2)
            self.keep_ticking_on(120)
            t1 = self.status().get("worldTicks") or 0
            time.sleep(1.5)
            if (self.status().get("worldTicks") or 0) <= t1:
                raise Aborted("keep_ticking does not see BioWorldInfo.Tick")
            self.check_logs()
            if saving:  # before the first file, so the career-less sessions' autosaves are undone too
                self.backup_now(saving[0].get("career"))
            for f, checks in selected:
                results.append(self.run_file(f, checks))
        except (Aborted, KeyboardInterrupt) as e:
            status = "ABORTED"
            self.warn(f"ABORTED: {e or 'Ctrl-C'}")
            print(f"ABORTED: {e or 'Ctrl-C'}", flush=True)
        except NotInstalled as e:  # nothing was tested: the plain sentence alone, for the person and for e2e.py
            prereq = e
            self.warn(str(e))
            print(str(e), flush=True)
            if self.progress:
                self.progress.write(f"{time.strftime('%H:%M:%S')} {e}\n")
                self.progress.flush()
        except (SuiteError, RestorePending, GuardError, StepFail, ToolError, SkipCheck, OSError,
                subprocess.SubprocessError) as e:  # a prerequisite, the server or the machine: STOPPED, exit 2
            prereq = e
            self.warn(f"stopped: {type(e).__name__}: {e}")
            print(f"scenario.py: stopped: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        except Exception as e:  # the runner's own bug: ERROR, exit 1, and the finally part still runs
            status = "ERROR"
            self.warn(f"runner error: {type(e).__name__}: {e}")
            traceback.print_exc()
        finally:
            if self.cur and "setup" in self.cur and self.cur not in results:
                results.append(self.cur)  # the file that was running
            code = self.finish(results, status, args, prereq)
        return code

    def check_install(self, required):
        """--require-install: before any file, each DLC folder of the install must hash (e2e_install.dlc_files) to
        the build under test. Else NotInstalled: the run stops with exit 2 and nothing is tested."""
        if not required:
            return
        le = to_wsl(self.install) if self.install else None
        seen, bad = {}, []
        for dlc, want in required.items():
            try:
                got = installed_dlc_sha(dlc, le)
            except Exception as e:  # a missing folder, an unreadable file, no e2e_install: not the build under test
                got = f"unreadable ({type(e).__name__}: {e})"
            seen[dlc] = got
            if str(got).lower() != want:
                bad.append(dlc)
        self.install_check = {"required": required, "seen": seen, "ok": not bad}
        if bad:
            raise NotInstalled(f"The game does not have the version being tested installed: {', '.join(bad)} "
                               f"{'differs' if len(bad) == 1 else 'differ'}. Nothing was tested.")
        print(f"installed version checked: {', '.join(required)}", flush=True)

    def finish(self, results, status, args, prereq):
        """keep_ticking off, the saves back when the game is closed, the report; returns the exit code. Each part
        catches its own errors, so the next one still runs, and a second Ctrl-C skips only keep_ticking off."""
        try:
            if self.game_state != "closed" and le1_running():
                self.call("live_keep_ticking", {"on": False})
        except (Exception, KeyboardInterrupt) as e:
            self.warn(f"keep_ticking not turned off ({type(e).__name__}: {short(str(e), 120)}): it goes off "
                      "when the game restarts")
        with HoldSignals() as held:  # the save restore and the report: a signal waits until they are done
            restore_code = 0
            if self.backup_state in ("held", "failed"):
                cmd = restore_command(backup=self.backup)
                if le1_running():
                    self.warn(f"saves not restored: close the game, then run {cmd}. It puts back the saves of the "
                              "backup and moves out what was saved after it, in play too (nothing is deleted)")
                    print(f"saves NOT restored yet: close the game, then: {cmd}", flush=True)
                    restore_code = 4
                else:
                    try:
                        r = self.restore_now()
                        if not r["ok"]:
                            self.warn(f"restored saves differ from the backup: {r['mismatch']}: {cmd}")
                        restore_code = 0 if r["ok"] else 4
                    except Exception as e:
                        self.warn(f"save restore failed ({type(e).__name__}: {e}): {cmd}")
                        restore_code = 4
            checks = [c for f in results for c in f["checks"]]
            bad_setup = any(r["status"] in ("FAIL", "ERROR") for f in results for r in f["setup"] + f["teardown"])
            code = restore_code or (4 if isinstance(prereq, RestorePending) else 2 if prereq
                                    else 3 if status == "ABORTED" else 1 if status == "ERROR" or bad_setup
                                    or any(c["status"] in ("FAIL", "ERROR") for c in checks) else 0)
            saves = {k: v for k, v in self.saves.items() if k != "plot_restore"}
            if self.backup_state:
                saves["state"] = self.backup_state
            res = {"suite": self.suite, "stamp": self.stamp, "args": args.paths, "bridge": self.bridge,
                   "server": getattr(self.s, "server", None), "status": "STOPPED" if prereq else status,
                   "files": results, "saves": saves, "plot_restore": self.saves.get("plot_restore", []),
                   "warns": self.warns, "exit": code}
            if prereq:
                res["stopped"] = str(prereq)
            if self.install_check:
                res["install_check"] = self.install_check
            if self.run_dir and os.path.isdir(self.run_dir):
                try:
                    write_report(self.run_dir, res)
                except OSError as e:
                    print(f"scenario.py: the report was not written: {e}", file=sys.stderr, flush=True)
                else:
                    try:
                        plain_summary(self.run_dir, res)
                    except Exception as e:  # e2e_report missing or broken: report.md and results.json stand
                        print(f"scenario.py: no summary.md ({type(e).__name__}: {e})", file=sys.stderr, flush=True)
        if held.got:
            print("scenario.py: a signal came during the save restore or the report; it waited for them",
                  file=sys.stderr, flush=True)
        for fh in (self.progress, self.calls_file):
            if fh:
                fh.close()
        self.s.close()
        totals = {}
        for c in checks:
            totals[c["status"]] = totals.get(c["status"], 0) + 1
        print(f"done: {', '.join(f'{k} {v}' for k, v in totals.items()) or 'nothing ran'}; exit {code}"
              + (f"; report {self.run_win}\\report.md" if self.run_win else ""), flush=True)
        return code


def write_report(run_dir, res):
    """results.json and report.md in the run folder."""
    with open(os.path.join(run_dir, "results.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1, default=str)
    cell = lambda t: str(t or "").replace("|", "\\|").replace("\n", " ")  # noqa: E731
    checks = [(f, c) for f in res["files"] for c in f["checks"]]
    totals = {}
    for _, c in checks:
        totals[c["status"]] = totals.get(c["status"], 0) + 1
    server = res.get("server") or {}
    out = [f"# Scenario run {res['suite']} {res['stamp']}", "",
           f"- Paths: {', '.join(res.get('args') or [])}",
           f"- MeleBridge {res.get('bridge') or '?'}, mele-mcp {server.get('version', '?') if isinstance(server, dict) else server}",
           f"- Totals: {', '.join(f'{k} {v}' for k, v in sorted(totals.items())) or 'nothing ran'}"
           + (f" (run {res['status']})" if res.get("status") in ("ABORTED", "STOPPED", "ERROR") else ""),
           f"- Exit code: {res.get('exit')}", ""]
    if res.get("stopped"):
        out[-1:-1] = [f"- Stopped: {cell(res['stopped'])}"]
    if res.get("warns"):
        out += ["## Warnings", ""] + [f"- {cell(w)}" for w in res["warns"]] + [""]
    out += ["| # | file/check | row | status | seen vs expected (first failure) | time | shots |",
            "|---|---|---|---|---|---|---|"]
    for n, (f, c) in enumerate(checks, 1):
        bad = next((s for s in c.get("steps", []) if s["status"] in ("FAIL", "ERROR")), None)
        seen = f"{bad['seen']} vs {bad['expected']}" if bad and (bad["seen"] or bad["expected"]) else c.get("reason", "")
        shots = " ".join(f"[{i + 1}]({p})" for i, p in enumerate(c.get("shots", [])))
        out.append(f"| {n} | {f['id']}/{c['id']} | {cell(c.get('row'))} | {c['status']} | {cell(short(seen, 140))} | "
                   f"{c.get('duration', 0)} s | {shots} |")
    for f in res["files"]:
        if f.get("setup") or f.get("warns"):
            out += ["", f"## {f['id']} setup", ""] + [step_line(s) for s in f.get("setup", [])]
            out += [f"- WARN: {cell(w)}" for w in f.get("warns", [])]
        for c in f["checks"]:
            out += ["", f"## {f['id']}/{c['id']}: {c['status']}", "", f"{c.get('title', '')}", ""]
            out += [f"{c['say']}", ""] if c.get("say") else []
            if c.get("reason"):
                out += [f"Reason: {cell(c['reason'])}", ""]
            out += [step_line(s) for s in c.get("steps", [])]
            out += ["", "Cleanup:", ""] + [step_line(s) for s in c["cleanup"]] if c.get("cleanup") else []
            out += [f"- WARN: {cell(w)}" for w in c.get("warns", [])]
            out += [f"![{p}]({p})" for p in c.get("shots", [])]
        if f.get("teardown"):
            out += ["", f"## {f['id']} teardown", ""] + [step_line(s) for s in f["teardown"]]
    if res.get("saves"):
        out += ["", "## Saves", "", "```", json.dumps(res["saves"], indent=1, default=str), "```"]
    if res.get("plot_restore"):
        out += ["", "## Plot restore", ""] + [f"- {r['file']}: {r['kind']} {r['id']} = {r['value']}: {r.get('restored')}"
                                              for r in res["plot_restore"]]
    with open(os.path.join(run_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def step_line(s):
    extra = f" (seen {s['seen']}, expected {s['expected']})" if s["status"] in ("FAIL", "WARN") and s.get("expected") else ""
    detail = str(s.get("detail") or "").replace("\n", " | ")
    return f"{s['i']}. {s['t'][11:19]} {s['ms'] / 1000:.1f} s **{s['status']}** {s['kind']} {s['name']} " \
           f"`{short(s['args'], 100)}` {short(detail, 200)}{extra}"


def cmd_restore(args, s):
    """--restore-saves: put a backup back, the game closed. Without a folder, the one the save folder's PENDING names,
    else the one PENDING an older scenario.py left under the report root. Exit 4 when it is refused or stops."""
    try:
        # The save folder's PENDING is found before the restore, which holds signals and spawns nothing (drop_pending).
        if args.restore_saves:
            backup = to_wsl(args.restore_saves)
            with open(os.path.join(backup, "manifest.json"), encoding="utf-8") as f:
                pending = pending_file(to_wsl(json.load(f)["save_root"]))
        else:
            save_root = save_folder()
            pending = pending_file(save_root)
            backup = read_pending(pending)
            if backup is None:
                root = to_wsl(args.out or s.get("MELE_SCENARIO_OUT")
                              or ntpath.join(ntpath.dirname(default_out()), "scenarios"))
                old = glob.glob(os.path.join(root, "*", "save-backup", "PENDING"))
                if len(old) != 1:
                    raise SuiteError(f"no PENDING backup for {to_win(save_root)}, and {len(old)} from an older "
                                     f"scenario.py under {to_win(root)}: name the backup folder")
                backup = read_pending(old[0])
        held = HoldSignals()
        try:
            with held:
                r = restore_saves(backup)
                print(json.dumps(r, indent=1))
                for w in drop_pending(backup, pending) if r["ok"] else []:
                    print(f"scenario.py: {w}", file=sys.stderr)
        finally:
            held.release()
        return 0 if r["ok"] else 4
    except GuardError as e:
        print(f"scenario.py: {e}", file=sys.stderr)
        return 4
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:  # a locked .pcsav, a broken manifest
        print(f"scenario.py: the restore stopped ({type(e).__name__}: {e}); its PENDING stays, so it can run again",
              file=sys.stderr)
        return 4


# ---- self-test (offline) ----

class FakeSession:
    """Canned tool replies for --selftest: {tool: reply or function(args)}."""

    def __init__(self, replies):
        self.replies, self.calls, self.server, self.tools = replies, [], {"name": "fake"}, set(TOOLS)

    def call(self, tool, args, timeout=None):
        if tool not in TOOLS:
            raise GuardError(tool)
        self.calls.append((tool, args))
        r = self.replies.get(tool)
        r = r(args) if callable(r) else r
        if isinstance(r, Exception):
            raise r
        return json.loads(json.dumps(r))

    def close(self):
        pass


def selftest():
    passed = [0]

    def ok(cond, what):
        if not cond:
            raise SystemExit(f"selftest FAILED: {what}")
        passed[0] += 1

    def raises(exc, fn, what):
        try:
            fn()
        except exc:
            passed[0] += 1
            return
        raise SystemExit(f"selftest FAILED: {what} did not raise {exc.__name__}")

    @contextlib.contextmanager
    def patched(**fns):
        """This module's functions (le1_running, documents...) swapped for the with block."""
        old = {k: globals()[k] for k in fns}
        globals().update(fns)
        try:
            yield
        finally:
            globals().update(old)

    def quiet():
        """stdout and stderr dropped: progress lines and --restore-saves output."""
        stack = contextlib.ExitStack()
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        return stack

    @contextlib.contextmanager
    def virtual_clock():
        """Advances a virtual clock on sleep() instead of blocking wall time, keeping every timeout/deadline branch live."""
        now = [time.time()]
        real_time, real_sleep = time.time, time.sleep

        def fake_time():
            return now[0]

        def fake_sleep(seconds):
            now[0] += max(0.0, float(seconds))

        time.time, time.sleep = fake_time, fake_sleep
        try:
            yield
        finally:
            time.time, time.sleep = real_time, real_sleep

    # expect and equality
    ok(check_expect("True", True)[0] and check_expect("hench_EXTRA", "Hench_Extra")[0], "plot text and case")
    ok(check_expect(1.00001, 1)[0] and not check_expect(1.01, 1)[0], "float tolerance")
    ok(check_expect(3, {"min": 1, "max": 3})[0] and not check_expect(4, {"max": 3})[0], "min/max")
    ok(check_expect(None, {None: True})[0] and check_expect("None", {"null": True})[0], "null key")
    ok(check_expect([1, 2], {"len": 2})[0] and check_expect("BioPawn_3", {"regex": "biopawn"})[0], "len, regex")
    ok(check_expect("BIOA_ICE00", {"in": ["bioa_ice00", "x"]})[0] and check_expect([4, 6], {"contains": 6})[0], "in")
    ok(not check_expect("text", {"gt": 0})[0], "a number op on text is false")
    # guards
    raises(GuardError, lambda: console_guard("savegame x"), "savegame")
    raises(GuardError, lambda: console_guard("nextframedefer quicksavegame Car00_QuickSave"), "quicksavegame")
    raises(GuardError, lambda: console_guard("god | exit"), "exit after |")
    raises(GuardError, lambda: console_guard("CleanDuplicatePlayerSaves"), "cleanduplicate")
    console_guard("ce Hench_PickSquad")
    console_guard("nextframedefer loadgame Car00_QuickSave DevId=-1", "Car00")
    raises(GuardError, lambda: console_guard("nextframedefer loadgame Other_01 DevId=-1", "Car00"), "other career")
    raises(GuardError, lambda: function_guard("ConsoleCommand"), "ConsoleCommand")
    raises(GuardError, lambda: function_guard("SaveGameEx"), "SaveGame*")
    for fn in ("AutoSave", "TryAutoSaving", "LoadGameFromCallback", "SaveProfile", "DumpSaveGame", "NewCharacterProfile",
               "CleanDuplicatePlayerSaves", "quicksave"):
        raises(GuardError, lambda: function_guard(fn), fn)
    raises(GuardError, lambda: console_guard("exec tests.txt"), "exec")
    raises(GuardError, lambda: console_guard("defer bioautosave"), "a save word")
    function_guard("FinalizeParty")
    function_guard("IsAbleToSave")
    function_guard("GetPlayerSelectable")
    raises(GuardError, lambda: assert_writable("/mnt/c/Games/LE/Game/ME1/x.png", r"C:\Games\LE"), "install path")
    raises(GuardError, lambda: assert_writable(r"c:\games\le", r"C:\Games\LE"), "install root")
    assert_writable(r"C:\Games\LE2\x.png", r"C:\Games\LE")
    ok(to_win("/mnt/d/a/b") == r"D:\a\b" and to_wsl(r"C:\Users\x") == "/mnt/c/Users/x", "path conversion")

    # canned game: three pawns, one henchman alive, one destroyed
    pawns = {"L.BioPawn_1": {"Tag": "hench_extra", "bDeleteMe": False, "m_oBehavior": "L.Beh_1", "Location": {"X": 0, "Y": 0, "Z": 0}},
             "L.BioPawn_2": {"Tag": "hench_extra", "bDeleteMe": True},
             "L.BioPawn_3": {"Tag": "hench_quarian", "bDeleteMe": False, "Location": {"X": 300, "Y": 400, "Z": 10}},
             "L.Beh_1": {"m_PawnAttributes": "L.Attr_1", "m_oEquipment": "L.Eq_1"},
             "L.Attr_1": {"m_TalentPoints": 37},
             "L.Eq_1": {"m_oEquipmentSlots": [{"oEquippedItem": "L.Item_1"}, {"oEquippedItem": None}]},
             "L.Item_1": {"m_nID": 12}}
    status = {"bridge": "3", "map": "BIOA_ICE00", "world": "L.BioWorldInfo_0", "begunPlay": True, "bPlayersOnly": False,
              "pc": "L.BioPlayerController_0", "pawn": "L.BioPawn_9", "keepTicking": True, "worldTicks": 5,
              "streaming": {"levels": 3, "pending": 0, "pendingNames": []}, "partySelectOpen": True,
              "partySelect": {"membersAvailable": 4}, "loadingMovie": {"playing": False, "state": "LMS_NotPlaying"}}

    def get(a):
        if a["property"] not in pawns.get(a["objectPath"], {}):
            return ToolError(f"InvalidOperationException: no property '{a['property']}' in X")
        return {"value": pawns[a["objectPath"]][a["property"]]}
    fake = FakeSession({"live_status": status, "live_get": get, "le_status": {},
                        "live_find": {"total": 3, "objects": [{"path": p} for p in pawns if "Pawn" in p]},
                        "game_plot": lambda a: {"values": [{"kind": a["kind"], "id": i, "value": "True"} for i in a["ids"]]},
                        "live_call": {"return": True}})
    r = Runner(fake)
    r.file = {"id": "t", "doc": {"career": "Car00"}}
    r.vars = {"n": 5, "loc": {"X": 1, "Y": 2, "Z": 3}, "names": ["a", "b"], "attr": "m_oBehavior>m_PawnAttributes",
              "hench": {"find": {"class": "BioPawn", "tag": "hench_extra"}}, "chain": "${attr}"}
    ok(r.interp("${n}") == 5 and r.interp("v=${n}") == "v=5", "interpolation types")
    ok(r.interp("${loc.X}") == 1 and r.interp("${names[1]}") == "b", "${a.b} and ${a[0]}")
    ok(r.interp("${chain}>m_TalentPoints") == "m_oBehavior>m_PawnAttributes>m_TalentPoints", "nested variable")
    raises(StepFail, lambda: r.interp("${nope}"), "unknown variable")
    ok(r.interp("${hench}") == "L.BioPawn_1", "finder variable resolves to the live one")
    ok(r.interp("${map}") == "BIOA_ICE00" and r.interp("${player}") == "L.BioPawn_9", "built-ins")
    ok(r.read("${hench}>m_oBehavior>m_PawnAttributes", "m_TalentPoints") == 37, "object chain")
    ok(r.read("hench", "${attr}>m_TalentPoints") == 37, "bare name and property chain")
    ok(r.read("${hench}", "m_oBehavior>m_oEquipment>m_oEquipmentSlots[*].oEquippedItem>m_nID") == [12, None], "[*]")
    ok(r.holds({"status": "partySelect.membersAvailable", "expect": {"gt": 0}})[0], "status condition")
    ok(r.holds({"count": "hench", "expect": 1})[0], "count skips destroyed pawns")
    r.rec = {}
    ok(r.k_count({"find": "hench", "expect": ["L.BioPawn_1"]}) == ["L.BioPawn_1"], "count against a saved list")
    raises(StepFail, lambda: r.k_count({"find": "hench", "expect": ["L.BioPawn_1", "L.BioPawn_2"]}),
           "count against a saved list names what went")
    ok(r.holds({"plot": {"bool": 4771}, "expect": True})[0], "plot condition")
    ok(r.holds({"all": [{"count": "hench", "expect": 1}, {"status": "map", "expect": "bioa_ice00"}]})[0], "all")
    ok(not r.holds({"any": [{"count": "hench", "expect": 0}, {"status": "bPlayersOnly", "expect": True}]})[0], "any")
    ok(round(r.distance({"a": "${hench}", "b": {"X": 300, "Y": 400, "Z": 0}}), 3) == 500, "distance")
    # every call names its game, but le_status, which takes none; a game the caller gave stays
    ok(all(a.get("game") == "LE1" for t, a in fake.calls if t != "le_status"), "game on every earlier call")
    del fake.calls[:]
    r.call("live_status", {"timeoutSeconds": 3})
    r.call("live_find", {"className": "BioPawn", "game": "LE2"})
    r.call("le_status")
    ok([a.get("game") for _, a in fake.calls] == ["LE1", "LE2", None], "game added, kept, or left out")
    # find_all: an object gone, or without the filtered property, does not match; a bridge that does not answer fails
    real_get = fake.replies["live_get"]
    fake.replies["live_get"] = lambda a: ToolError("IOException: MeleBridge did not answer 'get' within 7 s.")
    raises(ToolError, lambda: r.find_all("hench"), "a silent bridge is no count")
    ok(not r.holds_safe({"count": "hench", "expect": 0}), "count 0 not true while the bridge is silent")
    fake.replies["live_get"] = lambda a: ToolError("InvalidOperationException: no object at X (paths as find returns them)") \
        if a["objectPath"] == "L.BioPawn_1" else real_get(a)
    ok(r.find_all("hench") == [], "an object gone since live_find does not match")
    fake.replies["live_get"] = real_get
    # more matches than live_find returned: no count, and no pick of an event
    real_find = fake.replies["live_find"]
    fake.replies["live_find"] = {"total": 600, "objects": real_find["objects"]}
    raises(StepFail, lambda: r.find_all("hench"), "a part of the matches is no count")
    ok(not r.holds_safe({"count": "hench", "expect": 1}), "count is not true on a part of the matches")
    try:
        r.k_raise_event({"name": "Go"})
        ok(False, "raise_event picked from a part of the events")
    except StepFail as e:
        ok("more than" in str(e), "a part of the events is no pick")
    fake.replies["live_find"] = real_find
    # raise_event: every pick needs a match, a silent bridge is no "no such event", and pick is one or all
    events = {"L.Seq.SeqEvent_RemoteEvent_0": {"EventName": "Go"}, "L.Seq.SeqEvent_RemoteEvent_1": {"EventName": "Stop"}}
    pawns.update(events)
    fake.replies["live_find"] = lambda a: {"total": 2, "objects": [{"path": p} for p in events]} \
        if a.get("className") == "SeqEvent_RemoteEvent" else real_find
    del fake.calls[:]
    ok(r.k_raise_event({"name": "Go"}) == ["L.Seq.SeqEvent_RemoteEvent_0"], "raise_event finds the event by name")
    ok([a["objectPath"] for t, a in fake.calls if t == "live_call"] == ["L.Seq.SeqEvent_RemoteEvent_0"],
       "raise_event fires only the match")
    raises(StepFail, lambda: r.k_raise_event({"name": "Nope"}), "pick: one with no match")
    raises(StepFail, lambda: r.k_raise_event({"name": "Nope", "pick": "all"}), "pick: all with no match")
    fake.replies["live_get"] = lambda a: ToolError("IOException: MeleBridge did not answer 'get' within 7 s.")
    raises(ToolError, lambda: r.k_raise_event({"name": "Go", "pick": "all"}), "a silent bridge is no missing event")
    fake.replies["live_get"] = real_get
    ok(step_errors({"raise_event": {"name": "Go", "pick": "al"}})
       and not step_errors({"raise_event": {"name": "Go", "pick": "all"}}), "pick is one or all")
    fake.replies["live_find"] = real_find
    for path in events:
        del pawns[path]
    # a respawn that fails is a ToolError (a FAIL), never a SuiteError through the finally paths
    sess = Session.__new__(Session)
    sess.record, sess.proc, sess.spent = (lambda e: None), None, False
    sess.rpc = lambda *a: (_ for _ in ()).throw(ServerDead("server closed stdout"))
    sess.start = lambda: (_ for _ in ()).throw(SuiteError("MeleMcp.dll is locked"))
    raises(ToolError, lambda: sess.call("live_status", {}), "failed respawn")
    # a call goes again only when the server never got it, or when it only reads (REPLAY_SAFE)

    class Proc:
        code = None

        def poll(self):
            return self.code
    sends, starts, script = [], [], []

    def fake_start():
        starts.append(1)
        sess.proc, sess.spent = Proc(), False

    def fake_rpc(method, params, timeout):
        sends.append(params["name"])
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return {"content": [{"text": "{}"}]}
    sess.proc, sess.start, sess.rpc, sess.close = Proc(), fake_start, fake_rpc, (lambda: None)
    script[:] = [ServerDead("no answer before the deadline")]
    try:
        sess.call("live_console", {"command": "QuickSave"})
        ok(False, "a silent server after a console command")
    except ToolError as e:
        ok("may have run" in str(e) and sends == ["live_console"] and not starts, "a sent console command: not resent")
    script[:] = [None]
    sess.call("live_status", {})
    ok(starts == [1] and sends[-1] == "live_status", "the call after it goes to a new server")
    script[:] = [NotSent("server closed stdin"), None]
    sess.call("live_call", {"function": "FinalizeParty"})
    ok(sends[-2:] == ["live_call"] * 2 and len(starts) == 2, "a call the server never got is sent again")
    script[:] = [ServerDead("server closed stdout"), None]
    sess.call("live_get", {})
    ok(sends[-2:] == ["live_get"] * 2 and len(starts) == 3, "a read is sent again, to a new server")
    script[:] = [ServerDead("server closed stdout")]
    raises(ToolError, lambda: sess.call("game_plot", {"kind": "bool", "ids": [1], "value": "True"}), "a plot set")
    ok(sends[-1] == "game_plot" and sends[-2] == "live_get", "a plot set is not sent again")
    script[:], sess.spent = [None], False
    sess.proc.code = 0  # it died between two calls
    sess.call("game_cycle", {"commands": []})
    ok(len(starts) == 4 and sends[-1] == "game_cycle", "a server dead before the send is replaced first")
    ok(load_problems(status, "BIOA_ICE00", True) == [] and "the squad screen is open" in load_problems(status, None, False),
       "load_problems with the squad screen")
    ok(any("map is" in w for w in load_problems(dict(status, map="X", pawn=None), "BIOA_ICE00", True)), "wrong map")
    ok(any("loading movie" in w for w in load_problems(dict(status, loadingMovie={"playing": True}), None, True)), "movie")

    with virtual_clock(), tempfile.TemporaryDirectory() as tmp:
        # logs: problems, getall answers left out, normalising, Kismet order, the abort scan
        dl, kl = os.path.join(tmp, "DebugLogger.log"), os.path.join(tmp, "KismetLogger.log")
        with open(dl, "w") as f:
            f.write("[10:00:00.000 info] old line\n")
        with open(kl, "w") as f:
            f.write("[0001.000] SeqAct_Log L.TheWorld:PersistentLevel.Main_Sequence.SeqAct_Log_0 In\n")
        r.logs = Logs(paths=(dl, kl))
        r.marks = {"check": r.logs.offsets()}
        r.scan_at = list(r.logs.offsets())
        with open(dl, "a") as f:
            f.write("[10:00:01.000 error] appLogErrorf: 0) BioWorldInfo L.BioWorldInfo_0.bHasPathNodes = True\n"
                    "[10:00:02.000 warning] Accessed None 'Foo' in BioPawn_12 at 0x1F00\n  Function x\n"
                    "[10:00:03.000 info] Loading package synchronously: BIOA_ICE00\n"
                    "[10:00:04.000 error] ScriptWarning BIOA_ICE20_00_SND bad\n")
        with open(kl, "a") as f:
            f.write("[0002.000] SeqAct_X L.TheWorld:PersistentLevel.SpawnHenchman_15 In\n"
                    "[0003.000] SeqEvent_RemoteEvent L.TheWorld:PersistentLevel.re_henchSpawnComplete Out\n")
        found = r.log_entries("check")
        ok(len(found) == 2 and normalise(found[0][1]) == "Accessed None 'Foo' in BioPawn_N at 0x?", "log entries")
        ok(len(r.log_entries("check", ignore=["ICE20_00_SND"])) == 1, "ignore")
        r.rec = {}
        r.k_assert_kismet({"since": "check", "order": ["SpawnHenchman_15", "re_henchSpawnComplete"]})
        raises(StepFail, lambda: r.k_assert_kismet({"since": "check", "order": ["re_henchSpawnComplete", "SpawnHenchman_15"]}),
               "Kismet order")
        r.alive_t = time.time() + 3600
        r.cur = {"warns": []}
        r.scan()
        with open(dl, "a") as f:
            f.write("[10:00:05.000 info] Saved Car00_AutoSave on device Id 1\n")
        r.scan()
        ok(any("Car00_AutoSave" in w for w in r.warns), "unexpected save flagged")
        with open(dl, "a") as f:
            f.write("[10:00:06.000 error] appLogErrorf: Loading Car00_AutoSave on device Id 0...\n")
        raises(Aborted, r.scan, "unexpected load aborts")
        ok(r.load_aborted, "plot restore skipped after it")
        # wait_loaded without map: the map of the load line must be the one loaded
        r.load_aborted, r.rec = False, {}
        mark = r.logs.offsets()
        with open(dl, "a") as f:
            f.write("[10:00:07.000 info] Loading package synchronously: BIOA_NOR10_LOC\n"
                    "[10:00:07.100 info] Loading package synchronously: BIOA_NOR10\n")
        try:
            r.wait_loaded({"expect_load": "auto", "allow_party": True, "timeout": 1.5, "load_grace": 0}, mark)
            ok(False, "the old map passed after a load line")
        except StepFail as e:
            ok("map is BIOA_ICE00" in str(e), "wait_loaded wants the map of the load line")
        mark = r.logs.offsets()
        with open(dl, "a") as f:
            f.write("[10:00:08.000 info] Loading package synchronously: BIOA_ICE00\n")
        ok(r.wait_loaded({"expect_load": "auto", "allow_party": True, "timeout": 10}, mark)["map"] == "BIOA_ICE00",
           "wait_loaded passes on the map of the load line")
        # write_restore never raises, whatever the server does
        fake.replies["game_plot"] = lambda a: SuiteError("no mele-mcp server")
        globals()["le1_running"], real = (lambda: True), globals()["le1_running"]
        try:
            r.saves = {}
            r.write_restore([{"file": "t", "kind": "bool", "id": 4771, "value": "True"}], r.loads)
        finally:
            globals()["le1_running"] = real
        ok(r.saves["plot_restore"][0]["restored"].startswith("failed: SuiteError"), "write_restore records the failure")

        # suite validation
        suite = os.path.join(tmp, "suite")
        os.makedirs(suite)
        with open(os.path.join(suite, "_bases.yaml"), "w") as f:
            f.write("vars:\n  hench: {find: {class: BioPawn, tag: hench_extra}}\nmacros:\n"
                    "  B1:\n    - load: {slot: 99, map: BIOA_ICE00}\n    - plot: {bool: {4775: true}}\n")
        good = ("suite: s4\ntitle: t\ninclude: [_bases.yaml]\nrestore: {bool: [4771]}\nsetup:\n  - use: B1\nchecks:\n"
                "  - id: one\n    steps:\n      - mark: pick\n      - squad_pick: {members: [hench_extra, 5]}\n"
                "      - wait_until: {count: hench, expect: 1, stable: 4, timeout: 30}\n"
                "      - live_get: {object: '${hench}>m_oBehavior', property: m_TalentPoints, expect: 37}\n"
                "        save_as: tp\n      - assert_kismet: {since: 'mark:pick', contains: '${tp}'}\n"
                "      - keep_ticking: on\n      - screenshot: shot\n")
        with open(os.path.join(suite, "01-good.yaml"), "w") as f:
            f.write(good)
        ok(len(load_all([suite])) == 1, "a good suite validates")
        bad = good.replace("mark: pick", "fly: away").replace("stable: 4", "stabel: 4").replace("${tp}", "${tq}") + \
            "      - console: savegame x\n      - game_cycle: {commands: []}\n      - quicksave: {}\n"
        with open(os.path.join(suite, "02-bad.yaml"), "w") as f:
            f.write(bad)
        try:
            load_all([suite])
            ok(False, "a bad suite fails")
        except SuiteError as e:
            for frag in ("exactly one kind key", "unknown argument stabel", "unknown variable ${tq}",
                         "console command refused", "cold_start", "needs career", "no such mark"):
                ok(frag in str(e), f"validation reports '{frag}'")
        os.remove(os.path.join(suite, "02-bad.yaml"))
        # A check may be named "macros": its steps are still checked (macro lists are told apart by position).
        with open(os.path.join(suite, "03-macros.yaml"), "w") as f:
            f.write("suite: t\ntitle: t\nchecks:\n  - id: macros\n    title: t\n    steps:\n      - use: NO_SUCH_MACRO\n")
        try:
            load_all([os.path.join(suite, "03-macros.yaml")])
            ok(False, "a check named macros is validated")
        except SuiteError as e:
            ok("unknown macro NO_SUCH_MACRO" in str(e), "a check named macros is validated")
        os.remove(os.path.join(suite, "03-macros.yaml"))

        # report
        rec = {"i": 1, "kind": "count", "name": "", "status": "FAIL", "t": now_iso(), "ms": 1200, "args": {"find": "hench"},
               "seen": "2", "expected": "== 1", "detail": "matching live objects: 2"}
        res = {"suite": "s4", "stamp": "x", "args": ["a"], "bridge": "3", "server": {"version": "0"}, "status": "PASS",
               "files": [{"id": "01", "setup": [], "teardown": [], "checks": [
                   {"id": "c", "title": "t", "row": "r|1", "status": "FAIL", "reason": "step 1", "warns": ["w"],
                    "duration": 1.2, "steps": [rec], "cleanup": [], "shots": ["shots/01.png"]}]}],
               "saves": {}, "plot_restore": [], "warns": ["w"], "exit": 1}
        write_report(tmp, res)
        with open(os.path.join(tmp, "report.md")) as f:
            md = f.read()
        ok("| 1 | 01/c | r\\|1 | FAIL | 2 vs == 1 |" in md and json.load(open(os.path.join(tmp, "results.json")))["exit"] == 1,
           "report.md and results.json")

        # saves: back up, change, restore
        save = os.path.join(tmp, "Save", "ME1")
        for rel, data in (("Car00/Car00_01.pcsav", "a"), ("Car00/Car00_AutoSave.pcsav", "b"),
                          ("PROFILE/GamerProfile.pcsav", "c"), ("Launcher_Profile", "d"), ("Other00/x.pcsav", "e")):
            os.makedirs(os.path.dirname(os.path.join(save, rel)), exist_ok=True)
            with open(os.path.join(save, rel), "w") as f:
                f.write(data)
        backup = os.path.join(tmp, "backup")
        man = backup_saves(save, "Car00", backup)
        ok(len(man["files"]) == 4 and "Other00" in man["top_level"], "backup manifest")
        for rel, data in (("Car00/Car00_QuickSave.pcsav", "q"), ("Car00/Car00_AutoSave.pcsav", "B"),
                          ("Launcher_Profile", "D"), ("Save/Save_01.pcsav", "s")):
            os.makedirs(os.path.dirname(os.path.join(save, rel)), exist_ok=True)
            with open(os.path.join(save, rel), "w") as f:
                f.write(data)
        real = globals()["le1_running"]
        globals()["le1_running"] = lambda: False
        try:
            out = restore_saves(backup)
        finally:
            globals()["le1_running"] = real
        ok(out["ok"] and open(os.path.join(save, "Car00/Car00_AutoSave.pcsav")).read() == "b", "restore")
        ok(not os.path.exists(os.path.join(save, "Car00/Car00_QuickSave.pcsav")) and not os.path.exists(
            os.path.join(save, "Save")) and len(out["displaced"]) == 4, "restore displaces, deletes nothing")
        ok(any("Save: it appeared in the save folder after the backup of" in w for w in out["warns"]), "moved-out note")

        # logs: a new game session's log reads from 0, even when it is already longer than the old offset
        logs = Logs(paths=(os.path.join(tmp, "gen.log"), os.path.join(tmp, "none.log")))
        with open(logs.paths[0], "w") as f:
            f.write("[09:00:00.000 info] first session\n")
        old = logs.offsets()
        with open(logs.paths[0], "a") as f:
            f.write("[09:00:01.000 info] more\n")
        ok(logs.lines(0, old[0])[0] == ["[09:00:01.000 info] more"], "the same log reads from the offset")
        with open(logs.paths[0], "w") as f:
            f.write("[10:00:00.000 info] second session, its first line longer than the whole old log\n"
                    "[10:00:01.000 info] x\n")
        got, at = logs.lines(0, old[0])
        ok(len(got) == 2 and got[0].startswith("[10:00:00.000"), "a new log reads an old offset from 0")
        ok(logs.lines(0, at)[0] == [] and logs.lines(0, 0)[0][1] == "[10:00:01.000 info] x", "offsets of the new log")

        # a log that cannot be read fails the checks on it; a DebugLogger.log that takes no line stops the run
        r2 = Runner(fake)
        r2.logs = Logs(paths=(os.path.join(tmp, "probe.log"), os.path.join(tmp, "none.log")))
        r2.marks = {"check": r2.logs.offsets()}
        raises(StepFail, lambda: r2.k_assert_log({}), "assert_log without a DebugLogger.log")
        raises(StepFail, lambda: r2.k_assert_kismet({"contains": "x", "expect": 0}), "assert_kismet without a KismetLogger.log")
        ok(not r2.holds_safe({"log": {"regex": "x"}, "expect": 0}), "a log condition is not true without the log")
        raises(SuiteError, lambda: r2.open_logs({}), "le_status without an LE1 folder stops the run")
        with patched(LOG_PROBE=0.3):
            fake.replies["live_console"] = {"lines": []}
            raises(SuiteError, r2.check_logs, "a missing DebugLogger.log stops the run")
            with open(r2.logs.paths[0], "w") as f:
                f.write("[09:00:00.000 info] left by an earlier session\n")
            raises(SuiteError, r2.check_logs, "a DebugLogger.log that takes no line stops the run")

            def answer(a):
                with open(r2.logs.paths[0], "a") as f:
                    f.write("[09:00:01.000 error] appLogErrorf: 0) BioWorldInfo L.BioWorldInfo_0.bHasPathNodes = True\n")
                return {"lines": []}
            fake.replies["live_console"] = answer
            r2.check_logs()
        ok(any("none.log" in w for w in r2.warns), "a missing KismetLogger.log is a warning")
        ok(r2.k_assert_log({}) == [], "assert_log reads a DebugLogger.log that is there")

        # the load window closes with a load step that failed, so a save load after it aborts
        fake.replies.update({"live_console": {"lines": []}, "live_keep_ticking": {"on": True},
                             "game_cycle": {"ready": True, "steps": ["at the main menu"]}})
        r.scan_at, r.marks, recs, loads = list(r.logs.offsets()), {"check": r.logs.offsets()}, [], r.loads
        with quiet():
            r.run_step({"load": {"slot": 7, "map": "BIOA_X", "timeout": 0.2}}, {}, 1, 1, "t", recs)
        ok(recs[-1]["status"] == "FAIL" and not r.load_window and r.loads == loads + 1, "a failed load: window closed")
        with open(dl, "a") as f:
            f.write("[10:01:00.000 error] appLogErrorf: Loading Car00_01 on device Id 0...\n")
        raises(Aborted, r.scan, "a death reload after a failed load step")
        # close_game, then game_cycle: up again; a failed close_game leaves crash detection on
        r.load_aborted, r.ticking_off, r.cache = False, True, {("gvt", "X"): "old"}
        r.file = {"id": "t", "doc": {"career": "Car00", "cold_start": True}}
        with quiet(), patched(le1_running=lambda: False):
            r.run_step({"close_game": {"timeout": 1}}, {}, 1, 1, "t", recs)
        ok(recs[-1]["status"] == "ok" and r.game_state == "closed", "close_game: closed")
        loads = r.loads
        with quiet(), patched(le1_running=lambda: True):
            r.run_step({"game_cycle": {}}, {}, 1, 2, "t", recs, waits=True)
            ok(recs[-1]["status"] == "ok" and r.game_state == "up" and r.load_window and r.loads == loads + 1
               and not r.ticking_off and not r.cache, "game_cycle: up, a new session, the window kept for wait_loaded")
            r.run_step({"status": None}, {}, 2, 2, "t", recs)
            ok(not r.load_window, "the window closes with the step after game_cycle")
            r.run_step({"close_game": {"timeout": 0}}, {}, 1, 1, "t", recs)
        ok(recs[-1]["status"] == "FAIL" and r.game_state == "up", "a failed close_game leaves crash detection on")
        # a game_cycle that fails stops its list before the wait_loaded: the load it expected ends with the list
        fake.replies["game_cycle"], recs = {"ready": False, "steps": ["the game did not start"]}, []
        with quiet(), patched(le1_running=lambda: True):
            done = r.run_list([{"game_cycle": {}}, {"wait_loaded": {"expect_load": False}}], "t", recs)
        ok(done is False and [x["kind"] for x in recs] == ["game_cycle"] and recs[0]["status"] == "FAIL"
           and not r.load_window, "a failed game_cycle: its wait_loaded never runs, and the window closes")
        fake.replies["game_cycle"] = {"ready": True, "steps": ["at the main menu"]}
        # keep_ticking: off holds through a wait_loaded, until keep_ticking: on
        off = dict(status, keepTicking=False)
        ok("keep_ticking is off" in load_problems(off, None, True) and not load_problems(off, None, True, False),
           "load_problems after keep_ticking: off")
        r.k_keep_ticking({"on": False})
        fake.replies["live_status"], calls, r.rec = off, len(fake.calls), {}
        r.wait_loaded({"expect_load": False, "allow_party": True, "timeout": 5}, r.logs.offsets())
        ok(r.ticking_off and not any(t == "live_keep_ticking" for t, _ in fake.calls[calls:]),
           "wait_loaded leaves an explicit keep_ticking off alone")
        fake.replies["live_status"] = status
        r.k_keep_ticking({"on": True})
        ok(not r.ticking_off, "keep_ticking: on ends it")
        # an off lasts for its own check: one that fails before its keep_ticking: on leaves the next check with it on
        kt = {"on": True}
        fake.replies["live_keep_ticking"] = lambda a: kt.update(on=a["on"]) or {"on": a["on"]}
        fake.replies["live_status"] = lambda a: dict(status, keepTicking=kt["on"])
        f1 = {"id": "t", "doc": r.file["doc"]}
        with quiet():
            c1 = r.run_check(f1, {"id": "c1", "steps": [
                {"keep_ticking": False}, {"live_get": {"object": "L.BioPawn_3", "property": "Tag", "expect": "x"}},
                {"keep_ticking": True}]})
            calls = len(fake.calls)
            c2 = r.run_check(f1, {"id": "c2", "steps": [
                {"wait_loaded": {"expect_load": False, "allow_party": True, "timeout": 5, "settle": 0}}]})
        ok(c1["status"] == "FAIL" and c2["status"] == "PASS" and kt["on"] and not r.ticking_off
           and ("live_keep_ticking", {"on": True, "timeoutSeconds": 5, "game": "LE1"}) in fake.calls[calls:],
           "a check that turned keep_ticking off and failed: the next one turns it on again")
        fake.replies["live_status"], fake.replies["live_keep_ticking"] = status, {"on": True}
        # plot values read before a load are not written into the loaded save's plot table
        r.saves, loads = {}, r.loads
        r.loads += 1
        with patched(le1_running=lambda: True):
            r.write_restore([{"file": "t", "kind": "bool", "id": 4771, "value": "True"}], loads)
        ok(r.saves["plot_restore"][0]["restored"].startswith("skipped: a save loaded")
           and any("plot values of t not restored" in w for w in r.warns), "write_restore after a load: skipped, WARN")
        # a mark left for a wait_loaded that never ran goes to no later step
        r.trigger = (5, 5)
        with quiet():
            r.run_list([{"mark": "m"}], "t", [])
        ok(r.trigger_in is None and r.trigger is None, "no stale load trigger")

        # saves: one PENDING per save folder, the backup states, a restore that Ctrl-C does not cut
        docs = os.path.join(tmp, "Docs")
        me1 = os.path.join(docs, "BioWare", "Mass Effect Legendary Edition", "Save", "ME1")
        for rel in ("Car00/Car00_01.pcsav", "PROFILE/GamerProfile.pcsav"):
            os.makedirs(os.path.dirname(os.path.join(me1, rel)), exist_ok=True)
            with open(os.path.join(me1, rel), "w") as f:
                f.write("v1")
        quick = os.path.join(me1, "Car00", "Car00_QuickSave.pcsav")

        def runner(root):
            x = Runner(FakeSession({"live_status": status}))
            x.suite_root, x.install = os.path.join(tmp, root, "s4"), r"C:\Games\LE"
            x.file = {"id": "t", "doc": {"career": "Car00"}}
            return x
        with patched(documents=lambda: docs, pending_dir=lambda: os.path.join(tmp, "pending"),
                     le1_running=lambda: False):
            pend = pending_file(me1)
            a = runner("out-a")
            with quiet():
                a.backup_now("Car00")
            ok(a.backup_state == "held" and same_path(read_pending(pend), a.backup)
               and not os.path.exists(pend + ".tmp"), "a backup is held, and the save folder's PENDING names it")
            with open(quick, "w") as f:
                f.write("q")
            b = runner("out-b")  # another suite and report root, the same save folder
            with quiet():
                b.backup_now("Car00")
            ok(b.saves.get("reused") and same_path(b.backup, a.backup), "another run reuses the save folder's PENDING")
            raises(RestorePending, lambda: runner("out-c").backup_now("Other00"), "a PENDING of another career")
            # restore_saves, then no save until backup_saves takes a new backup, in a folder of its own
            a.rec = {}
            a.k_restore_saves({})
            ok(a.backup_state == "restored" and not os.path.exists(pend) and not os.path.exists(quick), "restore_saves")
            raises(GuardError, a.career_guard, "a save after restore_saves")
            first = a.backup
            with quiet():
                a.k_backup_saves({})
            ok(a.backup_state == "held" and not same_path(a.backup, first) and same_path(read_pending(pend), a.backup)
               and len(a.saves["earlier"]) == 1, "backup_saves after restore_saves takes a new backup")
            # finish restores a held backup, also after an earlier restore in the run
            with open(quick, "w") as f:
                f.write("q2")
            with quiet():
                code = a.finish([], "PASS", argparse.Namespace(paths=[]), None)
            ok(code == 0 and a.backup_state == "restored" and not os.path.exists(quick) and not os.path.exists(pend),
               "finish restores the held backup")
            # a PENDING that names no folder stops a backup
            with open(pend, "w"):
                pass
            raises(RestorePending, lambda: read_pending(pend), "an empty PENDING")
            raises(RestorePending, lambda: runner("out-d").backup_now("Car00"), "a backup while PENDING names none")
            # --restore-saves deletes only a PENDING that names its folder, and exits 4 when the restore stops
            write_pending(pend, a.backup)
            with quiet():
                code = cmd_restore(argparse.Namespace(restore_saves=first, out=None), {})
            ok(code == 0 and same_path(read_pending(pend), a.backup), "--restore-saves of another folder keeps PENDING")
            with quiet():
                code = cmd_restore(argparse.Namespace(restore_saves="", out=None),
                                   {"MELE_SCENARIO_OUT": os.path.join(tmp, "out-a")})
            ok(code == 0 and not os.path.exists(pend), "--restore-saves restores what PENDING names, then deletes it")
            with quiet():
                code = cmd_restore(argparse.Namespace(restore_saves=os.path.join(tmp, "nothing"), out=None), {})
            ok(code == 4, "--restore-saves exits 4 when the restore stops")
            # Ctrl-C during a restore waits until it ends, then stops the run as usual
            write_pending(pend, a.backup)
            a.backup_state = "held"
            with open(quick, "w") as f:
                f.write("q3")
            real_restore, old_int = restore_saves, signal.getsignal(signal.SIGINT)

            def interrupted(backup):
                os.kill(os.getpid(), signal.SIGINT)  # before the first file moves
                return real_restore(backup)
            signal.signal(signal.SIGINT, signal.default_int_handler)
            try:
                with patched(restore_saves=interrupted):
                    raises(KeyboardInterrupt, a.restore_now, "Ctrl-C during a restore")
            finally:
                signal.signal(signal.SIGINT, old_int)
            ok(a.backup_state == "restored" and not os.path.exists(quick) and not os.path.exists(pend),
               "the restore ran to its end before the Ctrl-C")
            # nothing looks PENDING's path up while signals are held: a Ctrl-C there ends powershell.exe, and
            # default_out's SystemExit would skip the report

            def outside_hold():
                if isinstance(getattr(signal.getsignal(signal.SIGINT), "__self__", None), HoldSignals):
                    raise SystemExit("cannot find %LOCALAPPDATA%")
                return os.path.join(tmp, "pending")
            with quiet():
                a.k_backup_saves({})
            a.run_dir = os.path.join(tmp, "run-finish")
            os.makedirs(a.run_dir)
            with open(quick, "w") as f:
                f.write("q4")
            try:
                with quiet(), patched(pending_dir=outside_hold):
                    code = a.finish([], "PASS", argparse.Namespace(paths=[]), None)
            except SystemExit as e:
                code = f"SystemExit: {e}"
            ok(code == 0 and a.backup_state == "restored" and not os.path.exists(pend) and not os.path.exists(quick)
               and os.path.isfile(os.path.join(a.run_dir, "results.json")), "finish: restore, PENDING gone, report")
            write_pending(pend, a.backup)
            try:
                with quiet(), patched(pending_dir=outside_hold):
                    code = cmd_restore(argparse.Namespace(restore_saves=a.backup, out=None), {})
            except SystemExit as e:
                code = f"SystemExit: {e}"
            ok(code == 0 and not os.path.exists(pend), "--restore-saves finds PENDING before it holds signals")

        # ---- say, key, assert_log order and only, elapsed, warn bands, window shots, --require-install ----
        # validation
        ok(step_errors({"key": "f5"}) and step_errors({"key": "F9"}) and step_errors({"key": "nope"})
           and step_errors({"key": {"key": "a", "times": 0}}) and step_errors({"key": True}), "key: f5, f9, bad names")
        ok(not step_errors({"key": {"key": "Esc", "hold_ms": 60, "times": 2, "gap_ms": 400}, "save_as": "press",
                            "say": "Esc goes to the game."}) and not step_errors({"key": 7}), "a good key step")
        ok(step_errors({"assert_log": {"order": ["a"], "expect": 1}}) and step_errors({"assert_log": {"order": "a"}})
           and step_errors({"assert_log": {"order": []}}) and step_errors({"assert_log": {"only": ["a"]}})
           and not step_errors({"assert_log": {"since": "check", "order": ["a", "b"], "only": "^U"}}),
           "assert_log order and only")
        ok(not step_errors({"assert": {"elapsed": {"from": "${press}", "to": {"log": "x", "since": "mark:p"}},
                                       "expect": {"max": 30}, "warn": {"max": 20}}})
           and not step_errors({"wait_until": {"elapsed": {"from": "12:00:00.000", "to": {"log": {"regex": "x"}}},
                                               "expect": {"max": 3}, "warn": {"min": 1}, "timeout": 5}}),
           "elapsed with warn validates")
        ok(step_errors({"assert": {"elapsed": {"from": "${press}"}, "expect": 1}})
           and step_errors({"assert": {"elapsed": {"from": "noon", "to": "${p}"}, "expect": 1}})
           and step_errors({"assert": {"elapsed": {"from": "${a}", "to": "${b}"}}})
           and step_errors({"assert": {"elapsed": {"from": "${a}", "to": {"log": {"rx": "x"}}}, "expect": 1}})
           and step_errors({"live_get": {"object": "o", "property": "p", "warn": {"between": 1}}}),
           "elapsed and warn errors")
        ok(step_errors({"status": None, "say": 3}) and not step_errors({"status": None, "say": "Reads the state."})
           and split_step({"live_get": {"object": "o", "property": "p", "say": "inside"}})[2]["say"] == "inside",
           "say: a string, beside the kind or inside its mapping")
        e2 = os.path.join(tmp, "e2")
        os.makedirs(e2)
        with open(os.path.join(e2, "10-lift.yaml"), "w") as f:
            f.write("suite: demo\ntitle: t\nsay: What happens at the lift.\nchecks:\n"
                    "  - id: lift\n    say: You press Esc.\n    steps:\n"
                    "      - mark: press\n"
                    "      - key: esc\n        save_as: press\n        say: Esc goes to the game window.\n"
                    "      - assert_log: {since: 'mark:press', order: ['^Lift: LS_Idle', '^Lift: LS_Moving'], "
                    "only: '^Lift: LS_'}\n        say: One trip.\n"
                    "      - assert:\n          elapsed: {from: '${press}', to: {log: '^Lift: LS_Moving', since: "
                    "'mark:press'}}\n          expect: {min: 10, max: 30}\n          warn: {min: 15, max: 21}\n"
                    "        say: In time.\n")
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            dry_run(select_checks(load_all([e2]), None, None), {"DLC_MOD_X": "a" * 64})
        ok(all(s in printed.getvalue() for s in ("say: What happens at the lift.", "say: You press Esc.",
                                                 "say: Esc goes to the game window.", "DLC_MOD_X must hash")),
           "--dry-run prints say and the install check")
        for name in ("e2e.yaml", "E2E.yml", "_inc.yaml", "README.yaml"):
            with open(os.path.join(e2, name), "w") as f:
                f.write("mod: X\ndlc: DLC_MOD_X\nruns: []\n")
        ok([os.path.basename(p) for p in suite_paths([e2])] == ["10-lift.yaml"],
           "a folder skips e2e.yaml, _* and README*")
        e2bad = os.path.join(tmp, "e2bad")
        os.makedirs(e2bad)
        with open(os.path.join(e2bad, "10-bad.yaml"), "w") as f:
            f.write("suite: demo\ntitle: t\nsay: [not, a, sentence]\nchecks:\n  - id: c\n    say: 4\n    steps:\n"
                    "      - key: f5\n      - assert: {elapsed: {from: '${nobody}', to: {log: x, since: 'mark:nope'}}, "
                    "expect: 1}\n")
        try:
            load_all([e2bad])
            ok(False, "a bad engine-2 suite fails")
        except SuiteError as e:
            for frag in ("say: a sentence", "check c: say", "f5 is refused", "unknown variable ${nobody}",
                         "since: mark:nope"):
                ok(frag in str(e), f"validation reports '{frag}'")

        # log lines of a mod: LogInternal prefix, times, midnight
        r3 = Runner(fake)
        r3.file = {"id": "t", "doc": {}}
        el = os.path.join(tmp, "e2-DebugLogger.log")
        with open(el, "w") as f:
            f.write("[23:59:58.000 info] before the mark\n")
        r3.logs = Logs(paths=(el, kl))
        r3.marks = {"check": r3.logs.offsets()}
        r3.marks["mark:press"] = r3.marks["check"]
        r3.scan_at, r3.alive_t = list(r3.logs.offsets()), time.time() + 3600
        d = "LogInternal() from MyModLift MyMod_Deck.TheWorld.PersistentLevel.MyModLift_0: "
        with open(el, "a") as f:
            f.write(f"[23:59:59.900 info] {d}Lift: LS_Idle -> LS_Called (the player pressed the button)\n"
                    f"[23:59:59.950 info] {d}Door: DS_Shut -> DS_Open\n"
                    f"[00:00:00.400 info] {d}Lift: LS_Called -> LS_Moving (the doors closed)\n"
                    f"[00:00:17.300 info] {d}Lift: LS_Moving -> LS_Idle (arrived: deck 2)\n")
        ok(message(d + "Door: x\nmore") == "Door: x" and log_match(r"^Door: x$", d + "Door: x")
           and log_match("MyModLift_0", d + "Door: x") and not log_match("^Door", "Other: Door"),
           "a regex matches the whole entry or the mod's words")
        trip = ["^Lift: LS_Idle -> LS_Called ", "^Lift: LS_Called -> LS_Moving ", "^Lift: LS_Moving -> LS_Idle "]
        r3.rec = {}
        got = r3.k_assert_log({"since": "mark:press", "order": trip, "only": "^Lift: LS_"})
        ok(len(got) == 3 and got[2].startswith("Lift: LS_Moving -> LS_Idle"), "order and only pass")
        raises(StepFail, lambda: r3.k_assert_log({"since": "mark:press", "order": [trip[1], trip[0]]}),
               "order: lines out of order")
        raises(StepFail, lambda: r3.k_assert_log({"since": "mark:press", "order": trip[:2], "only": "^Lift: LS_"}),
               "only: one more line of the family")
        ok(len(r3.k_assert_log({"since": "mark:press", "order": trip[:2]})) == 2, "order alone allows later lines")
        raises(StepFail, lambda: r3.k_assert_log({"since": "mark:press", "only": "^Door: "}), "only alone: none allowed")
        # the FLUSH that brings info lines out goes at most once a second
        r3.flushed_t, n0 = 0.0, len(fake.calls)
        for _ in range(5):
            r3.holds({"log": {"regex": "^Lift", "since": "mark:press"}, "expect": 3})
        flushes = lambda: [a for t, a in fake.calls[n0:] if t == "live_console" and a.get("command") == FLUSH]  # noqa: E731
        ok(len(flushes()) == 1, "five log reads in a second: one flush")
        time.sleep(1.5)
        ok(r3.holds({"log": {"regex": "^Lift", "since": "mark:press"}, "expect": 3})[0] and len(flushes()) == 2,
           "a second later: one more flush")
        # elapsed from a key press to a log line, across midnight
        ok(clock("23:59:59.500") == 86399.5 and span(86399.5, 1.25) == 1.75 and span(1.25, 86399.5) == -1.75,
           "midnight wrap")
        raises(StepFail, lambda: clock("noon"), "not a time of day")
        r3.vars = {"press": {"key": "esc", "at_local": "23:59:59.500"}}
        to_none = {"log": "^Lift: LS_Moving -> LS_Idle ", "since": "mark:press"}
        held, v, _ = r3.holds({"elapsed": {"from": "${press}", "to": to_none}, "expect": {"min": 10, "max": 30}})
        ok(held and abs(v - 17.8) < 1e-6, "elapsed from a key press to a log line, across midnight")
        ok(r3.elapsed({"from": {"log": {"regex": "^Lift: LS_Idle", "since": "mark:press"}},
                       "to": "${press.at_local}"}) == -0.4, "elapsed from a log line to a time, before it")
        raises(StepFail, lambda: r3.elapsed({"from": "${press}", "to": {"log": "^never", "since": "mark:press"}}),
               "no matching line, no elapsed")
        # warn bands: the expect passes, the value is outside the band: WARN, with the value seen; say copied
        recs = []
        cond = {"elapsed": {"from": "${press}", "to": to_none}}
        with quiet():
            r3.run_step({"assert": dict(cond, expect={"min": 10, "max": 30}, warn={"min": 15, "max": 17}),
                         "say": "The lift arrives in time."}, {}, 1, 6, "t", recs)
            r3.run_step({"assert": dict(cond, expect={"max": 10}, warn={"min": 15, "max": 17})}, {}, 2, 6, "t", recs)
            r3.run_step({"assert": dict(cond, expect={"min": 10, "max": 30}, warn={"min": 15, "max": 21})},
                        {}, 3, 6, "t", recs)
            r3.run_step({"live_get": {"object": "L.BioPawn_1", "property": "Tag", "expect": "hench_extra",
                                      "warn": "hench_other"}}, {}, 4, 6, "t", recs)
            r3.run_step({"wait_until": {"status": "worldTicks", "expect": {"min": 1}, "warn": {"min": 10},
                                        "timeout": 2}}, {}, 5, 6, "t", recs)
            r3.run_step({"assert_log": {"since": "mark:press", "errors": False, "regex": "^Lift: ", "expect": 3,
                                        "warn": {"max": 2}}}, {}, 6, 6, "t", recs)
        ok([x["status"] for x in recs] == ["WARN", "FAIL", "ok", "WARN", "WARN", "WARN"], "warn bands: WARN, not FAIL")
        ok(recs[0]["seen"] == "17.8" and "warn band min 15 max 17" in recs[0]["expected"]
           and recs[0]["say"] == "The lift arrives in time." and recs[1]["say"] == "", "the seen value and say kept")
        # key: post_key per press, the last press kept, f5 refused before anything is sent
        posts = []

        def fake_key(key, hold_ms):
            posts.append((key, hold_ms))
            return {"key": key, "vk": 27, "scan": 1, "pid": 1, "hwnd": 2, "at_utc": "x",
                    "at_local": f"10:00:0{len(posts)}.000"}
        r3.post_key = fake_key
        with quiet():
            r3.run_step({"key": {"key": "Esc", "times": 2, "gap_ms": 100}, "save_as": "press2",
                         "say": "Esc at level ${level}."}, {"level": 3}, 1, 1, "t", recs)
            ok(recs[-1]["status"] == "ok" and posts == [("esc", 60)] * 2 and r3.vars["press2"]["at_local"] == "10:00:02.000"
               and recs[-1]["say"] == "Esc at level 3.", "key: two presses, save_as keeps the last, say filled")
            r3.run_step({"key": "f5"}, {}, 1, 1, "t", recs)
            ok(recs[-1]["status"] == "FAIL" and "refused" in recs[-1]["detail"] and len(posts) == 2, "key f5 refused")
            slept, mono, real_mono = [], [100.0], time.monotonic
            r3.sleep, time.monotonic = slept.append, lambda: mono[0]
            try:  # a send that takes 0.15 s, then one that takes no time
                r3.post_key = lambda key, hold_ms: mono.__setitem__(0, mono[0] + 0.15) or fake_key(key, hold_ms)
                r3.run_step({"key": {"key": "esc", "times": 2, "gap_ms": 100}}, {}, 1, 1, "t", recs)
                r3.post_key = fake_key
                r3.run_step({"key": {"key": "esc", "times": 2, "gap_ms": 400}}, {}, 1, 1, "t", recs)
            finally:
                del r3.sleep
                time.monotonic = real_mono
            ok(slept == [0.0, 0.4], f"key: gap_ms counts from the start of the press before: {slept}")
            r3.post_key = lambda key, hold_ms: (_ for _ in ()).throw(RuntimeError("no game window"))
            r3.run_step({"key": "esc", "optional": True}, {}, 1, 1, "t", recs)
            ok(recs[-1]["status"] == "WARN" and "did not reach the game" in recs[-1]["detail"], "a key without a window")
        # say in the results: file, check, step
        doc = {"suite": "s", "title": "t", "say": "File at level ${lvl}.",
               "checks": [{"id": "c", "say": "Check say.", "steps": [{"status": None, "say": "Step say."}]}]}
        with quiet():
            fr = r3.run_file({"id": "e", "path": "x", "doc": doc, "vars": {"lvl": 4}, "macros": {}}, doc["checks"])
        ok(fr["say"] == "File at level 4." and fr["checks"][0]["say"] == "Check say."
           and fr["checks"][0]["steps"][0]["say"] == "Step say." and fr["checks"][0]["status"] == "PASS",
           "say copied into the results")
        # screenshots: the game window by its class first, else game_screenshot
        r3.run_dir, r3.install, r3.check_id = os.path.join(tmp, "run-shots"), r"C:\Games\LE", "c"
        r3.run_win, r3.cur, shots, n0 = to_win(r3.run_dir), {"warns": [], "shots": []}, [], len(fake.calls)
        def fake_shot(path, w):
            shots.append((path, w))
            with open(path, "wb") as f:
                f.write(b"\x89PNG")
            return {"path": path, "w": w, "h": 720}
        r3.window_shot = fake_shot
        r3.k_screenshot({"name": "dock"})
        ok(len(shots) == 1 and shots[0][0].endswith("-dock.png") and "window capture" in r3.rec["detail"]
           and not any(t == "game_screenshot" for t, _ in fake.calls[n0:]), "screenshot: the window capture first")
        r3.window_shot = lambda path, w: shots.append((path, w)) or {"path": path, "w": w, "h": 720}
        r3.k_screenshot({"name": "nofile"})
        ok(any(t == "game_screenshot" for t, _ in fake.calls[n0:]) and "wrote no file" in r3.rec["detail"],
           "screenshot: a window capture that wrote no file falls back")
        r3.window_shot = lambda path, w: (_ for _ in ()).throw(RuntimeError("the window is minimized"))
        r3.k_screenshot({"name": "dock2"})
        ok(any(t == "game_screenshot" for t, _ in fake.calls[n0:]) and "minimized" in r3.rec["detail"]
           and len(r3.cur["shots"]) == 3, "screenshot: game_screenshot when the window capture fails")
        # le1_running reads the whole task list; a failed read counts as running
        sv = {"image": "svchost.exe", "pid": 4, "session": "Services", "mem_kb": 1}
        with patched(tasklist_rows=lambda: [sv, {"image": "MassEffect1.exe", "pid": 9, "session": "Console",
                                                 "mem_kb": 1}]):
            ok(le1_running(), "the game in the task list")
        with patched(tasklist_rows=lambda: [sv]):
            ok(not le1_running(), "no game in the task list")
        with patched(tasklist_rows=lambda: (_ for _ in ()).throw(RuntimeError("tasklist failed"))):
            ok(le1_running(), "a failed read counts as running")
        # --require-install: a different install stops the run before any file, exit 2, and the report says so
        ok(parse_require(["DLC_MOD_X=" + "A" * 64]) == {"DLC_MOD_X": "a" * 64}, "--require-install parsed")
        raises(SuiteError, lambda: parse_require(["DLC_MOD_X=abc"]), "--require-install with a short hash")
        summaries, le = [], {"legendaryEditionDir": r"C:\Games\LE", "le1GamePath": r"C:\Games\LE\Game\ME1"}
        fake4, r4 = FakeSession({"le_status": le}), Runner(None)
        r4.new_session = lambda s, record: fake4
        sel = [({"id": "e", "path": "x", "doc": {"suite": "demo", "title": "t", "checks": [{"id": "c", "steps": []}]},
                 "vars": {}, "macros": {}}, [{"id": "c", "steps": []}])]
        args4 = argparse.Namespace(paths=["x"], out=os.path.join(tmp, "out-e2"),
                                   require_install=["DLC_MOD_X=" + "b" * 64])
        printed = io.StringIO()
        with quiet(), patched(le1_running=lambda: True, installed_dlc_sha=lambda dlc, le=None: "a" * 64,
                              plain_summary=lambda run_dir, res: summaries.append((run_dir, res))):
            with contextlib.redirect_stdout(printed):
                code = r4.go(sel, args4, {})
        sent = {t for t, _ in fake4.calls}
        line = "The game does not have the version being tested installed: DLC_MOD_X differs. Nothing was tested."
        ok(code == 2 and summaries and summaries[0][1]["stopped"] == line and summaries[0][1]["exit"] == 2
           and line in printed.getvalue() and not sent & {"live_status", "live_console", "live_call"}
           and summaries[0][1]["install_check"]["ok"] is False, "--require-install mismatch: exit 2, nothing tested")
        with open(os.path.join(r4.run_dir, "report.md")) as f:
            ok(line in f.read(), "report.md says why nothing was tested")
        r5 = Runner(fake)
        with quiet(), patched(installed_dlc_sha=lambda dlc, le=None: "b" * 64):
            r5.check_install({"DLC_MOD_X": "b" * 64})
        ok(r5.install_check["ok"], "--require-install: the same hash goes on")
        with patched(installed_dlc_sha=lambda dlc, le=None: (_ for _ in ()).throw(OSError("no such folder"))):
            raises(NotInstalled, lambda: r5.check_install({"DLC_MOD_X": "b" * 64}), "an unreadable install differs")
        # summary.md: a missing e2e_report warns, and the run's end goes on
        r6 = Runner(fake)
        r6.run_dir = os.path.join(tmp, "run-nosummary")
        os.makedirs(r6.run_dir)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), \
                patched(le1_running=lambda: False,
                        plain_summary=lambda run_dir, res: (_ for _ in ()).throw(ImportError("no e2e_report"))):
            code = r6.finish([], "PASS", argparse.Namespace(paths=[]), None)
        ok(code == 0 and "no summary.md" in err.getvalue()
           and os.path.isfile(os.path.join(r6.run_dir, "results.json")), "no e2e_report: warned, report written")
    print(f"selftest: {passed[0]} checks passed")
    return 0


def on_signal(signum, frame):
    """SIGTERM (a stopped background task) and SIGHUP (a closed terminal) take Ctrl-C's path: ABORTED, then
    keep_ticking off, the plot values and the report. A second signal kills at once, but a save restore and the report
    hold signals until they are done (HoldSignals)."""
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_DFL)
    if signum == signal.SIGHUP:  # no terminal left: printing would raise
        try:
            sys.stdout = sys.stderr = open(os.devnull, "w")
        except OSError:
            pass
    raise KeyboardInterrupt(signal.Signals(signum).name)


def main():
    p = argparse.ArgumentParser(description="Run in-game test suites against LE1 (docs/scenarios.md).")
    p.add_argument("paths", nargs="*", help="suite files or folders")
    p.add_argument("--only", help="comma list of fnmatch patterns on <file id> and <file id>/<check id>")
    p.add_argument("--from", dest="start", help="skip everything before the first file or check matching this")
    p.add_argument("--dry-run", action="store_true", help="validate offline and print the plan")
    p.add_argument("--out", help="report root (Windows or /mnt path)")
    p.add_argument("--unattended", action="store_true", help="checks that need a person become SKIP")
    p.add_argument("--require-install", action="append", metavar="DLC=SHA256",
                   help="before any file, the installed DLC folder must hash to SHA256 (e2e_install.dlc_files), else "
                        "exit 2 and nothing is tested; repeatable")
    p.add_argument("--restore-saves", nargs="?", const="", metavar="BACKUP_DIR", help="restore a save backup, game closed")
    p.add_argument("--selftest", action="store_true", help="check the runner's own logic offline")
    args = p.parse_args()
    try:
        if args.selftest:
            return selftest()
        if args.restore_saves is not None:
            return cmd_restore(args, settings())
        if not args.paths:
            p.print_usage(sys.stderr)
            return 2
        required = parse_require(args.require_install)
        selected = select_checks(load_all(args.paths), args.only, args.start)
        if args.dry_run:
            return dry_run(selected, required)
        s = settings()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, on_signal)
        return Runner(None, args.unattended).go(selected, args, s)
    except SuiteError as e:
        print(f"scenario.py: {e}", file=sys.stderr)
        return 2
    except RestorePending as e:
        print(f"scenario.py: {e}", file=sys.stderr)
        return 4
    except GuardError as e:
        print(f"scenario.py: refused: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
