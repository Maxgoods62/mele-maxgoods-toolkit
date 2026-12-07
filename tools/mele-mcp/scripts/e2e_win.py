#!/usr/bin/env python3
"""The Windows side of the e2e tests, from WSL: the process list, the game's processes and start times, key presses
posted to the game window, and pictures of that window.

    python3 -I e2e_win.py --selftest         offline checks, no Windows call
    python3 -I e2e_win.py --tasklist         the full process list, read only
    python3 -I e2e_win.py --procs [IMAGE]    the game's processes with their start times
    python3 -I e2e_win.py --shot PATH.png [--width N]
    python3 -I e2e_win.py --key NAME [--hold MS]

The game window is the visible top-level window of class LaunchUnrealUWindowsClient owned by the game's process, found
by enumerating windows: Process.MainWindowHandle is the DebugLogger console when that console is open. The PowerShell
helpers live in win/ beside this file and print one JSON object each.
"""

import csv
import io
import json
import os
import re
import subprocess
import sys
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
WIN_DIR = os.path.join(HERE, "win")
GAME_IMAGE = "MassEffect1.exe"
WINDOW_CLASS = "LaunchUnrealUWindowsClient"

WM_KEYDOWN, WM_KEYUP = 0x100, 0x101

# name -> (virtual-key code, set-1 scan code on a US layout). The game reads the virtual key; the scan code goes into
# lParam as a real press carries it.
KEYS = {
    "esc": (0x1B, 0x01), "enter": (0x0D, 0x1C), "space": (0x20, 0x39), "tab": (0x09, 0x0F),
    "backspace": (0x08, 0x0E),
    "up": (0x26, 0x48), "down": (0x28, 0x50), "left": (0x25, 0x4B), "right": (0x27, 0x4D),
}
for _row, _first in (("qwertyuiop", 0x10), ("asdfghjkl", 0x1E), ("zxcvbnm", 0x2C)):
    for _i, _c in enumerate(_row):
        KEYS[_c] = (ord(_c.upper()), _first + _i)
for _i, _c in enumerate("1234567890"):
    KEYS[_c] = (ord(_c), 0x02 + _i)
for _n in range(1, 13):
    KEYS[f"f{_n}"] = (0x6F + _n, 0x3A + _n if _n <= 10 else 0x4C + _n)
del _row, _first, _i, _c, _n

EXTENDED = frozenset({"up", "down", "left", "right"})  # lParam bit 24, as the arrow block's keys carry it
REFUSED_KEYS = {"f5": "F5 is quicksave", "f9": "F9 is quickload"}  # a test never saves or loads by key

# Every Windows call goes through this, so the selftest can swap it for a fake.
_RUN = subprocess.run


class EnvError(Exception):
    """The computer or the game is not in a state where the call can work (no game, no window, no answer)."""


# ---- paths ----

