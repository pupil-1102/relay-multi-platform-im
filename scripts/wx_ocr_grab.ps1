# Capture the WeCom desktop window and OCR it in a single process.
#
# Why one process: a poll cycle needs capture+OCR per conversation, and each
# powershell.exe launch costs ~700ms. Doing both here halves that.
#
# Why Windows.Media.Ocr: it ships with Windows 10/11 and supports zh-Hans-CN,
# so the bridge needs no OCR dependency, no model download and no admin rights.
#
# Output is JSON on stdout so the Python driver never parses human text.
#
# Usage:
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File wx_ocr_grab.ps1
#   ... -ClickX 300 -ClickY 172      # click inside the window first
#   ... -SaveTo D:\tmp\shot.png      # also keep the bitmap for debugging

param(
    [int]$ClickX = -1,
    [int]$ClickY = -1,
    [int]$WaitMs = 900,
    [string]$SaveTo = '',
    [switch]$NoOcr
)

$ErrorActionPreference = 'Stop'

Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Runtime.WindowsRuntime

Add-Type @"
using System; using System.Text; using System.Runtime.InteropServices;
public class WxGrab {
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr hdc, uint flags);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, int dx, int dy, uint d, IntPtr e);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern int GetWindowThreadProcessId(IntPtr h, out int p);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L,T,R,B; }

  public static System.Collections.ArrayList Found = new System.Collections.ArrayList();
  public static int TargetPid;
  public static bool Cb(IntPtr h, IntPtr l) {
    int pid; GetWindowThreadProcessId(h, out pid);
    if (pid != TargetPid) return true;
    var cls = new StringBuilder(256); GetClassName(h, cls, 256);
    RECT r; GetWindowRect(h, out r);
    Found.Add(new object[] { h, cls.ToString(), r.R - r.L, r.B - r.T, IsWindowVisible(h) });
    return true;
  }
}
"@

$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($op, $type) {
    $asTask = $asTaskGeneric.MakeGenericMethod($type)
    $netTask = $asTask.Invoke($null, @($op))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

function Fail($code, $message) {
    $obj = [ordered]@{ ok = $false; error = $code; message = $message }
    $obj | ConvertTo-Json -Compress
    exit 1
}

$proc = Get-Process WXWork -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $proc) { Fail 'no_window' 'WXWork is not running' }

# MainWindowHandle is unreliable here: while the client sits in the tray it
# points at Tencent.WXWork.WedocHostWindow (1x1) rather than the real client.
# Enumerate this process's own top-level windows and select by class name.
[WxGrab]::Found.Clear()
[WxGrab]::TargetPid = $proc.Id
$null = [WxGrab]::EnumWindows([WxGrab+EnumProc]{ param($a, $b) [WxGrab]::Cb($a, $b) }, [IntPtr]::Zero)

$candidates = @()
foreach ($entry in [WxGrab]::Found) {
    $candidates += [pscustomobject]@{
        Handle  = [IntPtr]$entry[0]
        Class   = [string]$entry[1]
        Width   = [int]$entry[2]
        Height  = [int]$entry[3]
        Visible = [bool]$entry[4]
    }
}
$main = $candidates | Where-Object { $_.Class -eq 'WeWorkWindow' } | Select-Object -First 1
if (-not $main) {
    # Fallback: biggest real window, so a renamed class does not brick the driver.
    $main = $candidates | Where-Object { $_.Width -gt 300 -and $_.Height -gt 300 } |
        Sort-Object { $_.Width * $_.Height } -Descending | Select-Object -First 1
}
if (-not $main) { Fail 'no_window' 'no usable WXWork window (client hidden and not restorable)' }
$h = $main.Handle

# The client keeps living in the tray; SW_SHOW then SW_RESTORE brings the real
# window back without changing any application state.
if (-not [WxGrab]::IsWindowVisible($h)) {
    [WxGrab]::ShowWindow($h, 5) | Out-Null
    Start-Sleep -Milliseconds 350
}
[WxGrab]::ShowWindow($h, 9) | Out-Null
[WxGrab]::SetForegroundWindow($h) | Out-Null
Start-Sleep -Milliseconds 420

$rect = New-Object WxGrab+RECT
[WxGrab]::GetWindowRect($h, [ref]$rect) | Out-Null
$w = $rect.R - $rect.L
$ht = $rect.B - $rect.T
if ($w -le 0 -or $ht -le 0) { Fail 'bad_rect' "bad window size ${w}x${ht}" }

if ($ClickX -ge 0 -and $ClickY -ge 0) {
    [WxGrab]::SetCursorPos(($rect.L + $ClickX), ($rect.T + $ClickY)) | Out-Null
    Start-Sleep -Milliseconds 110
    [WxGrab]::mouse_event(0x0002, 0, 0, 0, [IntPtr]::Zero)
    Start-Sleep -Milliseconds 60
    [WxGrab]::mouse_event(0x0004, 0, 0, 0, [IntPtr]::Zero)
    Start-Sleep -Milliseconds $WaitMs
}

$bmp = New-Object System.Drawing.Bitmap($w, $ht)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$hdc = $g.GetHdc()
$printed = [WxGrab]::PrintWindow($h, $hdc, 2)
$g.ReleaseHdc($hdc)
$g.Dispose()

if ($SaveTo) { $bmp.Save($SaveTo, [System.Drawing.Imaging.ImageFormat]::Png) }

$lines = @()
if (-not $NoOcr) {
    $tmp = if ($SaveTo) { $SaveTo } else { Join-Path $env:TEMP ("wxgrab-{0}.png" -f [guid]::NewGuid().ToString('N')) }
    if (-not $SaveTo) { $bmp.Save($tmp, [System.Drawing.Imaging.ImageFormat]::Png) }
    $bmp.Dispose()

    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($tmp)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $lang = New-Object Windows.Globalization.Language 'zh-Hans-CN'
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    if ($null -eq $engine) { Fail 'no_ocr_engine' 'zh-Hans-CN OCR language pack missing' }
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    foreach ($line in @($result.Lines)) {
        $words = @($line.Words)
        if ($words.Length -eq 0) { continue }
        $f = $words[0].BoundingRect
        $l = $words[$words.Length - 1].BoundingRect
        $lines += [ordered]@{
            x1 = [int]$f.X
            y1 = [int]$f.Y
            x2 = [int]($l.X + $l.Width)
            y2 = [int]($f.Y + $f.Height)
            text = $line.Text
        }
    }
    if (-not $SaveTo) { Remove-Item $tmp -ErrorAction SilentlyContinue }
} else {
    $bmp.Dispose()
}

$payload = [ordered]@{
    ok = $true
    width = $w
    height = $ht
    rect = [ordered]@{ left = $rect.L; top = $rect.T }
    printed = $printed
    lines = $lines
}
$payload | ConvertTo-Json -Depth 5 -Compress
