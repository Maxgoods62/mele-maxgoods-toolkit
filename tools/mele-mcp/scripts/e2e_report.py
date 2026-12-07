"""The one page a person reads after an in-game test run: summary.md in the run folder, in plain words.

  e2e_report.py RUN_DIR [--pipeline FILE]    writes RUN_DIR/summary.md from RUN_DIR/results.json
  e2e_report.py --selftest

Line 1 says what the reader must do. Then how many checks passed, then groups: what broke, what was slow or unsure,
what did not run and why, the pictures to look at, what passed. Everything technical (ids, seen and expected values,
file names, hashes) sits below the line "Details (you can skip this):". The plain part is written from each check's
and step's "say" sentence, which the suites write for a person who does not code.

res is a scenario.py results.json dict; pipeline (from e2e.py) is None or {first_line, build {mod, ref, mod_commit,
mod_dirty, dlc_sha256}, install_verified, restore {saves, install, game_closed}, problems [plain lines], runs [{name,
exit, results}]}.
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile

DETAILS = "Details (you can skip this):"
LINE_RESTORE = "Run the restore before you play: the test could not put everything back."
LINE_SAVES = "Run the save restore before you play: the test could not put your saves back."
LINE_VERSION = "The game does not run the version being tested. Nothing was tested."
LINE_NOTHING = "What you need to do: nothing."
LINE_BACK = " The game is back as it was before the test."
PASSED = ("PASS", "REVIEW")
MAX_PICTURES = 5
VERSION_MARK = "does not have the version being tested installed"

_LINT = [
    (re.compile(r"`"), "a backtick"),
    (re.compile(r"\w[\\/]\w"), "a path"),
    (re.compile(r"\.(ya?ml|py|uc|pcc|sav|json|md|sh|asi|ini|tsv|txt|m3cd|ps1)\b", re.I), "a file name"),
    (re.compile(r"\b(?=[0-9a-fA-F]*[0-9])(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,}\b"), "a hash"),
    (re.compile(r"\b[A-Za-z0-9]+_[A-Za-z0-9_]+\b"), "a name with underscores"),
    (re.compile(r"\b[a-z]+[A-Z]\w*"), "a code name"),
    (re.compile(r"\b[A-Z][a-z]+[A-Z]\w*"), "a code name"),
    (re.compile(r"[A-Za-z_]\.[A-Za-z_]{2,}"), "a dotted name"),
    (re.compile(r"(^|\s)--\w"), "a command option"),
]


def plain_problems(text):
    """What makes a text unfit for the plain part of the page ([] when it reads as plain words)."""
    out = []
    for rx, what in _LINT:
        m = rx.search(text or "")
        if m and what not in out:
            out.append(f"{what} ({m.group(0).strip()})")
    return out


# ---- words ----

def _clean(text):
    return re.sub(r"\s+", " ", str(text or "").replace("`", "")).strip()


def _bare(text):
    """A sentence without its end mark, so it can sit before a colon."""
    return _clean(text).rstrip(" .!?:;")


def _sentence(text):
    t = _clean(text)
    return t if not t or t[-1] in ".!?" else t + "."


def _plural(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _number(value):
    """A short number for a seen value, or None when the value is not a number."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        x = float(str(value).strip())
    except ValueError:
        return None
    if x != x or abs(x) == float("inf"):
        return None
    return str(int(x)) if x == int(x) and abs(x) < 1e15 else f"{x:.1f}"


def check_name(check):
    return _bare(check.get("say") or check.get("title") or check.get("id") or "a check") or "a check"


def _first_bad(steps, statuses=("FAIL", "ERROR")):
    return next((s for s in steps or [] if s.get("status") in statuses), None)


def _step_words(step):
    """The step's plain sentence; else its name when that reads as plain words (suites written before say)."""
    say = _bare((step or {}).get("say"))
    if say:
        return say
    name = _bare((step or {}).get("name"))
    return name if name and not plain_problems(name) else None


def _measured(step):
    """' (measured N)' for a numeric seen value of a step that has words (a bare number means nothing)."""
    n = _number((step or {}).get("seen"))
    return f" (measured {n})" if n is not None and _step_words(step) else ""


