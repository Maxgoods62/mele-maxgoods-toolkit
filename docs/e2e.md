# End-to-end test runs

`tools/mele-mcp/scripts/e2e.py` tests a mod in LE1 from start to end: when the player does this, the game does that.
It builds the mod (or takes a build you made), installs it, starts the game on a test save, runs the mod's in-game
tests, then puts everything back as it was: the version of the mod you had installed, and your saves. It ends with
one page in plain words. Run the same tests before each release, and a change that broke something shows up.

The tests themselves are suite files for [scenario.py](scenarios.md), which e2e.py runs once per game start. LE1 only.

## What you need

- What [scenario.py needs](scenarios.md#prerequisites), with the game closed: e2e.py starts its own game. PyYAML
  (`python3-yaml`) is required, since `e2e.yaml` is YAML.
- ME3Tweaks Mod Manager (M3), for `mod_install`, and the LEX Interop ASI, for `game_cycle` on LE1.
- The mod installed once through M3. The run keeps a copy of that version and puts it back at the end. With
  `--no-reinstall` the tested version stays installed instead, and the mod does not have to be installed first.
- One developer save per game start: `BioSaveGame<n>.sav` in the game's own `BioGame/Save` folder. The run only reads
  it, and checks after the run that it did not change.
- `e2e_win.py` with its `win/` folder, `e2e_install.py` and `e2e_report.py`, beside e2e.py. Without `e2e_report.py`
  the report is a plainer page.

Settings come from the environment, then from `tools/mele-mcp/build.env`:

| Setting | Meaning |
|---|---|
| `MELE_LE_DIR` | The Legendary Edition folder, as a Windows path. Unset: the registry. It must be the folder mele-mcp uses. |
| `E2E_STORE` (environment only), `MELE_E2E_STORE` | Where the runs and the kept versions go. Default `%LOCALAPPDATA%\mele-mcp\e2e`. |
| `MELE_E2E_BUILD` (environment only) | The root of the build folders outside the checkout, `<root>/<mod>`. Default `~/.cache/mele-e2e/build`. |
| `MELE_DOTNET`, `MELE_OUT`, `MELE_DLL` | The server, as for scenario.py. |

## Running

```
python3 -I e2e.py TESTS_DIR [--build | --dist PATH] [--checkout PATH] [--only IDS] [--runs NAMES] [--out DIR]
                  [--template PATH] [--no-reinstall]
python3 -I e2e.py TESTS_DIR --dry-run [--only IDS] [--runs NAMES]
python3 -I e2e.py --restore-run RUN_DIR
python3 -I e2e.py --selftest
```

| Argument | Meaning |
|---|---|
| `TESTS_DIR` | The mod's tests folder: `e2e.yaml` and the suite files. |
| `--build` | Builds the mod first. Without `--build` or `--dist`, the newest build at `build.dist`, in the build folder outside the checkout (`~/.cache/mele-e2e/build/<mod>`, or `<MELE_E2E_BUILD>/<mod>`) or in the checkout, is tested. |
| `--dist` | A built mod folder (`moddesc.ini` at its root) to test. |
| `--checkout` | The mod's repo to build in. Default: the git repo that holds `TESTS_DIR`. |
| `--only` | Passed to scenario.py: `fnmatch` patterns on `<file id>` and `<file id>/<check id>`. A game start with no check left is skipped. |
| `--runs` | Comma list of run names from `e2e.yaml`. Default: all, in file order. |
| `--out` | The folder the run folder is made in. Default `<store>/runs/<mod>`. |
| `--template` | A mod folder of the version installed now, for its kept copy (see step 4). Default: the tested mod folder. |
| `--no-reinstall` | Leaves the tested version installed at the end. |
| `--dry-run` | Checks `e2e.yaml` and refuses suites that save, load or restart the game, then runs `scenario.py --dry-run` on each game start's files. Touches nothing. |
| `--restore-run` | Finishes putting back what a cut-short run left (see below). |
| `--selftest` | Checks e2e.py's own logic offline, with a fake game and temp folders. |

## A mod's e2e.yaml

```yaml
mod: Galaxy Map Normandy
dlc: DLC_MOD_GalaxyMapNormandy
build: {command: ./build.sh, dist: dist/Galaxy Map Normandy}
runs:
  - name: noveria
    slot: 99
    map: BIOA_ICE00
    suites: [00-smoke.yaml, 10-noveria-dock.yaml, 20-pax-system.yaml, 21-relay.yaml]
  - {name: citadel, slot: 98, map: BIOA_STA00, suites: [11-citadel-dock.yaml]}
```

| Key | Meaning |
|---|---|
| `mod` | Required. The mod's name, which also names its run folders. |
| `dlc` | Required. The DLC folder the mod installs. The hash of its files names the version tested. |
| `build` | `command`, run with bash in the checkout, and `dist`, the built mod folder. Both relative to the checkout. |
| `runs` | Required. One entry per game start, run in this order. |
| `say` | A sentence in plain words about the run. |

| Run key | Meaning |
|---|---|
| `name` | Required, `[a-z0-9_-]+`, for `--runs`. |
| `slot` | Required. The developer save the game starts on. |
| `map` | Required. The map that save loads. The start waits for it. |
| `suites` | Required. Suite files, relative to the tests folder, run in this order in one game. All use the same `suite:` name. A name starting with `_` is an include, not a suite. |
| `timeout` | Minutes this game start's tests may take. Default 90. |
| `say` | A sentence printed when this game starts. |

## What a run does

1. **Get ready.** It takes a lock, so only one run or restore goes at a time. It refuses while an earlier run still owes
   a restore, and while the game is open: it reads the whole Windows task list, alone. It finds earlier runs under the
   store, and through the store's index, which names every run folder, `--out` ones too. It checks every suite, refuses
   one that saves, loads or restarts the game ([Writing tests for it](#writing-tests-for-it)), starts mele-mcp and
   checks that mele-mcp looks at the same game folder. It prints the plan: game starts, checks, minutes.
2. **Build** (`--build`). The build command runs in the checkout with `MELE_BUILD` set to a folder outside it (a
   folder inside would make the build stamp say "dirty"), under a 6 GiB memory cap when `prlimit` is there, for at most
   45 minutes. The mod folder must then hold a fresh `build.stamp`. The version tested is named by the hash of its DLC
   folder (`e2e_install.dlc_files`).
3. **Copy the saves.** `Save/ME1` and `LauncherConfig.cfg` from `Documents/BioWare/Mass Effect Legendary Edition` go
   into the run folder, each copy checked, `manifest.json` written last. The developer saves' md5s are noted.
4. **Keep the installed version.** The DLC folder installed now becomes a mod folder M3 can install, in the store. Its
   `moddesc.ini`, `LICENSE/` and `README.txt` come from the template. That `moddesc.ini` must be the one M3 installed,
   which M3's install record names by md5. A new version number changes `moddesc.ini`: then pass `--template` with a
   mod folder of the installed version, such as the release you installed, or the run stops before it changes
   anything. A copy of the same version made by an earlier run is reused.
5. **Install.** With the game closed, `mod_install` puts the tested mod folder in through M3. The installed DLC folder
   must then hash the same as the tested one, or the run stops: "The game does not run the version being tested.
   Nothing was tested." When that version is installed already, this step does nothing.
6. **For each game start:**
   - **Start the game.** It waits until 20 s have passed since the last game exit (the EA app drops a launch that comes
     sooner), checks again that no game runs, then `game_cycle` starts LE1 on the run's save and waits for its map.
     The run notes the game's process id and start time. A start that fails skips its tests, and the next one still
     goes.
   - **Run the tests.** e2e.py closes its own mele-mcp first, as only one program may talk to MeleBridge. scenario.py
     then runs the files with `--unattended` and `--require-install <dlc>=<hash>`, so it tests nothing if the version
     installed is not the tested one. Its lines are printed as they come.
   - **Close the game**, only when the game running has the process id and start time noted at its start:
     `game_close`, then a forced close if it is still open a minute later. Any other game is left open, and the run
     ends with exit 4.
7. **Put everything back.** This step always runs, also after an error, Ctrl-C, SIGTERM or SIGHUP. It needs the game
   closed. Each save file that differs from the copy moves to `world-displaced/` in the run folder, then the copy goes
   back; a file the game made during the run moves there too. Nothing is deleted. The kept version is installed again
   through M3 and checked by its hash. The developer saves are compared with their md5s, never written.
8. **Report.** `summary.md` in the run folder, by `e2e_report.py`. Its first lines are printed.

## If a run is cut short

Each change to the game, its install or your saves gets a line in the run's `journal.jsonl` before it starts and one
when it is done, each written to disk at once. When a run is killed (a crash, WSL out of memory, a power cut), the
journal says what is still owed, and no new run starts until it is done:

```
python3 -I e2e.py --restore-run RUN_DIR
```

It closes the run's game, if it can prove the game is that one by the process id and start time noted when it
started. A run killed while its game was starting noted neither: close that game yourself, then run the restore
again. Then it puts the saves back and installs the kept version again. It exits 0 when nothing is owed any more, 4
when something still is (a game left open, an install that failed), 2 when it cannot start, and 3 when Ctrl-C or a
signal stops it before it begins.

A lock left by a killed run is taken over only by that run's restore, or once that run owes nothing.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Every check passed, and everything is back as it was. |
| 1 | A check failed. |
| 2 | Something the run needs was missing, the version installed was not the tested one, or a game start failed. |
| 3 | The run was stopped (Ctrl-C, a signal), or a game start's tests ran past their `timeout`. |
| 4 | The game is not left as found: a restore failed or still waits. `summary.md` says how to finish. |

When several apply, the highest wins.

## The run folder

`<store>/runs/<mod>/<yyyymmdd-hhmmss>/`, or a stamped folder under `--out`:

| File | Holds |
|---|---|
| `summary.md` | The page to read first. Its first line says what you need to do. |
| `e2e.log` | What the run printed. |
| `scenario/<run>/`, `<run>-scenario.log` | Each game start's scenario.py report folder ([the report](scenarios.md#the-report)) and output. |
| `state.json`, `journal.jsonl`, `run.json` | The run's state and history, its changes, and what was asked. |
| `pipeline.json` | The results of all game starts together, as the summary used them. |
| `world/`, `world-displaced/` | The copy of your saves, and the files the restore moved aside. |
| `calls.jsonl`, `build.log`, `errors.log` | mele-mcp calls, the build's output, errors of e2e.py itself. |

`<mod>` is the mod's name in lower case, with dashes. Each kept version is in `<store>/before/<mod>/<yyyymmdd>-<hash>/`:
a mod folder M3 can install, and `archive.json` beside it. `<store>/index/` holds one small file per run that may
still owe a restore, naming its folder; the run removes it once it owes nothing. The lock is
`%LOCALAPPDATA%\mele-mcp\e2e\run.lock`, wherever the store is.

e2e.py never deletes run folders or kept versions. You may delete them by hand: a run folder once its run owes nothing
(a new run starts, or `--restore-run` says nothing is left to put back), and a kept version under
`<store>/before/<mod>/` that no run still owing a restore names. A run that owes needs both: its folder holds the copy
of your saves, and the kept version is what its restore installs again.

## What it never does

- Write into the game folder. Mods go in only through M3, with the game closed. The developer saves there are only
  read.
- Close a game it cannot prove it started, by its process id and start time.
- Start while the game is open, while another run goes on, or while an earlier run still owes a restore.
- Delete your files. What the restore replaces goes into the run folder.
- Save, load a save in a running game, or press F5 or F9. scenario.py's [guards](scenarios.md#guards) refuse these.

## Writing tests for it

- The game is on the run's map when the first file starts. Its `setup` checks that state (plot values, the mod's
  objects) and loads nothing.
- The files of one game start share that game, in order: each goes on from where the one before left it. A check that
  changes the world goes last in its file, and the next file's `setup` checks what it starts from.
- No `saves: true` or `cold_start`, and no `load`, `quickload`, `quicksave`, `game_cycle`, `close_game`,
  `backup_saves` or `restore_saves` step in `setup`, a check's `steps` or `cleanup`, or `teardown`, nor in a macro they
  use: e2e.py starts and closes the game and puts the saves back itself. e2e.py, and its `--dry-run`, refuse a chosen
  file that has one before anything is built, installed or started, and name the file, the check and the step. A macro
  nothing uses is not counted.
- Give each check and step a `say`. The summary is written from them, for a reader who does not code.
- For key presses, timings and log sequences, use the `key` step, `elapsed`, `warn` and `assert_log` `order` and
  `only` ([scenarios](scenarios.md)).
- Check offline with `e2e.py TESTS_DIR --dry-run` before a run. `scenario.py --dry-run TESTS_DIR` works too (a folder
  skips `e2e.yaml`), but only `e2e.py` refuses the steps listed above.

## Adopting it in another mod

1. The mod's build writes its mod folder, with `moddesc.ini` at its root, and last a `build.stamp` of `key=value`
   lines in that folder or the one above it. e2e.py reads `mod_commit` and `mod_dirty` from it for the report. The
   build may use `MELE_BUILD` as its work folder, so a test build does not clash with yours.
2. One developer save per starting place, in the game's `BioGame/Save` folder.
3. `tests/game/e2e.yaml` and the suite files, in the mod's repo. Galaxy Map Normandy's are a full example.
4. The mod installed once through M3.
5. `e2e.py tests/game --dry-run`, then a real run with the game closed.

A mod with one DLC folder only, for now: the kept copy of the installed version holds one.
