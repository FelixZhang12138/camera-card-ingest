# camera-card-ingest / ingest-card.ps1
# 把相机存储卡上的照片和视频复制到归档盘，按拍摄日期整理，并逐个校验。
# 源卡只读，绝不删除或修改卡上的任何文件。
# 兼容 Windows PowerShell 5.1（Windows 自带）。文件须以 UTF-8 带 BOM 保存。

[CmdletBinding()]
param(
    [string]$Source,          # 相机卡根目录，如 F:\ ；不填则询问
    [string]$DestRoot,        # 归档根目录；不填 = 本脚本所在文件夹的上一级
    [string]$Label,           # 本次导入的名字；不填 = 日期_时间_卷标
    [switch]$Yes,             # 不询问，直接开始
    [switch]$PlanOnly         # 只生成计划清单，不复制
)

$ErrorActionPreference = 'Stop'
$PhotoExt = @('.jpg','.jpeg','.arw','.hif','.heif','.heic','.dng','.cr2','.cr3','.nef','.nrw','.raf','.orf','.rw2','.pef','.srw','.x3f','.gpr')
$VideoExt = @('.mp4','.mov','.mts','.m2ts','.avi','.mxf','.insv','.lrv')
$BufSize  = 4MB

function Say($msg, $color = 'Gray') { Write-Host $msg -ForegroundColor $color }
function GB($bytes) { '{0:N1} GB' -f ($bytes / 1GB) }

