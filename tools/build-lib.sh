# shellcheck shell=bash
# Shared build infrastructure for Mass Effect LE mod builds (sourced by mods/*/build.sh).
#
# Provides:
#   mele_tools_init [toolkit_dir]
#       Builds lectool & mele-mcp ONCE per toolkit tree_stamp into a shared Windows NTFS cache
#       ($MELE_TOOL_CACHE, default %LOCALAPPDATA%\mele-tool-cache else %TEMP%\mele-tool-cache)
#       using an NTFS --artifacts-path under flock + atomic directory rename.
#       Exports: MELE_TOOLS_DIR, MELE_TOOLS_STAMP, MELE_LECTOOL_DIR, MELE_LECTOOL_EXE,
#                MELE_LECTOOL_WIN, MELE_MCP_DIR, MELE_MCP_DLL.
#   mele_build_helper <name> <src_dir> <csproj> <exe_name> [lib_prop=LecDir]
#       Builds a mod's C# helper tool into the NTFS tool cache against MELE_LECTOOL_DIR and
#       prints the NTFS executable's WSL path on stdout (messages go to stderr).
#   lectool_start / lectool_stop / lectool / lectool_game / lectool_batch
#       Manages a build-scoped persistent `lectool.exe serve` daemon behind Unix socket
#       MELE_LECTOOL_SOCK (with EXE mismatch guard & automatic fallback when unset).
#   mcp_start / mcp_stop / mcp
#       Manages a build-scoped persistent `MeleMcp` daemon behind Unix socket MELE_MCP_SOCK
#       via tools/mele-mcp/scripts/mcp_daemon.py (with MELE_MCP_DAEMON_DLL guard).
#   mele_scratch_start [key] / mele_scratch_stop
#       Allocates & removes a unique Windows NTFS scratch folder (MELE_SCRATCH_WSL / _WIN).
#   mele_register_cleanup [extra_fn]
#       Installs an EXIT trap cleaning up lectool_stop, mcp_stop, and mele_scratch_stop.

MELE_BUILD_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MELE_BUILD_LIB_TOOLKIT="${MELE_BUILD_LIB_TOOLKIT:-$(cd "$MELE_BUILD_LIB_DIR/.." && pwd)}"

_mele_die() {
    if declare -F die > /dev/null; then die "$*"; else echo "build-lib.sh: $*" >&2; exit 1; fi
}

mele_win() { wslpath -w "$1"; }

mele_tree_stamp() {
    local tk="${1:-$MELE_BUILD_LIB_TOOLKIT}" h
    h="$(git -C "$tk" rev-parse --verify -q HEAD 2>/dev/null)" || { echo ""; return 0; }
    echo "$h $( { git -C "$tk" diff HEAD; git -C "$tk" submodule foreach --quiet 'git diff HEAD';
        git -C "$tk" ls-files -o --exclude-standard -z | (cd "$tk" && xargs -0 -r cat); } | md5sum | cut -c1-8)"
}

_mele_resolve_win_dirs() {
    [[ -z "${_MELE_WIN_DIRS_RESOLVED:-}" ]] || return 0
    local out local_win temp_win
    if command -v cmd.exe >/dev/null 2>&1; then
        out="$( (cd /mnt/c 2>/dev/null || true; cmd.exe /c 'echo %LOCALAPPDATA%&echo %TEMP%' < /dev/null 2>/dev/null) | tr -d '\r' || true)"
        local_win="$(printf '%s\n' "$out" | sed -n '1p')"
        temp_win="$(printf '%s\n' "$out" | sed -n '2p')"
        if [[ -n "$local_win" && "$local_win" != "%LOCALAPPDATA%" ]]; then
            _MELE_WIN_LOCALAPPDATA_WSL="$(wslpath -u "$local_win" 2>/dev/null || true)"
        fi
        if [[ -n "$temp_win" && "$temp_win" != "%TEMP%" ]]; then
            _MELE_WIN_TEMP_WSL="$(wslpath -u "$temp_win" 2>/dev/null || true)"
        fi
    fi
    export _MELE_WIN_LOCALAPPDATA_WSL="${_MELE_WIN_LOCALAPPDATA_WSL:-}"
    export _MELE_WIN_TEMP_WSL="${_MELE_WIN_TEMP_WSL:-}"
    export _MELE_WIN_DIRS_RESOLVED=1
}

