#!/usr/bin/env python3
"""Persistent broker daemon for MeleMcp over a local Unix domain socket.

Usage:
  mcp_daemon.py start <sock_path> [--foreground] [--ready-file <path>]
                      [--log <stderr_log>] [--idle-timeout <sec>]
  mcp_daemon.py stop  <sock_path> [--ready-file <path>]

Protocol (1 newline-delimited JSON request/response per connection, strict `id` echo):
  {"id": "<str>", "op": "ping"}                            -> {"id": "<str>", "ok": true, "pid": <int>, "dll": "<path>"}
  {"id": "<str>", "op": "shutdown"}                        -> {"id": "<str>", "ok": true}
  {"id": "<str>", "tool": "<name>", "arguments": {...}}    -> {"id": "<str>", "result": {...}}
                                                              | {"id": "<str>", "error": {...}}

Environment & build.env resolution matches mcp_call.py:
  MELE_DOTNET, MELE_DLL / MELE_OUT, and every other MELE_* variable forwarded via WSLENV.
  Prefers MeleMcp.exe beside MeleMcp.dll when present and executable.
  Atomically writes {"pid": <pid>, "dll": "<canonical>"} to --ready-file once listening.
"""
from __future__ import annotations

import argparse
import enum
import json
import os
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time

BUILD_ENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "build.env")
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_SKIP_FORWARD = frozenset(("MELE_DOTNET", "MELE_DLL", "MELE_OUT", "MELE_MCP_SOCK", "MELE_MCP_DAEMON_DLL"))


class DaemonState(enum.Enum):
    STARTING = "starting"
    READY = "ready"
    STOPPING = "stopping"
    STOPPED = "stopped"


def canonical_win_path(path: str) -> str:
    p = path.strip().replace("/", "\\")
    while "\\\\" in p[2:]:
        p = p[:2] + p[2:].replace("\\\\", "\\")
    return p


def win_to_wsl_path(path: str) -> str | None:
    m = _WIN_DRIVE_RE.match(path.strip())
    if not m:
        return None
    drive = m.group(1).lower()
    rest = m.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def parse_build_env(path: str) -> dict[str, str]:
    """Pure-Python parser for simple KEY=VALUE / export KEY=VALUE build.env files.
    Falls back to bash only if shell expansion syntax is present."""
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return {}

    found: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, rest = line.partition("=")
        key = key.strip()
        if not sep or not key.isidentifier():
            return _parse_build_env_bash(path)
        if "$(" in rest or "`" in rest or "${" in rest:
            return _parse_build_env_bash(path)
        try:
            tokens = shlex.split(rest, comments=True, posix=True)
        except ValueError:
            return _parse_build_env_bash(path)
        val = tokens[0] if len(tokens) == 1 else ("" if not tokens else _parse_build_env_bash(path).get(key, ""))
        if isinstance(val, str) and key.startswith("MELE_"):
            found[key] = val
    return found


