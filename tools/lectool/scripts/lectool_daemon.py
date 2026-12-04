#!/usr/bin/env python3
"""Persistent broker daemon for `lectool.exe serve` over a local Unix domain socket.

Usage:
  lectool_daemon.py start <sock_path> [--foreground] [--exe <lectool.exe>]
                          [--ready-file <path>] [--log <stderr_log>] [--idle-timeout <sec>]
  lectool_daemon.py stop  <sock_path> [--ready-file <path>]

Protocol (1 NDJSON request/response per socket connection, strict `id` echo):
  {"id": 1, "op": "ping"}                                  -> {"id": 1, "ok": true}
  {"id": 2, "op": "shutdown"}                              -> {"id": 2, "ok": true}
  {"id": 3, "game": "LE1", "args": [...], "outFile": ...}  -> {"id": 3, "exitCode": 0, "stdout": "...", "stderr": "..."}
  {"id": 4, "op": "batch", "parallel": true, "jobs": 0,
   "commands": [...]}                                      -> {"id": 4, "exitCode": 0, "results": [...]}
"""
from __future__ import annotations

import argparse
import enum
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time


class DaemonState(enum.Enum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"


def atomic_write_json(path: str, payload: dict) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".lectool-ready-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def build_win_env() -> dict[str, str]:
    env = dict(os.environ)
    forward = []
    for k in ("MELE_LE_DIR", "LECGAME", "MELE_BACKUP_DIR", "WEMDIR", "WEMIDS", "EXTRADLLDIR"):
        if env.get(k):
            forward.append(k)
    existing = [x for x in env.get("WSLENV", "").split(":") if x]
    for k in forward:
        if k not in existing and not any(x.startswith(k + "/") for x in existing):
            existing.append(k)
    if existing:
        env["WSLENV"] = ":".join(existing)
    return env


def safe_unlink(path: str | None) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


class LectoolDaemon:
    def __init__(self, sock_path: str, exe_path: str, ready_file: str, log_path: str | None, idle_timeout: float):
        self.sock_path = os.path.abspath(sock_path)
        self.exe_path = os.path.realpath(exe_path)
        self.ready_file = os.path.abspath(ready_file)
        self.log_path = log_path
        self.idle_timeout = idle_timeout
        self.state = DaemonState.STARTING
        self.proc: subprocess.Popen | None = None
        self.server: socket.socket | None = None
        self.log_fp = None

    def transition(self, next_state: DaemonState) -> None:
        self.state = next_state

    def _send_backend(self, obj: dict) -> dict:
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()
        except BrokenPipeError:
            raise RuntimeError("lectool serve closed stdin unexpectedly")
        raw = self.proc.stdout.readline()
        if not raw:
            rc = self.proc.poll()
            raise RuntimeError(f"lectool serve closed stdout unexpectedly (rc={rc})")
        return json.loads(raw.decode("utf-8", "replace"))

    def _start_backend(self) -> None:
        if not os.path.isfile(self.exe_path):
            raise FileNotFoundError(f"lectool executable not found: {self.exe_path}")
        stderr_target = subprocess.DEVNULL
        if self.log_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.log_path)), exist_ok=True)
            self.log_fp = open(self.log_path, "ab")
            stderr_target = self.log_fp
        self.proc = subprocess.Popen(
            [self.exe_path, "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_target,
            env=build_win_env(),
        )
        reply = self._send_backend({"id": "__init__", "op": "ping"})
        if not reply.get("ok"):
            raise RuntimeError(f"lectool serve failed init ping: {reply}")

    def _stop_backend(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None and self.proc.stdin is not None:
                try:
                    self.proc.stdin.write(b'{"id":"__quit__","op":"quit"}\n')
                    self.proc.stdin.flush()
                    self.proc.stdin.close()
                except OSError:
                    pass
                try:
                    self.proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=2.0)
        finally:
            self.proc = None
            if self.log_fp is not None:
                try:
                    self.log_fp.close()
                except OSError:
                    pass
                self.log_fp = None

    def _bind_socket(self) -> None:
        os.makedirs(os.path.dirname(self.sock_path), exist_ok=True)
        safe_unlink(self.sock_path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        srv.listen(64)
        srv.setblocking(False)
        self.server = srv

    def _handle_client(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(600.0)
            rfile = conn.makefile("rb")
            line = rfile.readline()
            if not line:
                return
            try:
                req = json.loads(line.decode("utf-8"))
            except Exception as ex:
                resp = {"id": None, "exitCode": 1, "stdout": "", "stderr": f"invalid JSON: {ex}\n"}
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                return

            req_id = req.get("id")
            op = req.get("op")
            if op == "ping":
                resp = {"id": req_id, "ok": True}
            elif op == "shutdown":
                self.transition(DaemonState.STOPPING)
                resp = {"id": req_id, "ok": True}
            else:
                try:
                    resp = self._send_backend(req)
                except Exception as ex:
                    self.transition(DaemonState.STOPPING)
                    resp = {"id": req_id, "exitCode": 1, "stdout": "", "stderr": f"{ex}\n"}
            conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))

    def run(self) -> int:
        def on_signal(_signum, _frame):
            if self.state == DaemonState.RUNNING:
                self.transition(DaemonState.STOPPING)

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)

        try:
            self._start_backend()
            self._bind_socket()
            self.transition(DaemonState.RUNNING)
            atomic_write_json(self.ready_file, {"pid": os.getpid(), "exe": self.exe_path})

            last_activity = time.monotonic()
            assert self.server is not None
            while self.state == DaemonState.RUNNING:
                if self.proc is not None and self.proc.poll() is not None:
                    self.transition(DaemonState.STOPPING)
                    return 1
                timeout = 0.5
                if self.idle_timeout > 0:
                    remaining = self.idle_timeout - (time.monotonic() - last_activity)
                    if remaining <= 0:
                        self.transition(DaemonState.STOPPING)
                        break
                    timeout = min(timeout, remaining)
                try:
                    readable, _, _ = select.select([self.server], [], [], timeout)
                except InterruptedError:
                    continue
                if not readable:
                    continue
                try:
                    conn, _ = self.server.accept()
                except BlockingIOError:
                    continue
                last_activity = time.monotonic()
                try:
                    self._handle_client(conn)
                except OSError:
                    pass
            return 0
        finally:
            self.transition(DaemonState.STOPPING)
            if self.server is not None:
                try:
                    self.server.close()
                except OSError:
                    pass
                self.server = None
            self._stop_backend()
            safe_unlink(self.sock_path)
            safe_unlink(self.ready_file)
            self.transition(DaemonState.STOPPED)