mele_default_cache_dir() {
    if [[ -n "${MELE_TOOL_CACHE:-}" ]]; then
        echo "$MELE_TOOL_CACHE"
        return 0
    fi
    _mele_resolve_win_dirs
    if [[ -n "${_MELE_WIN_LOCALAPPDATA_WSL:-}" && -d "$_MELE_WIN_LOCALAPPDATA_WSL" && -w "$_MELE_WIN_LOCALAPPDATA_WSL" ]]; then
        echo "$_MELE_WIN_LOCALAPPDATA_WSL/mele-tool-cache"
        return 0
    fi
    if [[ -n "${_MELE_WIN_TEMP_WSL:-}" && -d "$_MELE_WIN_TEMP_WSL" && -w "$_MELE_WIN_TEMP_WSL" ]]; then
        echo "$_MELE_WIN_TEMP_WSL/mele-tool-cache"
        return 0
    fi
    echo "/tmp/mele-tool-cache"
}

_mele_build_one_tool() {
    # _mele_build_one_tool <name> <proj_dir> <csproj> <output_file> <stamp> <tools_dir> <art_dir>
    local name="$1" proj_dir="$2" csproj="$3" output_file="$4" stamp="$5" tools_dir="$6" art_dir="$7"
    local out="$tools_dir/$name"
    local dotnet="${DOTNET:-${MELE_DOTNET:-dotnet.exe}}"

    if [[ -n "$stamp" && -f "$out/$output_file" && -f "$out.stamp" && "$(cat "$out.stamp")" == "$stamp" ]]; then
        return 0
    fi

    echo "== building $name (NTFS cache: $out)" >&2
    local tmp="$tools_dir/$name.tmp.$$"
    rm -rf "$tmp"
    mkdir -p "$tmp" "$art_dir"
    local log="$tools_dir/$name.build.$$.log"
    if ! (cd "$proj_dir" && "$dotnet" build "$csproj" -c Release -nologo -v q \
        --artifacts-path "$(mele_win "$art_dir")" \
        -o "$(mele_win "$tmp")" < /dev/null > "$log" 2>&1); then
        tr -d '\r' < "$log" | grep -E ' error ' | sort -u >&2 || tr -d '\r' < "$log" | tail -n 30 >&2
        rm -rf "$tmp" "$log"
        _mele_die "$name did not build"
    fi
    rm -f "$log"
    [[ -f "$tmp/$output_file" ]] || { rm -rf "$tmp"; _mele_die "$name build produced no $output_file"; }
    chmod +x "$tmp/$output_file" 2>/dev/null || true
    [[ ! -f "$tmp/MeleMcp.exe" ]] || chmod +x "$tmp/MeleMcp.exe" 2>/dev/null || true

    rm -rf "$out" "$out.stamp"
    mv -T "$tmp" "$out"
    printf '%s\n' "$stamp" > "$out.stamp.tmp.$$"
    mv -f "$out.stamp.tmp.$$" "$out.stamp"
}

mele_tools_init() {
    local tk="${1:-${TOOLKIT:-$MELE_BUILD_LIB_TOOLKIT}}"
    local dotnet="${DOTNET:-${MELE_DOTNET:-dotnet.exe}}"
    command -v "$dotnet" >/dev/null 2>&1 || _mele_die "$dotnet not found: set MELE_DOTNET to the Windows dotnet.exe (.NET SDK 10)"
    [[ -f "$tk/tools/lectool/lectool.csproj" ]] || _mele_die "no toolkit at $tk: set MELE_TOOLKIT to a mele-maxgoods-toolkit checkout"
    [[ -f "$tk/tools/mele-mcp/external/LegendaryExplorer/LegendaryExplorer/LegendaryExplorerCore/LegendaryExplorerCore.csproj" ]] \
        || _mele_die "the toolkit's LEC submodule is missing: git -C '$tk' submodule update --init"

    MELE_BUILD_LIB_TOOLKIT="$tk"
    local stamp cache stamp_key tools_dir art_dir
    stamp="$(mele_tree_stamp "$tk")"
    [[ -n "${MELE_TOOL_CACHE:-}" ]] || _mele_resolve_win_dirs
    cache="$(mele_default_cache_dir)"
    if [[ -n "$stamp" ]]; then
        stamp_key="${stamp// /-}"
        tools_dir="$cache/$stamp_key"
        art_dir="$cache/artifacts/$stamp_key"
    else
        stamp_key="nogit-$$"
        tools_dir="$cache/$stamp_key"
        art_dir="$cache/artifacts/$stamp_key"
    fi

    mkdir -p "$cache" "$tools_dir"
    (
        exec 8> "$cache/.build-$stamp_key.lock"
        flock 8
        _mele_build_one_tool lectool "$tk/tools/lectool" lectool.csproj lectool.exe "$stamp" "$tools_dir" "$art_dir"
        _mele_build_one_tool mele-mcp "$tk/tools/mele-mcp" src/MeleMcp/MeleMcp.csproj MeleMcp.dll "$stamp" "$tools_dir" "$art_dir"
    )

    export MELE_TOOLS_DIR="$tools_dir"
    export MELE_TOOLS_STAMP="$stamp"
    export MELE_LECTOOL_DIR="$tools_dir/lectool"
    export MELE_LECTOOL_EXE="$tools_dir/lectool/lectool.exe"
    export MELE_LECTOOL_WIN
    MELE_LECTOOL_WIN="$(mele_win "$MELE_LECTOOL_EXE")"
    export MELE_MCP_DIR="$tools_dir/mele-mcp"
    export MELE_MCP_DLL
    MELE_MCP_DLL="$(mele_win "$tools_dir/mele-mcp/MeleMcp.dll")"
}