def _setup_reason(check, file):
    """The plain reason a file's checks did not run, from the setup step that failed."""
    m = re.match(r"setup step (\d+)", check.get("reason") or "")
    step = None
    if m and file:
        step = next((s for s in file.get("setup") or [] if str(s.get("i")) == m.group(1)), None)
    words = _step_words(step)
    return "the game was not in the state these checks start from" + (f" ({words})" if words else "")


def classify(check):
    """broke, not_run or passed."""
    st, reason = check.get("status"), check.get("reason") or ""
    if st in PASSED:
        return "passed"
    if st == "FAIL":
        return "broke"
    if st == "ERROR" and check.get("steps") and not reason.startswith(("setup", "stopped:", "no check ran")):
        return "broke"
    return "not_run"


def _unsure(check):
    return check.get("status") in PASSED and (bool(check.get("warns")) or _first_bad(check.get("steps"), ("WARN",)))


def plain_reason(check, file=None):
    """Why a check failed or did not run, in plain words ('' for a passed check)."""
    st, reason = check.get("status"), check.get("reason") or ""
    kind = classify(check)
    if kind == "broke":
        step = _first_bad(check.get("steps"))
        words = _step_words(step)
        if st == "ERROR":
            return ("the test itself hit a problem at this step: " + words + _measured(step) if words
                    else "the test itself hit a problem")
        return ("this step did not work: " + words + _measured(step) if words
                else "one of its steps did not give the expected result")
    if kind == "passed":
        return ""
    if st == "ABORTED":
        return "the test run was stopped before it got this far"
    if reason.startswith("setup step"):
        return _setup_reason(check, file)
    if reason.startswith("no check ran"):
        return "the test could not read the game values it has to put back afterwards"
    if reason.startswith("stopped:") or st == "ERROR":
        return "the test run stopped while this check was running"
    if reason in ("needs a person",) or reason.startswith("setup:"):
        return "it needs a person at the game"
    step = _first_bad(check.get("steps"), ("SKIP",))
    words = _step_words(step)
    if words:
        return "this step could not be done: " + words
    text = _bare(reason)
    if text and not plain_problems(text):
        return text
    return "the test file says to leave it out for now"


def plain_check_line(check, file=None):
    """One plain line for a check: its sentence, what happened, and why."""
    name, st = check_name(check), check.get("status")
    kind = classify(check)
    if kind == "passed":
        if st == "REVIEW":
            return f"{name}: passed. Look at its picture."
        if _unsure(check):
            step = _first_bad(check.get("steps"), ("WARN",))
            words = _step_words(step)
            return (f"{name}: passed, but this was slow or unsure: {words}{_measured(step)}." if words
                    else f"{name}: passed, but something was slow or unsure.")
        return f"{name}: passed."
    if kind == "broke":
        return f"{name}: failed, {plain_reason(check, file)}."
    return f"{name}: not run, because {plain_reason(check, file)}."


# ---- the page ----

def _checks(res):
    return [(f, c) for f in (res or {}).get("files") or [] for c in f.get("checks") or []]


def _pictures(checks):
    out = []
    for f, c in checks:
        if c.get("status") == "REVIEW":
            shots = c.get("shots") or []
            out.append((f, c, shots))
    return out


def _version_blocked(res, pipeline):
    if pipeline and pipeline.get("install_verified") is False:
        return True
    if ((res or {}).get("install_check") or {}).get("ok") is False:
        return True
    texts = [str(w) for w in (res or {}).get("warns") or []] + [str((res or {}).get(k) or "") for k in ("blocked", "reason")]
    return any(VERSION_MARK in t or LINE_VERSION in t for t in texts)


def _not_left_as_found(pipeline):
    r = (pipeline or {}).get("restore") or {}
    return r.get("saves") == "failed" or r.get("install") == "failed" or r.get("game_closed") is False


def _saves_pending(res):
    saves = (res or {}).get("saves") or {}
    return saves.get("state") in ("held", "failed") or (res or {}).get("exit") == 4


