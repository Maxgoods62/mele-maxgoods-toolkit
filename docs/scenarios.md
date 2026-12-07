# Scenario runner

`tools/mele-mcp/scripts/scenario.py` runs in-game tests from suite files, unattended, and writes a report. It runs on
LE1 only: `game` accepts only `LE1`, and the runner reads `MassEffect1.exe`, LE1's logs and `Save\ME1`. See
[games](games.md) for the other games. A suite lives with the mod it tests. [End-to-end runs](e2e.md) wrap it: they
build and install the mod, start the game, run the suites, then put everything back.

## Prerequisites

- LE1 running on any map, the main menu included.
- [MeleBridge](../tools/mele-bridge/README.md), with the DebugLogger and Kismet Logger ASIs. A bridge older than
  version 3 lacks the `status` and `keep_ticking` ops, and the run stops with "MeleBridge 3 or later is not installed".
  The run also stops at its start when `le_status` finds no LE1 folder, or when `DebugLogger.log` does not show the
  answer of a console command the runner sends: without that log every log check would pass on nothing. A missing
  `KismetLogger.log` is a warning, and the steps that read it fail.
- For a `cold_start` file, M3 and the LEX Interop ASI.
- mele-mcp deployed by `tools/mele-mcp/scripts/deploy.sh`. The runner starts its own server.
- WSL with Python 3. `.yaml` suites need PyYAML (`python3-yaml`); `.json` suites do not.
- Beside the runner, `e2e_win.py` and its `win/` folder for the `key` step, window pictures and the task list;
  `e2e_install.py` for `--require-install`; `e2e_report.py` for `summary.md`. Without them a `key` step fails, a
  screenshot goes through `game_screenshot`, `--require-install` counts the install as different, and `summary.md`
  is left out with a warning.

`MELE_DOTNET`, `MELE_DLL` or `MELE_OUT`, and `MELE_SCENARIO_OUT` come from the environment, then from
`tools/mele-mcp/build.env`. Every other `MELE_*` setting goes on to the server.

## Running

```
python3 -I scenario.py PATH [PATH...] [--only IDS] [--from ID] [--dry-run] [--out DIR] [--unattended]
                      [--require-install DLC=SHA256 ...]
python3 -I scenario.py --restore-saves [BACKUP_DIR] [--out DIR]
python3 -I scenario.py --selftest
```

| Argument | Meaning |
|---|---|
| `PATH` | A suite file (`.yaml`, `.yml`, `.json`) or a folder. A folder runs in name order and skips `_*`, `README*` and `e2e.yaml`. |
| `--only` | Comma list of `fnmatch` patterns on `<file id>` and `<file id>/<check id>`. A file with no check left runs nothing, not even its setup. |
| `--from` | Skips everything before the first file or check that matches. |
| `--dry-run` | Validates offline and prints the plan. No server starts. |
| `--out` | Report root, a Windows or `/mnt` path. Else the first file's `out`, `MELE_SCENARIO_OUT`, `%LOCALAPPDATA%\mele-mcp\scenarios`. |
| `--unattended` | A check with `needs: [user]`, or one reaching a `prompt` that does not hold yet, is SKIP. |
| `--require-install` | `DLC_FOLDER=SHA256`, repeatable. Before the first file, that installed DLC folder must hash to SHA256 (`e2e_install.dlc_files`), else nothing runs (see below). `--dry-run` prints the checks it would make. |
| `--restore-saves` | Puts a backup back, game closed. Without a folder it takes the one the save folder's `PENDING` names (see Saves). |
| `--selftest` | Checks the runner's own logic offline. |

Exit codes: 0 no FAIL, ERROR or ABORTED; 1 a FAIL or ERROR; 2 a usage, suite or prerequisite error; 3 ABORTED; 4 a save
restore pending or failed. Code 4 wins over the others. `--restore-saves` also exits 4 when it is refused or stops
(game running, a locked file, no `manifest.json`).