def _parse_build_env_bash(path: str) -> dict[str, str]:
    try:
        out = subprocess.run(
            ["bash", "-c", 'set -a; . "$1" > /dev/null || exit; exec env -0', "bash", path],
            stdout=subprocess.PIPE,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit(f"cannot read {os.path.normpath(path)} with bash")
    found: dict[str, str] = {}
    for item in out.decode("utf-8", "replace").split("\0"):
        key, sep, value = item.partition("=")
        if sep and key.startswith("MELE_"):
            found[key] = value
    return found


def load_settings() -> dict[str, str]:
    found = parse_build_env(BUILD_ENV)
    found.update((k, v) for k, v in os.environ.items() if k.startswith("MELE_"))
    return found


def default_out() -> str:
    try:
        out = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding = [Text.Encoding]::UTF8; $env:LOCALAPPDATA",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ).stdout
        local = out.decode("utf-8", "replace").strip()
    except OSError:
        local = ""
    if not local:
        raise SystemExit("cannot find %LOCALAPPDATA%: set MELE_DLL or MELE_OUT (or put MELE_OUT in build.env)")
    return local + r"\mele-mcp\server"


def resolve_server_command(settings: dict[str, str]) -> tuple[list[str], str, dict[str, str]]:
    dotnet = settings.get("MELE_DOTNET") or "dotnet.exe"
    dll = settings.get("MELE_DLL") or (settings.get("MELE_OUT") or default_out()).rstrip("\\") + r"\MeleMcp.dll"
    dll_canon = canonical_win_path(dll)

    cmd: list[str]
    if dll_canon.lower().endswith(".dll"):
        exe_win = dll_canon[:-4] + ".exe"
        exe_wsl = win_to_wsl_path(exe_win)
        if exe_wsl and os.path.isfile(exe_wsl) and os.access(exe_wsl, os.X_OK):
            cmd = [exe_wsl]
        else:
            cmd = [dotnet, dll_canon]
    else:
        cmd = [dotnet, dll_canon]

    env = dict(os.environ)
    passed = sorted(k for k, v in settings.items() if v and k not in _SKIP_FORWARD)
    env.update((k, settings[k]) for k in passed)
    existing = [x for x in env.get("WSLENV", "").split(":") if x]
    for k in passed:
        if k not in existing and not any(x.startswith(k + "/") for x in existing):
            existing.append(k)
    if existing:
        env["WSLENV"] = ":".join(existing)
    return cmd, dll_canon, env


def atomic_write_json(path: str, payload: dict) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".mcp-ready-")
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


