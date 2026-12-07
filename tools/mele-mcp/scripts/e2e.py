#!/usr/bin/env python3
"""The whole end-to-end test run of one LE1 mod: build it (or take a built one), install it, start the game on each
run's test save, run that run's suites with scenario.py, then put everything back as it was, and write a report.

  e2e.py TESTS_DIR [--checkout PATH] [--build | --dist PATH] [--only IDS] [--runs NAMES] [--out DIR]
         [--template PATH] [--no-reinstall] [--dry-run]
  e2e.py --restore-run RUN_DIR
  e2e.py --selftest

TESTS_DIR holds e2e.yaml (mod, dlc, build {command, dist}, runs [{name, slot, map, suites}], paths relative) and the
suite files. The steps, in this order:
  PREFLIGHT  one run at a time (run.lock), no earlier run left owing a restore (under the store, or named by the
             store's index/, which finds --out runs), the game closed (the whole task list, read alone), the suites
             valid and asking for nothing e2e.py does itself (OWN_FLAGS, OWN_KINDS: refused before any build), the
             mele-mcp server up.
  BUILD      (--build) the mod's build command in the checkout with MELE_BUILD=<build root>/<mod>, a folder OUTSIDE the
             checkout (an untracked folder inside it makes the build's stamp say "dirty"); --dist names a built mod
             folder instead. The artifact is that mod folder; its DLC folder's dlc_files hash names the version.
  SNAPSHOT   Save/ME1 and LauncherConfig.cfg of Documents/BioWare/Mass Effect Legendary Edition copied into
             <run>/world (manifest.json written last), and the md5s of the dev slots in the game folder (read only).
  ARCHIVE    the build installed now, as an M3 mod folder in <store>/before/<mod> (e2e_install.archive_installed).
  INSTALL    mod_install of the artifact, the game closed; the installed DLC folder must then hash as the artifact.
  per run    BOOT (game_cycle on the run's dev slot), RUN (scenario.py on the run's suites, --require-install), CLOSE
             (game_close, only for the game this run started: same process id and start time). A boot waits 20 s
             after the last game exit (the EA app drops a launch that comes sooner), then reads the task list.
  RESTORE    always (finally, Ctrl-C, SIGTERM, SIGHUP): the run's game closed, the saves put back (what differs moves
             to <run>/world-displaced first, nothing is deleted), the archived build installed again and checked.
  REPORT     summary.md in plain words (e2e_report), and the first lines of it printed.
Every change to the game, its install or the saves gets a journal row before it (intent) and after it (done), so
--restore-run RUN_DIR finishes a restore that a killed run never did, and no new run starts while one is owed.

Exit codes: 0 all passed; 1 a check failed; 2 a prerequisite or BLOCKED; 3 aborted; 4 the game is not left as found
(a restore failed or waits). Settings as for scenario.py: the environment, then tools/mele-mcp/build.env (MELE_DOTNET,
MELE_OUT or MELE_DLL, MELE_LE_DIR). The store is E2E_STORE or MELE_E2E_STORE (default %LOCALAPPDATA%\\mele-mcp\\e2e):
runs/<mod>/<yyyymmdd-hhmmss>/ and before/<mod>/. The design: docs/e2e.md.
"""
import argparse
import contextlib
import datetime
import enum
import functools
import glob
import hashlib
import importlib
import io
import json
import ntpath
import math
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:  # python3 -I leaves the script's folder off sys.path
    sys.path.insert(0, HERE)
import scenario  # noqa: E402

SCENARIO = os.path.join(HERE, "scenario.py")
GAME = "LE1"
GAME_IMAGE = "MassEffect1.exe"
EXIT_GAP = 20.0  # seconds between a game exit and the next boot: the EA app drops a launch that comes sooner
# The build folder lives outside the checkout: a folder inside it is an untracked change, so the mod's build.stamp
# would say mod_dirty. MELE_E2E_BUILD overrides the root.
BUILD_ROOT = os.path.expanduser("~/.cache/mele-e2e/build")


def build_dir(mod):
    root = os.environ.get("MELE_E2E_BUILD") or BUILD_ROOT
    return os.path.join(root, re.sub(r"[^a-z0-9]+", "-", str(mod).lower()).strip("-") or "mod")
BUILD_TIMEOUT = 45 * 60
BUILD_AS = 6 * 1024 ** 3  # the build's address-space cap (prlimit), so it cannot take all of WSL's memory
CYCLE_TIMEOUT = 240
INSTALL_TIMEOUT = 180
CLOSE_WAIT = 60
RUN_MINUTES = 90  # a run's suites stop after this long (e2e.yaml timeout: minutes)
CLOCK_SKEW = 120  # seconds of WSL/Windows clock difference tolerated when a start time is compared with ours
OWN_WINDOW = 15 * 60  # a game started this long after a boot intent is likely that boot's (logged, never proof)
LOCK_FRESH = 60  # seconds an empty run.lock counts as held: its maker is between creating it and writing it
INDEX_DIR = "index"
DOCS = ("BioWare", "Mass Effect Legendary Edition")
WORLD = ("Save/ME1", "LauncherConfig.cfg")
MCP_TOOLS = {"le_status", "mod_install", "game_cycle", "game_close", "live_status"}
MCP_READS = {"le_status", "live_status"}  # may be sent again when the server died after the call went out
CONFIG_KEYS = {"mod", "dlc", "build", "runs", "say"}
BUILD_KEYS = {"command", "dist"}
RUN_KEYS = {"name", "slot", "map", "suites", "timeout", "say"}
NAME = re.compile(r"[a-z0-9_-]+")
DLC_NAME = re.compile(r"DLC_[A-Za-z0-9_]+")
MAP_NAME = re.compile(r"[A-Za-z0-9_]+")
RUN_FOLDER = re.compile(r"^run folder: (.+)$")
VERSION_MARK = "does not have the version being tested installed"
LINE_GAME_OPEN = "The game is open. Close it first; the test starts its own game."
LINE_VERSION = "The game does not run the version being tested. Nothing was tested."
LINE_RESTORE = "Run the restore before you play: the test could not put everything back."
LINE_OWN = ("The test files ask for something the end-to-end run does itself (saving, loading or restarting the game), "
            "so nothing was done. Take it out of the test files the details name.")
# What e2e.py does itself (docs/e2e.md, "Writing tests for it"): it starts and closes the game and puts the saves back.
# A suite file that sets one of OWN_FLAGS, or has a step of one of OWN_KINDS (scenario.KINDS' names), is refused
# before anything is built, installed or started.
OWN_FLAGS = ("saves", "cold_start")
OWN_KINDS = ("load", "quickload", "quicksave", "game_cycle", "close_game", "backup_saves", "restore_saves")


class RunState(enum.Enum):
    PREFLIGHT = "PREFLIGHT"
    BUILD = "BUILD"
    SNAPSHOT = "SNAPSHOT"
    ARCHIVE = "ARCHIVE"
    INSTALL = "INSTALL"
    BOOT = "BOOT"
    RUN = "RUN"
    CLOSE = "CLOSE"
    RESTORE = "RESTORE"
    REPORT = "REPORT"
    DONE = "DONE"
    ABORTED = "ABORTED"


S = RunState
# Every state but the last ones can stop into RESTORE (nothing left to do before it) or ABORTED (a signal, a bug).
ALLOWED = {
    None: {S.PREFLIGHT, S.RESTORE},
    S.PREFLIGHT: {S.BUILD, S.SNAPSHOT, S.RESTORE, S.ABORTED},
    S.BUILD: {S.SNAPSHOT, S.RESTORE, S.ABORTED},
    S.SNAPSHOT: {S.ARCHIVE, S.RESTORE, S.ABORTED},
    S.ARCHIVE: {S.INSTALL, S.RESTORE, S.ABORTED},
    S.INSTALL: {S.BOOT, S.RESTORE, S.ABORTED},
    S.BOOT: {S.RUN, S.CLOSE, S.RESTORE, S.ABORTED},
    S.RUN: {S.CLOSE, S.RESTORE, S.ABORTED},
    S.CLOSE: {S.BOOT, S.RESTORE, S.ABORTED},
    S.ABORTED: {S.RESTORE},
    S.RESTORE: {S.REPORT},
    S.REPORT: {S.DONE},
    S.DONE: set(),
}


class Stop(Exception):
    """The run cannot go on. words: the plain reason; code 2 (a prerequisite, BLOCKED) or 3; first: the report's first
    line when this stop has its own; detail: technical lines for the log and the Details part."""

    def __init__(self, words, code=2, first=None, detail=None):
        super().__init__(words)
        self.words, self.code, self.first, self.detail = words, code, first, list(detail or [])


class RunSkip(Exception):
    """One run of e2e.yaml cannot go on (its game did not come up); the runs after it still go."""

    def __init__(self, words, detail=None):
        super().__init__(words)
        self.words, self.detail = words, list(detail or [])


# ---- small helpers ----

def sibling(name):
    """e2e_win, e2e_install or e2e_report, imported when first needed (--dry-run and --selftest need none)."""
    return importlib.import_module(name)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_utc(text):
    """An aware datetime from an ISO 8601 time (Z or an offset; PowerShell's 7-digit fractions too), or None."""
    if not isinstance(text, str) or not text.strip():
        return None
    t = text.strip().replace("Z", "+00:00")
    t = re.sub(r"(\.\d{6})\d+", r"\1", t)
    try:
        d = datetime.datetime.fromisoformat(t)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)


def same_game(proc, booted):
    """Whether a process is the game a boot recorded: the same process id and start time (to the second)."""
    if not proc or not booted or proc.get("pid") is None or proc.get("pid") != booted.get("pid"):
        return False
    a, b = parse_utc(proc.get("start_utc")), parse_utc(booted.get("start_utc"))
    return a is not None and b is not None and abs((a - b).total_seconds()) < 1.5


def started_in(start, intent_utc):
    """Whether a game's start time falls in the window after a boot intent, so that boot may have started it."""
    a, b = parse_utc(start), parse_utc(intent_utc)
    if a is None or b is None:
        return False
    delta = (a - b).total_seconds()
    return -CLOCK_SKEW <= delta <= OWN_WINDOW


def write_json(path, data):
    """A whole JSON file, written beside its target, flushed, then moved over it."""
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, default=str)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-") or "mod"


def is_dirty(value):
    return str(value if value is not None else "").strip().lower() not in ("", "0", "false", "no")


def alive(pid):
    """Whether a WSL process with this id runs an e2e.py (a pid reused by another program is not the holder)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"e2e" in f.read()
    except OSError:
        return True


def restore_line(run_dir):
    return f"python3 -I {shlex.quote(os.path.join(HERE, 'e2e.py'))} --restore-run {shlex.quote(run_dir)}"


def owing_stop(other):
    """The Stop a new run gets while the run folder `other` still owes a restore."""
    return Stop("An earlier test run did not finish putting things back, so this one did not start. Run that restore "
                "first.", first="Run the restore before you play: an earlier test did not put everything back.",
                detail=[f"unfinished run: {scenario.to_win(other)}", f"restore: {restore_line(other)}"])


def run_owes(run_dir):
    """Whether a run folder's journal still owes a restore (False when it has none)."""
    path = os.path.join(run_dir, "journal.jsonl")
    return os.path.isfile(path) and owes(owed(Journal(path).rows()))


# <store>/index/: one file per run naming its folder, so a run made with --out elsewhere is still found while it owes.

def index_add(store, slug_, stamp, run_dir):
    folder = os.path.join(store, INDEX_DIR)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{slug_}-{stamp}-{os.getpid()}.json")
    write_json(path, {"run_dir": run_dir, "created": utc_now()})
    return path


def index_runs(store):
    """[(index file, run folder)] of every run the store's index names."""
    out = []
    for path in sorted(glob.glob(os.path.join(store, INDEX_DIR, "*.json"))):
        run_dir = (read_json(path, {}) or {}).get("run_dir")
        if isinstance(run_dir, str) and run_dir:
            out.append((path, run_dir))
    return out


def index_drop(store, run_dir):
    """Removes the index files of a run that owes nothing any more."""
    for path, other in index_runs(store):
        if os.path.normpath(other) == os.path.normpath(run_dir):
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ---- e2e.yaml ----

def relative(path):
    return isinstance(path, str) and path.strip() and not os.path.isabs(path) \
        and not re.match(r"^[A-Za-z]:|^\\\\|^~", path)


def config_errors(doc, tests_dir):
    """Every problem of an e2e.yaml (shape, names, relative paths, suite files present)."""
    if not isinstance(doc, dict):
        return ["the top level is a mapping"]
    errs = [f"unknown key {k}" for k in doc if k not in CONFIG_KEYS]
    if not isinstance(doc.get("mod"), str) or not doc["mod"].strip():
        errs.append("mod: the mod's name is required")
    if not isinstance(doc.get("dlc"), str) or not DLC_NAME.fullmatch(doc["dlc"]):
        errs.append("dlc: the DLC folder name is required, e.g. DLC_MOD_MyMod")
    if "say" in doc and not isinstance(doc["say"], str):
        errs.append("say: a sentence in plain words")
    build = doc.get("build")
    if build is not None:
        if not isinstance(build, dict):
            errs.append("build: a mapping {command, dist}")
        else:
            errs += [f"build: unknown key {k}" for k in build if k not in BUILD_KEYS]
            if not isinstance(build.get("command"), str) or not build["command"].strip():
                errs.append("build.command: the build command, run in the checkout")
            if not relative(build.get("dist")):
                errs.append("build.dist: the built mod folder, relative to the checkout")
    runs = doc.get("runs")
    if not isinstance(runs, list) or not runs:
        return errs + ["runs: a non-empty list"]
    names = []
    for i, r in enumerate(runs, 1):
        where = f"runs[{i}]"
        if not isinstance(r, dict):
            errs.append(f"{where}: a mapping {{name, slot, map, suites}}")
            continue
        errs += [f"{where}: unknown key {k}" for k in r if k not in RUN_KEYS]
        name = r.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            errs.append(f"{where}: name is required, [a-z0-9_-]+")
        elif name in names:
            errs.append(f"{where}: the name {name} is used twice")
        names.append(name)
        slot = r.get("slot")
        if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot <= 9999:
            errs.append(f"{where}: slot is the dev save slot number (BioSaveGame<n>)")
        if not isinstance(r.get("map"), str) or not MAP_NAME.fullmatch(r["map"]):
            errs.append(f"{where}: map is the map the save loads, e.g. BIOA_ICE00")
        if "timeout" in r and (not isinstance(r["timeout"], (int, float)) or isinstance(r["timeout"], bool)
                               or r["timeout"] <= 0):
            errs.append(f"{where}: timeout is in minutes, more than 0")
        if "say" in r and not isinstance(r["say"], str):
            errs.append(f"{where}: say is a sentence in plain words")
        suites = r.get("suites")
        if not isinstance(suites, list) or not suites:
            errs.append(f"{where}: suites is a non-empty list of suite files")
            continue
        for s in suites:
            if not relative(s):
                errs.append(f"{where}: suite {s!r} is a path relative to the tests folder")
            elif os.path.basename(s).startswith("_"):
                errs.append(f"{where}: {s} starts with _, so it is an include, not a suite")
            elif not os.path.isfile(os.path.join(tests_dir, s)):
                errs.append(f"{where}: no suite file {s} in the tests folder")
    return errs


def own_steps(f):
    """Detail lines, one per thing a loaded suite file (scenario.load_file) asks for that e2e.py does itself: a flag of
    OWN_FLAGS set, or a step of OWN_KINDS in its setup, any check's steps or cleanup, or its teardown, with the macros
    they use inlined by scenario.flatten (a macro no list uses never runs, so it is not counted). [] when none."""
    doc = f["doc"]
    out = [f"{f['path']}: {k}: {doc[k]!r}" for k in OWN_FLAGS if doc.get(k)]
    lists = scenario.all_steps(f)
    # all_steps puts the macros last. They are left out by position, not by their "macros." label: a check may have
    # the id macros, and its steps and cleanup run.
    for where, steps in lists[:len(lists) - len(f["macros"])]:
        if not isinstance(steps, list):
            continue
        try:
            flat = scenario.flatten(steps, f["macros"])
        except scenario.SuiteError:
            continue  # an unknown or looping macro: scenario.load_all refuses the file itself
        for i, (step, _) in enumerate(flat, 1):
            try:
                kind = scenario.split_step(step)[0]
            except scenario.SuiteError:
                continue
            if kind in OWN_KINDS:
                via = "" if any(step is s for s in steps) else " (inside a macro)"
                out.append(f"{f['path']}: {where} step {i}: {kind}{via}")
    return out