def cmd_start(args: argparse.Namespace) -> int:
    exe = args.exe or os.environ.get("MELE_LECTOOL_EXE")
    if not exe:
        sys.stderr.write("lectool_daemon.py: set --exe or MELE_LECTOOL_EXE\n")
        return 1
    ready_file = args.ready_file or (args.sock_path + ".ready")

    if args.foreground:
        idle = args.idle_timeout if args.idle_timeout is not None else 0.0
        return LectoolDaemon(args.sock_path, exe, ready_file, args.log, idle).run()

    # Background mode: spawn foreground child detached, wait for ready file, print sock path.
    idle = args.idle_timeout if args.idle_timeout is not None else 600.0
    safe_unlink(ready_file)
    child_cmd = [
        sys.executable, "-I", os.path.abspath(__file__),
        "start", args.sock_path, "--foreground",
        "--exe", exe,
        "--ready-file", ready_file,
        "--idle-timeout", str(idle),
    ]
    if args.log:
        child_cmd.extend(["--log", args.log])

    err_log = args.log
    err_fp = open(err_log, "ab") if err_log else None
    try:
        child = subprocess.Popen(
            child_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_fp if err_fp is not None else subprocess.PIPE,
            start_new_session=True,
        )
    finally:
        if err_fp is not None:
            err_fp.close()

    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if os.path.isfile(ready_file) and os.path.exists(args.sock_path):
            print(args.sock_path)
            return 0
        rc = child.poll()
        if rc is not None:
            err = ""
            if child.stderr is not None:
                err = child.stderr.read().decode("utf-8", "replace")
            sys.stderr.write(f"lectool_daemon.py: daemon exited early (rc={rc}): {err}\n")
            return 1
        time.sleep(0.02)

    try:
        child.terminate()
    except OSError:
        pass
    sys.stderr.write("lectool_daemon.py: timed out waiting for daemon startup\n")
    return 1


def cmd_stop(args: argparse.Namespace) -> int:
    sock_path = args.sock_path
    ready_file = args.ready_file or (sock_path + ".ready")
    pid = None
    if os.path.isfile(ready_file):
        try:
            pid = json.load(open(ready_file, encoding="utf-8")).get("pid")
        except Exception:
            pid = None

    if os.path.exists(sock_path):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(5.0)
                s.connect(sock_path)
                s.sendall(b'{"id":"stop","op":"shutdown"}\n')
                s.makefile("rb").readline()
        except OSError:
            pass

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not os.path.exists(sock_path) and not os.path.isfile(ready_file):
            return 0
        time.sleep(0.02)

    if isinstance(pid, int) and pid > 1:
        try:
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.2)
        except OSError:
            pass
    safe_unlink(sock_path)
    safe_unlink(ready_file)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Persistent lectool serve broker over Unix socket")
    sub = p.add_subparsers(dest="subcmd", required=True)

    p_start = sub.add_parser("start")
    p_start.add_argument("sock_path")
    p_start.add_argument("--foreground", action="store_true")
    p_start.add_argument("--exe", default=None)
    p_start.add_argument("--ready-file", default=None)
    p_start.add_argument("--log", default=None)
    p_start.add_argument("--idle-timeout", type=float, default=None)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("sock_path")
    p_stop.add_argument("--ready-file", default=None)

    args = p.parse_args()
    if args.subcmd == "start":
        return cmd_start(args)
    return cmd_stop(args)


if __name__ == "__main__":
    raise SystemExit(main())