mele_build_helper() {
    # mele_build_helper <name> <src_dir> <csproj> <exe_name> [lib_prop=LecDir]
    local name="$1" src_dir="$2" csproj="$3" exe_name="$4" lib_prop="${5:-LecDir}"
    local dotnet="${DOTNET:-${MELE_DOTNET:-dotnet.exe}}"
    [[ -n "${MELE_LECTOOL_DIR:-}" && -d "$MELE_LECTOOL_DIR" ]] || _mele_die "mele_build_helper: call mele_tools_init first"

    local hash cache_root cache out art
    hash="$( {
        (cd "$src_dir" && find . -maxdepth 3 -type f ! -path './bin/*' ! -path './obj/*' ! -path './.git/*' -print0 \
            | LC_ALL=C sort -z | xargs -0 -r md5sum)
        printf '%s\n' "${MELE_TOOLS_STAMP:-}" "$lib_prop"
    } | md5sum | cut -c1-16)"
    [[ -n "${MELE_TOOL_CACHE:-}" ]] || _mele_resolve_win_dirs
    cache_root="$(mele_default_cache_dir)"
    cache="$cache_root/helpers"
    out="$cache/$name-$hash"
    art="$cache_root/artifacts/helpers/$name-$hash"
    mkdir -p "$cache"

    (
        exec 8> "$cache/.build-$name-$hash.lock"
        flock 8
        if [[ -f "$out/$exe_name" && -f "$out.stamp" && "$(cat "$out.stamp")" == "$hash" ]]; then
            exit 0
        fi
        echo "== building helper $name (NTFS cache: $out)" >&2
        local tmp="$out.tmp.$$"
        rm -rf "$tmp"
        mkdir -p "$tmp" "$art"
        # Copy LEC/MeleMcp.Core runtime deps directly NTFS -> NTFS (excluding lectool's own binaries).
        cp -r "$MELE_LECTOOL_DIR/." "$tmp/"
        rm -f "$tmp"/lectool.*
        local log="$cache/$name-$hash.build.$$.log"
        if ! (cd "$src_dir" && "$dotnet" build "$csproj" -c Release -nologo -v q \
            --artifacts-path "$(mele_win "$art")" \
            -o "$(mele_win "$tmp")" \
            "-p:${lib_prop}=$(mele_win "$MELE_LECTOOL_DIR")" < /dev/null > "$log" 2>&1); then
            tr -d '\r' < "$log" | grep -E ' error ' | sort -u >&2 || tr -d '\r' < "$log" | tail -n 30 >&2
            rm -rf "$tmp" "$log"
            _mele_die "helper $name did not build"
        fi
        rm -f "$log"
        [[ -f "$tmp/$exe_name" ]] || { rm -rf "$tmp"; _mele_die "helper $name produced no $exe_name"; }
        chmod +x "$tmp/$exe_name" 2>/dev/null || true
        rm -rf "$out" "$out.stamp"
        mv -T "$tmp" "$out"
        printf '%s\n' "$hash" > "$out.stamp.tmp.$$"
        mv -f "$out.stamp.tmp.$$" "$out.stamp"
    )
    echo "$out/$exe_name"
}