def refuse_own(files):
    """Stop when one of these loaded suite files asks for what e2e.py does itself; every such file, check and step
    kind is named in the detail."""
    lines = []
    for f in files:
        lines += [line for line in own_steps(f) if line not in lines]  # a file in two runs is named once
    if lines:
        raise Stop(LINE_OWN, first=LINE_OWN, detail=lines + [f"refused: {', '.join(OWN_FLAGS)} and the steps {', '.join(OWN_KINDS)} "
                                             "(docs/e2e.md, Writing tests for it)"])


def load_config(tests_dir):
    path = os.path.join(tests_dir, "e2e.yaml")
    if not os.path.isfile(path):
        raise Stop("The tests folder has no test settings file, so nothing was done.", detail=[f"no {path}"])
    try:
        doc = scenario.read_doc(path)
    except scenario.SuiteError as e:
        raise Stop("The test settings file could not be read, so nothing was done.", detail=[str(e)])
    errs = config_errors(doc, tests_dir)
    if errs:
        raise Stop("The test settings file has mistakes, so nothing was done.", detail=[f"{path}: {e}" for e in errs])
    return doc


# ---- the journal ----

class Journal:
    """<run>/journal.jsonl: one row before each change to the game, its install or the saves (intent) and one after
    it (done), each flushed and fsynced. A torn last line (a killed run) is skipped when read."""

    def __init__(self, path):
        self.path, self.last_utc = path, None
        self.seq = max((r.get("seq", 0) for r in self.rows()), default=0)

    def rows(self):
        try:
            with open(self.path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            return []
        out = []
        for line in data.split(b"\n"):
            try:
                row = json.loads(line) if line.strip() else None
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("kind") in ("intent", "done") and isinstance(row.get("seq"), int):
                out.append(row)
        return out

    def write(self, row):
        line = (json.dumps(row, default=str) + "\n").encode("utf-8")
        with open(self.path, "a+b") as f:
            f.seek(0, os.SEEK_END)
            if f.tell():
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":  # a torn line before: end it, so this row stands alone
                    line = b"\n" + line
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

    def intent(self, op, **args):
        self.seq += 1
        self.last_utc = utc_now()
        self.write({"seq": self.seq, "kind": "intent", "op": op, "utc": self.last_utc, "args": args})
        return self.seq

    def done(self, ref, op, **result):
        self.seq += 1
        self.write({"seq": self.seq, "kind": "done", "ref": ref, "op": op, "utc": utc_now(), "result": result})


def owed(rows):
    """What a journal still owes, from its rows in order: {"game": the last boot ({"intent", "done"}) with no close
    done after it, "world": the snapshot to put back (once a game was booted after it, until a world_restore is done),
    "install": {"archive": the archive row's result} while an install has no reinstall or keep_install done after it}.
    An intent with no done row counts as done-or-not: owed until something proves otherwise."""
    results = {r["ref"]: r.get("result") or {} for r in rows if r["kind"] == "done"}
    game = snapshot = archive = install = None
    booted = False
    for r in rows:
        if r["kind"] != "intent":
            continue
        op, out = r.get("op"), results.get(r["seq"])
        if op == "snapshot" and out and out.get("ok"):
            snapshot = out
        elif op == "archive" and out and out.get("ok"):
            archive = out
        elif op == "boot":
            game, booted = {"intent": r, "done": out}, True
        elif op == "close" and out and out.get("closed"):
            game = None
        elif op == "install":
            install = True
        elif op in ("reinstall", "keep_install") and out and out.get("ok"):
            install = None
        elif op == "world_restore" and out and out.get("ok"):
            booted = False
    return {"game": game, "world": snapshot if snapshot and booted else None,
            "install": {"archive": archive} if install else None}


def owes(need):
    return any(v is not None for v in need.values())


# ---- the saves: snapshot and restore ----

def world_files(docs):
    """The rel paths ('/' separators) of every file of WORLD under docs now."""
    out = []
    for item in WORLD:
        path = os.path.join(docs, *item.split("/"))
        if os.path.isdir(path):
            for d, _, names in os.walk(path):
                out += [os.path.relpath(os.path.join(d, n), docs).replace(os.sep, "/") for n in names]
        elif os.path.lexists(path):
            out.append(item)
    return sorted(out)


def world_dirs(docs):
    out = []
    for item in WORLD:
        path = os.path.join(docs, *item.split("/"))
        if os.path.isdir(path):
            out.append(item)
            for d, subs, _ in os.walk(path):
                out += [os.path.relpath(os.path.join(d, s), docs).replace(os.sep, "/") for s in subs]
    return sorted(out)


def snap_world(docs, dest):
    """Copies every file of WORLD under docs into dest (dest.tmp until done), checks each copy against its original,
    writes manifest.json last, then renames dest.tmp to dest: a world folder with a manifest is a whole one."""
    tmp = dest + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    entries = []
    for rel in world_files(docs):
        src, dst = os.path.join(docs, rel), os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        for attempt in (1, 2):
            want = sha256(src)
            shutil.copy2(src, dst)
            if sha256(dst) == want:
                break
            if attempt == 2:
                raise ValueError(f"the copy of {rel} differs from the original twice")
        st = os.stat(src)
        entries.append({"rel": rel, "size": os.path.getsize(dst), "sha256": want, "mtime_ns": st.st_mtime_ns})
    items = {item: "dir" if os.path.isdir(os.path.join(docs, *item.split("/")))
             else "file" if os.path.isfile(os.path.join(docs, *item.split("/"))) else "missing" for item in WORLD}
    man = {"created": utc_now(), "docs": docs, "items": items, "dirs": world_dirs(docs), "files": entries}
    write_json(os.path.join(tmp, "manifest.json"), man)
    if os.path.exists(dest):
        shutil.rmtree(dest)
    os.rename(tmp, dest)
    return man


def restore_world(world, docs, away):
    """Puts the snapshot in world back into docs (the game closed). A file the snapshot does not have, or one that
    differs from it, moves to away first (nothing is deleted); the snapshot's copy is written beside its target, then
    moved over it. Folders that appeared and are empty now go. Returns {ok, restored, displaced, mismatch}."""
    man = read_json(os.path.join(world, "manifest.json"))
    if not isinstance(man, dict) or not isinstance(man.get("files"), list):
        raise ValueError(f"{world} has no readable manifest.json: the snapshot is not whole")
    known = {e["rel"]: e for e in man["files"]}
    restored, displaced = [], []

    def displace(rel):
        dst = os.path.join(away, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(os.path.join(docs, rel), dst)
        displaced.append(rel)

    for rel in world_files(docs):
        if rel not in known:
            displace(rel)
    for rel, e in sorted(known.items()):
        target = os.path.join(docs, rel)
        if os.path.isfile(target) and os.path.getsize(target) == e["size"] and sha256(target) == e["sha256"]:
            continue
        if os.path.lexists(target):
            displace(rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + ".e2e-tmp"
        try:
            shutil.copy2(os.path.join(world, rel), tmp)
            os.replace(tmp, target)
        finally:  # a copy that failed part-way leaves no temp file in the user's saves
            if os.path.lexists(tmp):
                with contextlib.suppress(OSError):
                    os.remove(tmp)
        restored.append(rel)
    keep = set(man.get("dirs") or [])
    for rel in sorted(world_dirs(docs), key=lambda r: -r.count("/")):
        if rel not in keep:
            with contextlib.suppress(OSError):
                os.rmdir(os.path.join(docs, rel))
    now = world_files(docs)
    mismatch = sorted(set(now) ^ set(known)) + [r for r in sorted(known) if r in now
                                                 and sha256(os.path.join(docs, r)) != known[r]["sha256"]]
    return {"ok": not mismatch, "restored": restored, "displaced": displaced, "mismatch": mismatch}


# ---- child processes ----

def stream(proc, prefix, log_path, timeout, out, on_line=None, int_group=False):
    """Prints a child's output lines as they come (prefix before each) and copies them to log_path; returns its exit
    code, or None when it ran past timeout seconds. A Ctrl-C (or the timeout) sends it SIGINT once (its whole process
    group when int_group) and lets it finish its own clean-up for up to 120 s, then kills it; the Ctrl-C then goes on
    up as KeyboardInterrupt. on_line(text) sees every line (and may raise KeyboardInterrupt, as --selftest does)."""
    fd, buf = proc.stdout.fileno(), b""
    deadline, state = time.time() + timeout, {"why": None, "at": None}

    def interrupt(why):
        if state["at"] is not None:
            return
        state.update(why=why, at=time.time())
        try:
            os.killpg(proc.pid, signal.SIGINT) if int_group else os.kill(proc.pid, signal.SIGINT)
        except (ProcessLookupError, PermissionError):
            pass

    def kill():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)

    log = open(log_path, "ab")
    try:
        while True:
            try:
                if time.time() > deadline:
                    interrupt("timeout")
                if state["at"] is not None and time.time() > state["at"] + 120:
                    kill()
                if not select.select([fd], [], [], 1.0)[0]:
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                log.write(chunk)
                log.flush()
                buf += chunk
                while b"\n" in buf:
                    line, _, buf = buf.partition(b"\n")
                    text = line.decode("utf-8", "replace").rstrip("\r")
                    out(prefix + text)
                    if on_line:
                        on_line(text)
            except KeyboardInterrupt:
                interrupt("interrupt")
        if buf.strip():
            out(prefix + buf.decode("utf-8", "replace").rstrip())
    except KeyboardInterrupt:  # outside the read loop: the child is told all the same
        interrupt("interrupt")
    finally:
        log.close()
    while True:
        try:
            left = 30 if state["at"] is None else max(1.0, state["at"] + 120 - time.time())
            code = proc.wait(timeout=left)
            break
        except subprocess.TimeoutExpired:
            kill()
            code = proc.wait()
            break
        except KeyboardInterrupt:
            interrupt("interrupt")
    if state["why"] == "interrupt":
        raise KeyboardInterrupt("Ctrl-C")
    return None if state["why"] == "timeout" else code


# ---- mele-mcp ----

class McpSession(scenario.Session):
    """scenario.Session whose server runs in its own process group: a Ctrl-C typed in the terminal reaches e2e.py
    (which then restores) but must not end a server in the middle of mod_install or game_close."""

    def start(self):
        popen = subprocess.Popen
        subprocess.Popen = functools.partial(popen, start_new_session=True)
        try:
            super().start()
        finally:
            subprocess.Popen = popen


class Mcp:
    """The mele-mcp server, started on first use and closed before scenario.py runs (one client on the bridge pipe
    at a time). Only MCP_TOOLS go through. A call the server may have run is never sent twice, but reads are."""

    def __init__(self, s, record):
        self.s, self.record, self.sess = s, record, None

    def ensure(self):
        if self.sess is None:
            self.sess = McpSession(self.s, self.record)
        elif self.sess.spent or self.sess.proc is None or self.sess.proc.poll() is not None:
            self.sess.close()
            self.sess.start()

    def tools(self):
        self.ensure()
        return set(self.sess.tools)

    def call(self, tool, args, timeout):
        if tool not in MCP_TOOLS:
            raise scenario.GuardError(f"tool {tool} is not on e2e.py's list")
        entry, t0 = {"t": scenario.now_iso(), "tool": tool, "args": args}, time.time()
        try:
            for attempt in (1, 2):
                try:
                    self.ensure()
                except scenario.SuiteError as e:
                    raise scenario.ToolError(f"mele-mcp did not start: {e}")
                try:
                    result = self.sess.rpc("tools/call", {"name": tool, "arguments": args}, timeout + 30)
                    break
                except scenario.ServerDead as e:
                    self.sess.spent = True
                    sent = not isinstance(e, scenario.NotSent)
                    if attempt == 2 or (sent and tool not in MCP_READS):
                        raise scenario.ToolError(f"mele-mcp: {e}" + (f" after {tool} was sent, so it may have run"
                                                                     if sent else ""))
                except BaseException:
                    self.sess.spent = True  # a Ctrl-C while waiting: its reply would reach no one
                    raise
            text = "".join(b.get("text", "") for b in result.get("content", []))
            try:
                value = json.loads(text)
            except ValueError:
                value = text
            if result.get("isError"):
                raise scenario.ToolError(text)
            entry.update(ok=True, result=value)
            return value
        except scenario.ToolError as e:
            entry.update(ok=False, error=str(e))
            raise
        finally:
            entry["ms"] = int((time.time() - t0) * 1000)
            self.record(entry)

    def close(self):
        if self.sess is not None:
            self.sess.close()
            self.sess = None


# ---- what the run does to the machine (--selftest swaps in FakeDeps) ----

class Deps:
    def __init__(self, s):
        self.s, self._local, self._le = s, None, None

    def tasklist(self):
        return sibling("e2e_win").full_tasklist()

    def processes(self):
        return sibling("e2e_win").game_processes(GAME_IMAGE)

    def documents(self):
        return scenario.documents()

    def le_dir(self):
        if self._le is None:
            self._le = sibling("e2e_install").le_dir()
        return self._le

    def dlc_dir(self, dlc):
        return sibling("e2e_install").dlc_dir(dlc, self.le_dir())

    def dlc_files(self, folder):
        return sibling("e2e_install").dlc_files(folder)

    def mod_dlcs(self, folder):
        return sibling("e2e_install").mod_dlcs(folder)

    def archive(self, installed, template, dest):
        return sibling("e2e_install").archive_installed(installed, template, dest)

    def read_stamp(self, path):
        return sibling("e2e_install").read_stamp(path)

    def md5(self, path):
        return sibling("e2e_install").md5(path)

    def summary(self, run_dir, res, pipeline):
        return sibling("e2e_report").write_summary(run_dir, res, pipeline=pipeline)

    def mcp(self, record):
        return Mcp(self.s, record)

    def localappdata(self):
        """%LOCALAPPDATA% as a WSL path, asked once (default_out is %LOCALAPPDATA%\\mele-mcp\\server)."""
        if self._local is None:
            try:
                self._local = scenario.to_wsl(ntpath.dirname(ntpath.dirname(scenario.default_out())))
            except SystemExit as e:  # default_out's own way to say it found none
                raise RuntimeError(str(e))
        return self._local

    def lock_path(self):
        return os.path.join(self.localappdata(), "mele-mcp", "e2e", "run.lock")

    def store(self):
        raw = os.environ.get("E2E_STORE") or self.s.get("MELE_E2E_STORE")
        return scenario.to_wsl(raw) if raw else os.path.join(self.localappdata(), "mele-mcp", "e2e")

    def now(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)

    def popen(self, args, cwd=None, env=None):
        return subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)

    def scenario_cmd(self):
        return [sys.executable, "-I", SCENARIO]


# ---- the pipeline ----

class Pipeline:
    def __init__(self, args, deps):
        self.args, self.d = args, deps
        self.state, self.history, self.resumed = None, [], False
        self.tests = os.path.abspath(scenario.to_wsl(args.tests_dir)) if getattr(args, "tests_dir", None) else None
        self.cfg, self.plans, self.runs = None, [], []
        self.problems, self.details, self.codes = [], [], []
        self.first, self.aborted, self.build, self.install_verified = None, None, None, None
        self.restore = {"saves": "not run", "install": "not run", "game_closed": None}
        self.restore_left, self.booted = False, False
        self.run_dir = self.journal = self.lock = self.mcp = self.store = self.slug = self.le = None
        self.artifact = self.artifact_sha = self.checkout = None
        self.no_reinstall = bool(getattr(args, "no_reinstall", False))
        self.only = getattr(args, "only", None)
        self.last_exit, self.code, self.stamp, self.finished = None, None, None, False

    # -- output and records --

    def say(self, text):
        line = f"{time.strftime('%H:%M:%S')} {text}"
        self.out(line)
        if self.run_dir:
            with contextlib.suppress(OSError):
                with open(os.path.join(self.run_dir, "e2e.log"), "a", encoding="utf-8") as f:
                    f.write(line + "\n")

    def out(self, line):
        with contextlib.suppress(OSError, ValueError):  # a closed terminal (SIGHUP)
            print(line, flush=True)

    def problem(self, words):
        if words and words not in self.problems:
            self.problems.append(words)

    def detail(self, *lines):
        for line in lines:
            if line and line not in self.details:
                self.details.append(line)
                self.say(f"  details: {line}")

    def record(self, entry):
        if not self.run_dir:
            return
        with contextlib.suppress(OSError):
            with open(os.path.join(self.run_dir, "calls.jsonl"), "a", encoding="utf-8") as f:
                text = {k: v if len(json.dumps(v, default=str)) <= 4000 else json.dumps(v, default=str)[:4000]
                        for k, v in entry.items()}
                f.write(json.dumps(text, default=str) + "\n")

    def log_error(self):
        with contextlib.suppress(OSError):
            with open(os.path.join(self.run_dir, "errors.log"), "a", encoding="utf-8") as f:
                f.write(f"{utc_now()}\n{traceback.format_exc()}\n")

    # -- the state --

    def go_state(self, new):
        """The one place the run's state changes: checks the transition (a resumed run may go to RESTORE from any
        state), then rewrites state.json."""
        if new not in ALLOWED[self.state] and not (self.resumed and new is S.RESTORE):
            raise RuntimeError(f"run state {self.state.name if self.state else None} -> {new.name} is not allowed")
        self.resumed = False
        self.state = new
        self.history.append([new.name, utc_now()])
        self.save_state()

    def save_state(self):
        if not self.run_dir:
            return
        write_json(os.path.join(self.run_dir, "state.json"), {
            "state": self.state.name if self.state else None, "history": self.history, "pid": os.getpid(),
            "mod": (self.cfg or {}).get("mod"), "runs": self.runs, "codes": self.codes, "code": self.code,
            "aborted": self.aborted, "build": self.build, "install_verified": self.install_verified,
            "restore": self.restore, "problems": self.problems, "details": self.details})

    def abort(self, why):
        self.aborted = self.aborted or why
        if self.state not in (S.ABORTED, S.RESTORE, S.REPORT, S.DONE):
            self.go_state(S.ABORTED)

    # -- the run --

    def run(self):
        """The whole run; returns the exit code. The restore and the report run on every way out."""
        self.cfg = load_config(self.tests)
        self.make_run_dir()
        try:
            try:
                self.preflight()
                self.get_artifact()
                self.snapshot()
                self.archive()
                self.install()
                self.do_runs()
            except Stop as e:
                self.stopped(e)
            except KeyboardInterrupt as e:
                self.say("Stopped by Ctrl-C or a stop signal: putting everything back now.")
                self.abort(str(e) or "Ctrl-C")
            except Exception as e:  # e2e.py's own bug: the restore still runs
                self.log_error()
                self.problem("The test program itself hit an error, so the run stopped early.")
                self.detail(f"{type(e).__name__}: {e} (errors.log)")
                self.abort(f"{type(e).__name__}: {e}")
        finally:
            _signals["n"] = max(_signals["n"], 1)  # from here on a signal never raises: the restore must run
            held = None
            for attempt in (1, 2):
                try:
                    with scenario.HoldSignals() as held:
                        self.finish()
                    break
                except KeyboardInterrupt:  # it came before HoldSignals took over: finish again (it is idempotent)
                    self.aborted = self.aborted or "Ctrl-C"
            if held is not None and held.got:
                self.say("A stop signal came while things were being put back; it waited for that to end.")
            self.close_mcp()  # the restore is done with it; closed while the lock is still held
            if self.lock:
                with contextlib.suppress(Exception):
                    self.lock.release()
        return self.code

    def close_mcp(self):
        """Closes the last mele-mcp session, errors suppressed (it runs on every way out of a run or restore)."""
        if self.mcp is not None:
            with contextlib.suppress(Exception):
                self.mcp.close()

    def stopped(self, e):
        self.codes.append(e.code)
        self.problem(e.words)
        if e.first and not self.first:
            self.first = e.first
        self.say(e.words)
        self.detail(*e.detail)
        if e.code == 3:
            self.abort(e.words)

    def make_run_dir(self):
        self.slug = slug(self.cfg["mod"])
        try:
            self.store = self.d.store()
            self.le = self.d.le_dir()
        except Exception as e:
            raise Stop("The game folder or the test's own folder is not known, so nothing was done.",
                       detail=[f"{type(e).__name__}: {e}"])
        root = scenario.to_wsl(self.args.out) if self.args.out else os.path.join(self.store, "runs", self.slug)
        for path in (root, self.store):
            try:
                scenario.assert_writable(path, scenario.to_win(self.le))
            except scenario.GuardError as e:
                raise Stop("The test's folders would be inside the game folder, so nothing was done.", detail=[str(e)])
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for n in range(1, 100):
            path = os.path.join(root, stamp if n == 1 else f"{stamp}-{n}")
            try:
                os.makedirs(path)
                break
            except FileExistsError:
                continue
        self.run_dir, self.stamp = path, os.path.basename(path)
        self.journal = Journal(os.path.join(path, "journal.jsonl"))
        write_json(os.path.join(path, "run.json"), {
            "created": utc_now(), "mod": self.cfg["mod"], "dlc": self.cfg["dlc"], "slug": self.slug,
            "tests_dir": self.tests, "store": self.store, "no_reinstall": self.no_reinstall, "only": self.only,
            "runs": getattr(self.args, "runs", None), "argv": sys.argv[1:]})
        self.go_state(S.PREFLIGHT)

    # -- PREFLIGHT --

    def preflight(self):
        self.say(f"Getting ready to test {self.cfg['mod']}. The run folder is {scenario.to_win(self.run_dir)}")
        try:
            self.lock = RunLock(self.d.lock_path())
        except Exception as e:
            raise Stop("The test could not find the folder for its own files, so nothing was done.",
                       detail=[f"lock: {type(e).__name__}: {e}"])
        self.lock.take(self.run_dir)
        self.check_left_behind()
        try:  # before any change: a later run finds this one through the store even with --out elsewhere
            index_add(self.store, self.slug, self.stamp, self.run_dir)
        except OSError as e:
            raise Stop("The test could not write its own files, so nothing was done.", detail=[f"index: {e}"])
        self.say("Checking that the game is closed ...")
        if self.games():
            raise Stop(LINE_GAME_OPEN, first=LINE_GAME_OPEN)
        self.plans = self.select()
        self.mcp = self.d.mcp(self.record)
        try:
            missing = sorted(MCP_TOOLS - self.mcp.tools())
            if missing:
                raise Stop("The test tools are too old for this test, so nothing was done.",
                           detail=[f"mele-mcp has no {', '.join(missing)}: deploy it first"])
            le = self.mcp.call("le_status", {}, 120)
        except (scenario.ToolError, scenario.SuiteError, scenario.GuardError) as e:
            raise Stop("The test tools did not start, so nothing was done.", detail=[f"mele-mcp: {e}"])
        server_le = (le or {}).get("legendaryEditionDir") if isinstance(le, dict) else None
        if server_le and ntpath.normpath(scenario.to_win(server_le)).casefold() != \
                ntpath.normpath(scenario.to_win(self.le)).casefold():
            raise Stop("The test tools and this script look at two different game folders, so nothing was done.",
                       detail=[f"mele-mcp: {server_le}; MELE_LE_DIR: {scenario.to_win(self.le)}"])
        checks = sum(len(c) for p in self.plans for _, c in p["chosen"])
        # Measured on Galaxy Map Normandy, 2026-12-07: build 0.4 min, saves and installs 0.2, each game start (the 20 s
        # gap, boot, close) about 1, each check about 0.3 (64 checks over four starts: 23 minutes). Each is rounded up.
        minutes = math.ceil((1 if getattr(self.args, "build", False) else 0) + 1 + 1.5 * len(self.plans) + 0.35 * checks)
        self.say(f"Plan: {len(self.plans)} game start(s) ({', '.join(p['run']['name'] for p in self.plans)}), "
                 f"{checks} checks, about {minutes} minutes.")

    def check_left_behind(self):
        """Refuses while an earlier run still owes a restore: its journal says what. The runs are those under the
        store, beside this run folder, and every run the store's index names (--out elsewhere). Index files of runs
        that owe nothing, or whose folder is gone, are removed (the lock is held, so no other run is going on)."""
        roots = {os.path.join(self.store, "runs", "*", "*"), os.path.join(os.path.dirname(self.run_dir), "*")}
        others = [os.path.dirname(p) for pattern in sorted(roots)
                  for p in sorted(glob.glob(os.path.join(pattern, "journal.jsonl")))]
        for path, other in index_runs(self.store):
            if not os.path.isdir(other) or not run_owes(other):
                with contextlib.suppress(FileNotFoundError):
                    os.remove(path)
            else:
                others.append(other)
        for other in others:
            if os.path.normpath(other) != os.path.normpath(self.run_dir) and run_owes(other):
                raise owing_stop(other)

    def games(self, tries=3):
        """The MassEffect1.exe rows of the whole task list, read alone; Stop when the list cannot be trusted."""
        last = None
        for i in range(tries):
            try:
                rows = self.d.tasklist()
                return [r for r in rows if str(r.get("image", "")).casefold() == GAME_IMAGE.casefold()]
            except Exception as e:  # e2e_win.EnvError, or a process ended by a Ctrl-C
                last = e
                if i < tries - 1:
                    self.d.sleep(2)
        raise Stop("The computer did not answer when asked which programs run, so the test did not go on.",
                   detail=[f"tasklist: {type(last).__name__}: {last}"])

    def games_soft(self):
        try:
            return self.games()
        except Stop as e:
            self.detail(*e.detail)
            return None

    def processes(self):
        for i in range(3):
            try:
                return list(self.d.processes())
            except Exception as e:
                if i == 2:
                    self.detail(f"game process list: {type(e).__name__}: {e}")
                    return None
                self.d.sleep(2)

    def select(self, refuse=True):
        """[{run, paths, chosen}] for the runs asked (--runs) with at least one check --only keeps. With refuse, a
        chosen file that asks for what e2e.py does itself (refuse_own) stops the run, before anything is built."""
        wanted = [n.strip() for n in (getattr(self.args, "runs", None) or "").split(",") if n.strip()]
        names = [r["name"] for r in self.cfg["runs"]]
        unknown = [n for n in wanted if n not in names]
        if unknown:
            raise Stop("A run asked for is not in the test settings, so nothing was done.",
                       detail=[f"unknown run {', '.join(unknown)}; runs: {', '.join(names)}"])
        plans = []
        for r in self.cfg["runs"]:
            if wanted and r["name"] not in wanted:
                continue
            paths = [os.path.join(self.tests, s) for s in r["suites"]]
            try:
                files = scenario.load_all(paths)
            except scenario.SuiteError as e:
                raise Stop("The test files have mistakes, so nothing was done.", detail=str(e).splitlines())
            try:
                chosen = scenario.select_checks(files, self.only, None)
            except scenario.SuiteError as e:
                if "no check selected" in str(e):
                    self.say(f"The {r['name']} tests: none matches what was asked, so they are left out.")
                    continue
                raise Stop("The test files have mistakes, so nothing was done.", detail=[f"{r['name']}: {e}"])
            plans.append({"run": r, "paths": paths, "chosen": chosen})
        if not plans:
            raise Stop("No test matches what was asked, so nothing was done.")
        if refuse:
            refuse_own([f for p in plans for f, _ in p["chosen"]])
        return plans

    # -- BUILD: the artifact --

    def git(self, *args):
        try:
            return subprocess.run(["git", "-C", self.checkout, *args], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=30, check=True).stdout.decode().strip()
        except (OSError, subprocess.SubprocessError):
            return None

    def find_checkout(self):
        if getattr(self.args, "checkout", None):
            return os.path.abspath(scenario.to_wsl(self.args.checkout))
        try:
            return subprocess.run(["git", "-C", self.tests, "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=30, check=True).stdout.decode().strip() or None
        except (OSError, subprocess.SubprocessError):
            return None

    def stamp_file(self, folder):
        for path in (os.path.join(folder, "build.stamp"), os.path.join(os.path.dirname(folder), "build.stamp")):
            if os.path.isfile(path):
                return path
        return None

    def get_artifact(self):
        b = self.cfg.get("build") or {}
        self.checkout = self.find_checkout()
        if getattr(self.args, "build", False):
            self.go_state(S.BUILD)
            folder = self.run_build(b)
        elif getattr(self.args, "dist", None):
            folder = self.dist_folder(os.path.abspath(scenario.to_wsl(self.args.dist)), b.get("dist"))
        else:
            folder = self.built_folder(b.get("dist"))
        self.artifact = os.path.abspath(folder)
        dlc = self.cfg["dlc"]
        try:
            dlcs = self.d.mod_dlcs(self.artifact)
        except Exception as e:
            raise Stop("The mod folder to test is not complete, so nothing was installed or tested.",
                       detail=[f"{self.artifact}: {type(e).__name__}: {e}"])
        if dlc not in dlcs or not os.path.isdir(os.path.join(self.artifact, dlc)):
            raise Stop("The mod folder to test does not hold the mod's game folder, so nothing was installed or "
                       "tested.", detail=[f"{self.artifact}: no {dlc} (moddesc.ini installs {', '.join(dlcs)})"])
        files = self.d.dlc_files(os.path.join(self.artifact, dlc))
        self.artifact_sha = files["sha256"]
        stamp_path = self.stamp_file(self.artifact)
        stamp = self.d.read_stamp(stamp_path) if stamp_path else {}
        branch = self.git("rev-parse", "--abbrev-ref", "HEAD") if self.checkout else None
        commit = stamp.get("mod_commit") or (self.git("rev-parse", "HEAD") if self.checkout else None)
        self.build = {"mod": self.cfg["mod"], "ref": branch, "mod_commit": commit,
                      "mod_dirty": stamp.get("mod_dirty") if stamp else None, "dlc_sha256": self.artifact_sha}
        self.save_state()
        self.say(f"The version to test: {branch or 'unknown branch'}, commit {(commit or 'unknown')[:8]}"
                 + (", with changes not committed" if is_dirty(stamp.get("mod_dirty")) else "")
                 + f"; {files['count']} files.")
        self.detail(f"artifact {scenario.to_win(self.artifact)}; {dlc} sha256 {self.artifact_sha}"
                    + (f"; stamp {stamp_path}" if stamp_path else "; no build.stamp"))

    def run_build(self, b):
        if not b.get("command") or not b.get("dist"):
            raise Stop("The test settings do not say how to build the mod, so nothing was done.")
        if not self.checkout:
            raise Stop("The project folder to build is not known, so nothing was done.",
                       detail=["give --checkout, or keep the tests folder inside the mod's git repo"])
        bdir = build_dir(self.cfg["mod"])
        os.makedirs(bdir, exist_ok=True)
        env = dict(os.environ, MELE_BUILD=bdir, OPENBLAS_NUM_THREADS="1", MALLOC_ARENA_MAX="2")
        cmd = ["bash", "-c", b["command"]]
        if shutil.which("prlimit"):
            cmd = ["prlimit", f"--as={BUILD_AS}"] + cmd
        self.say("Building the mod (a few minutes) ...")
        t0 = time.time()
        log = os.path.join(self.run_dir, "build.log")
        proc = self.d.popen(cmd, cwd=self.checkout, env=env)
        code = stream(proc, "  build | ", log, BUILD_TIMEOUT, self.out, int_group=True)
        if code is None:
            raise Stop(f"The build did not end within {BUILD_TIMEOUT // 60} minutes, so nothing was installed or "
                       "tested.", detail=[f"build log: {scenario.to_win(log)}"])
        if code != 0:
            raise Stop("The build failed, so nothing was installed or tested.",
                       detail=[f"build exit {code}; log {scenario.to_win(log)}"])
        for folder in (os.path.join(bdir, b["dist"]), os.path.join(self.checkout, b["dist"])):
            stamp = self.stamp_file(folder)
            if os.path.isfile(os.path.join(folder, "moddesc.ini")) and stamp and os.path.getmtime(stamp) >= t0 - 5:
                return folder
        raise Stop("The build ended without a finished mod folder, so nothing was installed or tested.",
                   detail=[f"no {b['dist']} with a fresh build.stamp under {bdir} or {self.checkout}"])

    def dist_folder(self, path, dist):
        for folder in [path] + ([os.path.join(path, os.path.basename(dist)), os.path.join(path, dist)] if dist else []):
            if os.path.isfile(os.path.join(folder, "moddesc.ini")):
                return folder
        raise Stop("The built mod folder named for the test has no mod in it, so nothing was done.",
                   detail=[f"no moddesc.ini in {path}"])

    def built_folder(self, dist):
        found = []
        for folder in ([os.path.join(build_dir(self.cfg["mod"]), dist), os.path.join(self.checkout, dist)]
                       if self.checkout and dist else []):
            stamp = self.stamp_file(folder)
            if os.path.isfile(os.path.join(folder, "moddesc.ini")):
                found.append((os.path.getmtime(stamp) if stamp else 0, folder))
        if not found:
            raise Stop("There is no built mod to test: build it first, or name a built mod folder.",
                       detail=["e2e.py --build, or --dist <mod folder>"])
        return max(found)[1]

    # -- SNAPSHOT, ARCHIVE --

    def dev_slots(self):
        folder = os.path.join(self.le, "Game", "ME1", "BioGame", "Save")
        return {os.path.basename(p): self.d.md5(p) for p in sorted(glob.glob(os.path.join(folder, "BioSaveGame*.sav")))}

    def snapshot(self):
        self.go_state(S.SNAPSHOT)
        try:
            docs = os.path.join(self.d.documents(), *DOCS)
        except Exception as e:
            raise Stop("The test could not find your saves folder, so it changed nothing and tested nothing.",
                       detail=[f"Documents: {type(e).__name__}: {e}"])
        if not os.path.isdir(os.path.join(docs, "Save", "ME1")):
            raise Stop("The test could not find your saves folder, so it changed nothing and tested nothing.",
                       detail=[f"no Save/ME1 in {docs}"])
        world = os.path.join(self.run_dir, "world")
        self.say("Copying your saves and game settings to a safe place first ...")
        seq = self.journal.intent("snapshot", dir=world, docs=docs)
        try:
            man = snap_world(docs, world)
            slots = self.dev_slots()
        except (OSError, ValueError) as e:
            self.journal.done(seq, "snapshot", ok=False, error=f"{type(e).__name__}: {e}")
            raise Stop("The test could not copy your saves first, so it changed nothing and tested nothing.",
                       detail=[f"{type(e).__name__}: {e}"])
        self.journal.done(seq, "snapshot", ok=True, dir=world, docs=docs, files=len(man["files"]), dev_slots=slots)
        self.say(f"  {len(man['files'])} files copied and checked.")

    def archive(self):
        self.go_state(S.ARCHIVE)
        installed = self.d.dlc_dir(self.cfg["dlc"])
        seq = self.journal.intent("archive", installed=installed)
        if not os.path.isdir(installed):
            self.journal.done(seq, "archive", ok=False, none=True)
            if self.no_reinstall:
                self.say("The mod is not installed now; the tested version will stay installed, as asked.")
                return
            raise Stop("The mod is not installed in the game now, and the test cannot take it out again afterwards, "
                       "so it changed nothing and tested nothing.", detail=[f"no {installed}"])
        template = os.path.abspath(scenario.to_wsl(self.args.template)) if getattr(self.args, "template", None) \
            else self.artifact
        dest = os.path.join(self.store, "before", self.slug)
        self.say("Keeping a copy of the version you have installed now, to put it back afterwards ...")
        try:
            a = self.d.archive(installed, template, dest)
        except Exception as e:  # e2e_install.ArchiveError, OSError
            self.journal.done(seq, "archive", ok=False, error=f"{type(e).__name__}: {e}")
            if self.no_reinstall:
                self.detail(f"no copy of the installed build: {e}")
                return
            raise Stop("The test could not keep a copy of the version you have installed, so it changed nothing and "
                       "tested nothing.", detail=[f"{type(e).__name__}: {e}"])
        self.journal.done(seq, "archive", ok=True, path=a["path"], key=a.get("key"), dlc_sha256=a["dlc_sha256"],
                          reused=a.get("reused"))
        self.say("  kept" + (" (the same copy as an earlier run)." if a.get("reused") else "."))
        self.detail(f"installed before: {a['dlc_sha256']} kept in {scenario.to_win(a['path'])}")

    # -- INSTALL --

    def installed_sha(self):
        folder = self.d.dlc_dir(self.cfg["dlc"])
        return self.d.dlc_files(folder)["sha256"] if os.path.isdir(folder) else None

    def mod_install(self, folder):
        """mod_install of a mod folder (the caller checks the game is closed right before); (result, error)."""
        try:
            return self.mcp_call("mod_install", {"game": GAME, "mod": scenario.to_win(folder),
                                                 "timeoutSeconds": INSTALL_TIMEOUT}, INSTALL_TIMEOUT + 60), None
        except (scenario.ToolError, scenario.GuardError) as e:
            return None, str(e)

    def mcp_call(self, tool, args, timeout):
        if self.mcp is None:
            self.mcp = self.d.mcp(self.record)
        return self.mcp.call(tool, args, timeout)

    def install(self):
        self.go_state(S.INSTALL)
        if self.installed_sha() == self.artifact_sha:
            self.install_verified = True
            self.say("The version to test is already installed: nothing to install.")
            return
        if self.games():
            raise Stop("The game was opened while the test was getting ready, so it stopped.", first=LINE_GAME_OPEN)
        self.say("Installing the version to test with the mod manager ...")
        seq = self.journal.intent("install", mod=self.artifact, dlc_sha256=self.artifact_sha)
        r, err = self.mod_install(self.artifact)
        got = self.installed_sha()
        r = r if isinstance(r, dict) else {}
        self.install_verified = got == self.artifact_sha
        self.journal.done(seq, "install", ok=self.install_verified, dlc_sha256=got, completed=r.get("completed"),
                          files_checked=r.get("filesChecked"), differences=r.get("differences"), error=err)
        self.save_state()
        if not self.install_verified:
            if r.get("completed") is False or err:
                self.problem("The mod manager may show a message window from the install: click OK in it.")
            raise Stop(LINE_VERSION, first=LINE_VERSION,
                       detail=[f"installed {got}, tested {self.artifact_sha}", f"mod_install: {err or r}"])
        self.say(f"  installed and checked: every file is the same as the build ({r.get('filesChecked')} checked).")

    # -- BOOT, RUN, CLOSE --

    def do_runs(self):
        for plan in self.plans:
            self.go_state(S.BOOT)
            try:
                self.boot(plan)
            except RunSkip as e:
                self.run_done(plan, None, None, why=e.words)
                self.detail(*e.detail)
                self.go_state(S.CLOSE)
                self.close_after_run()
                continue
            self.go_state(S.RUN)
            code, results = self.run_suites(plan)
            self.run_done(plan, code, results)
            self.go_state(S.CLOSE)
            self.close_after_run()

    def wait_gap(self):
        last = self.last_exit
        if last is None:  # the first boot: the DebugLogger log is last written as a game exits
            log = os.path.join(self.le, "Game", "ME1", "Binaries", "Win64", "Logs", "DebugLogger.log")
            with contextlib.suppress(OSError):
                last = os.path.getmtime(log)
        if last is not None:
            left = EXIT_GAP - (self.d.now() - last)
            if left > 0:
                self.say(f"Waiting {left:.0f} s after the last game exit (a start that comes too soon is dropped) ...")
                self.d.sleep(left)

    def own_game(self, intent_utc):
        """{pid, start_utc} of the game the boot started: the whole task list showed none right before the boot, so
        the one game running after it is that boot's (the clocks of WSL and Windows may differ, so the start time is
        only checked for the log). None when there is none, or more than one."""
        procs = None
        for i in range(3):
            procs = self.processes()
            if not procs:
                return None
            if len(procs) == 1 and procs[0].get("pid") is not None and procs[0].get("start_utc"):
                if not started_in(procs[0].get("start_utc"), intent_utc):
                    self.detail(f"the game's start {procs[0].get('start_utc')} is far from the boot at {intent_utc} "
                                "(clocks differ?)")
                return {"pid": procs[0].get("pid"), "start_utc": procs[0].get("start_utc")}
            if i < 2:
                self.d.sleep(2)
        self.detail(f"game processes not proven this run's: {procs}")
        return None

    def boot(self, plan):
        r = plan["run"]
        self.wait_gap()
        self.say(f"Starting the game for the {r['name']} tests (test save {r['slot']}, map {r['map']}); this takes "
                 "1 to 3 minutes ...")
        if r.get("say"):
            self.say(f"  {r['say']}")
        # Read right before game_cycle, never before the wait: its first phase sends exit to any running LE1.
        if self.games():
            raise Stop("A game is open that this test did not start, so it stopped before starting its own.")
        seq = self.journal.intent("boot", run=r["name"], slot=r["slot"], map=r["map"])
        intent_utc = self.journal.last_utc
        self.booted = True
        res, err = None, None
        try:
            res = self.mcp_call("game_cycle", {"game": GAME, "loadSlot": r["slot"], "waitForMap": r["map"],
                                               "screenshot": False, "settleSeconds": 8, "force": False,
                                               "timeoutSeconds": CYCLE_TIMEOUT}, CYCLE_TIMEOUT * 2 + 150)
        except (scenario.ToolError, scenario.GuardError) as e:
            err = str(e)
        res = res if isinstance(res, dict) else {}
        game = self.own_game(intent_utc)
        steps = [str(s).strip() for s in (res.get("steps") or [])]
        self.journal.done(seq, "boot", ready=bool(res.get("ready")), map=res.get("map"),
                          pid=(game or {}).get("pid"), start_utc=(game or {}).get("start_utc"), steps=steps[-6:],
                          error=err)
        if not res.get("ready"):
            raise RunSkip("The game did not start, or did not load the test save, so these tests did not run.",
                          detail=[f"game_cycle: {err or '; '.join(steps[-3:]) or res}"])
        if not game:
            if self.games_soft() == []:
                raise RunSkip("The game closed right after it started, so these tests did not run.")
            raise RunSkip("The game started, but the test could not tell which program it is, so these tests did "
                          "not run.")
        self.say(f"  the game is up on {res.get('map')} (process {game['pid']}).")

    def run_suites(self, plan):
        """scenario.py on the run's suites; (its exit code, or None when it ran too long; its results.json or None)."""
        r = plan["run"]
        if self.mcp is not None:
            self.mcp.close()  # one client on the MeleBridge pipe at a time: scenario.py starts its own server
        out = os.path.join(self.run_dir, "scenario", r["name"])
        os.makedirs(out, exist_ok=True)
        cmd = self.d.scenario_cmd() + plan["paths"] + ["--out", out, "--unattended",
                                                        "--require-install", f"{self.cfg['dlc']}={self.artifact_sha}"]
        if self.only:
            cmd += ["--only", self.only]
        checks = sum(len(c) for _, c in plan["chosen"])
        self.say(f"Running the {r['name']} tests ({checks} checks) ...")
        seen = {}

        def on_line(text):
            m = RUN_FOLDER.match(text.strip())
            if m:
                seen["dir"] = scenario.to_wsl(m.group(1).strip())
        minutes = r.get("timeout", RUN_MINUTES)
        proc = self.d.popen(cmd, cwd=self.tests, env=dict(os.environ))
        code = stream(proc, f"  {r['name']} | ", os.path.join(self.run_dir, f"{r['name']}-scenario.log"),
                      minutes * 60, self.out, on_line=on_line)
        results = os.path.join(seen["dir"], "results.json") if seen.get("dir") else None
        if not results or not os.path.isfile(results):
            found = sorted(glob.glob(os.path.join(out, "*", "*", "results.json")), key=os.path.getmtime)
            results = found[-1] if found else None
        if code is None:
            self.problem(f"The {r['name']} tests took longer than {minutes} minutes and were stopped.")
        return code, results

    def run_done(self, plan, code, results, why=None):
        name = plan["run"]["name"]
        self.runs.append({"name": name, "exit": code, "results": results})
        if why:
            self.problem(why)
            self.codes.append(2)
        elif code is None:
            self.codes.append(3)
        elif code in (0, 1, 2, 3):
            self.codes.append(code)
        else:
            self.codes.append(2)
        res = read_json(results) if results else None
        if code == 2 and res and ((res.get("install_check") or {}).get("ok") is False
                                  or any(VERSION_MARK in str(w) for w in res.get("warns") or [])):
            self.install_verified = False
            self.first = self.first or LINE_VERSION
        self.save_state()
        word = {0: "all passed", 1: "some checks failed", 2: "could not run", 3: "stopped early"}
        self.say(f"The {name} tests: {word.get(code, 'did not run' if why else 'ended badly')}.")

    def close_after_run(self):
        if not self.close_game():
            raise Stop("A game is open that this test cannot close safely, so the remaining tests did not run.")

    def booted_game(self):
        """The journal's last boot with no close after it ({"intent", "done"}), or None."""
        return owed(self.journal.rows())["game"]

    def is_ours(self, proc, boot):
        """Only a recorded process id and start time prove a game is this run's: a start time near the boot is no
        proof (the user may have started that game), and game_close kills every LE1 by name."""
        return same_game(proc, boot.get("done") or {})

    def wait_gone(self, seconds):
        end = self.d.now() + seconds
        while True:
            games = self.games_soft()
            if games == []:
                return True
            if self.d.now() >= end:
                return False
            self.d.sleep(2)

    def close_game(self):
        """Closes the game this run started, proven by its process id and start time; never another one. True when
        no game is left open."""
        boot = self.booted_game()
        games = self.games_soft()
        if games is None:
            self.problem("The computer did not say whether the game is still open.")
            return False
        if boot and not games and not (boot.get("done") or {}).get("pid"):
            # a boot cut short: M3 may still be starting the game it asked for
            if (parse_utc(utc_now()) - parse_utc(boot["intent"]["utc"])).total_seconds() < 180:
                end = self.d.now() + 45
                while not games and self.d.now() < end:
                    self.d.sleep(3)
                    games = self.games_soft()
                    if games is None:  # unknown is not closed: the journal keeps owing the close
                        self.problem("The computer did not say whether the game is still open.")
                        return False
        if not games:
            if boot:
                seq = self.journal.intent("close", how="not running")
                self.journal.done(seq, "close", closed=True, how="not running")
                self.last_exit = self.d.now()
            return True
        if not boot:
            self.problem("A game is open that this test did not start: the test left it alone.")
            return False
        done = boot.get("done") or {}
        if done.get("pid") is None or not done.get("start_utc"):
            self.problem("A game is open, and the test has no record of which game it started, so it left it open. "
                         "Close the game yourself, then run the restore again.")
            self.detail(f"boot without a recorded process: {boot['intent']}")
            return False
        procs = self.processes() or []
        if len(procs) != 1 or not self.is_ours(procs[0], boot):
            self.problem("A game is open that this test cannot prove it started, so it left it open.")
            self.detail(f"running {procs}; booted {boot.get('done') or boot['intent']}")
            return False
        game = procs[0]
        self.say("Closing the game (without saving) ...")
        seq = self.journal.intent("close", pid=game.get("pid"), start_utc=game.get("start_utc"))
        closed, steps = False, []
        for force in (False, True):
            try:
                r = self.mcp_call("game_close", {"game": GAME, "force": force}, 150)
                steps += [str(s).strip() for s in ((r or {}).get("steps") or [])] if isinstance(r, dict) else []
            except (scenario.ToolError, scenario.GuardError) as e:
                steps.append(f"game_close: {e}")
            if self.wait_gone(CLOSE_WAIT):
                closed = True
                break
            procs = self.processes() or []
            if len(procs) != 1 or not self.is_ours(procs[0], boot):
                break  # only the same game is ever closed with force
        self.journal.done(seq, "close", closed=closed, steps=steps[-6:])
        if closed:
            self.last_exit = self.d.now()
            self.say("  the game is closed.")
        else:
            self.problem("The test could not close the game it started.")
        return closed

    # -- RESTORE --

    def finish(self):
        """RESTORE, then REPORT, then DONE; each part catches its own errors so the next still runs. Once DONE, a
        second call does nothing."""
        if self.finished:
            return
        try:
            if self.state is not S.RESTORE:
                self.go_state(S.RESTORE)
            self.restore_all()
        except BaseException as e:
            self.log_error()
            self.restore_left = True
            self.problem("Putting things back hit an error.")
            self.detail(f"restore: {type(e).__name__}: {e} (errors.log)")
        if not self.restore_left and self.store and self.run_dir:
            with contextlib.suppress(OSError):
                index_drop(self.store, self.run_dir)
        self.code = self.final_code()
        try:
            self.go_state(S.REPORT)
            self.report()
        except BaseException as e:
            self.log_error()
            self.detail(f"report: {type(e).__name__}: {e} (errors.log)")
        with contextlib.suppress(BaseException):
            self.go_state(S.DONE)
        self.finished = True

    def restore_all(self):
        if not self.journal:
            return
        rows = self.journal.rows()
        need = owed(rows)
        self.booted = self.booted or any(r.get("op") == "boot" for r in rows)
        snapped = any(r.get("op") == "snapshot" and r["kind"] == "done" and (r.get("result") or {}).get("ok")
                      for r in rows)
        self.restore = {"saves": "same" if snapped else "not run", "install": "same", "game_closed": None}
        if owes(need):
            self.say("Putting everything back as it was before the test ...")
        if need["game"] is not None:
            self.close_game()
        games = self.games_soft() if self.booted or owes(need) else []
        closed = games == []
        if self.booted:
            self.restore["game_closed"] = None if games is None else closed
        if need["world"] is not None:
            if not closed:
                self.restore["saves"] = "failed"
                self.problem("Your saves were not put back yet, because the game is still open.")
            else:
                self.restore["saves"] = self.put_world_back(need["world"])
        if need["install"] is not None:
            if self.no_reinstall:
                seq = self.journal.intent("keep_install")
                self.journal.done(seq, "keep_install", ok=True)
                self.restore["install"] = "not run"
                self.problem("The tested version of the mod stays installed, as asked.")
            elif not closed:
                self.restore["install"] = "failed"
                self.problem("The version you had installed was not put back yet, because the game is still open.")
            else:
                self.restore["install"] = self.reinstall(need["install"])
        self.compare_dev_slots(rows)
        left = owed(self.journal.rows())
        self.restore_left = owes(left)
        if left["world"] is not None:
            self.restore["saves"] = "failed"
        if left["install"] is not None:
            self.restore["install"] = "failed"
        if left["game"] is not None:
            self.restore["game_closed"] = False
        self.save_state()

    def put_world_back(self, snap):
        self.say("Putting your saves and game settings back ...")
        away = os.path.join(self.run_dir, "world-displaced", time.strftime("%Y%m%d-%H%M%S"))
        seq = self.journal.intent("world_restore", dir=snap.get("dir"), away=away)
        try:
            r = restore_world(snap["dir"], snap["docs"], away)
        except (OSError, ValueError, KeyError) as e:
            self.journal.done(seq, "world_restore", ok=False, error=f"{type(e).__name__}: {e}")
            self.problem("Your saves could not be put back.")
            self.detail(f"world restore: {type(e).__name__}: {e}")
            return "failed"
        self.journal.done(seq, "world_restore", ok=r["ok"], restored=r["restored"], displaced=r["displaced"],
                          mismatch=r["mismatch"])
        if not r["ok"]:
            self.problem("Some of your saves still differ from how they were before the test.")
            self.detail(f"saves still different: {', '.join(r['mismatch'][:10])}")
            return "failed"
        if r["restored"] or r["displaced"]:
            self.say(f"  {len(r['restored'])} files put back, {len(r['displaced'])} files the game wrote moved aside "
                     "(kept, not deleted).")
            self.detail(f"saves moved aside: {scenario.to_win(away)}: {', '.join(r['displaced'][:10])}")
            return "restored"
        self.say("  nothing had changed.")
        return "same"

    def reinstall(self, entry):
        arch = entry.get("archive") or {}
        before = arch.get("dlc_sha256")
        try:
            now = self.installed_sha()
        except Exception as e:
            now = None
            self.detail(f"installed hash: {type(e).__name__}: {e}")
        if before and now == before:
            seq = self.journal.intent("reinstall", how="already back")
            self.journal.done(seq, "reinstall", ok=True, how="already back")
            return "same"
        if not before or not arch.get("path") or not os.path.isdir(arch["path"]):
            self.problem("The version you had installed before could not be put back: the test has no copy of it.")
            return "failed"
        if self.games_soft() != []:
            self.problem("The version you had installed was not put back yet, because the game is open.")
            return "failed"
        self.say("Putting back the version you had installed before the test ...")
        seq = self.journal.intent("reinstall", mod=arch["path"], dlc_sha256=before)
        r, err = self.mod_install(arch["path"])
        r = r if isinstance(r, dict) else {}
        try:
            got = self.installed_sha()
        except Exception as e:
            got, err = None, err or f"{type(e).__name__}: {e}"
        ok = got == before
        self.journal.done(seq, "reinstall", ok=ok, dlc_sha256=got, completed=r.get("completed"), error=err)
        if not ok:
            self.problem("The version you had installed before could not be put back.")
            if r.get("completed") is False or err:
                self.problem("The mod manager may show a message window: click OK in it, then run the restore.")
            self.detail(f"reinstall: installed {got}, wanted {before}; {err or r}")
            return "failed"
        self.say("  put back and checked.")
        return "restored"

    def compare_dev_slots(self, rows):
        snap = next((r.get("result") for r in reversed(rows) if r.get("op") == "snapshot" and r["kind"] == "done"
                     and (r.get("result") or {}).get("ok")), None)
        if not snap or "dev_slots" not in snap:
            return
        try:
            after = self.dev_slots()
        except Exception as e:
            self.detail(f"dev slots not read: {e}")
            return
        before = snap["dev_slots"] or {}
        changed = sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))
        if changed:
            self.problem("The test saves kept in the game folder changed during the run. The test never writes them.")
            self.detail(f"dev slots changed: {', '.join(changed)}")

    # -- REPORT --

    def final_code(self):
        if self.restore_left or self.restore["saves"] == "failed" or self.restore["install"] == "failed" \
                or (self.booted and self.restore["game_closed"] is False):
            return 4
        if self.aborted:
            return 3
        return max(self.codes, default=0)

    def merged(self):
        """One results dict for all runs (scenario.py's shape), with every check that did not run as SKIP, and the
        MeleBridge and mele-mcp versions the game starts' results name (one_version)."""
        files, warns, seen = [], [], {"bridge": [], "server": []}
        by_run = {r["name"]: r for r in self.runs}
        for plan in self.plans:
            name = plan["run"]["name"]
            run = by_run.get(name)
            res = read_json(run["results"]) if run and run.get("results") else None
            got = {f.get("id"): f for f in (res or {}).get("files") or []}
            warns += [f"{name}: {w}" for w in (res or {}).get("warns") or []]
            for k in seen:
                seen[k].append((name, (res or {}).get(k)))
            why = ("the tests of this part did not run" if run is None
                   else "the run stopped before this test" if res else "the tests of this part did not run")
            for f, checks in plan["chosen"]:
                fres = got.pop(f["id"], None)
                if fres is None:
                    files.append(not_run_file(f, checks, why, name))
                    continue
                fres = dict(fres, run=name)
                ids = {c.get("id") for c in fres.get("checks") or []}
                fres["checks"] = list(fres.get("checks") or []) + [not_run_check(c, why) for c in checks
                                                                    if c["id"] not in ids]
                files.append(fres)
            files += [dict(f, run=name) for f in got.values()]
        for run in self.runs:  # a resumed run whose plans could not be read again
            if run["name"] not in {p["run"]["name"] for p in self.plans} and run.get("results"):
                res = read_json(run["results"]) or {}
                files += [dict(f, run=run["name"]) for f in res.get("files") or []]
                for k in seen:
                    seen[k].append((run["name"], res.get(k)))
        status = "ABORTED" if self.aborted else "STOPPED" if not self.runs and self.codes else \
            "PASS" if self.code == 0 else "FAIL"
        return {"suite": (self.cfg or {}).get("mod"), "stamp": self.stamp, "args": [self.tests],
                "bridge": one_version(seen["bridge"]), "server": one_version(seen["server"]), "status": status,
                "files": files, "warns": warns, "saves": {}, "plot_restore": [], "exit": self.code}

    def pipeline_info(self):
        return {"first_line": LINE_RESTORE if self.code == 4 else self.first, "build": self.build,
                "install_verified": self.install_verified, "restore": self.restore, "problems": self.problems,
                "runs": self.runs, "details": self.details}

    def report(self):
        res, pipeline = self.merged(), self.pipeline_info()
        write_json(os.path.join(self.run_dir, "pipeline.json"), {"results": res, "pipeline": pipeline})
        try:
            path = self.d.summary(self.run_dir, res, pipeline)
        except Exception as e:  # no e2e_report, or its bug: a plainer page still says what to do
            self.log_error()
            self.detail(f"e2e_report: {type(e).__name__}: {e}")
            path = fallback_summary(self.run_dir, res, pipeline)
        self.say(f"Done. The report is {scenario.to_win(path)}")
        with contextlib.suppress(OSError):
            with open(path, encoding="utf-8") as f:
                for line in f.read().splitlines()[:14]:
                    if line.startswith("Details"):
                        break
                    self.out(f"  {line}")
        if self.code == 4:
            self.out(f"  To put everything back, close the game if it is open, then run: {restore_line(self.run_dir)}")


def one_version(pairs):
    """A version for the merged results from [(run name, a game start's value)] (results.json's bridge, or its server
    {name, version}): the first non-empty value when every start that has one agrees, else 'value (run), ...' naming
    each start's; None when no start has one."""
    def text(v):
        return str(v.get("version") or json.dumps(v, sort_keys=True)) if isinstance(v, dict) else str(v)
    got = [(name, v) for name, v in pairs if v is not None and v != "" and v != {}]
    if len({text(v) for _, v in got}) <= 1:
        return got[0][1] if got else None
    return ", ".join(f"{text(v)} ({name})" for name, v in got)


def not_run_check(c, why):
    return {"id": c["id"], "title": c.get("title", ""), "say": c.get("say"), "row": c.get("row", ""),
            "status": "SKIP", "reason": why, "warns": [], "duration": 0, "steps": [], "cleanup": [], "shots": []}


def not_run_file(f, checks, why, run):
    doc = f["doc"]
    return {"id": f["id"], "title": doc.get("title", ""), "say": doc.get("say"), "status": "SKIP", "skip": why,
            "run": run, "setup": [], "teardown": [], "warns": [], "shots": [],
            "checks": [not_run_check(c, why) for c in checks]}


def fallback_summary(run_dir, res, pipeline):
    """A plain page when e2e_report cannot write one."""
    r = pipeline.get("restore") or {}
    bad = r.get("saves") == "failed" or r.get("install") == "failed" or r.get("game_closed") is False \
        or res.get("exit") == 4
    first = LINE_RESTORE if bad else \
        pipeline.get("first_line") or "What you need to do: nothing."
    checks = [c for f in res.get("files") or [] for c in f.get("checks") or []]
    passed = sum(c.get("status") in ("PASS", "REVIEW") for c in checks)
    lines = [first, "", f"{passed} of {len(checks)} checks passed." if checks else "Nothing was tested."]
    lines += [""] + [f"- {p}" for p in pipeline.get("problems") or []]
    lines += ["", "Details (you can skip this):", ""] + [f"- {d}" for d in pipeline.get("details") or []]
    lines += [f"- {f.get('id')}/{c.get('id')}: {c.get('status')} {c.get('reason') or ''}".rstrip()
              for f in res.get("files") or [] for c in f.get("checks") or []]
    if bad:
        lines.append(f"- To finish the restore, with the game closed: {restore_line(run_dir)}")
    path = os.path.join(run_dir, "summary.md")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return path


# ---- one run at a time ----

class RunLock:
    """%LOCALAPPDATA%\\mele-mcp\\e2e\\run.lock, created exclusively: one e2e run or restore at a time. A lock whose
    e2e.py is gone (a killed run) is taken over only by a restore of that run, or once that run owes nothing."""

    def __init__(self, path):
        self.path, self.held = path, False

    def read(self):
        return read_json(self.path, {}) or {}

    def fresh(self):
        """Whether the lock file was written in the last LOCK_FRESH seconds (either way: the clocks may differ)."""
        try:
            return abs(time.time() - os.path.getmtime(self.path)) < LOCK_FRESH
        except OSError:
            return False

    def take(self, run_dir):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        for attempt in (1, 2):
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                holder = self.read()
                # An empty lock may be one another run created a moment ago and has not written yet.
                stale = not alive(holder.get("pid")) and (holder or not self.fresh())
                if attempt == 1 and stale:
                    other = holder.get("run_dir")
                    if isinstance(other, str) and other and os.path.normpath(other) != os.path.normpath(run_dir) \
                            and run_owes(other):
                        raise owing_stop(other)  # the lock stays: it still names the run that owes
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(self.path)
                    continue
                raise Stop("Another test run is going on now, so this one did not start. Wait for it to end.",
                           detail=[f"lock {scenario.to_win(self.path)}: {holder}"])
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "run_dir": run_dir, "start": utc_now()}, f)
                f.flush()
                os.fsync(f.fileno())
            self.held = True
            return

    def release(self):
        if self.held and self.read().get("pid") == os.getpid():
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.path)
        self.held = False