def to_win(path):
    """A Windows path for a Windows path, /mnt/<drive>/..., or (through wslpath -w) any other WSL path."""
    if re.match(r"^[A-Za-z]:([\\/]|$)|^\\\\", path):
        return path.replace("/", "\\")
    m = re.match(r"^/mnt/([A-Za-z])(/.*)?$", path)
    if m:
        return m.group(1).upper() + ":" + (m.group(2) or "\\").replace("/", "\\")
    try:
        out = subprocess.run(["wslpath", "-w", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=30, check=True).stdout
        return out.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return path


def to_wsl(path):
    """A WSL path for a drive path (C:\\x is /mnt/c/x), a UNC path (through wslpath -u) or a WSL path."""
    m = re.match(r"^([A-Za-z]):[\\/]?(.*)$", path)
    if m:
        return "/mnt/" + m.group(1).lower() + "/" + m.group(2).replace("\\", "/")
    if path.startswith("\\\\"):
        try:
            out = subprocess.run(["wslpath", "-u", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=30, check=True).stdout
            return out.decode("utf-8", "replace").strip()
        except (OSError, subprocess.SubprocessError):
            return path
    return path


def _process_name(image):
    """'MassEffect1.exe' -> 'MassEffect1' (Get-Process takes the name without .exe)."""
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", image or ""):
        raise ValueError(f"not a process image name: {image!r}")
    return image[:-4] if image.lower().endswith(".exe") else image


# ---- the process list ----

def decode_tasklist(data):
    """tasklist.exe's bytes as text. It writes the console code page (cp850 on a French Windows: 0xFF is the
    thousands space), never UTF-8; a UTF-16 BOM is honoured in case a Windows version writes that."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    return data.decode("cp850", "replace")


def parse_tasklist(data):
    """Rows of `tasklist /FO CSV /NH` output (bytes): [{"image", "pid", "session", "mem_kb"}]. Raises EnvError
    when no row is svchost.exe: a list without the services is not a real read."""
    tasks = []
    for row in csv.reader(io.StringIO(decode_tasklist(data))):
        if len(row) < 5:
            continue
        try:
            pid = int(row[1].strip())
        except ValueError:
            continue
        digits = "".join(ch for ch in row[4] if "0" <= ch <= "9")
        tasks.append({"image": row[0].strip(), "pid": pid, "session": row[2].strip(),
                      "mem_kb": int(digits) if digits else 0})
    if not any(t["image"].lower() == "svchost.exe" for t in tasks):
        raise EnvError("The computer did not give a usable list of running programs (no svchost.exe in it).")
    return tasks


TASKLIST_ARGS = ["tasklist.exe", "/FO", "CSV", "/NH"]  # no /FI filter: a filtered read once missed a running game


def full_tasklist():
    """Every running process, from one unfiltered tasklist.exe run on its own. Raises EnvError when it fails."""
    try:
        done = _RUN(TASKLIST_ARGS, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise EnvError(f"The computer did not answer the list of running programs ({type(e).__name__}).") from e
    if done.returncode != 0:
        raise EnvError(f"The list of running programs failed (tasklist exit {done.returncode}).")
    return parse_tasklist(done.stdout)


# ---- PowerShell helpers ----

_ps_cache = {}


def _ps_path(script):
    if script not in _ps_cache:
        path = os.path.join(WIN_DIR, script)
        if not os.path.isfile(path):
            raise EnvError(f"The helper {script} is missing from {WIN_DIR}.")
        _ps_cache[script] = to_win(path)
    return _ps_cache[script]


def parse_ps_json(stdout):
    """The last JSON object line a helper printed, or None."""
    text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return None


def run_ps(script, params, timeout=60):
    """Runs win/<script> with -Name value parameters and returns its JSON object. Raises EnvError when PowerShell
    cannot run or prints no JSON; a JSON answer with ok false is returned as is."""
    argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", _ps_path(script)]
    for name, value in params.items():
        argv += [f"-{name}", str(value)]
    try:
        done = _RUN(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise EnvError(f"Windows did not answer in {timeout} s ({script}).") from e
    except (OSError, subprocess.SubprocessError) as e:
        raise EnvError(f"PowerShell could not run {script} ({type(e).__name__}: {e}).") from e
    reply = parse_ps_json(done.stdout)
    if reply is None:
        err = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise EnvError(f"{script} gave no answer (exit {done.returncode}){': ' + err[-1][:200] if err else ''}.")
    return reply


_PLAIN = {
    "no_game": "The game is not running.",
    "no_window": "The game is running but has no game window yet.",
    "minimized": "The game window is minimized, so no picture can be taken.",
    "no_client": "The game window has no picture area yet.",
    "print_failed": "Windows could not copy the game window.",
    "post_failed": "Windows refused to pass the key to the game window.",
}


def _env_error(reply, script):
    code = reply.get("error") or "unknown"
    plain = _PLAIN.get(code, f"{script} failed.")
    detail = reply.get("message")
    return EnvError(plain + (f" ({detail})" if detail and code not in ("no_game",) else ""))


# ---- game processes ----

def game_processes(image=GAME_IMAGE):
    """The running processes of image, from the full process list, with each start time in UTC (ISO 8601, ms, Z) from
    Get-Process -Id. start_utc is None when Windows refuses to tell; a process gone between the two reads is left out.
    Raises EnvError when either read fails."""
    _process_name(image)
    images = {t["pid"]: t["image"] for t in full_tasklist() if t["image"].lower() == image.lower()}
    if not images:
        return []
    reply = run_ps("procs.ps1", {"Ids": ",".join(str(p) for p in images)}, timeout=60)
    if not reply.get("ok"):
        raise EnvError(f"Windows did not give the game's start time ({reply.get('message') or reply.get('error')}).")
    procs = reply.get("procs") or []
    if isinstance(procs, dict):  # PowerShell 5.1 can unroll a one-item array
        procs = [procs]
    found = {p.get("pid"): p for p in procs if isinstance(p, dict)}
    return [{"pid": pid, "image": name, "start_utc": found[pid].get("start_utc") or None}
            for pid, name in images.items() if found.get(pid, {}).get("found")]


# ---- keys ----

def lparam(scan, extended=False, up=False):
    """WM_KEYDOWN/WM_KEYUP lParam: repeat count 1, scan code in bits 16-23, bit 24 for an extended key, and on key up
    bit 30 (was down) and bit 31 (being released)."""
    value = 1 | ((scan & 0xFF) << 16) | ((1 << 24) if extended else 0)
    if up:
        value |= (1 << 30) | (1 << 31)
    return value


def key_spec(key):
    """(name, vk, scan, extended) for a key name; ValueError for an unknown key or a refused one (F5, F9)."""
    name = str(key).strip().lower()
    if name in REFUSED_KEYS:
        raise ValueError(f"key {name} is refused: {REFUSED_KEYS[name]}")
    if name not in KEYS:
        raise ValueError(f"unknown key {key!r}; known: {', '.join(sorted(k for k in KEYS if k not in REFUSED_KEYS))}")
    vk, scan = KEYS[name]
    return name, vk, scan, name in EXTENDED


def post_key(key, hold_ms=60, image=GAME_IMAGE):
    """Posts one press of key to the game window: WM_KEYDOWN, hold_ms, WM_KEYUP. No focus change, no mouse.
    Returns {"key", "vk", "scan", "pid", "hwnd", "at_utc", "at_local"}; at_local is the local time (HH:MM:SS.mmm, the
    DebugLogger clock) read right before the key-down was posted. ValueError for an unknown key, F5 or F9; EnvError when
    there is no game or no game window, or Windows refuses the message."""
    name, vk, scan, ext = key_spec(key)
    if isinstance(hold_ms, bool) or not isinstance(hold_ms, int) or not 0 <= hold_ms <= 10000:
        raise ValueError(f"hold_ms must be a whole number of milliseconds from 0 to 10000, not {hold_ms!r}")
    params = {"Name": _process_name(image), "Class": WINDOW_CLASS, "Vk": vk,
              "LDown": lparam(scan, ext), "LUp": lparam(scan, ext, up=True), "HoldMs": hold_ms, "UpOnly": 0}
    try:
        reply = run_ps("postkey.ps1", params, timeout=30 + hold_ms // 1000)
    except BaseException:
        # Interrupted or no answer: the key-down may have landed without its key-up. A lone key-up is harmless.
        try:
            run_ps("postkey.ps1", dict(params, HoldMs=0, UpOnly=1), timeout=15)
        except BaseException:
            pass
        raise
    if not reply.get("ok"):
        if reply.get("error") == "post_failed" and reply.get("down_ok") and not reply.get("up_ok"):
            try:
                run_ps("postkey.ps1", dict(params, HoldMs=0, UpOnly=1), timeout=15)
            except EnvError:
                pass
        raise _env_error(reply, "postkey.ps1")
    return {"key": name, "vk": vk, "scan": scan, "pid": reply.get("pid"), "hwnd": reply.get("hwnd"),
            "at_utc": reply.get("at_utc"), "at_local": reply.get("at_local")}


# ---- pictures ----

def window_shot(path, max_width=1280, image=GAME_IMAGE):
    """A PNG of the game window (PrintWindow flag 2, the client area, no alpha), scaled down to max_width. path may be
    a WSL or Windows path and must end in .png. The picture is written beside path and moved over it. Returns
    {"path", "w", "h"} with path as given. EnvError when the game or its window is missing or minimized."""
    return _window_shot(path, max_width, image, WINDOW_CLASS)


def _window_shot(path, max_width, image, window_class):
    if not isinstance(path, str) or not path.lower().endswith(".png"):
        raise ValueError(f"the picture path must end in .png: {path!r}")
    if isinstance(max_width, bool) or not isinstance(max_width, int) or max_width < 0:
        raise ValueError(f"max_width must be a whole number (0 = full size), not {max_width!r}")
    target = os.path.abspath(to_wsl(path))
    folder = os.path.dirname(target)
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, f".{os.path.basename(target)}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        reply = run_ps("shot.ps1", {"Name": _process_name(image), "Class": window_class, "Out": to_win(tmp),
                                    "MaxWidth": max_width, "Flags": 2}, timeout=60)
        if not reply.get("ok"):
            raise _env_error(reply, "shot.ps1")
        if not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            raise EnvError("Windows said the picture was saved, but the file is not there.")
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return {"path": path, "w": reply.get("w"), "h": reply.get("h")}


# ---- selftest ----

class _Fake:
    """Stands in for subprocess.run: records argv, answers from a list of handlers, refuses anything unexpected."""

    def __init__(self, *handlers):
        self.handlers = list(handlers)
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if not self.handlers:
            raise AssertionError(f"unexpected call {argv[:3]}")
        out = self.handlers.pop(0)(argv)
        if isinstance(out, BaseException):
            raise out
        rc, stdout = out
        return subprocess.CompletedProcess(argv, rc, stdout, b"")


def _arg(argv, name):
    return argv[argv.index(f"-{name}") + 1]


def selftest():
    global _RUN, to_win
    passed, failed = [], []

    def check(label, cond, detail=""):
        (passed if cond else failed).append(label)
        if not cond:
            print(f"FAIL {label} {detail}".rstrip())

    def raises(label, exc, fn):
        try:
            fn()
        except exc:
            check(label, True)
            return
        except BaseException as e:  # noqa: BLE001 - the selftest reports any wrong exception
            check(label, False, f"raised {type(e).__name__}: {e}")
            return
        check(label, False, "did not raise")

    french = (b'"System Idle Process","0","Services","0","8 Ko"\r\n'
              b'"System","4","Services","0","30\xff096 Ko"\r\n'
              b'"svchost.exe","1234","Services","0","12\xff345 Ko"\r\n'
              b'"Pr\x82f\x82rences.exe","2222","Console","1","1\xff024 Ko"\r\n'
              b'"MassEffect1.exe","4242","Console","1","3\xff456\xff789 Ko"\r\n'
              b'\r\n')
    tasks = parse_tasklist(french)
    check("tasklist rows", len(tasks) == 5, str(len(tasks)))
    check("tasklist thousands byte", tasks[1]["mem_kb"] == 30096, str(tasks[1]))
    check("tasklist accented image", tasks[3]["image"] == "Pr\u00e9f\u00e9rences.exe", repr(tasks[3]["image"]))
    check("tasklist game row", tasks[4] == {"image": "MassEffect1.exe", "pid": 4242, "session": "Console",
                                            "mem_kb": 3456789}, str(tasks[4]))
    check("tasklist english", parse_tasklist(b'"svchost.exe","8","Services","0","1,234 K"\r\n')[0]["mem_kb"] == 1234)
    check("tasklist utf-16", parse_tasklist('"svchost.exe","9","Services","0","5 K"\r\n'.encode("utf-16"))[0]["pid"]
          == 9)
    check("tasklist N/A memory", parse_tasklist(b'"svchost.exe","8","Services","0","N/A"\r\n')[0]["mem_kb"] == 0)
    raises("tasklist without svchost", EnvError, lambda: parse_tasklist(b'"MassEffect1.exe","1","Console","1","5 K"'))
    raises("tasklist empty", EnvError, lambda: parse_tasklist(b""))
    raises("tasklist garbage", EnvError, lambda: parse_tasklist(b"\xff\xfe\x00garbage\xff"))
    check("tasklist argv unfiltered", "/FI" not in [a.upper() for a in TASKLIST_ARGS])

    real_run, real_to_win = _RUN, to_win
    to_win = lambda p: p  # noqa: E731 - offline: no wslpath call
    try:
        fake = _Fake(lambda argv: (0, french))
        _RUN = fake
        check("full_tasklist via fake", len(full_tasklist()) == 5 and fake.calls[0] == TASKLIST_ARGS)
        _RUN = _Fake(lambda argv: (1, b""))
        raises("full_tasklist exit 1", EnvError, full_tasklist)
        _RUN = _Fake(lambda argv: OSError("no tasklist"))
        raises("full_tasklist OSError", EnvError, full_tasklist)
        _RUN = _Fake(lambda argv: subprocess.TimeoutExpired(argv, 60))
        raises("full_tasklist timeout", EnvError, full_tasklist)

        # keys
        need = ["esc", "enter", "space", "tab", "backspace", "up", "down", "left", "right"]
        need += list("abcdefghijklmnopqrstuvwxyz0123456789") + [f"f{n}" for n in range(1, 13)]
        check("key table names", sorted(KEYS) == sorted(need), str(set(KEYS) ^ set(need)))
        check("key table unique vk", len({v for v, _ in KEYS.values()}) == len(KEYS))
        check("key table unique scan", len({s for _, s in KEYS.values()}) == len(KEYS))
        known = {"esc": (0x1B, 0x01), "enter": (0x0D, 0x1C), "space": (0x20, 0x39), "tab": (0x09, 0x0F),
                 "backspace": (0x08, 0x0E), "up": (0x26, 0x48), "down": (0x28, 0x50), "left": (0x25, 0x4B),
                 "right": (0x27, 0x4D), "a": (0x41, 0x1E), "e": (0x45, 0x12), "m": (0x4D, 0x32),
                 "p": (0x50, 0x19), "q": (0x51, 0x10), "x": (0x58, 0x2D), "z": (0x5A, 0x2C), "1": (0x31, 0x02),
                 "0": (0x30, 0x0B), "f1": (0x70, 0x3B), "f5": (0x74, 0x3F), "f9": (0x78, 0x43),
                 "f10": (0x79, 0x44), "f11": (0x7A, 0x57), "f12": (0x7B, 0x58)}
        bad = {k: (KEYS.get(k), v) for k, v in known.items() if KEYS.get(k) != v}
        check("key table values", not bad, str(bad))
        check("lparam esc down", lparam(0x01) == 0x00010001)
        check("lparam esc up", lparam(0x01, up=True) == 0xC0010001)
        check("lparam enter down", lparam(0x1C) == 0x001C0001)
        check("lparam up-arrow down", lparam(0x48, extended=True) == 0x01480001)
        check("lparam up-arrow up", lparam(0x48, extended=True, up=True) == 0xC1480001)
        check("key_spec extended", key_spec("Left")[3] is True and key_spec("a")[3] is False)

        _RUN = _Fake()  # any call fails the check
        raises("post_key refuses f5", ValueError, lambda: post_key("f5"))
        raises("post_key refuses F9", ValueError, lambda: post_key("F9"))
        raises("post_key unknown", ValueError, lambda: post_key("ctrl"))
        raises("post_key bad hold", ValueError, lambda: post_key("esc", hold_ms=-1))
        raises("post_key bad image", ValueError, lambda: post_key("esc", image="a;b"))
        check("refusals made no call", not _RUN.calls)

        ok_key = json.dumps({"ok": True, "pid": 4242, "hwnd": 1320622, "at_local": "13:02:54.726",
                             "at_utc": "2026-12-07T12:02:54.726Z", "down_ok": True, "up_ok": True}).encode()
        _ps_cache.clear()
        _ps_cache["postkey.ps1"] = "C:\\fake\\postkey.ps1"
        fake = _Fake(lambda argv: (0, b"WARNING: noise\r\n" + ok_key + b"\r\n"))
        _RUN = fake
        got = post_key("ESC", hold_ms=80)
        argv = fake.calls[0]
        check("post_key result", got == {"key": "esc", "vk": 27, "scan": 1, "pid": 4242, "hwnd": 1320622,
                                         "at_utc": "2026-12-07T12:02:54.726Z", "at_local": "13:02:54.726"}, str(got))
        check("post_key argv", argv[:7] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                                            "Bypass", "-File", "C:\\fake\\postkey.ps1"]
              and _arg(argv, "Vk") == "27" and _arg(argv, "LDown") == str(0x00010001)
              and _arg(argv, "LUp") == str(0xC0010001) and _arg(argv, "HoldMs") == "80"
              and _arg(argv, "Name") == "MassEffect1" and _arg(argv, "Class") == WINDOW_CLASS
              and _arg(argv, "UpOnly") == "0", str(argv))
        fake = _Fake(lambda argv: (0, b'{"ok":false,"error":"no_game","message":"no MassEffect1 process"}'))
        _RUN = fake
        raises("post_key no game", EnvError, lambda: post_key("enter"))
        check("post_key no game: one call", len(fake.calls) == 1)
        _RUN = _Fake(lambda argv: (0, b'{"ok":false,"error":"no_window"}'))
        raises("post_key no window", EnvError, lambda: post_key("enter"))
        fake = _Fake(lambda argv: KeyboardInterrupt(), lambda argv: (0, ok_key))
        _RUN = fake
        raises("post_key interrupted re-raises", KeyboardInterrupt, lambda: post_key("space"))
        check("post_key interrupted releases", len(fake.calls) == 2 and _arg(fake.calls[1], "UpOnly") == "1"
              and _arg(fake.calls[1], "LUp") == str(lparam(0x39, up=True)), str(fake.calls[1:]))
        fake = _Fake(lambda argv: subprocess.TimeoutExpired(argv, 30), lambda argv: (0, ok_key))
        _RUN = fake
        raises("post_key timeout", EnvError, lambda: post_key("up"))
        check("post_key timeout releases", len(fake.calls) == 2 and _arg(fake.calls[1], "UpOnly") == "1")
        _RUN = _Fake(lambda argv: (1, b"Add-Type failed"))
        raises("post_key no json", EnvError, lambda: post_key("tab"))

        # game_processes
        _ps_cache["procs.ps1"] = "C:\\fake\\procs.ps1"
        fake = _Fake(lambda argv: (0, french), lambda argv: (0, json.dumps(
            {"ok": True, "procs": {"pid": 4242, "found": True, "image": "MassEffect1.exe",
                                   "start_utc": "2026-12-07T02:00:00.123Z"}}).encode()))
        _RUN = fake
        got = game_processes()
        check("game_processes", got == [{"pid": 4242, "image": "MassEffect1.exe",
                                         "start_utc": "2026-12-07T02:00:00.123Z"}], str(got))
        check("game_processes ids", _arg(fake.calls[1], "Ids") == "4242")
        fake = _Fake(lambda argv: (0, french.replace(b"MassEffect1.exe", b"Other.exe")))
        _RUN = fake
        check("game_processes none", game_processes() == [] and len(fake.calls) == 1)
        _RUN = _Fake(lambda argv: (0, french), lambda argv: (0, b'{"ok":true,"procs":[{"pid":4242,"found":false}]}'))
        check("game_processes exited", game_processes() == [])
        _RUN = _Fake(lambda argv: (0, french), lambda argv: (0, b'{"ok":false,"error":"exception","message":"x"}'))
        raises("game_processes read fails", EnvError, game_processes)

        # window_shot
        import tempfile
        _ps_cache["shot.ps1"] = "C:\\fake\\shot.ps1"
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "sub dir", "a.png")

            def saves(argv):
                with open(_arg(argv, "Out"), "wb") as f:
                    f.write(b"\x89PNG fake")
                return 0, b'{"ok":true,"w":1280,"h":720,"pid":4242,"hwnd":1}'

            fake = _Fake(saves)
            _RUN = fake
            got = window_shot(target)
            check("window_shot result", got == {"path": target, "w": 1280, "h": 720}, str(got))
            check("window_shot file", open(target, "rb").read() == b"\x89PNG fake")
            check("window_shot argv", _arg(fake.calls[0], "Flags") == "2" and _arg(fake.calls[0], "MaxWidth")
                  == "1280" and _arg(fake.calls[0], "Class") == WINDOW_CLASS)
            check("window_shot temp beside", os.path.dirname(_arg(fake.calls[0], "Out")) == os.path.dirname(target))
            check("window_shot no temp left", os.listdir(os.path.dirname(target)) == ["a.png"])

            def minimized(argv):
                with open(_arg(argv, "Out"), "wb") as f:  # a half-written file must not survive
                    f.write(b"partial")
                return 0, b'{"ok":false,"error":"minimized"}'

            _RUN = _Fake(minimized)
            raises("window_shot minimized", EnvError, lambda: window_shot(os.path.join(tmpdir, "b.png")))
            check("window_shot minimized leaves nothing", sorted(os.listdir(tmpdir)) == ["sub dir"])
            _RUN = _Fake(lambda argv: (0, b'{"ok":true,"w":1,"h":1}'))
            raises("window_shot missing file", EnvError, lambda: window_shot(os.path.join(tmpdir, "c.png")))
            _RUN = _Fake()
            raises("window_shot needs .png", ValueError, lambda: window_shot(os.path.join(tmpdir, "d.jpg")))
            check("window_shot old file kept on failure", open(target, "rb").read() == b"\x89PNG fake")
        check("ps json noise", parse_ps_json(b"x\r\n{bad\r\n{\"ok\": true}\r\n\r\n") == {"ok": True})
        check("to_wsl drive", to_wsl("C:\\Games\\shots\\a.png") == "/mnt/c/Games/shots/a.png")
        check("process name", _process_name("MassEffect1.exe") == "MassEffect1")
    finally:
        _RUN, to_win = real_run, real_to_win
        _ps_cache.clear()

    print(f"e2e_win selftest: {len(passed)} checks passed, {len(failed)} failed")
    return 0 if not failed else 1


# ---- command line ----

def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="Windows side of the e2e tests (process list, keys, pictures).")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--selftest", action="store_true")
    g.add_argument("--tasklist", action="store_true", help="the full process list (read only)")
    g.add_argument("--procs", nargs="?", const=GAME_IMAGE, metavar="IMAGE", help="the game's processes")
    g.add_argument("--shot", metavar="PATH.png", help="a picture of the game window")
    g.add_argument("--key", metavar="NAME", help="post one key press to the game window")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--hold", type=int, default=60)
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    try:
        if a.tasklist:
            out = full_tasklist()
        elif a.procs:
            out = game_processes(a.procs)
        elif a.shot:
            out = window_shot(a.shot, a.width)
        else:
            out = post_key(a.key, a.hold)
    except (EnvError, ValueError) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