def first_line(res, pipeline=None, pictures=0):
    if pipeline and _clean(pipeline.get("first_line")):
        return _sentence(pipeline["first_line"])
    if _not_left_as_found(pipeline):
        return LINE_RESTORE
    if pipeline is None and _saves_pending(res):
        return LINE_SAVES
    if _version_blocked(res, pipeline):
        return LINE_VERSION
    line = LINE_NOTHING
    r = (pipeline or {}).get("restore") or {}
    if pipeline and r.get("saves") in ("same", "restored") and r.get("install") in ("same", "restored") \
            and r.get("game_closed") is not False:
        line += LINE_BACK
    if pictures:
        line += f" Look at {_plural(pictures, 'picture')}."
    return line


def summary_lines(res, pipeline=None, run_dir=None):
    """The page as a list of lines."""
    res = res or {}
    checks = _checks(res)
    pics = _pictures(checks)
    n_pics = sum(max(1, len(s)) for _, _, s in pics)
    lines = [first_line(res, pipeline, n_pics)]

    passed = [(f, c) for f, c in checks if classify(c) == "passed"]
    broke = [(f, c) for f, c in checks if classify(c) == "broke"]
    not_run = [(f, c) for f, c in checks if classify(c) == "not_run"]
    unsure = [(f, c) for f, c in passed if _unsure(c)]
    mod = _bare(((pipeline or {}).get("build") or {}).get("mod"))
    lead = f"{mod}: " if mod and not plain_problems(mod) else ""
    if checks:
        count = f"{lead}{len(passed)} of {_plural(len(checks), 'check')} passed."
    else:
        count = f"{lead}Nothing was tested."
    if res.get("status") in ("ABORTED", "STOPPED", "ERROR"):
        count += " The test run stopped early."
    lines.append(count)
    if (((pipeline or {}).get("build") or {}).get("mod_dirty")) in (True, 1, "1", "true"):
        lines.append("The version tested holds changes that are not saved in the project history yet.")

    def group(title, items, count=None):
        if items:
            lines.extend(["", f"{title} ({len(items) if count is None else count}):"] + [f"- {x}" for x in items])

    problems = [_sentence(p) for p in (pipeline or {}).get("problems") or [] if _clean(p)]
    for run in (pipeline or {}).get("runs") or []:
        if not run.get("results") and run.get("exit") not in (0, None):
            name = _bare(run.get("name"))
            problems.append(f"The tests of the {name} part did not run." if name and not plain_problems(name)
                            else "One part of the tests did not run.")
    group("Problems during the run", problems)
    if checks:
        if broke:
            group("What broke", [f"{check_name(c)}: {plain_reason(c, f)}." for f, c in broke])
        else:
            lines.extend(["", "What broke: nothing."])
    group("Slow or unsure, but passed", [_unsure_line(c) for _, c in unsure])
    group("Not run", [f"{check_name(c)}: {plain_reason(c, f)}." for f, c in not_run])
    if pics:
        items = [f"{check_name(c)}" + (f" ({_plural(len(s), 'picture')})" if len(s) > 1 else "") + "." for _, c, s in pics]
        if len(pics) > MAX_PICTURES:
            items = items[:MAX_PICTURES] + [f"and {len(pics) - MAX_PICTURES} more."]
        group("Pictures to look at", items, len(pics))
        lines.append("Where the pictures are is written under Details, below.")
    group("What passed", [f"{check_name(c)}." for f, c in passed])

    lines += ["", DETAILS, ""] + _details(res, pipeline, run_dir, checks)
    return lines


def _unsure_line(check):
    step = _first_bad(check.get("steps"), ("WARN",))
    words = _step_words(step)
    if words:
        return f"{check_name(check)}: this was slow or unsure: {words}{_measured(step)}."
    return f"{check_name(check)}: something was slow or unsure."


def _short(value, n=200):
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = text.replace("\n", " | ")
    return text if len(text) <= n else text[:n] + " ..."


def _step_label(s):
    return " ".join(str(x) for x in ("step", s.get("i"), s.get("kind"), s.get("name")) if x not in (None, ""))