# ---- --restore-run, --dry-run ----

def restore_run(args, deps):
    """Finishes what a run's journal still owes: its game closed, the saves and the build installed before put back.
    Exit 0 when nothing is left owed, 4 otherwise, 2 when it cannot start."""
    run_dir = os.path.abspath(scenario.to_wsl(args.restore_run))
    meta = read_json(os.path.join(run_dir, "run.json"))
    if not meta or not os.path.isfile(os.path.join(run_dir, "journal.jsonl")):
        print(f"e2e.py: {run_dir} is not a test run folder (no run.json or journal.jsonl).", file=sys.stderr)
        return 2
    p = Pipeline(argparse.Namespace(tests_dir=meta.get("tests_dir"), no_reinstall=meta.get("no_reinstall"),
                                    only=meta.get("only"), runs=meta.get("runs")), deps)
    p.run_dir, p.stamp, p.store, p.slug = run_dir, os.path.basename(run_dir), meta.get("store"), meta.get("slug")
    p.journal = Journal(os.path.join(run_dir, "journal.jsonl"))
    old = read_json(os.path.join(run_dir, "state.json"), {}) or {}
    p.history, p.runs, p.codes = old.get("history") or [], old.get("runs") or [], old.get("codes") or []
    p.build, p.install_verified, p.aborted = old.get("build"), old.get("install_verified"), old.get("aborted")
    p.state = RunState[old["state"]] if old.get("state") in RunState.__members__ else None
    p.resumed = True
    p.cfg = {"mod": meta.get("mod"), "dlc": meta.get("dlc"), "runs": []}
    if not owes(owed(p.journal.rows())):
        p.say("Nothing is left to put back for this run.")
        if p.store:
            with contextlib.suppress(OSError):
                index_drop(p.store, run_dir)
        return 0
    # p.lock is set before take() runs, inside the try whose finally releases it: a Ctrl-C anywhere after the take
    # (before the signal guard below) leaves no lock behind. release() removes only a lock this process took.
    try:
        try:
            p.le = deps.le_dir()
            p.lock = RunLock(deps.lock_path())
            p.lock.take(run_dir)
        except Stop as e:
            p.say(e.words)
            p.detail(*e.detail)
            return 2
        except Exception as e:
            p.say(f"The restore could not start: {type(e).__name__}: {e}")
            return 2
        with contextlib.suppress(Exception):  # the checks that did not run, for the report: best effort
            p.cfg = load_config(p.tests)
            p.plans = p.select(refuse=False)
        p.say(f"Finishing the restore of {scenario.to_win(run_dir)} ...")
        _signals["n"] = max(_signals["n"], 1)  # from here on a signal never raises: the restore must end
        with scenario.HoldSignals():
            p.finish()
    finally:
        p.close_mcp()  # the restore is done with it; closed while the lock is still held
        if p.lock:
            with contextlib.suppress(Exception):
                p.lock.release()
    return 4 if p.code == 4 else 0


