# Posts one key press (WM_KEYDOWN, a hold, WM_KEYUP) to the game window, for e2e_win.py post_key(). No focus change,
# no mouse. The window is the visible top-level window of class $Class owned by a $Name process: never
# MainWindowHandle, which is the DebugLogger console when that console is open. The key-up is posted in a finally, so a
# failed hold never leaves the key down. -UpOnly 1 posts only the key-up (release after an interrupted press).
# Prints one JSON object (ASCII): {"ok", "error", "pid", "hwnd", "at_local", "at_utc", "down_ok", "up_ok"}.
# at_local is the local wall time (HH:mm:ss.fff, the DebugLogger clock) read right before the key-down was posted.
param(
    [string]$Name = "MassEffect1",
    [string]$Class = "LaunchUnrealUWindowsClient",
    [int]$Vk = 0,
    [long]$LDown = 0,
    [long]$LUp = 0,
    [int]$HoldMs = 60,
    [int]$UpOnly = 0
)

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
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
public static class E2EKey {
    public delegate bool EnumProc(IntPtr h, IntPtr l);
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L, T, R, B; }
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc f, IntPtr l);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassNameW(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr h, out RECT r);
    [DllImport("user32.dll", SetLastError = true)] static extern bool PostMessageW(IntPtr h, uint m, IntPtr w, IntPtr l);

    // The largest visible top-level window of class cls owned by one of pids.
    public static IntPtr Find(uint[] pids, string cls, out uint owner) {
        IntPtr best = IntPtr.Zero; uint bestPid = 0; long bestArea = -1;
        EnumWindows((h, l) => {
            uint p; GetWindowThreadProcessId(h, out p);
            if (Array.IndexOf(pids, p) < 0 || !IsWindowVisible(h)) return true;
            var s = new StringBuilder(256); GetClassNameW(h, s, 256);
            if (s.ToString() != cls) return true;
            RECT r; GetClientRect(h, out r);
            long area = (long)(r.R - r.L) * (r.B - r.T);
            if (area > bestArea) { bestArea = area; best = h; bestPid = p; }
            return true;
        }, IntPtr.Zero);
        owner = bestPid;
        return best;
    }

    public static bool DownOk, UpOk;
    public static int Win32Error;
    public static DateTime At;

    public static void Press(IntPtr h, int vk, long down, long up, int holdMs, bool upOnly) {
        DownOk = upOnly; UpOk = false; Win32Error = 0; At = DateTime.Now;
        try {
            if (!upOnly) {
                At = DateTime.Now;
                DownOk = PostMessageW(h, 0x100, new IntPtr(vk), new IntPtr(down));
                if (!DownOk) Win32Error = Marshal.GetLastWin32Error();
                if (holdMs > 0) Thread.Sleep(holdMs);
            }
        } finally {
            UpOk = PostMessageW(h, 0x101, new IntPtr(vk), new IntPtr(up));
            if (!UpOk && Win32Error == 0) Win32Error = Marshal.GetLastWin32Error();
        }
    }
}
"@

    $procs = @(Get-Process -Name $Name -ErrorAction SilentlyContinue)
    if ($procs.Count -eq 0) {
        Out-Json @{ ok = $false; error = "no_game"; message = "no $Name process" }
        exit 0
    }
    $pids = [uint32[]]@($procs | ForEach-Object { [uint32]$_.Id })
    $owner = [uint32]0
    $h = [E2EKey]::Find($pids, $Class, [ref]$owner)
    if ($h -eq [IntPtr]::Zero) {
        Out-Json @{ ok = $false; error = "no_window"; message = "no visible $Class window owned by $Name" }
        exit 0
    }
    [E2EKey]::Press($h, $Vk, $LDown, $LUp, $HoldMs, ($UpOnly -ne 0))
    $inv = [System.Globalization.CultureInfo]::InvariantCulture
    $at = [E2EKey]::At
    $ok = [E2EKey]::DownOk -and [E2EKey]::UpOk
    Out-Json @{
        ok = $ok
        error = $(if ($ok) { $null } else { "post_failed" })
        message = $(if ($ok) { $null } else { "PostMessage failed, Win32 error " + [E2EKey]::Win32Error })
        pid = [int]$owner
        hwnd = $h.ToInt64()
        at_local = $at.ToString("HH':'mm':'ss'.'fff", $inv)
        at_utc = $at.ToUniversalTime().ToString("yyyy-MM-dd'T'HH':'mm':'ss'.'fff'Z'", $inv)
        down_ok = [E2EKey]::DownOk
        up_ok = [E2EKey]::UpOk
    }
    exit 0
} catch {
    Out-Json @{ ok = $false; error = "exception"; message = $_.Exception.Message }
    exit 1
}