def _details(res, pipeline, run_dir, checks):
    out = []
    if run_dir:
        out.append(f"- Run folder: {run_dir}")
    if pipeline:
        b = pipeline.get("build") or {}
        if b:
            out.append(f"- Build: mod {b.get('mod')}, ref {b.get('ref')}, commit {b.get('mod_commit')}, "
                       f"dirty {b.get('mod_dirty')}, DLC files sha256 {b.get('dlc_sha256')}")
        out.append(f"- Install verified: {pipeline.get('install_verified')}")
        r = pipeline.get("restore") or {}
        out.append(f"- Restore: saves {r.get('saves')}, install {r.get('install')}, game closed {r.get('game_closed')}")
        if _not_left_as_found(pipeline) and run_dir:
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "e2e.py")
            out.append(f"- To finish the restore, with the game closed: python3 -I {script} --restore-run {run_dir}")
        for run in pipeline.get("runs") or []:
            out.append(f"- Run {run.get('name')}: exit {run.get('exit')}, results {run.get('results')}")
        for line in pipeline.get("details") or []:  # e2e.py's own technical lines (paths, hashes, tool replies)
            out.append(f"- {_short(line, 300)}")
    elif _saves_pending(res):
        out.append("- Saves not restored: close the game, then run python3 -I scenario.py --restore-saves "
                   f"(backup {((res.get('saves') or {}).get('backup'))})")
    if res:
        server = res.get("server") or {}
        out.append(f"- Scenario run {res.get('suite')} {res.get('stamp')}: status {res.get('status')}, exit "
                   f"{res.get('exit')}, MeleBridge {res.get('bridge')}, mele-mcp "
                   f"{server.get('version') if isinstance(server, dict) else server}")
    ic = (res or {}).get("install_check")
    if ic:
        out.append(f"- Installed version check: ok {ic.get('ok')}, required {ic.get('required')}, seen {ic.get('seen')}")
    lint = []
    for f in (res or {}).get("files") or []:
        fid = f.get("id")
        bad_setup = [s for s in f.get("setup") or [] if s.get("status") in ("FAIL", "ERROR", "WARN")]
        for s in bad_setup:
            out.append(f"- {fid} setup {_step_label(s)}: {s.get('status')}, "
                       f"seen {_short(s.get('seen'), 120)}, expected {_short(s.get('expected'), 80)}, "
                       f"{_short(s.get('detail'))}")
        for w in f.get("warns") or []:
            out.append(f"- {fid} warning: {_short(w)}")
        for where, text in [(f"file {fid}", f.get("say"))]:
            if text and plain_problems(text):
                lint.append(f"{where}: {', '.join(plain_problems(text))}")
    for f, c in checks:
        label = f"{f.get('id')}/{c.get('id')}"
        line = f"- {label}: {c.get('status')}, {c.get('duration', 0)} s"
        if c.get("row"):
            line += f", row {_short(c.get('row'), 120)}"
        if c.get("reason"):
            line += f", reason {_short(c.get('reason'))}"
        out.append(line)
        for s in c.get("steps") or []:
            if s.get("status") in ("FAIL", "ERROR", "WARN", "SKIP", "ABORTED"):
                out.append(f"  - {_step_label(s)}: {s.get('status')}, seen "
                           f"{_short(s.get('seen'), 120)}, expected {_short(s.get('expected'), 80)}, "
                           f"{_short(s.get('detail'))}")
        for w in c.get("warns") or []:
            out.append(f"  - warning: {_short(w)}")
        for p in c.get("shots") or []:
            out.append(f"  - picture: {os.path.join(run_dir, p) if run_dir and not os.path.isabs(p) else p}")
        texts = [("check", c.get("say"))] + [(f"step {s.get('i')}", s.get("say")) for s in c.get("steps") or []]
        for where, text in texts:
            if text and plain_problems(text):
                lint.append(f"{label} {where}: {', '.join(plain_problems(text))}")
        if not c.get("say"):
            lint.append(f"{label}: no plain sentence (say), the title was used")
    for w in (res or {}).get("warns") or []:
        out.append(f"- Run warning: {_short(w, 300)}")
    for text in (pipeline or {}).get("problems") or []:
        if plain_problems(str(text)):
            lint.append(f"pipeline problem line: {', '.join(plain_problems(str(text)))}")
    if lint:
        out.append("- Sentences to make plainer in the test files:")
        out += [f"  - {x}" for x in lint]
    return out