def dry_run(args):
    """Checks e2e.yaml and runs scenario.py --dry-run on every run's suites; touches nothing."""
    tests = os.path.abspath(scenario.to_wsl(args.tests_dir))
    try:
        cfg = load_config(tests)
    except Stop as e:
        print(f"e2e.py: {e.words}", file=sys.stderr)
        for line in e.detail:
            print(f"  {line}", file=sys.stderr)
        return 2
    wanted = [n.strip() for n in (args.runs or "").split(",") if n.strip()]
    unknown = [n for n in wanted if n not in [r["name"] for r in cfg["runs"]]]
    if unknown:
        print(f"e2e.py: no run {', '.join(unknown)} in e2e.yaml", file=sys.stderr)
        return 2
    chosen = []  # the files a real run would choose; one scenario.py cannot load is left to its --dry-run below
    for r in cfg["runs"]:
        if wanted and r["name"] not in wanted:
            continue
        with contextlib.suppress(scenario.SuiteError):
            files = scenario.load_all([os.path.join(tests, s) for s in r["suites"]])
            chosen += [f for f, _ in scenario.select_checks(files, args.only, None)]
    try:
        refuse_own(chosen)
    except Stop as e:
        print(f"e2e.py: {e.words}", file=sys.stderr)
        for line in e.detail:
            print(f"  {line}", file=sys.stderr)
        return 2
    print(f"{cfg['mod']} ({cfg['dlc']}): {len(cfg['runs'])} run(s) in e2e.yaml (dry run: nothing is started, "
          "installed or written)")
    worst = 0
    for r in cfg["runs"]:
        if wanted and r["name"] not in wanted:
            continue
        print(f"\n== run {r['name']}: boot test save {r['slot']}, wait for {r['map']}, then {', '.join(r['suites'])}")
        cmd = [sys.executable, "-I", SCENARIO, "--dry-run"] + [os.path.join(tests, s) for s in r["suites"]]
        if args.only:
            cmd += ["--only", args.only]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        print(r.stdout.decode("utf-8", "replace").rstrip())
        code = r.returncode
        if code:
            print(f"   scenario.py --dry-run exit {code}")
        worst = max(worst, 2 if code else 0)
    return worst


