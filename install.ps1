[CmdletBinding()]
param(
    [switch]$NoRegister,
    [switch]$SkipModels,
    [string]$LiveDataDir,
    [string]$InstallRoot = (Join-Path $env:LOCALAPPDATA 'MoectMCP')
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -eq 'ARM64') {
    throw 'Windows x64 is required.'
}

function Get-MoectUv {
    $found = Get-Command uv.exe -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    $tool = Join-Path $InstallRoot 'tools\uv-0.11.26.exe'
    if (Test-Path -LiteralPath $tool) { return $tool }
    $tempFile = [IO.Path]::GetTempFileName()
    try {
        $url = 'https://files.pythonhosted.org/packages/d0/13/9c588226d5b478328d739e654944430719f3ffe8999d6a24d425ec9664ab/uv-0.11.26-py3-none-win_amd64.whl'
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $url -OutFile $tempFile -UseBasicParsing
        if ((Get-FileHash -LiteralPath $tempFile -Algorithm SHA256).Hash -ne 'd95567e9470dc48ff03265f420c3c6973f6437f18a79d5e00b6eb4b2d9379907') {
            throw 'uv checksum mismatch.'
        }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zip = [IO.Compression.ZipFile]::OpenRead($tempFile)
        try {
            $entry = $zip.Entries | Where-Object Name -eq 'uv.exe' | Select-Object -First 1
            if (!$entry) { throw 'uv.exe missing in package.' }
            [IO.Directory]::CreateDirectory((Split-Path $tool)) | Out-Null
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry,$tool,$false)
        } finally { $zip.Dispose() }
    } finally { Remove-Item -LiteralPath $tempFile -ErrorAction SilentlyContinue }
    return $tool
}

if (!$NoRegister) {
    $codex = (Get-Command codex.exe -ErrorAction SilentlyContinue).Source
    if (!$codex) { $codex = (Get-Command codex.cmd -ErrorAction SilentlyContinue).Source }
    if (!$codex -and (Get-Command Get-AppxPackage -ErrorAction SilentlyContinue)) {
        $pkg = Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
        if ($pkg) { $codex = Join-Path $pkg.InstallLocation 'app\resources\codex.exe' }
    }
    if (!$codex -or !(Test-Path -LiteralPath $codex)) { throw 'Install Codex first, then retry.' }
    $servers = & $codex mcp list --json
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read Codex MCP configuration.' }
    $existing = ($servers | ConvertFrom-Json) | Where-Object { $_.name -eq 'moect' }
    if ($existing) {
        $transport = $existing.transport
        if ($transport.args -contains '--session' -or $transport.args -contains '--data-dir') {
            throw 'Existing restricted or custom archive configuration. Use -NoRegister and preserve its arguments.'
        }
        if (!$LiveDataDir) { $LiveDataDir = $transport.env.MOECT_LIVE_DIR }
        if (!$LiveDataDir) {
            foreach ($arg in $transport.args) {
                if ($arg -match '[\\/]wechat-reader[\\/]live\.py$') {
                    $previous = Join-Path (Split-Path $arg) 'data'
                    if (Test-Path -LiteralPath (Join-Path $previous 'live.sqlite3')) { $LiveDataDir = $previous }
                }
            }
        }
    }
}
$uv = Get-MoectUv
$files = @('alerts.py','analysis.py','live.py','mcp_server.py','refresh.py','wx.py','smoke.py',
           'attachments.py','catalog.py','customers.py','delta.py','embedding.py','insights.py',
           'media.py','media_sources.py','queries.py','vectors.py',
           'read.ps1','refresh.ps1','pyproject.toml','uv.lock','LICENSE','NOTICE.md','README.md',
           'core\__init__.py','core\data.py','core\paths.py','wx4\__init__.py','wx4\game_emojis.py','wx4\reader.py')
$hashes = foreach ($file in $files) {
    (Get-FileHash -LiteralPath (Join-Path $PSScriptRoot $file) -Algorithm SHA256).Hash
}
$sha = [Security.Cryptography.SHA256]::Create()
try { $tag = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::ASCII.GetBytes(($hashes -join '')))).Replace('-','').Substring(0,16) }
finally { $sha.Dispose() }
$dest = Join-Path $InstallRoot "versions\$tag"
foreach ($file in $files) {
    $to = Join-Path $dest $file
    [IO.Directory]::CreateDirectory((Split-Path $to)) | Out-Null
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $to -Force
}
Write-Host "Installing to $dest"
Push-Location -LiteralPath $dest
try {
    & $uv sync --frozen --python 3.11 --no-dev --link-mode copy
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    $python = Join-Path $dest '.venv\Scripts\python.exe'
    if (!$SkipModels) {
        & $python -B -X utf8 (Join-Path $dest 'smoke.py') --prepare
        if ($LASTEXITCODE -ne 0) { throw 'Model setup failed. Retry or use -SkipModels for text-only installation.' }
    }
    & $python -B -X utf8 (Join-Path $dest 'smoke.py')
    if ($LASTEXITCODE -ne 0) { throw 'MCP check failed. Codex config unchanged.' }
} finally { Pop-Location }

if (!$NoRegister) {
    $options = @('mcp','add','moect')
    if ($LiveDataDir) {
        if (![IO.Path]::IsPathRooted($LiveDataDir)) { throw 'Use an absolute live data directory.' }
        $options += @('--env',"MOECT_LIVE_DIR=$LiveDataDir")
    }
    $options += @('--',$python,'-B','-X','utf8',(Join-Path $dest 'mcp_server.py'))
    & $codex @options
    if ($LASTEXITCODE -ne 0) { throw 'Failed to register MCP with Codex.' }
    Write-Host 'Registered moect. Open Moect > Sessions for history refresh. Start window polling with set_sync(true).'
}