# ---- persistent lectool daemon -------------------------------------------------------------------------------------
lectool_start() {
    [[ -z "${MELE_LECTOOL_SOCK:-}" || ! -S "${MELE_LECTOOL_SOCK:-}" ]] || return 0
    [[ -n "${MELE_LECTOOL_EXE:-}" && -f "$MELE_LECTOOL_EXE" ]] || _mele_die "lectool_start: MELE_LECTOOL_EXE not set (call mele_tools_init first)"
    local sock="${1:-/tmp/mele-lectool-$$.sock}"
    local log="${sock%.sock}.log"
    MELE_LE_DIR="${LE_DIR:-${MELE_LE_DIR:-}}" \
    MELE_BACKUP_DIR="${MELE_BACKUP_DIR:-}" \
    python3 -I "$MELE_BUILD_LIB_TOOLKIT/tools/lectool/scripts/lectool_daemon.py" \
        start "$sock" --exe "$MELE_LECTOOL_EXE" --ready-file "$sock.ready" --log "$log" > /dev/null \
        || _mele_die "lectool_start failed (see $log)"
    export MELE_LECTOOL_SOCK="$sock"
    export MELE_LECTOOL_DAEMON_EXE
    MELE_LECTOOL_DAEMON_EXE="$(realpath "$MELE_LECTOOL_EXE")"
    _MELE_LECTOOL_LOG="$log"
}

lectool_stop() {
    if [[ -n "${MELE_LECTOOL_SOCK:-}" ]]; then
        python3 -I "$MELE_BUILD_LIB_TOOLKIT/tools/lectool/scripts/lectool_daemon.py" \
            stop "$MELE_LECTOOL_SOCK" --ready-file "$MELE_LECTOOL_SOCK.ready" > /dev/null 2>&1 || true
        rm -f "${_MELE_LECTOOL_LOG:-}" 2>/dev/null || true
        unset MELE_LECTOOL_SOCK MELE_LECTOOL_DAEMON_EXE _MELE_LECTOOL_LOG
    fi
}

lectool_game() {
    local g="$1"; shift
    MELE_LE_DIR="${LE_DIR:-${MELE_LE_DIR:-}}" \
    LECGAME="$g" \
    python3 -I "$MELE_BUILD_LIB_TOOLKIT/tools/lectool/scripts/lectool_call.py" --game "$g" -- "$@"
}

lectool() {
    lectool_game "${LECGAME:-LE1}" "$@"
}

lectool_batch() {
    MELE_LE_DIR="${LE_DIR:-${MELE_LE_DIR:-}}" \
    LECGAME="${LECGAME:-LE1}" \
    python3 -I "$MELE_BUILD_LIB_TOOLKIT/tools/lectool/scripts/lectool_call.py" --batch "$@"
}

# ---- persistent mele-mcp daemon ------------------------------------------------------------------------------------
mcp_start() {
    [[ -z "${MELE_MCP_SOCK:-}" || ! -S "${MELE_MCP_SOCK:-}" ]] || return 0
    local dll="${MELE_DLL:-${MELE_MCP_DLL:-}}"
    [[ -n "$dll" ]] || _mele_die "mcp_start: MELE_MCP_DLL/MELE_DLL not set (call mele_tools_init first)"
    local sock="${1:-/tmp/mele-mcp-$$.sock}"
    local log="${sock%.sock}.log"
    MELE_DOTNET="${DOTNET:-${MELE_DOTNET:-dotnet.exe}}" \
    MELE_DLL="$dll" \
    MELE_LE_DIR="${LE_DIR:-${MELE_LE_DIR:-}}" \
    MELE_BACKUP_DIR="${MELE_BACKUP_DIR:-}" \
    MELE_OWN_DLC="${MELE_OWN_DLC:-}" \
    MELE_LEVELS_JSON="${MELE_LEVELS_JSON:-}" \
    python3 -I "$MELE_BUILD_LIB_TOOLKIT/tools/mele-mcp/scripts/mcp_daemon.py" \
        start "$sock" --ready-file "$sock.ready" --log "$log" > /dev/null \
        || _mele_die "mcp_start failed (see $log)"
    export MELE_MCP_SOCK="$sock"
    export MELE_MCP_DAEMON_DLL="$dll"
    _MELE_MCP_LOG="$log"
}