# ---- signals ----

_signals = {"n": 0}


def on_signal(signum, frame):
    """The first Ctrl-C, SIGTERM or SIGHUP stops the run, which then puts everything back; later ones are ignored
    until that is done (SIGKILL still kills; --restore-run then finishes from the journal)."""
    if signum == signal.SIGHUP:  # no terminal left: printing would raise
        with contextlib.suppress(OSError):
            sys.stdout = sys.stderr = open(os.devnull, "w")
    _signals["n"] += 1
    if _signals["n"] == 1:
        raise KeyboardInterrupt(signal.Signals(signum).name)
    with contextlib.suppress(OSError, ValueError):
        print("e2e.py: still putting things back; it ends on its own when that is done", file=sys.stderr, flush=True)


# ---- self-test (offline: fake game, fake server, temp folders) ----

FAKE_SCENARIO = r"""
import json, os, sys
spec = json.loads(sys.argv[1])
out = os.path.join(spec["out"], "t", "20260101-000000")
os.makedirs(out, exist_ok=True)
print("run folder: " + out, flush=True)
for f in spec["files"]:
    print("00:00:00 " + f["id"] + "/setup 1/1 sleep PASS (0.0 s)", flush=True)
with open(os.path.join(out, "results.json"), "w") as fh:
    json.dump({"suite": "t", "files": spec["files"], "warns": spec.get("warns", []), "exit": spec["exit"],
               "bridge": spec.get("bridge"), "server": spec.get("server")}, fh)
for rel, text in spec.get("writes", {}).items():
    path = os.path.join(spec["docs"], rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as fh:
        fh.write(text)
print("done: PASS; exit %d" % spec["exit"], flush=True)
sys.exit(spec["exit"])
"""