def safe_unlink(path: str | None) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def read_line_socket(conn: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl >= 0:
            chunks.append(chunk[:nl])
            break
        chunks.append(chunk)
    return b"".join(chunks)


class McpDaemon:
    def __init__(self, sock_path: str, ready_file: str, log_path: str | None, idle_timeout: float):
        self.sock_path = os.path.abspath(sock_path)
        self.ready_file = os.path.abspath(ready_file)
        self.log_path = log_path
        self.idle_timeout = max(0.0, float(idle_timeout))
        self.state = DaemonState.STARTING
        self.dll_canon = ""
        self.proc: subprocess.Popen | None = None
        self.server: socket.socket | None = None
        self.log_fp = None
        self._next_rpc_id = 1
        self._stop_requested = False

    def transition(self, next_state: DaemonState) -> None:
        self.state = next_state

    def _rpc_send(self, msg: dict) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        raw = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()

    def _rpc_recv(self, want_id: int) -> dict:
        assert self.proc is not None and self.proc.stdout is not None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MeleMcp server closed stdout")
            try:
                msg = json.loads(line)
            except ValueError as e:
                raise RuntimeError(f"non-JSON line from MeleMcp server: {line.decode('utf-8', 'replace').strip()[:200]}") from e
            if msg.get("id") == want_id:
                return msg

    def _start_backend(self) -> None:
        settings = load_settings()
        cmd, dll_canon, env = resolve_server_command(settings)
        self.dll_canon = dll_canon

        stderr_target = subprocess.DEVNULL
        if self.log_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.log_path)), exist_ok=True)
            self.log_fp = open(self.log_path, "ab")
            stderr_target = self.log_fp

        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_target,
                env=env,
            )
        except FileNotFoundError as e:
            raise RuntimeError(f"cannot start MeleMcp ({cmd[0]}): {e}") from e

        init_id = self._next_rpc_id
        self._next_rpc_id += 1
        self._rpc_send(
            {
                "jsonrpc": "2.0",
                "id": init_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "mcp_daemon", "version": "1"},
                },
            }
        )
        init_resp = self._rpc_recv(init_id)
        if "error" in init_resp:
            raise RuntimeError(f"MeleMcp initialize failed: {init_resp['error']}")
        self._rpc_send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _bind_socket(self) -> None:
        parent = os.path.dirname(self.sock_path)
        os.makedirs(parent, exist_ok=True)
        safe_unlink(self.sock_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        sock.listen(64)
        sock.setblocking(False)
        self.server = sock
        atomic_write_json(self.ready_file, {"pid": os.getpid(), "dll": self.dll_canon})

    def _handle_client(self, conn: socket.socket) -> None:
        conn.setblocking(True)
        conn.settimeout(600.0)
        raw = read_line_socket(conn)
        if not raw:
            return
        try:
            req = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            reply = {"id": None, "error": {"code": -32700, "message": f"invalid JSON: {e}"}}
            conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
            return

        req_id = req.get("id")
        op = req.get("op")
        if op == "ping":
            reply = {"id": req_id, "ok": True, "pid": os.getpid(), "dll": self.dll_canon}
            conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            return
        if op == "shutdown":
            reply = {"id": req_id, "ok": True}
            conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            self._stop_requested = True
            self.transition(DaemonState.STOPPING)
            return

        tool = req.get("tool")
        arguments = req.get("arguments")
        if not isinstance(tool, str) or not tool:
            reply = {"id": req_id, "error": {"code": -32602, "message": "request must specify 'tool' or 'op'"}}
            conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            return
        if arguments is None:
            arguments = {}

        if self.proc is None or self.proc.poll() is not None:
            reply = {"id": req_id, "error": {"code": -32000, "message": "MeleMcp backend is not running"}}
            conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            self._stop_requested = True
            self.transition(DaemonState.STOPPING)
            return

        rpc_id = self._next_rpc_id
        self._next_rpc_id += 1
        try:
            self._rpc_send(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                }
            )
            resp = self._rpc_recv(rpc_id)
        except Exception as e:
            reply = {"id": req_id, "error": {"code": -32000, "message": str(e)}}
            try:
                conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
            except OSError:
                pass
            self._stop_requested = True
            self.transition(DaemonState.STOPPING)
            return

        if "error" in resp:
            reply = {"id": req_id, "error": resp["error"]}
        else:
            reply = {"id": req_id, "result": resp.get("result", {})}
        conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))

    def _cleanup(self) -> None:
        if self.state != DaemonState.STOPPED:
            self.transition(DaemonState.STOPPING)
        if self.server is not None:
            try:
                self.server.close()
            except OSError:
                pass
            self.server = None
        safe_unlink(self.sock_path)
        safe_unlink(self.ready_file)
        if self.proc is not None:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        self.proc.kill()
                        self.proc.wait(timeout=2)
                    except OSError:
                        pass
            self.proc = None
        if self.log_fp is not None:
            try:
                self.log_fp.close()
            except OSError:
                pass
            self.log_fp = None
        self.transition(DaemonState.STOPPED)

    def serve_forever(self) -> int:
        def on_signal(_signum, _frame):
            self._stop_requested = True
            if self.state in (DaemonState.STARTING, DaemonState.READY):
                self.transition(DaemonState.STOPPING)

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)

        try:
            self._start_backend()
            self._bind_socket()
            self.transition(DaemonState.READY)
            last_activity = time.monotonic()

            while self.state == DaemonState.READY and not self._stop_requested:
                if self.proc is None or self.proc.poll() is not None:
                    break
                if self.idle_timeout > 0 and (time.monotonic() - last_activity) >= self.idle_timeout:
                    break
                wait = 0.25
                if self.idle_timeout > 0:
                    wait = min(wait, max(0.05, self.idle_timeout - (time.monotonic() - last_activity)))
                try:
                    readable, _, _ = select.select([self.server], [], [], wait)
                except (OSError, InterruptedError):
                    continue
                if not readable:
                    continue
                try:
                    conn, _ = self.server.accept()
                except OSError:
                    continue
                last_activity = time.monotonic()
                try:
                    with conn:
                        self._handle_client(conn)
                except OSError:
                    pass
            return 0
        finally:
            self._cleanup()


def socket_request(sock_path: str, payload: dict, timeout: float = 10.0) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        raw = read_line_socket(s)
    if not raw:
        raise RuntimeError("daemon closed connection without replying")
    return json.loads(raw.decode("utf-8"))