def write_summary(run_dir, res, pipeline=None):
    """Writes <run_dir>/summary.md (beside it first, then moved over it) and returns its path."""
    path = os.path.join(run_dir, "summary.md")
    text = "\n".join(summary_lines(res, pipeline, run_dir)) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".summary.", suffix=".tmp", dir=run_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


# ---- self-test ----

def _step(i, status="ok", say=None, seen=None, expected=None, kind="assert", detail=""):
    s = {"i": i, "kind": kind, "name": "", "status": status, "t": "2026-12-07T01:02:03.000", "ms": 10, "args": {},
         "seen": seen, "expected": expected, "detail": detail}
    if say is not None:
        s["say"] = say
    return s


def _check(cid, status, say, steps=(), reason="", warns=(), shots=()):
    return {"id": cid, "title": f"title of {cid}", "row": "", "say": say, "status": status, "reason": reason,
            "warns": list(warns), "duration": 1.5, "steps": list(steps), "cleanup": [], "shots": list(shots)}


def _sample():
    nov = {"id": "10-noveria-dock", "title": "Noveria dock", "say": "The galaxy map at the Noveria dock.",
           "status": "FAIL", "skip": None, "setup": [_step(1, say="The game is at the Noveria dock.")], "teardown": [],
           "warns": [], "shots": [], "checks": [
               _check("open", "PASS", "Opening the map at Noveria shows the Normandy at the dock.",
                      [_step(1, say="Press Enter at the console.", kind="key")]),
               _check("zoom", "FAIL", "Zooming out at the dock flies the Normandy away.",
                      [_step(1), _step(2, "FAIL", "The map comes back within 30 seconds", "31.24", "max 30",
                                       "wait_until", "not true within 30 s")],
                      reason="step 2 wait_until: not true within 30 s"),
               _check("slow", "PASS", "Leaving the dock brings the map back.",
                      [_step(1, "WARN", "The map comes back within 18 seconds", "22.0", "max 18")],
                      warns=["10-noveria-dock/slow step 1: slow"]),
               _check("look", "REVIEW", "The Normandy looks right next to the station.", [_step(1)],
                      shots=["shots/look-1.png"]),
               _check("crash", "ERROR", "Hovering a relay shows its name.",
                      [_step(1, "ERROR", "Hover the relay", detail="runner error: KeyError")],
                      reason="step 1 live_get: runner error"),
               _check("person", "SKIP", "Using a game pad moves the cursor.", reason="needs a person")]}
    cit = {"id": "11-citadel-dock", "title": "Citadel dock", "say": "The galaxy map at the Citadel dock.",
           "status": "ERROR", "skip": None, "setup": [_step(1, "FAIL", "The game is at the Citadel dock", "BIOA_NOR10",
                                                            "BIOA_STA00")],
           "teardown": [], "warns": [], "shots": [], "checks": [
               _check("cit-open", "ERROR", "Opening the map at the Citadel.", reason="setup step 1 status: no"),
               _check("cit-tech", "SKIP", "Leaving the Citadel.", reason="see tests/game/README.md for BIOA_STA00")]}
    return {"suite": "game", "stamp": "20261207-010203", "args": ["x"], "bridge": "4", "server": {"version": "0.1"},
            "status": "PASS", "files": [nov, cit], "saves": {}, "plot_restore": [], "warns": ["a run warning"],
            "exit": 1}