SUITE = """suite: t
title: {title}
say: {title}.
checks:
  - id: c1
    title: {title} works
    say: {title} works.
    steps:
      - sleep: 0
"""


FAKE_SERVER = r"""
import json, os, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method, params = msg["method"], msg.get("params") or {}
    if method == "initialize":
        result = {"serverInfo": {"name": "fake", "version": "0"}}
    elif method == "tools/list":
        result = {"tools": [{"name": n} for n in ("le_status", "mod_install", "game_cycle", "game_close")]}
    elif params.get("name") == "game_close":
        sys.exit(0)  # dies with the call sent: it may have run
    elif params.get("name") == "mod_install":
        result = {"isError": True, "content": [{"type": "text", "text": "M3 refused"}]}
    else:
        text = json.dumps({"legendaryEditionDir": "X:\\LE", "sid": os.getsid(0)})
        result = {"content": [{"type": "text", "text": text}]}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
"""


class Killed(BaseException):
    """--selftest's stand-in for SIGKILL: nothing catches it, so no restore runs."""


class FakeMcp:
    def __init__(self, w):
        self.w = w

    def tools(self):
        self.w.mcp_open = True
        return set(MCP_TOOLS)

    def call(self, tool, args, timeout):
        w = self.w
        w.mcp_open = True
        w.calls.append((tool, dict(args)))
        if tool == "le_status":
            return {"legendaryEditionDir": scenario.to_win(w.le)}
        if tool == "mod_install":
            if w.game:
                raise scenario.ToolError("the game runs")
            src = os.path.join(scenario.to_wsl(args["mod"]), w.dlc)
            if not w.install_works:
                return {"completed": False, "filesChecked": 0, "differences": ["x"]}
            dst = w.dlc_dir(w.dlc)
            shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst)
            moddesc = os.path.join(scenario.to_wsl(args["mod"]), "moddesc.ini")
            with open(os.path.join(dst, "_metacmm.txt"), "w") as f:  # M3's install record, as M3 writes it
                f.write(metacmm(w.md5(moddesc)))
            return {"completed": True, "filesChecked": 1, "differences": []}
        if tool == "game_cycle":
            if w.game:
                w.cycled_over.append(dict(w.game))  # game_cycle's first phase would send exit to it
            w.pid += 1
            start = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=w.skew)
            w.game = {"pid": w.pid, "start_utc": start.isoformat().replace("+00:00", "Z")}
            if w.cycle_raise:
                raise w.cycle_raise
            return {"ready": w.boot_works, "map": args["waitForMap"], "steps": ["  1.0s fake boot"]}
        if tool == "game_close":
            w.game = None
            return {"closed": True, "steps": ["  0.5s fake close"]}
        return {}

    def close(self):
        self.w.closes += 1
        self.w.mcp_open, self.w.lock_at_close = False, os.path.exists(self.w.lock_file)


class FakeDeps(Deps):
    """A whole fake machine in a temp folder: Documents, the game folder, the store, the lock, the game process."""

    def __init__(self, root):
        super().__init__({})
        self.root, self.dlc = root, "DLC_MOD_Test"
        self.docs_parent = os.path.join(root, "Documents")
        self.docs = os.path.join(self.docs_parent, *DOCS)
        self.le = os.path.join(root, "LE")
        self.store_dir = os.path.join(root, "store")
        self.lock_file = os.path.join(root, "local", "mele-mcp", "e2e", "run.lock")
        self.t, self.slept, self.calls, self.closes = 1_000_000.0, [], [], 0
        self.game, self.pid, self.skew = None, 4000, 0
        self.install_works = self.boot_works = True
        self.scenario_exit, self.scenario_raise, self.on_scenario = 0, None, None
        self.cycle_raise, self.cycled_over, self.scenario_args = None, [], []
        self.writes = {"Save/ME1/_AutoSave.pcsav": "new", "Save/ME1/Career1/a.pcsav": "+changed"}
        self.summaries = []
        self.bridges, self.mcp_open, self.lock_at_close = {}, False, None  # bridges: run name -> MeleBridge version

    def tasklist(self):
        rows = [{"image": "svchost.exe", "pid": 4, "session": "Services", "mem_kb": 1}]
        return rows + ([{"image": GAME_IMAGE, "pid": self.game["pid"], "session": "Console", "mem_kb": 9}]
                       if self.game else [])

    def processes(self):
        return [{"pid": self.game["pid"], "image": GAME_IMAGE, "start_utc": self.game["start_utc"]}] if self.game else []

    def documents(self):
        return self.docs_parent

    def le_dir(self):
        return self.le

    def dlc_dir(self, dlc):
        return os.path.join(self.le, "Game", "ME1", "BioGame", "DLC", dlc)

    # dlc_files, mod_dlcs, archive, read_stamp and md5 are Deps' own: the real e2e_install code runs on the fake
    # machine, so the hash the pipeline installs by is the one scenario.py --require-install checks.

    def summary(self, run_dir, res, pipeline):
        self.summaries.append((res, pipeline))
        return fallback_summary(run_dir, res, pipeline)

    def mcp(self, record):
        return FakeMcp(self)

    def lock_path(self):
        return self.lock_file

    def store(self):
        return self.store_dir

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds

    def scenario_cmd(self):
        return ["fake-scenario"]

    def popen(self, args, cwd=None, env=None):
        if args[:1] != ["fake-scenario"]:
            return super().popen(args, cwd, env)
        self.scenario_args.append(list(args))
        if self.on_scenario:
            self.on_scenario(self)
        if self.scenario_raise:
            raise self.scenario_raise
        out = args[args.index("--out") + 1]
        files = []
        for p in args[1:args.index("--out")]:
            fid = os.path.splitext(os.path.basename(p))[0]
            files.append({"id": fid, "title": fid, "status": "PASS", "setup": [], "teardown": [], "warns": [],
                          "checks": [{"id": "c1", "title": "x", "say": "x works.", "status":
                                      "PASS" if self.scenario_exit == 0 else "FAIL", "reason": "", "steps": [],
                                      "warns": [], "shots": []}]})
        spec = {"out": out, "files": files, "exit": self.scenario_exit, "docs": self.docs, "writes": self.writes,
                "bridge": self.bridges.get(os.path.basename(out), "6"),
                "server": {"name": "MeleMcp", "version": "0.1.0.0"}}
        return super().popen([sys.executable, "-I", "-c", FAKE_SCENARIO, json.dumps(spec)], cwd, env)


MODDESC = """[ModManager]
cmmver = 9.0
[ModInfo]
modname = Test Mod
modver = 1.0
[CUSTOMDLC]
sourcedirs = DLC_MOD_Test
destdirs = DLC_MOD_Test
"""


def metacmm(moddesc_md5):
    """An M3 install record (_metacmm.txt) naming the moddesc.ini it was installed from by its md5."""
    return "\n".join(["Test Mod", "1.0", "143", "", "[SOURCEMODDESC]X:\\dist\\Test Mod\\moddesc.ini",
                      f"[SOURCEMODDESCHASH]{moddesc_md5}", "[INSTALLTIME]639320597025283299", ""])


