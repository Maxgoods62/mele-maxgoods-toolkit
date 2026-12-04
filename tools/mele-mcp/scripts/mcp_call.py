"""Calls one mele-mcp tool from the shell: mcp_call.py <tool> ['<json arguments>'].

  mcp_call.py le_status '{}'
  mcp_call.py pkg_info '{"game": "LE1", "package": "BIOA_CRD00.pcc"}'
  mcp_call.py live_status '{"game": "LE3"}'

Every tool that takes game requires it (LE1, LE2 or LE3), and this script adds none. le_status takes no arguments.

When MELE_MCP_SOCK points to a live mcp_daemon.py Unix socket (and MELE_DLL is unset or matches the daemon's DLL),
the call is routed to the warm persistent server without spawning .NET. Otherwise starts a fresh server process
(preferring MeleMcp.exe beside MeleMcp.dll when present), so it works while the Claude Code session's own server
is stopped or stale.

Settings come from the environment, then from tools/mele-mcp/build.env (not in git, see build.env.example):
MELE_DOTNET (default: dotnet.exe on PATH), MELE_DLL (default: <MELE_OUT>\\MeleMcp.dll, where deploy.sh publishes).
Every other MELE_* setting that is set goes on to the server: MELE_LE_DIR (unset, the server finds the game in the
registry), MELE_OWN_DLC, MELE_LEVELS_JSON, MELE_BACKUP_DIR.
"""
import json
import os
import re
import shlex
import socket
import subprocess
import sys

BUILD_ENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "build.env")
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_SKIP_FORWARD = frozenset(("MELE_DOTNET", "MELE_DLL", "MELE_OUT", "MELE_MCP_SOCK", "MELE_MCP_DAEMON_DLL"))


def _norm_win_path(path):
    p = path.strip().replace("/", "\\")
    while "\\\\" in p[2:]:
        p = p[:2] + p[2:].replace("\\\\", "\\")
    return p.lower()


def _win_to_wsl(path):
    m = _WIN_DRIVE_RE.match(path.strip())
    if not m:
        return None
    return f"/mnt/{m.group(1).lower()}/{m.group(2).replace(chr(92), '/')}"


def _parse_build_env_bash():
    try:
        out = subprocess.run(["bash", "-c", 'set -a; . "$1" > /dev/null || exit; exec env -0', "bash", BUILD_ENV],
                             stdout=subprocess.PIPE, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit(f"cannot read {os.path.normpath(BUILD_ENV)} with bash")
    found = {}
    for item in out.decode("utf-8", "replace").split("\0"):
        key, sep, value = item.partition("=")
        if sep and key.startswith("MELE_"):
            found[key] = value
    return found


def settings():
    """The MELE_* variables of build.env, overridden by the environment. Pure-Python fast path for standard
    KEY=VALUE files, falling back to bash if shell expansions are used."""
    found = {}
    if os.path.isfile(BUILD_ENV):
        try:
            with open(BUILD_ENV, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            lines = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, sep, rest = line.partition("=")
            key = key.strip()
            if not sep or not key.isidentifier() or "$(" in rest or "`" in rest or "${" in rest:
                found = _parse_build_env_bash()
                break
            try:
                tokens = shlex.split(rest, comments=True, posix=True)
            except ValueError:
                found = _parse_build_env_bash()
                break
            if len(tokens) > 1:
                found = _parse_build_env_bash()
                break
            if key.startswith("MELE_"):
                found[key] = tokens[0] if tokens else ""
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


def _daemon_dll_for(sock_path):
    env_dll = os.environ.get("MELE_MCP_DAEMON_DLL")
    if env_dll:
        return env_dll
    ready_file = sock_path + ".ready"
    if os.path.isfile(ready_file):
        try:
            with open(ready_file, encoding="utf-8") as f:
                dll = json.load(f).get("dll")
                if isinstance(dll, str) and dll:
                    return dll
        except (OSError, ValueError):
            pass
    return None


def _try_daemon(tool, arguments):
    sock_path = os.environ.get("MELE_MCP_SOCK")
    if not sock_path or not os.path.exists(sock_path):
        return None
    req_dll = os.environ.get("MELE_DLL")
    if req_dll:
        daemon_dll = _daemon_dll_for(sock_path)
        if not daemon_dll or _norm_win_path(req_dll) != _norm_win_path(daemon_dll):
            return None

    req_id = f"call-{os.getpid()}"
    payload = (json.dumps({"id": req_id, "tool": tool, "arguments": arguments}, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(600.0)
            s.connect(sock_path)
            s.sendall(payload)
            chunks = []
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                nl = chunk.find(b"\n")
                if nl >= 0:
                    chunks.append(chunk[:nl])
                    break
                chunks.append(chunk)
    except OSError:
        return None

    raw = b"".join(chunks)
    if not raw:
        raise SystemExit("mcp_daemon closed connection without replying")
    resp = json.loads(raw.decode("utf-8"))
    if resp.get("id") != req_id:
        raise SystemExit(f"mcp_daemon replied with mismatched id {resp.get('id')!r} (expected {req_id!r})")
    return resp


def _emit_result(result):
    if "error" in result:
        raise SystemExit(f"JSON-RPC error: {result['error']}")
    body = result["result"]
    for block in body.get("content", []):
        text = block.get("text", "")
        try:
            print(json.dumps(json.loads(text), indent=2))
        except ValueError:
            print(text)
    sys.exit(1 if body.get("isError") else 0)


tool = sys.argv[1]
arguments = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}

daemon_resp = _try_daemon(tool, arguments)
if daemon_resp is not None:
    _emit_result(daemon_resp)

S = settings()
DOTNET = S.get("MELE_DOTNET") or "dotnet.exe"
DLL = S.get("MELE_DLL") or (S.get("MELE_OUT") or default_out()).rstrip("\\") + r"\MeleMcp.dll"

env = dict(os.environ)
# WSL hands only the variables WSLENV names to a Windows process: every MELE_* setting but the ones for this script.
passed = sorted(k for k, v in S.items() if v and k not in _SKIP_FORWARD)
env.update((k, S[k]) for k in passed)
existing = [x for x in env.get("WSLENV", "").split(":") if x]
for k in passed:
    if k not in existing and not any(x.startswith(k + "/") for x in existing):
        existing.append(k)
env["WSLENV"] = ":".join(existing)

cmd = [DOTNET, DLL]
if DLL.lower().endswith(".dll"):
    exe_wsl = _win_to_wsl(DLL[:-4] + ".exe")
    if exe_wsl and os.path.isfile(exe_wsl) and os.access(exe_wsl, os.X_OK):
        cmd = [exe_wsl]

try:
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env)
except FileNotFoundError:
    raise SystemExit(f"{cmd[0]} not found: set MELE_DOTNET to the Windows dotnet.exe (or put it in build.env)")


def send(msg):
    proc.stdin.write((json.dumps(msg) + "\n").encode())
    proc.stdin.flush()


def recv(want_id):
    while True:
        line = proc.stdout.readline()
        if not line:
            raise SystemExit("server closed stdout")
        try:
            msg = json.loads(line)
        except ValueError:    # dotnet.exe's own text, e.g. for a missing DLL
            raise SystemExit(f"no mele-mcp server at {DLL}: run deploy.sh, or set MELE_DLL or MELE_OUT")
        if msg.get("id") == want_id:
            return msg


send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "mcp_call", "version": "0"}}})
recv(1)
send({"jsonrpc": "2.0", "method": "notifications/initialized"})
send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
result = recv(2)
proc.stdin.close()
proc.wait(timeout=30)

_emit_result(result)
