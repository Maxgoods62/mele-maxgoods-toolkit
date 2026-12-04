#!/usr/bin/env python3
"""Client for lectool: routes over MELE_LECTOOL_SOCK when active & matching, else spawns MELE_LECTOOL_EXE.

Usage:
  lectool_call.py [--game LE1|LE2|LE3] [--out-file <win_path>] [--] <cmd> [args...]
  lectool_call.py --batch [--sequential] [--jobs N] [--jsonl]
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import uuid


def _norm_path(p: str | None) -> str:
    if not p:
        return ""
    try:
        return os.path.realpath(p).lower()
    except OSError:
        return os.path.abspath(p).lower()


def _socket_matches(sock_path: str) -> bool:
    if not sock_path or not os.path.exists(sock_path):
        return False
    want_exe = os.environ.get("MELE_LECTOOL_EXE")
    if not want_exe:
        return True
    daemon_exe = os.environ.get("MELE_LECTOOL_DAEMON_EXE")
    if daemon_exe:
        return _norm_path(want_exe) == _norm_path(daemon_exe)
    ready_file = sock_path + ".ready"
    if os.path.isfile(ready_file):
        try:
            meta = json.load(open(ready_file, encoding="utf-8"))
            if meta.get("exe"):
                return _norm_path(want_exe) == _norm_path(meta["exe"])
        except Exception:
            pass
    return True


def _sock_rpc(sock_path: str, req: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(600.0)
        s.connect(sock_path)
        s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        line = s.makefile("rb").readline()
        if not line:
            raise RuntimeError("lectool daemon closed connection without reply")
        resp = json.loads(line.decode("utf-8", "replace"))
        if resp.get("id") != req.get("id"):
            raise RuntimeError(f"lectool daemon id mismatch: expected {req.get('id')!r}, got {resp.get('id')!r}")
        return resp


def _caller_env_overrides() -> dict[str, str]:
    out = {}
    for k in ("WEMDIR", "WEMIDS", "EXTRADLLDIR", "MELE_BACKUP_DIR"):
        v = os.environ.get(k)
        if v:
            out[k] = v
    return out


def _direct_env(game: str | None) -> dict[str, str]:
    env = dict(os.environ)
    if game:
        env["LECGAME"] = game
    forward = [k for k in ("MELE_LE_DIR", "LECGAME", "MELE_BACKUP_DIR", "WEMDIR", "WEMIDS", "EXTRADLLDIR") if env.get(k)]
    existing = [x for x in env.get("WSLENV", "").split(":") if x]
    for k in forward:
        if k not in existing and not any(x.startswith(k + "/") for x in existing):
            existing.append(k)
    if existing:
        env["WSLENV"] = ":".join(existing)
    return env


def run_batch(args: list[str]) -> int:
    parallel = True
    jobs = 0
    jsonl_out = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--sequential":
            parallel = False
            i += 1
        elif a == "--jsonl":
            jsonl_out = True
            i += 1
        elif a == "--jobs" and i + 1 < len(args):
            jobs = int(args[i + 1])
            i += 2
        else:
            sys.stderr.write(f"lectool_call.py: unknown --batch option '{a}'\n")
            return 1

    commands = []
    default_env = _caller_env_overrides()
    default_game = os.environ.get("LECGAME") or "LE1"
    for idx, raw in enumerate(sys.stdin):
        raw = raw.strip()
        if not raw:
            continue
        item = json.loads(raw)
        if "id" not in item:
            item["id"] = idx + 1
        if "game" not in item and default_game:
            item["game"] = default_game
        if default_env:
            merged = dict(default_env)
            merged.update(item.get("env") or {})
            item["env"] = merged
        commands.append(item)

    if not commands:
        return 0

    sock_path = os.environ.get("MELE_LECTOOL_SOCK", "")
    if _socket_matches(sock_path):
        req = {
            "id": uuid.uuid4().hex[:12],
            "op": "batch",
            "parallel": parallel,
            "jobs": jobs,
            "commands": commands,
        }
        resp = _sock_rpc(sock_path, req)
        results = resp.get("results") or []
        exit_code = int(resp.get("exitCode", 1))
        if jsonl_out:
            for r in results:
                sys.stdout.write(json.dumps(r, ensure_ascii=False) + "\n")
        else:
            for r in results:
                if r.get("stdout"):
                    sys.stdout.write(r["stdout"])
                if r.get("stderr"):
                    sys.stderr.write(r["stderr"])
        return exit_code

    exe = os.environ.get("MELE_LECTOOL_EXE")
    if not exe:
        sys.stderr.write("lectool_call.py: neither MELE_LECTOOL_SOCK nor MELE_LECTOOL_EXE is set\n")
        return 1
    cmd = [exe, "batch"]
    if not parallel:
        cmd.append("--sequential")
    if jobs > 0:
        cmd.extend(["--jobs", str(jobs)])
    payload = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in commands).encode("utf-8")
    p = subprocess.run(cmd, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_direct_env(default_game))
    if p.stderr:
        sys.stderr.write(p.stderr.decode("utf-8", "replace"))
    lines = [ln for ln in p.stdout.decode("utf-8", "replace").splitlines() if ln.strip()]
    if jsonl_out:
        for ln in lines:
            sys.stdout.write(ln + "\n")
    else:
        for ln in lines:
            try:
                r = json.loads(ln)
            except ValueError:
                sys.stdout.write(ln + "\n")
                continue
            if r.get("stdout"):
                sys.stdout.write(r["stdout"])
            if r.get("stderr"):
                sys.stderr.write(r["stderr"])
    return p.returncode


def run_single(argv: list[str]) -> int:
    game = None
    out_file = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if a == "--game" and i + 1 < len(argv):
            game = argv[i + 1]
            i += 2
        elif a == "--out-file" and i + 1 < len(argv):
            out_file = argv[i + 1]
            i += 2
        else:
            break
    cmd_args = argv[i:]
    if not game:
        game = os.environ.get("LECGAME") or "LE1"

    sock_path = os.environ.get("MELE_LECTOOL_SOCK", "")
    if _socket_matches(sock_path):
        req: dict = {
            "id": uuid.uuid4().hex[:12],
            "game": game,
            "args": cmd_args,
        }
        if out_file:
            req["outFile"] = out_file
        env_ov = _caller_env_overrides()
        if env_ov:
            req["env"] = env_ov
        resp = _sock_rpc(sock_path, req)
        if resp.get("stdout"):
            sys.stdout.write(resp["stdout"])
        if resp.get("stderr"):
            sys.stderr.write(resp["stderr"])
        return int(resp.get("exitCode", 1))

    exe = os.environ.get("MELE_LECTOOL_EXE")
    if not exe:
        sys.stderr.write("lectool_call.py: neither MELE_LECTOOL_SOCK nor MELE_LECTOOL_EXE is set\n")
        return 1
    p = subprocess.run([exe] + cmd_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_direct_env(game))
    stdout_text = p.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    stderr_text = p.stderr.decode("utf-8", "replace").replace("\r\n", "\n")
    if out_file:
        target = out_file
        if len(out_file) >= 3 and out_file[1] == ":" and out_file[2] in ("\\", "/"):
            target = subprocess.check_output(["wslpath", "-u", out_file], text=True).strip()
        elif out_file.startswith("\\\\"):
            target = subprocess.check_output(["wslpath", "-u", out_file], text=True).strip()
        parent = os.path.dirname(os.path.abspath(target))
        os.makedirs(parent, exist_ok=True)
        tmp = f"{target}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(stdout_text)
        os.replace(tmp, target)
    else:
        if stdout_text:
            sys.stdout.write(stdout_text)
    if stderr_text:
        sys.stderr.write(stderr_text)
    return p.returncode


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--batch":
        return run_batch(argv[1:])
    return run_single(argv)


if __name__ == "__main__":
    raise SystemExit(main())