def selftest():
    fails = []

    def ok(cond, what):
        print(("ok   " if cond else "FAIL ") + what)
        if not cond:
            fails.append(what)

    def top(lines):
        return lines[:lines.index(DETAILS)]

    res = _sample()
    good = {"first_line": None, "build": {"mod": "Galaxy Map Normandy", "ref": "main",
                                          "mod_commit": "0123abc", "mod_dirty": False, "dlc_sha256": "ab" * 32},
            "install_verified": True, "restore": {"saves": "same", "install": "restored", "game_closed": True},
            "problems": [], "runs": [{"name": "noveria", "exit": 1, "results": "x/results.json"},
                                     {"name": "citadel", "exit": 2, "results": None}]}
    lines = summary_lines(res, good, "/runs/gmn/1")
    ok(lines[0] == LINE_NOTHING + LINE_BACK + " Look at 1 picture.", "first line: nothing to do, back as found, 1 picture")
    ok(lines[1] == "Galaxy Map Normandy: 3 of 8 checks passed.", "count line")
    t = top(lines)
    ok(not [x for x in t if plain_problems(x)], "plain part passes the plain-words lint")
    joined = "\n".join(t)
    ok("Zooming out at the dock flies the Normandy away: this step did not work: The map comes back within 30 seconds "
       "(measured 31.2)." in joined, "a failure reads from the check's and the step's sentences")
    ok("Leaving the dock brings the map back: this was slow or unsure: The map comes back within 18 seconds "
       "(measured 22)." in joined, "slow but passed")
    ok("Hovering a relay shows its name: the test itself hit a problem at this step: Hover the relay." in joined,
       "a runner error with steps counts as broken, in plain words")
    ok("Using a game pad moves the cursor: it needs a person at the game." in joined, "needs a person")
    ok("Opening the map at the Citadel: the game was not in the state these checks start from (The game is at the "
       "Citadel dock)." in joined, "setup failure names the setup step's sentence")
    ok("Leaving the Citadel: the test file says to leave it out for now." in joined,
       "a technical skip reason is replaced by plain words")
    ok("The tests of the citadel part did not run." in joined, "a run without results is a problem line")
    ok("Pictures to look at (1):" in joined and "What passed (3):" in joined and "What broke (2):" in joined
       and "Not run (3):" in joined, "groups with counts")
    d = lines[lines.index(DETAILS):]
    ok(any("10-noveria-dock/zoom: FAIL" in x for x in d) and any("seen 31.24, expected max 30" in x for x in d)
       and any(x.strip() == "- picture: /runs/gmn/1/shots/look-1.png" for x in d), "details: ids, seen vs expected, pictures")
    ok(not any("e2e.py --restore-run" in x for x in d), "no restore command when everything is back")
    d = summary_lines(res, dict(good, details=["artifact X:/dist/Mod; DLC_MOD_X sha256 " + "c" * 64]), "/r")
    ok(any(x == "- artifact X:/dist/Mod; DLC_MOD_X sha256 " + "c" * 64 for x in d[d.index(DETAILS):])
       and not any("sha256" in x for x in d[:d.index(DETAILS)]), "the pipeline's details go under Details only")

    # first-line priorities
    bad = dict(good, restore={"saves": "failed", "install": "same", "game_closed": True})
    lines = summary_lines(res, bad, "/runs/gmn/2")
    ok(lines[0] == LINE_RESTORE and any("--restore-run /runs/gmn/2" in x for x in lines), "restore failed: line 1 + command")
    ok(summary_lines(res, dict(good, restore={"saves": "same", "install": "same", "game_closed": False}))[0]
       == LINE_RESTORE, "game left open: restore line")
    blocked = dict(good, install_verified=False)
    ok(summary_lines({"files": []}, blocked)[0] == LINE_VERSION, "version blocked by the pipeline")
    stopped = {"suite": "game", "status": "STOPPED", "exit": 2, "files": [], "warns": [
        "The game does not have the version being tested installed: DLC_MOD_GalaxyMapNormandy differs. Nothing was tested."]}
    lines = summary_lines(stopped, None)
    ok(lines[0] == LINE_VERSION and lines[1] == "Nothing was tested. The test run stopped early.",
       "version blocked by scenario.py's require-install")
    ok(summary_lines({"status": "STOPPED", "exit": 2, "files": [], "install_check": {
        "required": {"DLC_MOD_X": "a" * 64}, "seen": {"DLC_MOD_X": "b" * 64}, "ok": False}})[0] == LINE_VERSION,
       "version blocked by the results' install check")
    ok(summary_lines(res, dict(good, first_line="The game is open. Close it first; the test starts its own game."))[0]
       == "The game is open. Close it first; the test starts its own game.", "the pipeline's own first line wins")
    ok(summary_lines(dict(res, saves={"state": "held"}, exit=4))[0] == LINE_SAVES, "scenario.py alone: saves pending")
    ok(summary_lines(dict(res, exit=0))[0] == LINE_NOTHING + " Look at 1 picture.", "scenario.py alone: no claim on the install")
    ok(summary_lines(res, dict(good, restore={"saves": "not run", "install": "not run", "game_closed": None}))[0]
       .startswith(LINE_NOTHING + " Look"), "restore not run: no 'back as it was' claim")

    # say texts that are not plain are flagged in the details, never refused
    tech = _sample()
    tech["files"][0]["checks"][0]["say"] = "Check D.TickCount in tests/game/_gmn.yaml"
    lines = summary_lines(tech, good)
    ok(any("Sentences to make plainer" in x for x in lines) and any("10-noveria-dock/open check" in x for x in lines),
       "a technical say is listed under Details")
    ok(plain_problems("Leaving the Noveria dock brings the map back within 4.5 seconds.") == [], "lint: plain sentence")
    ok(all(plain_problems(x) for x in ("see `x`", "tests/game", "a.yaml", "d1aca24e", "keep_ticking", "keepTicking",
                                       "GalaxyMapNormandy", "D.TickCount", "run --dry-run")), "lint: technical tokens")

    # plain_check_line
    c = res["files"][0]["checks"]
    ok(plain_check_line(c[0]) == "Opening the map at Noveria shows the Normandy at the dock: passed.", "line: passed")
    ok(plain_check_line(c[1]).startswith("Zooming out at the dock flies the Normandy away: failed, this step did not work"),
       "line: failed")
    ok(plain_check_line(c[3]) == "The Normandy looks right next to the station: passed. Look at its picture.", "line: review")
    ok(plain_check_line(c[5]) == "Using a game pad moves the cursor: not run, because it needs a person at the game.",
       "line: not run")
    ok(plain_check_line({"id": "x", "title": "Old title", "status": "PASS", "steps": []}) == "Old title: passed.",
       "line: title when there is no say")
    ok(summary_lines({})[1] == "Nothing was tested.", "empty results")

    # write_summary: atomic, no temp file left, real shape from scenario.py
    with tempfile.TemporaryDirectory(prefix="e2e_report-") as run:
        p = write_summary(run, res, good)
        ok(p == os.path.join(run, "summary.md") and os.listdir(run) == ["summary.md"], "write_summary: no temp file left")
        text = open(p, encoding="utf-8").read()
        ok(text.startswith(LINE_NOTHING) and DETAILS in text, "write_summary: the page")
        with open(os.path.join(run, "results.json"), "w", encoding="utf-8") as f:
            json.dump(res, f)
        with contextlib.redirect_stdout(io.StringIO()):
            code = main([run])
        ok(code == 0 and os.path.isfile(p), "CLI writes the page from results.json")
    print("e2e_report selftest:", "all passed" if not fails else f"{len(fails)} failed")
    return 1 if fails else 0


def main(argv):
    if argv == ["--selftest"]:
        return selftest()
    if not argv or argv[0].startswith("-") or len(argv) not in (1, 3) or (len(argv) == 3 and argv[1] != "--pipeline"):
        print(__doc__, file=sys.stderr)
        return 2
    run_dir = argv[0]
    try:
        with open(os.path.join(run_dir, "results.json"), encoding="utf-8") as f:
            res = json.load(f)
        pipeline = None
        if len(argv) == 3:
            with open(argv[2], encoding="utf-8") as f:
                pipeline = json.load(f)
        path = write_summary(run_dir, res, pipeline)
    except (OSError, ValueError) as e:
        print(f"e2e_report.py: {e}", file=sys.stderr)
        return 2
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