mcp_stop() {
    if [[ -n "${MELE_MCP_SOCK:-}" ]]; then
        python3 -I "$MELE_BUILD_LIB_TOOLKIT/tools/mele-mcp/scripts/mcp_daemon.py" \
            stop "$MELE_MCP_SOCK" > /dev/null 2>&1 || true
        rm -f "${_MELE_MCP_LOG:-}" 2>/dev/null || true
        unset MELE_MCP_SOCK MELE_MCP_DAEMON_DLL _MELE_MCP_LOG
    fi
}

mcp_call() {
    # mcp_call <tool> [json_args] [out_file]
    local tool="$1" args="${2:-}" out_file="${3:-}"
    [[ -n "$args" ]] || args='{}'
    local cmd_env=(
        "MELE_DOTNET=${DOTNET:-${MELE_DOTNET:-dotnet.exe}}"
        "MELE_DLL=${MELE_DLL:-${MELE_MCP_DLL:-}}"
        "MELE_LE_DIR=${LE_DIR:-${MELE_LE_DIR:-}}"
    )
    [[ -z "${MELE_BACKUP_DIR:-}" ]] || cmd_env+=("MELE_BACKUP_DIR=$MELE_BACKUP_DIR")
    [[ -z "${MELE_OWN_DLC:-}" ]] || cmd_env+=("MELE_OWN_DLC=$MELE_OWN_DLC")
    [[ -z "${MELE_LEVELS_JSON:-}" ]] || cmd_env+=("MELE_LEVELS_JSON=$MELE_LEVELS_JSON")
    if [[ -n "$out_file" ]]; then
        env "${cmd_env[@]}" python3 -I "$MELE_BUILD_LIB_TOOLKIT/tools/mele-mcp/scripts/mcp_call.py" "$tool" "$args" < /dev/null > "$out_file"
    else
        env "${cmd_env[@]}" python3 -I "$MELE_BUILD_LIB_TOOLKIT/tools/mele-mcp/scripts/mcp_call.py" "$tool" "$args" < /dev/null
    fi
}

mcp() {
    mcp_call "$@"
}

# ---- NTFS scratch directory ----------------------------------------------------------------------------------------
mele_scratch_start() {
    local key="${1:-build}"
    local root="${MELE_SCRATCH_ROOT:-}"
    if [[ -z "$root" ]]; then
        _mele_resolve_win_dirs
        if [[ -n "${_MELE_WIN_TEMP_WSL:-}" && -d "$_MELE_WIN_TEMP_WSL" && -w "$_MELE_WIN_TEMP_WSL" ]]; then
            root="$_MELE_WIN_TEMP_WSL/mele-build-tmp"
        else
            root="$(mele_default_cache_dir)/tmp"
        fi
    fi
    mkdir -p "$root"
    local dir
    dir="$(mktemp -d "$root/${key}-$$-XXXXXX")"
    export _MELE_SCRATCH_ROOT="$root"
    export MELE_SCRATCH_WSL="$dir"
    export MELE_SCRATCH_WIN
    MELE_SCRATCH_WIN="$(mele_win "$dir")"
}

mele_scratch_stop() {
    if [[ -n "${MELE_SCRATCH_WSL:-}" && -n "${_MELE_SCRATCH_ROOT:-}" ]]; then
        case "$MELE_SCRATCH_WSL" in
            "$_MELE_SCRATCH_ROOT"/*) rm -rf "$MELE_SCRATCH_WSL" ;;
        esac
        unset MELE_SCRATCH_WSL MELE_SCRATCH_WIN _MELE_SCRATCH_ROOT
    fi
}

# ---- RAII cleanup trap ---------------------------------------------------------------------------------------------
_MELE_CLEANUP_EXTRA=""
_mele_cleanup_all() {
    local rc=$?
    lectool_stop || true
    mcp_stop || true
    mele_scratch_stop || true
    if [[ -n "${_MELE_CLEANUP_EXTRA:-}" ]]; then
        eval "$_MELE_CLEANUP_EXTRA" || true
    fi
    return "$rc"
}

mele_register_cleanup() {
    local extra="${1:-}"
    if [[ -n "$extra" ]]; then
        _MELE_CLEANUP_EXTRA="${_MELE_CLEANUP_EXTRA:+${_MELE_CLEANUP_EXTRA}; }${extra}"
    fi
    trap '_mele_cleanup_all' EXIT
}
