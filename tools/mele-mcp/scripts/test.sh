#!/usr/bin/env bash
# Runs the toolkit's tests: tests/MeleMcp.Core.Tests (lectool is built first, for its tests), then the offline
# self-tests of scenario.py and of the e2e scripts (e2e_win.py, e2e_install.py, e2e_report.py, e2e.py).
#   scripts/test.sh [--allow-skips] [dotnet test args]    e.g. scripts/test.sh --filter WriteGuard
# Runs in WSL. Settings as for deploy.sh: the environment, then tools/mele-mcp/build.env.
#   MELE_DOTNET   the Windows dotnet.exe, as a WSL path (default: dotnet.exe on PATH; global.json pins the SDK)
#   MELE_LE_DIR   the Legendary Edition folder, as a Windows path (unset: the registry). Tests that read game files
#                 do not run without it, and none writes there.
# A test that did not run fails the script: without the game about a third of the tests are skipped, and dotnet test
# still exits 0. --allow-skips accepts such a run; the script says how many tests did not run and why either way.
# The output keeps the toolkit's own build warnings and each NuGet audit warning once, and leaves out the build
# warnings of external/LegendaryExplorer (test_report.py).
# No CI runs this: run it before a push. What is tested and why: tests/MeleMcp.Core.Tests/README.md.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
if [[ -f "$ROOT/build.env" ]]; then
    declare -A caller=()
    for v in $(compgen -e MELE_ || true); do caller[$v]="${!v}"; done
    set -a; . "$ROOT/build.env"; set +a
    for v in "${!caller[@]}"; do export "$v=${caller[$v]}"; done
fi

die() { echo "test.sh: $*" >&2; exit 1; }

# --allow-skips is this script's own switch; everything else goes to dotnet test.
report=()
args=()
for a in "$@"; do
    if [[ "$a" == --allow-skips ]]; then report=(--allow-skips); else args+=("$a"); fi
done

DOTNET="${MELE_DOTNET:-dotnet.exe}"
command -v "$DOTNET" >/dev/null || die "$DOTNET not found: set MELE_DOTNET to the Windows dotnet.exe (SDK: global.json)"

cd "$ROOT"
# Stage lectool on Windows NTFS (%TEMP%, or MELE_TEST_TMP / MELE_LECTOOL_OUT) when available so building and
# spawning lectool.exe avoid 9P overhead.
LECTOOL_TMP=""
if [[ -n "${MELE_LECTOOL_OUT:-}" ]]; then
    LECTOOL_DIR="$MELE_LECTOOL_OUT"
else
    WIN_TMP_ROOT="${MELE_TEST_TMP:-}"
    if [[ -z "$WIN_TMP_ROOT" ]]; then
        WIN_TMP_RAW="$(cmd.exe /d /c 'echo %TEMP%' 2>/dev/null | tr -d '\r\n' || true)"
        if [[ -n "$WIN_TMP_RAW" && "$WIN_TMP_RAW" != "%TEMP%" ]]; then
            WIN_TMP_ROOT="$(wslpath -u "$WIN_TMP_RAW" 2>/dev/null || true)"
        fi
    fi
    if [[ -n "$WIN_TMP_ROOT" && -d "$WIN_TMP_ROOT" && -w "$WIN_TMP_ROOT" ]]; then
        LECTOOL_TMP="$(mktemp -d "$WIN_TMP_ROOT/mele-test-lectool-XXXXXX")"
        LECTOOL_DIR="$LECTOOL_TMP"
    else
        LECTOOL_DIR="$ROOT/tests/MeleMcp.Core.Tests/bin/lectool"
    fi
fi
ART_ARGS=()
if [[ -n "${MELE_ARTIFACTS:-}" ]]; then
    ART_ARGS=(--artifacts-path "$MELE_ARTIFACTS")
fi
log="$(mktemp)"
trap 'rm -f "$log"; [[ -z "$LECTOOL_TMP" ]] || rm -rf "$LECTOOL_TMP"' EXIT
if ! "$DOTNET" build ../lectool/lectool.csproj -c Release -nologo -v q \
    ${ART_ARGS[@]+"${ART_ARGS[@]}"} -o "$(wslpath -w "$LECTOOL_DIR")" < /dev/null > "$log" 2>&1; then
    tr -d '\r' < "$log" | grep -E ' (error|erreur) ' | sort -u || tr -d '\r' < "$log" | tail -n 20
    die "lectool did not build"
fi

# Windows processes see only the variables WSLENV names.
export LECTOOL="$(wslpath -w "$LECTOOL_DIR/lectool.exe")"
WSLENV="${WSLENV:+$WSLENV:}LECTOOL"
[[ -n "${MELE_LE_DIR:-}" ]] && WSLENV="$WSLENV:MELE_LE_DIR"
export WSLENV

status=0
# -v q keeps MSBuild quiet; the console logger still names each failed or skipped test. The trx file holds every
# test's outcome and message for test_report.py. Results go under bin/ (ignored): a trx or --blame file holds machine
# paths. An earlier run's file goes first, so a run that stops before its tests is not read from it.
RESULTS="$ROOT/tests/MeleMcp.Core.Tests/bin/TestResults"
rm -f "$RESULTS/test.trx"
"$DOTNET" test tests/MeleMcp.Core.Tests -c Release -nologo -v q \
    ${ART_ARGS[@]+"${ART_ARGS[@]}"} --logger "console;verbosity=normal" \
    --logger "trx;LogFileName=test.trx" --results-directory "$(wslpath -w "$RESULTS")" \
    ${args[@]+"${args[@]}"} < /dev/null >> "$log" 2>&1 || status=1
python3 -I "$HERE/test_report.py" "$log" "$RESULTS/test.trx" ${report[@]+"${report[@]}"} || status=1
# Offline, no game and no Windows call: each one runs even when an earlier one failed.
for script in scenario.py e2e_win.py e2e_install.py e2e_report.py e2e.py; do
    python3 -I -u "$HERE/$script" --selftest || { echo "test.sh: $script --selftest failed" >&2; status=1; }
done
exit $status
