# Start times of processes by id, for e2e_win.py game_processes(). Read only.
# Prints one JSON object (ASCII): {"ok": true, "procs": [{"pid", "found", "image", "start_utc"}]}.
# start_utc is the process start in UTC, ISO 8601 with milliseconds and Z; null when Windows refuses to tell.
param([string]$Ids = "")

$ErrorActionPreference = "Stop"

function Out-Json($o) {
    $json = $o | ConvertTo-Json -Compress -Depth 6
    $sb = New-Object System.Text.StringBuilder
    foreach ($c in $json.ToCharArray()) {
        if ([int]$c -gt 126) { [void]$sb.AppendFormat("\u{0:x4}", [int]$c) } else { [void]$sb.Append($c) }
    }
    [Console]::Out.WriteLine($sb.ToString())
}

try {
    $inv = [System.Globalization.CultureInfo]::InvariantCulture
    $list = New-Object System.Collections.ArrayList
    foreach ($s in ($Ids -split ",")) {
        $t = $s.Trim()
        if ($t -eq "") { continue }
        $id = [int]$t
        $p = Get-Process -Id $id -ErrorAction SilentlyContinue
        if ($null -eq $p) {
            [void]$list.Add(@{ pid = $id; found = $false; image = $null; start_utc = $null })
            continue
        }
        $st = $null
        try { $st = $p.StartTime.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'", $inv) } catch { $st = $null }
        [void]$list.Add(@{ pid = $id; found = $true; image = ($p.ProcessName + ".exe"); start_utc = $st })
        $p.Dispose()
    }
    Out-Json @{ ok = $true; procs = $list.ToArray() }
    exit 0
} catch {
    Out-Json @{ ok = $false; error = "exception"; message = $_.Exception.Message }
    exit 1
}