def make_world(root):
    """A fake machine: saves, an installed old build, a dev slot, a built new build, tests with two runs."""
    w = FakeDeps(root)

    def put(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
    put(os.path.join(w.docs, "Save", "ME1", "Career1", "a.pcsav"), "A")
    put(os.path.join(w.docs, "Save", "ME1", "PROFILE", "GamerProfile.pcsav"), "P")
    put(os.path.join(w.docs, "LauncherConfig.cfg"), "Language=en_US\n")
    put(os.path.join(w.dlc_dir(w.dlc), "CookedPCConsole", "a.pcc"), "old")
    put(os.path.join(w.dlc_dir(w.dlc), "_metacmm.txt"), metacmm(hashlib.md5(MODDESC.encode()).hexdigest()))
    put(os.path.join(w.le, "Game", "ME1", "BioGame", "Save", "BioSaveGame99.sav"), "slot99")
    co = os.path.join(root, "checkout")
    put(os.path.join(co, "dist", "Test Mod", "moddesc.ini"), MODDESC)
    put(os.path.join(co, "dist", "Test Mod", w.dlc, "CookedPCConsole", "a.pcc"), "new")
    put(os.path.join(co, "dist", "build.stamp"), "mod_commit=abcdef1234\nmod_dirty=0\n")
    tests = os.path.join(co, "tests", "game")
    put(os.path.join(tests, "s1.yaml"), SUITE.format(title="Suite one"))
    put(os.path.join(tests, "s2.yaml"), SUITE.format(title="Suite two"))
    build = ('d="$MELE_BUILD/dist/Test Mod"; mkdir -p "$d/DLC_MOD_Test/CookedPCConsole" && '
             'printf built > "$d/DLC_MOD_Test/CookedPCConsole/a.pcc" && cp "dist/Test Mod/moddesc.ini" "$d/moddesc.ini" '
             '&& echo building && printf "mod_commit=0123456789\\nmod_dirty=0\\n" > "$MELE_BUILD/dist/build.stamp"')
    put(os.path.join(tests, "e2e.yaml"), json.dumps({
        "mod": "Test Mod", "dlc": w.dlc, "build": {"command": build, "dist": "dist/Test Mod"},
        "runs": [{"name": "one", "slot": 99, "map": "BIOA_ICE00", "suites": ["s1.yaml"]},
                 {"name": "two", "slot": 98, "map": "BIOA_STA00", "suites": ["s2.yaml"]}]}))
    w.tests, w.checkout = tests, co
    w.before = w.dlc_files(w.dlc_dir(w.dlc))["sha256"]
    w.saves = {rel: sha256(os.path.join(w.docs, rel)) for rel in world_files(w.docs)}
    return w


def ns(w, **kw):
    base = dict(tests_dir=w.tests, checkout=w.checkout, build=False, dist=os.path.join(w.checkout, "dist", "Test Mod"),
                only=None, runs=None, out=None, template=None, no_reinstall=False, dry_run=False, restore_run=None)
    base.update(kw)
    return argparse.Namespace(**base)


def selftest():
    passed = [0]
    roots = [tempfile.mkdtemp(prefix="e2e-selftest-build-")]
    os.environ["MELE_E2E_BUILD"] = roots[0]  # the selftest's fake builds stay in a temp folder

    def ok(cond, what):
        if not cond:
            raise SystemExit(f"e2e selftest FAILED: {what}")
        passed[0] += 1

    def world():
        root = tempfile.mkdtemp(prefix="e2e-selftest-")
        roots.append(root)
        return make_world(root)

    def run(w, quiet=True, **kw):
        p = Pipeline(ns(w, **kw), w)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = p.run()
        except BaseException:
            print(buf.getvalue())
            raise
        p.output = buf.getvalue()
        return code, p

    def resume(w, run_dir):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            return restore_run(argparse.Namespace(restore_run=run_dir), w)

    def tools(w):
        return [t for t, _ in w.calls]

    def saves_back(w):
        return {rel: sha256(os.path.join(w.docs, rel)) for rel in world_files(w.docs)} == w.saves

    try:
        # 1. the state machine: allowed transitions pass and write state.json, others raise
        w = world()
        p = Pipeline(ns(w), w)
        p.run_dir = tempfile.mkdtemp(dir=w.root)
        for st in (S.PREFLIGHT, S.SNAPSHOT, S.ARCHIVE, S.INSTALL, S.BOOT, S.RUN, S.CLOSE, S.BOOT, S.CLOSE, S.RESTORE,
                   S.REPORT, S.DONE):
            p.go_state(st)
        ok(read_json(os.path.join(p.run_dir, "state.json"))["state"] == "DONE", "state.json follows go_state")
        for a, b in ((None, S.BOOT), (S.PREFLIGHT, S.RUN), (S.RUN, S.BOOT), (S.RESTORE, S.BOOT), (S.DONE, S.RESTORE)):
            p.state = a
            try:
                p.go_state(b)
                ok(False, f"{a} -> {b} refused")
            except RuntimeError:
                ok(True, "")
        p.state, p.resumed = S.DONE, True
        p.go_state(S.RESTORE)
        ok(p.state is S.RESTORE and not p.resumed, "a resumed run may go to RESTORE once from any state")

        # 2. the journal: fsynced rows, a torn tail skipped, owed() follows intents and dones
        j = Journal(os.path.join(p.run_dir, "j.jsonl"))
        s1 = j.intent("snapshot")
        j.done(s1, "snapshot", ok=True, dir="w", docs="d")
        with open(j.path, "ab") as f:
            f.write(b'{"seq": 99, "kind": "int')
        s2 = Journal(j.path).intent("install")
        rows = Journal(j.path).rows()
        ok([r["seq"] for r in rows] == [1, 2, 3] and s2 == 3, "a torn line is skipped, the next row stands alone")
        need = owed(rows)
        ok(need["install"] is not None and need["world"] is None and need["game"] is None,
           "an install intent owes a reinstall; a snapshot with no boot owes nothing")
        j = Journal(j.path)
        b = j.intent("boot", run="one")
        need = owed(j.rows())
        ok(need["game"]["done"] is None and need["world"]["dir"] == "w", "a boot owes a close and the saves")
        j.done(b, "boot", pid=5, start_utc=utc_now())
        c = j.intent("close")
        j.done(c, "close", closed=True)
        r1 = j.intent("world_restore")
        j.done(r1, "world_restore", ok=True)
        r2 = j.intent("reinstall")
        j.done(r2, "reinstall", ok=True)
        ok(not owes(owed(j.rows())), "close, world_restore and reinstall done: nothing owed")

        # 3. e2e.yaml: mistakes are found, all of them
        errs = config_errors({"mod": "M", "dlc": "bad", "extra": 1, "build": {"command": "x", "dist": "/abs"},
                              "runs": [{"name": "A", "slot": True, "map": "m-1", "suites": ["_inc.yaml", "C:/x.yaml",
                                                                                            "missing.yaml"]}]}, w.tests)
        for want in ("unknown key extra", "dlc:", "build.dist", "name is required", "slot", "map", "include",
                     "relative", "no suite file"):
            ok(any(want in e for e in errs), f"config error about {want}: {errs}")
        ok(config_errors(read_json(os.path.join(w.tests, "e2e.yaml")), w.tests) == [], "the test e2e.yaml is valid")

        # 4. the world: snapshot, then a restore after play puts every file back and moves the new ones aside
        w = world()
        snap = os.path.join(w.root, "snap", "world")
        os.makedirs(os.path.dirname(snap))
        snap_world(w.docs, snap)
        with open(os.path.join(w.docs, "Save", "ME1", "Career1", "a.pcsav"), "a") as f:
            f.write("played")
        os.makedirs(os.path.join(w.docs, "Save", "ME1", "Career2"))
        with open(os.path.join(w.docs, "Save", "ME1", "Career2", "b.pcsav"), "w") as f:
            f.write("new")
        os.remove(os.path.join(w.docs, "LauncherConfig.cfg"))
        r = restore_world(snap, w.docs, os.path.join(w.root, "away"))
        ok(r["ok"] and saves_back(w), "restore_world puts the snapshot back")
        ok(sorted(r["displaced"]) == ["Save/ME1/Career1/a.pcsav", "Save/ME1/Career2/b.pcsav"]
           and os.path.isfile(os.path.join(w.root, "away", "Save", "ME1", "Career2", "b.pcsav")),
           "changed and new files are moved aside, not deleted")
        ok(not os.path.exists(os.path.join(w.docs, "Save", "ME1", "Career2")), "a new empty folder goes")
        ok(restore_world(snap, w.docs, os.path.join(w.root, "away2"))["restored"] == [], "a second restore is a no-op")

        # 5. a whole run, built here: two boots 20 s apart, everything put back, exit 0
        w = world()
        code, p = run(w, build=True, dist=None)
        ok(code == 0, f"a passing run exits 0 (got {code}): {p.problems} {p.details}")
        ok(tools(w) == ["le_status", "mod_install", "game_cycle", "game_close", "game_cycle", "game_close",
                        "mod_install"], f"the tool calls in order: {tools(w)}")
        ok(w.calls[1][1]["mod"] == scenario.to_win(os.path.join(build_dir("Test Mod"), "dist", "Test Mod")),
           "the built mod folder is installed, by path")
        ok(any(s >= EXIT_GAP - 0.01 for s in w.slept), "the second boot waits 20 s after the first game's exit")
        ok(saves_back(w), "the saves are back after the run")
        ok(os.path.isfile(os.path.join(p.run_dir, "world-displaced", os.listdir(
            os.path.join(p.run_dir, "world-displaced"))[0], "Save", "ME1", "_AutoSave.pcsav")),
           "the game's new autosave is moved aside")
        ok(w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before, "the build installed before is back")
        ok(not owes(owed(p.journal.rows())), "the journal owes nothing")
        ok(not os.path.exists(w.lock_file), "the lock is gone")
        ok(read_json(os.path.join(p.run_dir, "state.json"))["state"] == "DONE", "the run ends DONE")
        res, pipe = w.summaries[-1]
        ok(pipe["restore"] == {"saves": "restored", "install": "restored", "game_closed": True},
           f"the report's restore: {pipe['restore']}")
        ok(pipe["install_verified"] is True and pipe["build"]["mod_commit"] == "0123456789", "the report's build")
        ok(len(res["files"]) == 2 and all(f["checks"][0]["status"] == "PASS" for f in res["files"]),
           "both runs' results are merged")
        ok([r["name"] for r in pipe["runs"]] == ["one", "two"] and all(r["results"] for r in pipe["runs"]),
           "each run's results.json is found")
        ok("building" in p.output and "one | run folder" in p.output, "build and scenario lines are streamed")
        inst = sibling("e2e_install")
        art = os.path.join(build_dir("Test Mod"), "dist", "Test Mod", w.dlc)
        req = [a[a.index("--require-install") + 1] for a in w.scenario_args]
        ok(req and all(r == f"{w.dlc}={inst.dlc_files(art)['sha256']}" for r in req),
           f"--require-install carries e2e_install.dlc_files of the tested build: {req}")
        ok(glob.glob(os.path.join(w.store_dir, "before", "test-mod", "*", "archive.json")),
           "the build installed before is kept by e2e_install.archive_installed")
        ok(not glob.glob(os.path.join(w.store_dir, INDEX_DIR, "*.json")), "a run that owes nothing leaves no index file")
        ok(not w.mcp_open and w.lock_at_close is True,
           "the last mele-mcp session (the reinstall's) is closed at the end, while the lock is still held")
        ok(res["bridge"] == "6" and res["server"] == {"name": "MeleMcp", "version": "0.1.0.0"},
           f"the merged results name the versions the starts agree on: {res.get('bridge')}, {res.get('server')}")

        # 6. a failing check: exit 1, still all put back
        w = world()
        w.scenario_exit = 1
        code, p = run(w, runs="one")
        ok(code == 1 and saves_back(w) and tools(w).count("game_cycle") == 1, "a failed check exits 1, one run only")

        # 7. the game open at the start: exit 2, nothing done to the machine
        w = world()
        w.game = {"pid": 77, "start_utc": utc_now()}
        code, p = run(w)
        ok(code == 2 and w.calls == [] and w.summaries[-1][1]["first_line"] == LINE_GAME_OPEN,
           f"an open game stops the run before anything (code {code}, calls {w.calls})")
        ok(w.game["pid"] == 77 and not os.path.exists(w.lock_file), "the user's game is left alone, the lock gone")

        # 8. a live lock refuses; a dead one is taken over
        w = world()
        os.makedirs(os.path.dirname(w.lock_file))
        with open(w.lock_file, "w") as f:
            json.dump({"pid": os.getpid(), "run_dir": "x"}, f)
        code, p = run(w)
        ok(code == 2 and w.calls == [] and read_json(w.lock_file)["pid"] == os.getpid(), "a live lock refuses")
        with open(w.lock_file, "w") as f:
            json.dump({"pid": 2 ** 22 + 7, "run_dir": "x"}, f)
        code, p = run(w, runs="one")
        ok(code == 0 and not os.path.exists(w.lock_file), "a dead run's lock is taken over")

        # 9. an install that does not check out: BLOCKED, nothing booted, the old build still in place
        w = world()
        w.install_works = False
        code, p = run(w)
        pipe = w.summaries[-1][1]
        ok(code == 2 and "game_cycle" not in tools(w) and pipe["first_line"] == LINE_VERSION
           and pipe["install_verified"] is False, f"an unverified install blocks the run ({code}, {pipe})")
        ok(pipe["restore"]["install"] == "same" and not owes(owed(p.journal.rows())), "nothing left owed")
        ok(all(c["status"] == "SKIP" for f in w.summaries[-1][0]["files"] for c in f["checks"]),
           "the checks that did not run are listed as not run")

        # 10. Ctrl-C during a run: exit 3, the game closed, saves and build put back
        w = world()
        w.scenario_raise = KeyboardInterrupt("SIGINT")
        code, p = run(w)
        ok(code == 3 and tools(w)[-2:] == ["game_close", "mod_install"] and saves_back(w)
           and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before and not owes(owed(p.journal.rows())),
           f"Ctrl-C restores everything ({code}, {tools(w)})")
        ok(p.history[-4][0] == "ABORTED" and p.history[-1][0] == "DONE", "ABORTED, RESTORE, REPORT, DONE")

        # 11. a game not proven this run's is never closed; the restore waits (exit 4); --restore-run finishes it
        w = world()
        w.on_scenario = lambda w: setattr(w, "game", {"pid": 9999, "start_utc": "2020-01-01T00:00:00Z"})
        code, p = run(w)
        ok(code == 4 and "game_close" not in tools(w) and w.game["pid"] == 9999, "a foreign game is not closed")
        ok(owes(owed(p.journal.rows())) and w.summaries[-1][1]["restore"]["saves"] == "failed",
           "the restore is owed and the report says so")
        w.on_scenario, n = None, len(w.calls)
        code2, _ = run(w)
        ok(code2 == 2 and len(w.calls) == n, "a new run refuses while an earlier one owes a restore")
        w.game = None  # the user closed it
        ok(resume(w, p.run_dir) == 0 and saves_back(w) and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before,
           "--restore-run puts everything back once the game is closed")
        ok(not owes(owed(Journal(os.path.join(p.run_dir, "journal.jsonl")).rows())), "and the journal owes nothing")
        ok(resume(w, p.run_dir) == 0, "a second --restore-run has nothing to do")

        # 12. a run killed right after its boot (no finally): --restore-run closes its game and puts all back
        w = world()
        w.scenario_raise = Killed()
        p = Pipeline(ns(w), w)
        p.finish = lambda: None  # what SIGKILL skips
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                p.run()
            ok(False, "Killed goes through")
        except Killed:
            ok(True, "")
        with open(w.lock_file, "w") as f:  # the killed run's lock stays behind
            json.dump({"pid": 2 ** 22 + 9, "run_dir": p.run_dir}, f)
        for rel, text in w.writes.items():
            with open(os.path.join(w.docs, rel), "a") as f:
                f.write(text)
        ok(w.game is not None and owes(owed(p.journal.rows())), "the killed run left its game and a debt")
        ok(resume(w, p.run_dir) == 0 and w.game is None and tools(w)[-2:] == ["game_close", "mod_install"]
           and saves_back(w) and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before,
           f"--restore-run closes the run's own game and puts everything back ({tools(w)})")

        # 13. --only keeps one run: the other is not booted
        w = world()
        code, p = run(w, only="s2*")
        ok(code == 0 and tools(w).count("game_cycle") == 1 and w.calls[2][1]["loadSlot"] == 98, "--only s2*")

        # 14. a boot that fails skips its run, closes that game, and the next run still goes
        w = world()
        w.boot_works = False
        code, p = run(w)
        ok(code == 2 and tools(w).count("game_cycle") == 2 and tools(w).count("game_close") == 2 and saves_back(w),
           f"failed boots are closed and counted ({code}, {tools(w)})")

        # 15. --no-reinstall keeps the tested build, says so, and is not a failure
        w = world()
        code, p = run(w, runs="one", no_reinstall=True)
        ok(code == 0 and tools(w).count("mod_install") == 1 and not owes(owed(p.journal.rows()))
           and w.summaries[-1][1]["restore"]["install"] == "not run", "--no-reinstall keeps the tested build")

        # 16. Windows' clock an hour off WSL's: the one game after a boot that found none is still the run's
        w = world()
        w.skew = 3600
        code, p = run(w, runs="one")
        ok(code == 0 and tools(w).count("game_close") == 1 and w.game is None, "a clock gap does not hide the game")

        # 17. the mod manager fails the reinstall: exit 4, the install owed; --restore-run finishes it later
        w = world()
        w.on_scenario = lambda w: setattr(w, "install_works", False)
        code, p = run(w, runs="one")
        pipe = w.summaries[-1][1]
        ok(code == 4 and pipe["restore"]["install"] == "failed" and pipe["first_line"] == LINE_RESTORE
           and saves_back(w) and owes(owed(p.journal.rows())), f"a failed reinstall is reported ({code}, {pipe})")
        w.install_works, w.on_scenario = True, None
        ok(resume(w, p.run_dir) == 0 and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before,
           "--restore-run reinstalls the build kept before")

        # 18. --dry-run checks e2e.yaml and runs scenario.py --dry-run on each run's suites, touching nothing
        w = world()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = dry_run(ns(w))
        ok(code == 0 and "run one" in buf.getvalue() and w.calls == [] and not os.path.exists(w.store_dir),
           f"--dry-run passes on valid suites ({code})")
        with open(os.path.join(w.tests, "e2e.yaml"), "w") as f:
            f.write("mod: X\nruns: []\n")
        with contextlib.redirect_stderr(io.StringIO()):
            ok(dry_run(ns(w)) == 2, "--dry-run fails on a broken e2e.yaml")

        # 19. Mcp: its own process group, tool errors, a call that may have run is never sent twice
        d = tempfile.mkdtemp(dir=w.root)
        server = os.path.join(d, "fake_server.py")
        with open(server, "w") as f:
            f.write(FAKE_SERVER)
        calls = []
        m = Mcp({"MELE_DOTNET": sys.executable, "MELE_DLL": server}, calls.append)
        try:
            ok(m.tools() >= {"le_status", "mod_install", "game_cycle", "game_close"}, "Mcp lists the server's tools")
            r = m.call("le_status", {}, 10)
            ok(r["legendaryEditionDir"] == "X:\\LE" and r["sid"] != os.getsid(0), "the server runs in its own session")
            try:
                m.call("mod_install", {"game": GAME, "mod": "x"}, 10)
                ok(False, "isError raises")
            except scenario.ToolError as e:
                ok("M3 refused" in str(e), "isError raises ToolError with the text")
            try:
                m.call("game_close", {"game": GAME}, 10)
                ok(False, "a dead server raises")
            except scenario.ToolError as e:
                ok("may have run" in str(e), f"a call the server may have run is not sent again: {e}")
            ok(m.call("le_status", {}, 10)["legendaryEditionDir"] == "X:\\LE", "the next call starts a new server")
            try:
                m.call("game_console", {}, 10)
                ok(False, "a tool off the list is refused")
            except scenario.GuardError:
                ok(True, "")
            ok([c["tool"] for c in calls] == ["le_status", "mod_install", "game_close", "le_status"]
               and calls[1]["ok"] is False, "every call is recorded")
        finally:
            m.close()

        # 20. stream(): Ctrl-C forwards SIGINT, the child finishes its clean-up, the interrupt goes on up
        d = tempfile.mkdtemp(dir=w.root)
        child = ("import signal, sys, time\n"
                 "def bye(*a):\n    print('cleaned', flush=True); sys.exit(3)\n"
                 "signal.signal(signal.SIGINT, bye)\nprint('ready', flush=True)\ntime.sleep(30)\n")
        proc = Deps({}).popen([sys.executable, "-I", "-c", child])
        lines = []

        def hook(text):
            if text == "ready":
                raise KeyboardInterrupt
        try:
            stream(proc, "", os.path.join(d, "log"), 60, lines.append, on_line=hook)
            ok(False, "the interrupt goes on up")
        except KeyboardInterrupt:
            ok(lines == ["ready", "cleaned"] and proc.returncode == 3, f"the child cleaned up first: {lines}")
        proc = Deps({}).popen([sys.executable, "-I", "-c", "import time; print('x', flush=True); time.sleep(30)"])
        t0 = time.time()
        ok(stream(proc, "", os.path.join(d, "log2"), 1, lambda s: None) is None and time.time() - t0 < 20,
           "a child past its time is stopped and reported as None")

        # 21. a game opened during the 20 s wait before a boot: no game_cycle over it, it is left alone
        w = world()
        fake_sleep = w.sleep

        def sleep_then_open(seconds, w=w):
            fake_sleep(seconds)
            if seconds >= 10 and w.game is None:
                w.game = {"pid": 7777, "start_utc": utc_now()}
        w.sleep = sleep_then_open
        code, p = run(w)
        ok(w.cycled_over == [] and tools(w).count("game_cycle") == 1 and w.game["pid"] == 7777,
           f"no game_cycle while another game runs ({tools(w)}, {w.cycled_over})")
        ok(code == 4 and owes(owed(p.journal.rows())) and any("did not start" in x for x in p.problems),
           f"the run stops and the restore waits for that game ({code}, {p.problems})")
        w.game, w.sleep = None, fake_sleep
        ok(resume(w, p.run_dir) == 0 and saves_back(w), "the restore ends once that game is closed")

        # 22. a run made with --out elsewhere that owes a restore stops the next run (the store's index)
        w = world()
        w.on_scenario = lambda w: setattr(w, "install_works", False)
        code, p = run(w, runs="one", out=os.path.join(w.root, "elsewhere"))
        ok(code == 4 and owes(owed(p.journal.rows())) and glob.glob(os.path.join(w.store_dir, INDEX_DIR, "*.json")),
           "the --out run owes the reinstall and is in the index")
        w.install_works, w.on_scenario, n = True, None, len(w.calls)
        code2, p2 = run(w, runs="one")
        ok(code2 == 2 and len(w.calls) == n and w.summaries[-1][1]["first_line"].startswith("Run the restore")
           and any(p.run_dir in x for x in p2.details), f"the next run refuses and names it ({code2}, {p2.details})")
        ok(resume(w, p.run_dir) == 0 and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before
           and not glob.glob(os.path.join(w.store_dir, INDEX_DIR, "*.json")),
           "--restore-run puts the build back and drops the index file")
        code3, _ = run(w, runs="one")
        ok(code3 == 0, "then a new run goes")

        # 23. a killed run's stale lock names a run that owes: the lock is not taken over, except by its restore
        w = world()
        w.scenario_raise = Killed()
        p = Pipeline(ns(w, out=os.path.join(w.root, "elsewhere")), w)
        p.finish = lambda: None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                p.run()
        except Killed:
            pass
        with open(w.lock_file, "w") as f:
            json.dump({"pid": 2 ** 22 + 9, "run_dir": p.run_dir}, f)
        shutil.rmtree(os.path.join(w.store_dir, INDEX_DIR))  # the lock alone has to catch it
        w.scenario_raise, n = None, len(w.calls)
        code, p2 = run(w)
        ok(code == 2 and len(w.calls) == n and read_json(w.lock_file)["run_dir"] == p.run_dir and w.game is not None,
           f"a stale lock naming an owing run refuses the new run and stays ({code}, {w.calls[n:]})")
        ok(resume(w, p.run_dir) == 0 and w.game is None and not os.path.exists(w.lock_file)
           and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before, "its own restore takes the lock and ends it")

        # 24. an empty lock is a run that has not written it yet; an old empty one is taken over
        w = world()
        os.makedirs(os.path.dirname(w.lock_file))
        open(w.lock_file, "w").close()
        code, p = run(w, runs="one")
        ok(code == 2 and w.calls == [] and os.path.exists(w.lock_file), "a fresh empty lock refuses")
        old = time.time() - 2 * LOCK_FRESH
        os.utime(w.lock_file, (old, old))
        code, p = run(w, runs="one")
        ok(code == 0 and not os.path.exists(w.lock_file), "an old empty lock is taken over")

        # 25. while waiting for a cut-short boot's game, a failed task list read never counts as closed
        w = world()
        p = Pipeline(ns(w), w)
        p.run_dir = tempfile.mkdtemp(dir=w.root)
        p.journal = Journal(os.path.join(p.run_dir, "journal.jsonl"))
        p.journal.intent("boot", run="one", slot=99, map="BIOA_ICE00")
        reads = [0]
        listed = w.tasklist

        def flaky():
            reads[0] += 1
            if reads[0] > 1:
                raise RuntimeError("tasklist failed")
            return listed()
        w.tasklist = flaky
        with contextlib.redirect_stdout(io.StringIO()):
            closed = p.close_game()
        ok(closed is False and owed(p.journal.rows())["game"] is not None
           and any("did not say" in x for x in p.problems), "an unknown task list keeps the close owed")

        # 26. a boot with no recorded process (killed during game_cycle): --restore-run never closes a game by time
        w = world()
        w.cycle_raise = Killed()
        p = Pipeline(ns(w, runs="one"), w)
        p.finish = lambda: None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                p.run()
        except Killed:
            pass
        w.cycle_raise, n = None, len(w.calls)
        ok(owed(p.journal.rows())["game"]["done"] is None and w.game is not None, "the boot has no done row")
        ok(resume(w, p.run_dir) == 4 and "game_close" not in tools(w)[n:] and w.game is not None,
           f"a game proven only by its start time is left open ({tools(w)[n:]})")
        w.game = None
        ok(resume(w, p.run_dir) == 0 and saves_back(w) and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before,
           "once it is closed the restore ends")

        # 27. the real archive: an install record naming another moddesc.ini stops the run before any install
        w = world()
        with open(os.path.join(w.dlc_dir(w.dlc), "_metacmm.txt"), "w") as f:
            f.write(metacmm("f" * 32))
        code, p = run(w)
        ok(code == 2 and tools(w) == ["le_status"] and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before
           and any("could not keep a copy" in x for x in p.problems),
           f"ArchiveError: exit 2, nothing installed ({code}, {tools(w)}, {p.problems})")
        code, p = run(w, template=os.path.join(w.root, "nowhere"))
        ok(code == 2 and tools(w).count("mod_install") == 0, "a template that is not a mod folder stops it too")

        # 28. suite files that ask for what e2e.py does itself are refused before anything is built, installed or
        #     started: saves: true; a quicksave inside a macro; a clean file passes (an unused macro never runs)
        ok(set(OWN_KINDS) <= set(scenario.KINDS) and set(OWN_FLAGS) <= scenario.TOP,
           "OWN_KINDS and OWN_FLAGS are scenario.py's own names")
        w = world()
        s1, s2 = os.path.join(w.tests, "s1.yaml"), os.path.join(w.tests, "s2.yaml")
        with open(os.path.join(w.tests, "_inc.yaml"), "w") as f:
            f.write("macros:\n  never:\n    - load: {slot: 99, map: BIOA_ICE00}\n")
        clean = "include: [_inc.yaml]\n" + SUITE.format(title="Suite one")
        with open(s1, "w") as f:
            f.write(clean)
        ok(own_steps(scenario.load_file(s1)) == [], "a clean file asks for nothing e2e.py does (unused macro)")
        code, p = run(w, runs="one")
        ok(code == 0 and LINE_OWN not in p.problems, f"a clean file runs ({code}, {p.problems})")
        with open(s1, "w") as f:
            f.write("saves: true\n" + SUITE.format(title="Suite one"))
        n = len(w.calls)
        code, p = run(w, build=True, dist=None)
        ok(code == 2 and len(w.calls) == n and LINE_OWN in p.problems and "Building the mod" not in p.output
           and "BUILD" not in [h[0] for h in p.history] and any(x.endswith("s1.yaml: saves: True") for x in p.details),
           f"saves: true is refused before the build, nothing sent to the game ({code}, {p.details})")
        ok(not owes(owed(p.journal.rows())) and not os.path.exists(w.lock_file), "the refusal owes nothing")
        ok(w.summaries[-1][1]["first_line"] == LINE_OWN,
           f"the summary starts with what to do, not 'nothing': {w.summaries[-1][1]['first_line']}")
        n = len(w.calls)
        code, p = run(w, only="s2*")
        ok(code == 0 and [t for t, _ in w.calls[n:]].count("game_cycle") == 1,
           "a refused file that --only leaves out is not refused")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = dry_run(ns(w))
        ok(code == 2 and LINE_OWN in err.getvalue() and "s1.yaml: saves: True" in err.getvalue(),
           f"--dry-run refuses it too ({code}): {err.getvalue()}")
        with open(s1, "w") as f:
            f.write(clean)
        macro = ("career: Car00\nsaves: true\nmacros:\n  keep:\n    - quicksave: {}\n"
                 + SUITE.format(title="Suite two").replace("      - sleep: 0", "      - sleep: 0\n      - use: keep"))
        with open(s2, "w") as f:
            f.write(macro)
        n = len(w.calls)
        code, p = run(w)
        ok(code == 2 and len(w.calls) == n
           and any(x.endswith("s2.yaml: c1.steps step 2: quicksave (inside a macro)") for x in p.details),
           f"a quicksave inside a macro is found and named by file, check and kind ({code}, {p.details})")
        with open(s2, "w") as f:  # no flags: the walk alone finds every list's steps, macros inlined
            f.write("suite: t\ntitle: x\nmacros:\n  keep:\n    - quicksave: {}\nsetup:\n  - sleep: 0\n"
                    "teardown:\n  - load: {slot: 1, map: BIOA_ICE00}\nchecks:\n  - id: c1\n    steps:\n"
                    "      - use: keep\n    cleanup:\n      - restore_saves: {}\n")
        found = [x.split(": ", 1)[1] for x in own_steps(scenario.load_file(s2))]
        ok(found == ["teardown step 1: load", "c1.steps step 1: quicksave (inside a macro)",
                     "c1.cleanup step 1: restore_saves"], f"own_steps walks setup, steps, cleanup, teardown: {found}")
        with open(s2, "w") as f:  # a check may have the id macros: its steps run, so they are walked too
            f.write("suite: t\ntitle: x\nmacros:\n  m:\n    - sleep: 0\nchecks:\n  - id: macros\n    steps:\n"
                    "      - load: {slot: 1, map: BIOA_ICE00}\n      - use: m\n    cleanup:\n      - sleep: 0\n")
        found = [x.split(": ", 1)[1] for x in own_steps(scenario.load_all([s2])[0])]
        ok(found == ["macros.steps step 1: load"], f"a check with the id macros is walked: {found}")

        # 29. --restore-run: a Ctrl-C after the lock is taken, before the restore begins, leaves no lock behind; the
        #     restore then goes, and closes its last mele-mcp session before it lets the lock go
        w = world()
        w.scenario_raise = Killed()
        p = Pipeline(ns(w, runs="one"), w)
        p.finish = lambda: None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                p.run()
        except Killed:
            pass
        w.scenario_raise, real_load = None, load_config

        def interrupted(path):
            ok(os.path.exists(w.lock_file), "the restore holds the lock when the Ctrl-C comes")
            raise KeyboardInterrupt("SIGINT")
        globals()["load_config"] = interrupted
        try:
            resume(w, p.run_dir)
            ok(False, "the Ctrl-C goes on up")
        except KeyboardInterrupt:
            ok(not os.path.exists(w.lock_file) and owes(owed(p.journal.rows())),
               "a Ctrl-C before the restore began leaves no lock, and the debt stays")
        finally:
            globals()["load_config"] = real_load
        ok(resume(w, p.run_dir) == 0 and w.game is None and not w.mcp_open and w.lock_at_close is True
           and not os.path.exists(w.lock_file) and w.dlc_files(w.dlc_dir(w.dlc))["sha256"] == w.before,
           "the restore then ends, its mele-mcp session closed before the lock goes")

        # 30. restore_world: a copy that fails part-way leaves no temp file in the saves folder
        w = world()
        snap = os.path.join(w.root, "snap", "world")
        os.makedirs(os.path.dirname(snap))
        snap_world(w.docs, snap)
        with open(os.path.join(w.docs, "Save", "ME1", "Career1", "a.pcsav"), "a") as f:
            f.write("played")
        real_copy = shutil.copy2

        def torn(src, dst, *a, **k):
            with open(dst, "w") as f:
                f.write("part")
            raise OSError(28, "No space left on device")
        shutil.copy2 = torn
        try:
            restore_world(snap, w.docs, os.path.join(w.root, "away"))
            ok(False, "a failed copy raises")
        except OSError:
            left = [x for x in glob.glob(os.path.join(w.docs, "**", "*"), recursive=True) if x.endswith(".e2e-tmp")]
            ok(left == [], f"the temp file of a failed copy is removed: {left}")
        finally:
            shutil.copy2 = real_copy
        ok(restore_world(snap, w.docs, os.path.join(w.root, "away2"))["ok"] and saves_back(w),
           "the next restore puts the file back")

        # 31. game starts that name other MeleBridge versions: the merged results and the summary name each
        w = world()
        w.bridges = {"two": "5"}
        code, p = run(w)
        res, pipe = w.summaries[-1]
        ok(code == 0 and res["bridge"] == "6 (one), 5 (two)" and res["server"]["version"] == "0.1.0.0",
           f"starts that disagree are each named: {res.get('bridge')}, {res.get('server')}")
        with open(sibling("e2e_report").write_summary(p.run_dir, res, pipeline=pipe), encoding="utf-8") as f:
            text = f.read()
        ok("MeleBridge 6 (one), 5 (two), mele-mcp 0.1.0.0" in text, "the summary names the versions")
        ok(one_version([("a", None), ("b", "")]) is None and one_version([("a", None), ("b", "6"), ("c", "6")]) == "6",
           "a start with no version is passed over")
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)
    print(f"e2e selftest: {passed[0]} checks passed")
    return 0