def cmd_start(args: argparse.Namespace) -> int:
    sock_path = os.path.abspath(args.sock_path)
    ready_file = os.path.abspath(args.ready_file or f"{sock_path}.ready")

    if args.foreground:
        idle = args.idle_timeout if args.idle_timeout is not None else 0.0
        daemon = McpDaemon(sock_path, ready_file, args.log, idle)
        try:
            return daemon.serve_forever()
        except Exception as e:
            print(f"mcp_daemon.py: {e}", file=sys.stderr)
            return 1

    # Background mode: spawn a detached foreground child and wait until ready.
    idle = args.idle_timeout if args.idle_timeout is not None else 600.0
    safe_unlink(ready_file)
    child_cmd = [
        sys.executable,
        "-I",
        os.path.abspath(__file__),
        "start",
        sock_path,
        "--foreground",
        "--ready-file",
        ready_file,
        "--idle-timeout",
        str(idle),
    ]
    if args.log:
        child_cmd.extend(["--log", os.path.abspath(args.log)])

    err_fp = None
    stderr_dest = subprocess.DEVNULL
    if args.log:
        os.makedirs(os.path.dirname(os.path.abspath(args.log)), exist_ok=True)
        err_fp = open(args.log, "ab")
        stderr_dest = err_fp
    try:
        proc = subprocess.Popen(
            child_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_dest,
            start_new_session=True,
        )
    finally:
        if err_fp is not None:
            err_fp.close()

    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            detail = ""
            if args.log and os.path.isfile(args.log):
                try:
                    with open(args.log, encoding="utf-8", errors="replace") as f:
                        detail = "\n" + "".join(f.readlines()[-20:]).strip()
                except OSError:
                    pass
            print(f"mcp_daemon.py: daemon exited with code {proc.returncode}{detail}", file=sys.stderr)
            return 1
        if os.path.isfile(ready_file) and os.path.exists(sock_path):
            try:
                with open(ready_file, encoding="utf-8") as f:
                    meta = json.load(f)
                if meta.get("pid") == proc.pid:
                    pong = socket_request(sock_path, {"id": "ready-ping", "op": "ping"}, timeout=5.0)
                    if pong.get("id") == "ready-ping" and pong.get("ok"):
                        print(sock_path)
                        return 0
            except (OSError, ValueError, RuntimeError):
                pass
        time.sleep(0.01)

    try:
        proc.terminate()
    except OSError:
        pass
    print(f"mcp_daemon.py: timed out waiting for daemon at {sock_path}", file=sys.stderr)
    return 1


def cmd_stop(args: argparse.Namespace) -> int:
    sock_path = os.path.abspath(args.sock_path)
    ready_file = os.path.abspath(args.ready_file or f"{sock_path}.ready")

    pid: int | None = None
    if os.path.isfile(ready_file):
        try:
            with open(ready_file, encoding="utf-8") as f:
                raw_pid = json.load(f).get("pid")
                if isinstance(raw_pid, int):
                    pid = raw_pid
        except (OSError, ValueError):
            pass

    if os.path.exists(sock_path):
        try:
            socket_request(sock_path, {"id": "stop", "op": "shutdown"}, timeout=5.0)
        except (OSError, ValueError, RuntimeError):
            pass

    if pid is not None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pid = None
                break
            except PermissionError:
                break
            time.sleep(0.02)
        if pid is not None:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                except PermissionError:
                    break
                time.sleep(0.02)

    safe_unlink(sock_path)
    safe_unlink(ready_file)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Persistent MeleMcp Unix-socket daemon.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="Start the daemon.")
    p_start.add_argument("sock_path", help="Unix socket path.")
    p_start.add_argument("--foreground", action="store_true", help="Run in foreground instead of detaching.")
    p_start.add_argument("--ready-file", default=None, help="JSON readiness file path (default: <sock_path>.ready).")
    p_start.add_argument("--log", default=None, help="Stderr log file path.")
    p_start.add_argument("--idle-timeout", type=float, default=None, help="Idle shutdown timeout in seconds (0 disables).")

    p_stop = sub.add_parser("stop", help="Stop a running daemon.")
    p_stop.add_argument("sock_path", help="Unix socket path.")
    p_stop.add_argument("--ready-file", default=None, help="JSON readiness file path (default: <sock_path>.ready).")

    args = parser.parse_args()
    if args.cmd == "start":
        return cmd_start(args)
    return cmd_stop(args)


if __name__ == "__main__":
    sys.exit(main())
