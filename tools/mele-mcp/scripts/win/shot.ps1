# Saves a picture of the game window to a PNG, for e2e_win.py window_shot(). Read only on the game side.
# The window is the visible top-level window of class $Class owned by a $Name process (never MainWindowHandle: the
# DebugLogger console can be it). PrintWindow with $Flags (2 = PW_RENDERFULLCONTENT: DWM's composed content, so a
# covered or unfocused game still shows) draws the whole window; the client area is cut out of it, the alpha byte is
# dropped (low-alpha pixels showed as white dots before), and the result is scaled down to $MaxWidth.
# e2e_win.py passes a temp path beside the target and moves the file into place itself.
# Prints one JSON object (ASCII): {"ok", "error", "message", "pid", "hwnd", "w", "h", "src_w", "src_h"}.
param(
    [string]$Name = "MassEffect1",
    [string]$Class = "LaunchUnrealUWindowsClient",
    [string]$Out = "",
    [int]$MaxWidth = 1280,
    [int]$Flags = 2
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
    if ($Out -eq "") { throw "no -Out path" }
    Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @"
using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Text;
public static class E2EShot {
    public delegate bool EnumProc(IntPtr h, IntPtr l);
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L, T, R, B; }
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X, Y; }
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc f, IntPtr l);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassNameW(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref POINT p);
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr h, IntPtr dc, uint f);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr c);
    [DllImport("user32.dll")] static extern IntPtr GetWindowDpiAwarenessContext(IntPtr h);

    // Physical pixels: without DPI awareness Windows reports a scaled-down size on a scaled display.
    public static void DpiAware() {
        try { SetThreadDpiAwarenessContext(new IntPtr(-4)); } catch (EntryPointNotFoundException) { SetProcessDPIAware(); }
    }

    // Measure the window in its own DPI mode: PrintWindow draws a DPI-unaware window at its unscaled size, so physical
    // measures would leave a black band. A DPI-aware window keeps physical pixels.
    static void MatchDpi(IntPtr h) {
        try {
            IntPtr ctx = GetWindowDpiAwarenessContext(h);
            if (ctx != IntPtr.Zero) SetThreadDpiAwarenessContext(ctx);
        } catch (EntryPointNotFoundException) { }
    }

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

    public static int W, H, SrcW, SrcH;

    // "" when saved, else an error code.
    public static string Save(IntPtr h, string path, int maxWidth, uint flags) {
        if (IsIconic(h)) return "minimized";
        MatchDpi(h);
        RECT cr; if (!GetClientRect(h, out cr)) return "no_client";
        int cw = cr.R - cr.L, ch = cr.B - cr.T;
        if (cw <= 0 || ch <= 0) return "no_client";
        int capW = cw, capH = ch, offX = 0, offY = 0;
        if ((flags & 1) == 0) {
            RECT wr; if (!GetWindowRect(h, out wr)) return "no_client";
            POINT o = new POINT(); ClientToScreen(h, ref o);
            capW = wr.R - wr.L; capH = wr.B - wr.T; offX = o.X - wr.L; offY = o.Y - wr.T;
            if (capW <= 0 || capH <= 0 || offX < 0 || offY < 0 || offX + cw > capW || offY + ch > capH) return "no_client";
        }
        SrcW = cw; SrcH = ch;
        int ow = (maxWidth > 0 && cw > maxWidth) ? maxWidth : cw;
        int oh = Math.Max(1, (int)Math.Round(ch * (double)ow / cw));
        using (var full = new Bitmap(capW, capH, PixelFormat.Format32bppRgb)) {
            bool printed;
            using (var g = Graphics.FromImage(full)) {
                IntPtr dc = g.GetHdc();
                try { printed = PrintWindow(h, dc, flags); } finally { g.ReleaseHdc(dc); }
            }
            if (!printed) return "print_failed";
            using (var small = new Bitmap(ow, oh, PixelFormat.Format24bppRgb))
            using (var g2 = Graphics.FromImage(small))
            using (var attr = new ImageAttributes()) {
                attr.SetWrapMode(WrapMode.TileFlipXY);
                g2.InterpolationMode = (ow == cw) ? InterpolationMode.NearestNeighbor : InterpolationMode.HighQualityBicubic;
                g2.PixelOffsetMode = PixelOffsetMode.Half;
                g2.DrawImage(full, new Rectangle(0, 0, ow, oh), offX, offY, cw, ch, GraphicsUnit.Pixel, attr);
                small.Save(path, ImageFormat.Png);
            }
        }
        W = ow; H = oh;
        return "";
    }
}
"@

    [E2EShot]::DpiAware()
    $procs = @(Get-Process -Name $Name -ErrorAction SilentlyContinue)
    if ($procs.Count -eq 0) {
        Out-Json @{ ok = $false; error = "no_game"; message = "no $Name process" }
        exit 0
    }
    $pids = [uint32[]]@($procs | ForEach-Object { [uint32]$_.Id })
    $owner = [uint32]0
    $h = [E2EShot]::Find($pids, $Class, [ref]$owner)
    if ($h -eq [IntPtr]::Zero) {
        Out-Json @{ ok = $false; error = "no_window"; message = "no visible $Class window owned by $Name" }
        exit 0
    }
    $err = [E2EShot]::Save($h, $Out, $MaxWidth, [uint32]$Flags)
    if ($err -ne "") {
        Out-Json @{ ok = $false; error = $err; message = "no picture: $err"; pid = [int]$owner; hwnd = $h.ToInt64() }
        exit 0
    }
    Out-Json @{
        ok = $true; pid = [int]$owner; hwnd = $h.ToInt64()
        w = [E2EShot]::W; h = [E2EShot]::H; src_w = [E2EShot]::SrcW; src_h = [E2EShot]::SrcH
    }
    exit 0
} catch {
    Out-Json @{ ok = $false; error = "exception"; message = $_.Exception.Message }
    exit 1
}