# ---- main ----

def main():
    p = argparse.ArgumentParser(description="Build, install and test a mod in LE1 end to end, then put everything "
                                            "back (docs/e2e.md).")
    p.add_argument("tests_dir", nargs="?", help="the mod's tests folder, with e2e.yaml and the suite files")
    p.add_argument("--checkout", help="the mod's checkout to build (default: the git repo holding TESTS_DIR)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--build", action="store_true", help="build the mod first, in a build folder outside the checkout")
    g.add_argument("--dist", help="a built mod folder (moddesc.ini at its root) to test instead")
    p.add_argument("--only", help="passed to scenario.py: fnmatch patterns on <file id> and <file id>/<check id>")
    p.add_argument("--runs", help="comma list of run names from e2e.yaml (default: all)")
    p.add_argument("--out", help="the folder the run folder is made in (default: <store>/runs/<mod>)")
    p.add_argument("--template", help="a mod folder whose moddesc.ini matches the installed build (default: the "
                                      "tested mod folder), for its archive")
    p.add_argument("--no-reinstall", action="store_true", help="leave the tested build installed afterwards")
    p.add_argument("--dry-run", action="store_true", help="check e2e.yaml and the suites offline; touch nothing")
    p.add_argument("--restore-run", metavar="RUN_DIR", help="finish the restore a run left owing")
    p.add_argument("--selftest", action="store_true", help="check this script's own logic offline")
    args = p.parse_args()
    if args.selftest:
        return selftest()
    if not args.dry_run:
        for name in ("e2e_win", "e2e_install"):  # e2e_report is optional: a plainer page replaces its summary
            try:
                sibling(name)
            except Exception as e:
                print(f"e2e.py: a part of the test tools is missing ({name}: {type(e).__name__}: {e})", file=sys.stderr)
                return 2
    if args.restore_run:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, on_signal)
        try:
            return restore_run(args, Deps(scenario.settings()))
        except KeyboardInterrupt:  # before the restore began: nothing was changed
            return 3
        except SystemExit as e:
            if isinstance(e.code, str):
                print(f"e2e.py: {e.code}", file=sys.stderr)
                return 2
            raise
    if not args.tests_dir:
        p.print_usage(sys.stderr)
        return 2
    if args.dry_run:
        return dry_run(args)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)
    try:
        return Pipeline(args, Deps(scenario.settings())).run()
    except Stop as e:  # before the run folder exists: e2e.yaml, the game folder
        print(f"e2e.py: {e.words}", file=sys.stderr)
        for line in e.detail:
            print(f"  {line}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:  # before the run folder exists: nothing was changed
        return 3
    except SystemExit as e:  # scenario.settings() could not read build.env
        if isinstance(e.code, str):
            print(f"e2e.py: {e.code}", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())