`--require-install` reads the game folder from `le_status`, right after the server starts. A DLC folder that differs,
or cannot be read, stops the run with exit 2 before any file, `live_status` or `keep_ticking`, and prints "The game
does not have the version being tested installed: <DLC> differs. Nothing was tested." `results.json` then holds that
sentence in `stopped` and what was found in `install_check`.

## What a run does

1. Validates every file, then starts the server, checks `--require-install`, and waits up to 120 s for `live_status`.
2. Turns `keep_ticking` on and checks that `worldTicks` grows, so the game runs with its window in the background.
3. Backs up the career when a selected file has `saves: true`.
4. For each file: `setup`, reads the `restore` plot values, runs each check with its `cleanup`, then `teardown`. The
   plot values go back at the end of the file, unless the game is gone or a save loaded since they were read, which
   makes the plot table that save's: a `load`, `quickload` or `game_cycle` step (a WARN says so), or an unexpected load.
5. Turns `keep_ticking` off, restores saves if the game is closed, and writes the report.

Whether the game runs comes from the whole Windows task list (`e2e_win.full_tasklist`, no filter). A failed read, or a
list without `svchost.exe`, counts as running.

A failed `setup` or unreadable `restore` values make every check ERROR, and only `teardown` runs. A check stops at its
first failing step. Failures in `cleanup` and `teardown` are WARN, and so is a failed `screenshot`. A guard refusal is
always FAIL, even on an `optional` step. Ctrl-C, SIGTERM and SIGHUP end as ABORTED, which skips `cleanup` and
`teardown`. A second Ctrl-C cuts the plot values or turning `keep_ticking` off short, and a second SIGTERM or SIGHUP
kills at once, but a save restore and the report hold all three until they are done. A failing server or prerequisite
stops the run with exit 2.

When the server dies or does not answer in time, the next call starts a new one. A call goes again to the new server
only when the old one never got it, or when it only reads or sets `keep_ticking`. Any other call that got no answer
FAILs its step with "may have run", so a `QuickSave`, a `live_call` or a `game_cycle` never runs twice.

## A suite file

| Key | Meaning |
|---|---|
| `suite` | Required, `[a-z0-9_-]+`, the same in every file of a run. Names the report folder. |
| `title` | Required. |
| `say` | A sentence in plain words about the file, for the person who reads `summary.md`. |
| `checks` | Required list of `{id, title, say, row, skip, needs: [user], steps, cleanup}`. `id` is required, `[a-z0-9_-]+`. |
| `id` | The file's id. Default: its name without extension. |
| `game` | Only `LE1`, also when left out. The runner passes it to every tool that takes `game`, since the server requires it, so steps never name it. |
| `out` | Report root. |
| `include` | Files, relative to this one, whose `vars` and `macros` merge in. Later wins; the file's own come last. |
| `career` | Career folder name. Required by `load: {save}`, `quickload`, `quicksave`, `backup_saves`, `restore_saves`. |
| `saves` | `true`: the file may `quicksave`. |
| `cold_start` | `true`: the file may use `game_cycle` and `close_game`. It must be the last file, and the only such one. |
| `skip` | A reason. Every check is SKIP and nothing runs. |
| `rows` | Free text. |
| `restore` | `{bool: [ids], int: [ids], float: [ids]}`: plot values put back at the end of the file. |
| `vars`, `macros` | Variables, and named step lists for `use`. |
| `setup`, `teardown` | Step lists. |

A step is a mapping with one kind key. Beside it: `name`, `say`, `optional: true` (a failure is WARN and the check goes
on) and `save_as: var`. `save_as` works on `live_get`, `live_call`, `count`, `distance`, `snapshot`, `assert_log`,
`watch`, `status`, `squad_pick`, `key`, `assert` and `wait_until`. `save_as`, `optional` and `say` may also sit inside
the mapping.