# ---------- 1. 参数 ----------
if (-not $DestRoot) { $DestRoot = Split-Path -Parent $PSScriptRoot }
if (-not $Source) {
    $ans = Read-Host '相机卡的盘符（直接回车 = F）'
    if (-not $ans) { $ans = 'F' }
    $Source = $ans.TrimEnd(':','\') + ':\'
}
if (-not (Test-Path -LiteralPath $Source)) { Say "找不到 $Source" 'Red'; exit 1 }
if (-not (Test-Path -LiteralPath (Join-Path $Source 'DCIM')) -and -not (Test-Path -LiteralPath (Join-Path $Source 'PRIVATE'))) {
    Say "$Source 下面没有 DCIM 或 PRIVATE，看起来不是相机卡。" 'Red'; exit 1
}
$srcFull = (Resolve-Path -LiteralPath $Source).Path
$dstFull = [IO.Path]::GetFullPath($DestRoot)
if ($dstFull.StartsWith($srcFull, [StringComparison]::OrdinalIgnoreCase)) { Say '归档目录不能在相机卡里面。' 'Red'; exit 1 }

if (-not $Label) {
    $vol = $null
    try { $vol = (Get-Volume -DriveLetter $srcFull.Substring(0,1) -ErrorAction Stop).FileSystemLabel } catch {}
    if (-not $vol) { $vol = $srcFull.Substring(0,1) + '盘' }
    $Label = (Get-Date -Format 'yyyy-MM-dd_HHmm') + '_' + $vol
}
$LogDir = Join-Path $DestRoot ('_导入记录\' + $Label)
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# ---------- 2. 生成计划 ----------
Say "正在扫描 $srcFull ..." 'Cyan'
$plan = New-Object System.Collections.Generic.List[object]

function Add-PlanItem($file, $kind, $date, [string]$sub = '') {
    $year = $date.Substring(0,4)
    $root = if ($kind -eq 'photo') { '照片' } else { '视频' }
    $dir  = Join-Path $DestRoot "$root\$year\$date"
    if ($sub) { $dir = Join-Path $dir $sub }
    $plan.Add([pscustomobject]@{
        Kind = $kind; Src = $file.FullName; Dst = (Join-Path $dir $file.Name)
        Size = [int64]$file.Length; Mtime = $file.LastWriteTime
        SrcFolder = $file.Directory.Name; Date = $date
        Status = ''; SrcMD5 = ''; DstMD5 = ''; Result = ''
    })
}

# Sony 文件夹名：3 位序号 + 年份末位 + 月 + 日，如 16551030 = 2025-10-30
function Get-FolderDate($folderName, $sampleTime) {
    if ($folderName -match '^\d{3}(\d)(\d{2})(\d{2})$') {
        $d = [int]$Matches[1]; $m = [int]$Matches[2]; $dd = [int]$Matches[3]
        if ($m -lt 1 -or $m -gt 12 -or $dd -lt 1 -or $dd -gt 31) { return $null }
        $y = $sampleTime.Year
        $best = $null
        foreach ($cand in ($y - 10)..($y + 10)) {
            if (($cand % 10) -eq $d) {
                if ($best -eq $null -or [math]::Abs($cand - $y) -lt [math]::Abs($best - $y)) { $best = $cand }
            }
        }
        return ('{0:D4}-{1:D2}-{2:D2}' -f $best, $m, $dd)
    }
    return $null
}

# 2a. DCIM 下的照片（以及部分相机放在 DCIM 里的视频）
$dcim = Join-Path $srcFull 'DCIM'
if (Test-Path -LiteralPath $dcim) {
    foreach ($folder in Get-ChildItem -LiteralPath $dcim -Directory | Sort-Object Name) {
        $files = @(Get-ChildItem -LiteralPath $folder.FullName -File | Sort-Object Name)
        if ($files.Count -eq 0) { continue }
        $fd = Get-FolderDate $folder.Name $files[0].LastWriteTime
        foreach ($f in $files) {
            $ext = $f.Extension.ToLower()
            $date = if ($fd) { $fd } else { $f.LastWriteTime.ToString('yyyy-MM-dd') }
            if ($PhotoExt -contains $ext)     { Add-PlanItem $f 'photo' $date }
            elseif ($VideoExt -contains $ext) { Add-PlanItem $f 'video' $f.LastWriteTime.ToString('yyyy-MM-dd') }
        }
    }
}

# 2b. Sony XAVC 视频：PRIVATE\M4ROOT\CLIP\*.MP4 + 同名 XML + SUB 代理
$clipDir = Join-Path $srcFull 'PRIVATE\M4ROOT\CLIP'
$clipDate = @{}
if (Test-Path -LiteralPath $clipDir) {
    foreach ($mp4 in Get-ChildItem -LiteralPath $clipDir -File | Where-Object { $VideoExt -contains $_.Extension.ToLower() } | Sort-Object Name) {
        $base = [IO.Path]::GetFileNameWithoutExtension($mp4.Name)
        $date = $mp4.LastWriteTime.ToString('yyyy-MM-dd')
        $xml  = Get-Item -LiteralPath (Join-Path $clipDir ($base + 'M01.XML')) -ErrorAction SilentlyContinue
        if ($xml) {
            try {
                $txt = [IO.File]::ReadAllText($xml.FullName)
                if ($txt -match '<CreationDate value="(\d{4}-\d{2}-\d{2})') { $date = $Matches[1] }
            } catch {}
        }
        $clipDate[$base] = $date
        Add-PlanItem $mp4 'video' $date
        if ($xml) { Add-PlanItem $xml 'video' $date }
    }
    $subDir = Join-Path $srcFull 'PRIVATE\M4ROOT\SUB'
    if (Test-Path -LiteralPath $subDir) {
        foreach ($p in Get-ChildItem -LiteralPath $subDir -File | Sort-Object Name) {
            $base = $p.BaseName -replace 'S\d{2}$', ''
            $date = if ($clipDate.ContainsKey($base)) { $clipDate[$base] } else { $p.LastWriteTime.ToString('yyyy-MM-dd') }
            Add-PlanItem $p 'video' $date '代理'
        }
    }
}

# 2c. AVCHD
$streamDir = Join-Path $srcFull 'PRIVATE\AVCHD\BDMV\STREAM'
if (Test-Path -LiteralPath $streamDir) {
    foreach ($f in Get-ChildItem -LiteralPath $streamDir -File) { Add-PlanItem $f 'video' $f.LastWriteTime.ToString('yyyy-MM-dd') }
}

if ($plan.Count -eq 0) { Say '卡上没有找到照片或视频。' 'Yellow'; exit 0 }

# 2d. 目标重名处理：同一计划内重名、或目标已存在但大小不同 → 加后缀
$taken = @{}
foreach ($it in $plan) {
    $dst = $it.Dst
    $n = 1
    while ($true) {
        $key = $dst.ToLower()
        $exists = Test-Path -LiteralPath $dst
        $sameOnDisk = $exists -and ((Get-Item -LiteralPath $dst).Length -eq $it.Size)
        if (-not $taken.ContainsKey($key) -and (-not $exists -or $sameOnDisk)) { break }
        $dir = Split-Path -Parent $it.Dst
        $dst = Join-Path $dir ('{0}_{1}{2}' -f [IO.Path]::GetFileNameWithoutExtension($it.Dst), $n, [IO.Path]::GetExtension($it.Dst))
        $n++
    }
    $taken[$dst.ToLower()] = $true
    $it.Dst = $dst
    $it.Status = if (Test-Path -LiteralPath $dst) { '已存在' } else { '待复制' }
}

$plan | Select-Object Kind, Date, SrcFolder, Src, Dst, Size, Mtime, Status |
    Export-Csv -LiteralPath (Join-Path $LogDir '计划清单.csv') -NoTypeInformation -Encoding UTF8

# ---------- 3. 摘要并确认 ----------
$photos = @($plan | Where-Object Kind -eq 'photo')
$videos = @($plan | Where-Object Kind -eq 'video')
$total  = ($plan | Measure-Object Size -Sum).Sum
$todo   = @($plan | Where-Object Status -eq '待复制')
$todoB  = ($todo | Measure-Object Size -Sum).Sum
$drive  = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($dstFull))
$dates  = @($plan | Select-Object -ExpandProperty Date | Sort-Object -Unique)

Say ''
Say '================ 导入计划 ================' 'Cyan'
Say ("源：{0}    目标：{1}" -f $srcFull, $dstFull)
Say ("照片文件：{0} 个，{1}" -f $photos.Count, (GB (($photos | Measure-Object Size -Sum).Sum)))
foreach ($g in $photos | Group-Object { [IO.Path]::GetExtension($_.Src).ToUpper() }) { Say ("    {0}：{1}" -f $g.Name, $g.Count) }
Say ("视频相关文件：{0} 个，{1}" -f $videos.Count, (GB (($videos | Measure-Object Size -Sum).Sum)))
foreach ($g in $videos | Group-Object { [IO.Path]::GetExtension($_.Src).ToUpper() }) { Say ("    {0}：{1}" -f $g.Name, $g.Count) }
Say ("拍摄日期：{0} 天，{1} 到 {2}" -f @($dates).Count, $dates[0], $dates[-1])
Say ("需要复制：{0} 个，{1}（已存在相同大小的 {2} 个会跳过复制，但仍会校验）" -f $todo.Count, (GB $todoB), ($plan.Count - $todo.Count))
Say ("目标盘剩余空间：{0}" -f (GB $drive.AvailableFreeSpace))
Say ("计划清单已保存：{0}" -f (Join-Path $LogDir '计划清单.csv'))
if ($drive.AvailableFreeSpace -lt ($todoB + 1GB)) { Say '目标盘空间不够，已停止。' 'Red'; exit 1 }
if ($PlanOnly) { Say '只生成计划（-PlanOnly），没有复制。' 'Yellow'; exit 0 }
if (-not $Yes) {
    $ok = Read-Host '核对无误后输入 Y 回车开始复制（其他任意键取消）'
    if ($ok -notin @('Y','y')) { Say '已取消，没有复制任何文件。'; exit 0 }
}

# ---------- 4. 复制（边复制边算源文件 MD5） ----------
$sw = [Diagnostics.Stopwatch]::StartNew()
$tick = [Diagnostics.Stopwatch]::StartNew()
$doneBytes = [int64]0
$buf = New-Object byte[] $BufSize
$i = 0
foreach ($it in $plan) {
    $i++
    if ($it.Status -ne '待复制') { continue }
    $dir = Split-Path -Parent $it.Dst
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $tmp = $it.Dst + '.partial'
    $md5 = [Security.Cryptography.MD5]::Create()
    $in  = New-Object IO.FileStream($it.Src, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read, $BufSize, [IO.FileOptions]::SequentialScan)
    $out = New-Object IO.FileStream($tmp, [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::None, $BufSize)
    try {
        while (($n = $in.Read($buf, 0, $buf.Length)) -gt 0) {
            [void]$md5.TransformBlock($buf, 0, $n, $null, 0)
            $out.Write($buf, 0, $n)
            $doneBytes += $n
            if ($tick.ElapsedMilliseconds -lt 500) { continue }
            $tick.Restart()
            $sec = [math]::Max($sw.Elapsed.TotalSeconds, 0.1)
            $speed = $doneBytes / $sec
            $left = if ($speed -gt 0) { [int](($todoB - $doneBytes) / $speed) } else { 0 }
            Write-Progress -Activity '复制中' -Status ('{0}/{1}  {2} / {3}  {4:N0} MB/s  剩余约 {5} 分钟' -f $i, $plan.Count, (GB $doneBytes), (GB $todoB), ($speed / 1MB), [math]::Ceiling($left / 60)) `
                -PercentComplete ([math]::Min(100, 100 * $doneBytes / [math]::Max($todoB, 1))) -CurrentOperation $it.Src
        }
        [void]$md5.TransformFinalBlock($buf, 0, 0)
        $it.SrcMD5 = ([BitConverter]::ToString($md5.Hash) -replace '-', '').ToLower()
    } finally { $in.Dispose(); $out.Dispose(); $md5.Dispose() }
    Move-Item -LiteralPath $tmp -Destination $it.Dst -Force
    $fi = Get-Item -LiteralPath $it.Dst
    $fi.LastWriteTime = $it.Mtime
    $fi.CreationTime  = $it.Mtime
    $it.Status = '已复制'
}
Write-Progress -Activity '复制中' -Completed
$copyMin = $sw.Elapsed.TotalMinutes
Say ("复制完成，用时 {0:N1} 分钟。开始校验……" -f $copyMin) 'Cyan'

# ---------- 5. 校验：读回归档盘上的文件算 MD5，与源比对 ----------
function Get-MD5($path) {
    $md5 = [Security.Cryptography.MD5]::Create()
    $s = New-Object IO.FileStream($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read, $BufSize, [IO.FileOptions]::SequentialScan)
    try { return ([BitConverter]::ToString($md5.ComputeHash($s)) -replace '-', '').ToLower() } finally { $s.Dispose(); $md5.Dispose() }
}
$sw2 = [Diagnostics.Stopwatch]::StartNew()
$vb = [int64]0
$i = 0
foreach ($it in $plan) {
    $i++
    Write-Progress -Activity '校验中' -Status ('{0}/{1}  {2} / {3}' -f $i, $plan.Count, (GB $vb), (GB $total)) -PercentComplete (100 * $vb / [math]::Max($total, 1))
    try {
        if (-not $it.SrcMD5) { $it.SrcMD5 = Get-MD5 $it.Src }   # 跳过复制的文件：补算源 MD5
        $it.DstMD5 = Get-MD5 $it.Dst
        $it.Result = if ($it.SrcMD5 -eq $it.DstMD5) { '一致' } else { '不一致' }
    } catch { $it.Result = '错误：' + $_.Exception.Message }
    $vb += $it.Size
}
Write-Progress -Activity '校验中' -Completed

$plan | Select-Object Kind, Date, Src, Dst, Size, Status, SrcMD5, DstMD5, Result |
    Export-Csv -LiteralPath (Join-Path $LogDir '校验结果.csv') -NoTypeInformation -Encoding UTF8

$bad = @($plan | Where-Object Result -ne '一致')
$summary = @(
    "导入：$Label"
    "源：$srcFull"
    "目标：$dstFull"
    ("文件：{0} 个（照片 {1}，视频相关 {2}），{3}" -f $plan.Count, $photos.Count, $videos.Count, (GB $total))
    ("复制用时 {0:N1} 分钟，校验用时 {1:N1} 分钟" -f $copyMin, $sw2.Elapsed.TotalMinutes)
    ("校验一致：{0}    有问题：{1}" -f ($plan.Count - $bad.Count), $bad.Count)
)
if ($bad.Count -eq 0) { $summary += '结论：全部一致，这张卡可以在相机里格式化。' }
else { $summary += '结论：有文件校验未通过，先不要格式化卡！详见 校验结果.csv'; $summary += ($bad | ForEach-Object { "  $($_.Result)  $($_.Src)" }) }
$summary | Set-Content -LiteralPath (Join-Path $LogDir '导入摘要.txt') -Encoding UTF8

Say ''
foreach ($line in $summary) { Say $line $(if ($bad.Count -eq 0) { 'Green' } else { 'Yellow' }) }
Say ("记录保存在：{0}" -f $LogDir)