`say` is a sentence in plain words, on the file, a check or a step. The runner copies it into `results.json` (a
check's also into `report.md`), prints it in `--dry-run`, and does nothing else with it: `summary.md` is written from
it for a reader who does not code. Without one, the summary falls back to the check's `title`. `${name}` in a `say`
is filled only from a macro's `with` values and plain variables, never through a live call. A `say` on a `use` step
is dropped: put it on the macro's steps.

```yaml
suite: my_mod
title: The guard stands by the door
vars:
  guard: {find: {class: BioPawn, tag: my_guard}}
checks:
  - id: spawned
    steps:
      - at: {map: BIOA_MYM01, start: start_mym01}
      - wait_until: {count: guard, expect: 1, stable: 4, timeout: 30}
      - distance: {a: "${guard}", b: player, expect: {max: 800}}
        save_as: gap
```

### Variables and chains

`vars` values are literals or finders:
`{find: {class, tag, name_contains, path_contains, where: {Prop: expect}, alive: true}}`. A finder needs `class`,
`name_contains` or `path_contains`. `alive` drops objects with `bDeleteMe`. A finder whose `class`, `name_contains`
and `path_contains` match more than 500 live objects fails its step: narrow it. Where a step takes a finder, give the
variable's bare name or a finder mapping.

`${name}` works in any string. A string that is only `${name}` keeps the value's type, and `${a.b}` and `${a[0]}` index
into it. A finder in `${}` must match exactly one live object. Built-ins: `map`, `world`, `pc`, `player` (the pawn or
vehicle), `gvt` (the `BioGlobalVariableTable`), `gui` (`GetScaleFormManager`), `run_dir`, `stamp`, `file`, `check`,
`career`.

An object or property may hop through object properties with `>`: `"${guard}>m_oBehavior"` is an object. `[*]` maps the
rest over an array, and `.field` digs into a struct element: `m_oEquipmentSlots[*].oEquippedItem>m_nID` is a list.

### expect, conditions and marks

`expect` is a value (equality) or a mapping of `eq`, `ne`, `min`, `max`, `lt`, `gt`, `in`, `contains`, `regex`,
`null: true|false`, `len: n|{min, max}`. Strings compare without case, numbers within 1e-4, and plot text as a bool or
number.

A condition (`assert`, `wait_until`, `prompt.until`) has one source and an `expect`; without one the value must be true.
Sources: `status: <dotted key of live_status>`, `get: {object, property}`, `call: {object, function, args}`,
`count: <finder>`, `plot: {bool|int|float: id}`, `distance: {a, b, axis}`, `kismet: {contains, since}`,
`log: {regex, since, errors_only}`, `elapsed: {from, to}` (see below), and `all` or `any` with a list of conditions.

`warn` takes the same forms as `expect`, on `assert`, `wait_until` (its final value), `live_get` and the counting
`assert_log`. When `expect` passes and `warn` does not, the step is WARN, with the value seen, and the check goes on:
a value that is acceptable but not what it should be, such as a slow timing.

Marks are positions in both logs: `file`, `check`, `step`, `load` (the trigger of the last `wait_loaded` that passed)
and `mark:<name>`. Marks reset per file. `since:` takes one, default `check`, which does not exist during a file's
`setup`.

### Log lines

A DebugLogger entry is a `[HH:MM:SS.mmm level]` line plus the lines without a time after it. A log regex (`regex`,
`ignore`, `order`, `only`, a `log` condition, an `elapsed` end) matches without case, either the whole entry or the
mod's own words: the first line without DebugLogger's `LogInternal() from <class> <object>: ` prefix. So
`'^Lift: LS_Moving -> LS_Idle \('` anchors the start of what the mod logged.

DebugLogger writes info lines out only every 5 s. Before a read of info lines (a `log` condition without
`errors_only`, a log end of `elapsed`, an `assert_log` with `errors: false`, `order` or `only`), the runner sends a
flush command, at most once a second. A `mark` flushes too.

### elapsed

`elapsed: {from, to}` measures the seconds from one moment to another, negative when `to` comes first. It needs
`expect`. A moment is one of:

- `'${press}'`: a `key` step's `save_as`, or any value with an `at_local` time;
- a quoted time of day, `'HH:MM:SS.mmm'` (unquoted, YAML reads it as a number);
- `{log: regex, since}` or `{log: {regex, since}}`: the first entry since the mark (default `check`) that matches.

The times are the game's local clock, as DebugLogger writes them. Across midnight the difference is taken within 12
hours either way. In `wait_until`, a log moment with no line yet counts as not yet, so the step waits for the line.

```yaml
- mark: press
- key: e
  save_as: press
  say: You press E at the lift.
- wait_until:
    elapsed: {from: '${press}', to: {log: '^Lift: LS_Moving -> LS_Idle ', since: 'mark:press'}}
    expect: {min: 10, max: 30}
    warn: {min: 15, max: 21}
    timeout: 45
  say: The lift arrives between 10 and 30 seconds after the key, usually 15 to 21.
```

## Steps

Required keys come before the semicolon. `key: value` shows a default.

| Kind | Arguments | What it does |
|---|---|---|
| `use` | macro name, or `macro; with: {var: value}` | The macro's steps, with `with` set while they run. |
| `console` | command, or `command; expect_lines, forbid_lines, timeout: 10` | `live_console`, with regexes over its lines. |
| `load` | `slot` or `save`, `map; timeout: 240` | `BioLoadGame <slot>`, or `nextframedefer loadgame <career>_<n> DevId=-1`, then `wait_loaded`. |
| `quickload` | `map; timeout: 240` | Career guard, `QuickLoad`, then `wait_loaded`. |
| `at` | `map, start; allow_party: false, timeout: 240` | The cheat `at <map> <start>`, then `wait_loaded`. |
| `wait_loaded` | `map, expect_load: true, allow_party: false, settle: 3, load_grace: 10, timeout: 240` | See below. |
| `plot` | `bool: {id: value}`, `int`, `float` | Sets each value and reads it back. |
| `assert_plot` | `bool: {id: expect}`, `int`, `float` | Reads and checks. |
| `assert` | a condition; `warn` | Checks once. `save_as` keeps the value. |
| `wait_until` | a condition; `warn, timeout: 30, stable: 0, poll: 1` | Polls until it holds for `stable` seconds. A read that fails counts as not yet. |
| `sleep` | seconds | Waits, still watching the logs. |
| `mark` | name | Sets `mark:<name>`. |
| `key` | key, or `key; hold_ms: 60, times: 1, gap_ms: 400` | Presses a key in the game window, without focus or mouse: see below. `save_as` keeps the last press. |
| `live_get` | `object, property; depth, expect, warn` | Reads a property, through chains. |
| `live_set` | `object, property, value` | Sets it. The read-back must equal `value`. |
| `live_call` | `object, function; args: [], expect, timeout: 5` | `expect` checks the return. `save_as` keeps `{return, out}`. |
| `count` | `find; expect` | Live objects a finder matches. `save_as` keeps their paths; an `expect` that is such a list passes only on the same objects, in any order, and names the new and the gone ones. |
| `distance` | `a, b; axis: xyz, expect` | Between objects, `player`, `{X, Y, Z}` or `[x, y, z]`. `axis`: `xyz`, `xy`, `z`. |
| `teleport` | `to`, `near` or `ahead`; `object: player, offset` | `SetLocation`. Retries higher, or closer for `ahead`. |
| `raise_event` | `object` or `name`; `class: SeqEvent_RemoteEvent, path_contains: "${map}.TheWorld", originator, instigator, pick: one` | `CheckActivate`, which also reaches events nested in prefabs. `pick: all` fires every match and needs at least one. More than 500 objects of the class under `path_contains` fail the step. |
| `squad_pick` | `members; open: console, event, expect_spawn: true, timeout: 30` | See below. |
| `snapshot` | `name, object, props` | Keeps the props for `compare`, in this file. |
| `compare` | `snapshot` or `objects: [a, b], props`; `ignore, tol: 1e-4` | Lists every difference. |
| `quicksave` | `timeout: 60` | See Saves. |
| `screenshot` | name, or `name; review: false, max_width: 1280` | `shots/NN-<file>-<check>-<name>.png`, a picture of the game window (`e2e_win.window_shot`), else from `game_screenshot`. `review` makes the check REVIEW. |
| `assert_log` | `since: check, errors: true, regex, ignore, expect: {max: 0}, warn`, or `order` or `only`; `since: check, errors: false, ignore` | Counts DebugLogger entries, problems only with `errors`, or checks an order: see below. `save_as` keeps them normalised (the matched lines for `order`). Fails when the log cannot be read. |
| `compare_log` | `with; since: load, mode: no_extra, ignore` | Problems against a saved set. `mode: same` also fails on one gone. |
| `assert_kismet` | `contains; expect: {min: 1}` or `order`; `since: check` | KismetLogger lines. `order` wants each text after the last. Fails when the log cannot be read. |
| `prompt` | text, or `text; until, timeout: 300` | A message box for a person. It ends when `until` holds, or else when the box closes. |
| `watch` | `functions; seconds: 10, object_contains, expect: {min: 1}` | `live_watch`, counting the calls. |
| `keep_ticking` | `on` or `off` | Only for checks that test focus behaviour. `off` holds until `on`, a `game_cycle` or the end of its check (or `setup`), even when a step fails first: `wait_loaded` then neither turns it back on nor requires it. The next check, `teardown` or file starts with it on again. |
| `game_cycle` | `commands, wait_for_map, settle: 8, timeout: 300` | `cold_start` only. Reboots through M3 with no mod and runs `commands` at the main menu. Follow it with `wait_loaded`: a save load is expected until that step ends. |
| `close_game` | `timeout: 60, force: false` | `cold_start` only, and the only place `exit` is sent. `force` kills the game. |
| `backup_saves`, `restore_saves` | none | See Saves. |
| `status` | none | Records one `live_status`. |

### key

It posts a key down, then a key up `hold_ms` later, to the game's window (`e2e_win.post_key`), `times` times with
`gap_ms` between presses. Each press also takes about half a second to send. Names, any case: `esc`, `enter`,
`space`, `tab`, `backspace`, `up`, `down`, `left`, `right`, `a`-`z`, `0`-`9`, `f1`-`f12`. `f5` and `f9` are quicksave
and quickload: refused. A letter sends that letter's virtual-key code. The game still has to tick, which the runner's
`keep_ticking` sees to.

`save_as` keeps the last press: `{key, vk, scan, pid, hwnd, at_utc, at_local}`, where `at_local` is when the key went
down, on the clock DebugLogger writes (`HH:MM:SS.mmm`), for an `elapsed`. A key that does not reach the game (no game,
no window yet) fails the step.

### assert_log order and only

`order: [regex, ...]` wants each regex to match an entry after the one the regex before it matched, all since `since`.
`only: regex` wants every entry since `since` that matches it to be one of those matches: no extra line of that
family. `only` alone wants no such line at all. Both read every entry (`errors: false` unless set), and they go without
`regex`, `expect` and `warn`: count in another `assert_log`.

```yaml
- assert_log:
    since: 'mark:press'
    order: ['^Lift: LS_Idle -> LS_Called ', '^Lift: LS_Called -> LS_Moving ', '^Lift: LS_Moving -> LS_Idle ']
    only: '^Lift: LS_'
  say: The lift went through its three steps once, in order.
```

### wait_loaded

It first waits for `Loading package synchronously: <map>` after the step before it. `expect_load: true` requires that
line, `auto` waits `load_grace` seconds for it, and `false` skips it. A load error in the log fails at once. Then it
polls `live_status` every second, and a bridge timeout counts as loading.

A poll is ok when the map is right, the world has begun play and a pawn exists. No streaming level may be pending, the
loading movie must be off, and the world must not be paused. The squad screen must be closed unless `allow_party` is
set, and `keep_ticking` must be on, unless a `keep_ticking: off` step of the same check turned it off. Two ok polls,
`settle` seconds and one more ok poll mean loaded. Without `map`, the map of that line must be the one loaded.

Send nothing between a load and its `wait_loaded`, because console input during a load screen is lost.

### squad_pick

It opens the squad screen unless it is open (`ce Hench_PickSquad`, a `raise_event` mapping in `event`, or `open: none`)
and waits for the movie's member list. `members` must be two names, or every available one. Each must be available,
and a forced member must be among them. It sets them on the handler, calls `FinalizeParty` and waits for the panel to
close. It then checks the InParty flags, and `expect_spawn` waits for loading.

## Guards

- Tools: an allowlist of live, plot, log, screenshot, status and `game_cycle` tools. `game_remote_event` refuses
  `Live_NPC_*` and `Poll_NPC_*`.
- Keys: the `key` step refuses `f5` (quicksave) and `f9` (quickload), when the file is checked and when it runs.
- Console: refuses a first word containing `save`, and `quickload`, `loadgame`, `bioloadgame`, `exec`, `exit`, `quit`,
  `disconnect`, also behind `nextframedefer`, `defer` or `|`. `game_cycle` commands may load `<career>_*` saves.
- `live_call`: refuses `ConsoleCommand`, `QuickLoad`, `BioLoadGame`, `LoadGame*`, `NewCharacterProfile`, and any name
  with `Save` or `Saving`, except `IsAbleToSave`.
- Paths: nothing is written under the game install. Developer save slots live there, so they are only read.
- The run stops as ABORTED when a save loads that no step asked for (Shepard died, for example), or when the game
  closes. A `load` or `quickload` step expects its save load until it ends, passed or failed; a `game_cycle` until the
  end of the `wait_loaded` right after it, or its own end when that `wait_loaded` does not run (none follows, or the
  `game_cycle` failed). An autosave is a WARN.

## Saves

With a `saves: true` file selected, the runner backs up before the first file. It copies the career folder,
`PROFILE\GamerProfile.pcsav` and `Launcher_Profile*` from `Documents\BioWare\Mass Effect Legendary Edition\Save\ME1` to
`<root>\<suite>\save-backup\<stamp>\`, checks each copy, and writes a `PENDING` file. A `backup_saves` step does the
same when the run holds no backup, in a folder of its own after a `restore_saves`.

Every run shares the save folder, so its `PENDING` is one file per save folder, in
`%LOCALAPPDATA%\mele-mcp\scenario-pending\`, whatever the suite or report root. While it exists, no run takes a new
backup: one of the same career is reused, since it still holds the saves from before any run changed them. One of
another career, one that names no folder, or one an older `scenario.py` left in `<root>\<suite>\save-backup\` stops the
run with exit 4 and says how to restore it.

`quicksave` and `quickload` refuse unless `CurrentGame.m_sCharacterID` is the file's career and the run holds a backup
that no restore has run on yet. After a `restore_saves`, a `backup_saves` step must come before the next one.
`quicksave` ends when `<career>_QuickSave.pcsav` is rewritten and still for 1 s, or the game reports a finished save.

A restore needs the game closed. It runs at the end of the run whenever a backup is held, by a `restore_saves` step
after `close_game`, or later with `--restore-saves '<backup folder>'`. Changed files move to
`<backup>\displaced\<stamp>\`, nothing is deleted. A later restore also moves out what was saved in play after the
backup, and puts back that backup's `GamerProfile.pcsav`. Signals wait until a restore ends. Once every file checks out,
the restore deletes the `PENDING` that names its backup, and only that one.

## The report

Each run writes `<root>\<suite>\<yyyymmdd-hhmmss>\`: `report.md` (totals, warnings, every check with its `say`, every
step), `results.json` (the same as data), `summary.md` (the same in plain words, from the `say` sentences, by
`e2e_report.py`), `progress.log` (one line per step), `calls.jsonl` (every tool call and reply), `shots/`, and `logs/`
with each file's DebugLogger and KismetLogger lines. A run that a prerequisite stopped says why on a `Stopped:` line
of `report.md`, and in `stopped` in `results.json`.

`summary.md` starts with what the reader must do, then how many checks passed, then what broke, what was slow or
unsure (WARN), what did not run and why, the pictures to look at, and what passed. Ids, values and file names come
after a line "Details (you can skip this):".

Check statuses: PASS; FAIL (a step failed or a guard refused); ERROR (`setup`, `restore` or a runner bug); SKIP; REVIEW
(passed, with screenshots to look at); ABORTED.
