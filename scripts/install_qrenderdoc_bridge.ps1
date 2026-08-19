[CmdletBinding()]
param(
    [string]$RenderDocRoot = 'E:\RenderDoc',
    [string]$ProjectRoot = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = 'Stop'

$qrenderdoc = Join-Path $RenderDocRoot 'qrenderdoc.exe'
if (-not (Test-Path -LiteralPath $qrenderdoc -PathType Leaf)) {
    throw "qrenderdoc.exe was not found under $RenderDocRoot"
}
$source = Join-Path $ProjectRoot 'extensions\renderdoc_mcp_bridge'
if (-not (Test-Path -LiteralPath (Join-Path $source 'extension.json') -PathType Leaf)) {
    throw "Bridge extension source was not found under $source"
}

$extensionsRoot = Join-Path $env:APPDATA 'qrenderdoc\extensions'
$target = Join-Path $extensionsRoot 'renderdoc_mcp_bridge'
$clientConfigPath = Join-Path $ProjectRoot '.renderdoc-mcp-bridge.json'
$serverConfigPath = Join-Path $target 'bridge_config.json'
$spoolDirectory = Join-Path $ProjectRoot '.renderdoc-mcp-spool'

New-Item -ItemType Directory -Path $target -Force | Out-Null
New-Item -ItemType Directory -Path $spoolDirectory -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $source '__init__.py') -Destination $target -Force
Copy-Item -LiteralPath (Join-Path $source 'bridge.py') -Destination $target -Force
Copy-Item -LiteralPath (Join-Path $source 'extension.json') -Destination $target -Force

$token = $null
if (Test-Path -LiteralPath $clientConfigPath -PathType Leaf) {
    try {
        $existing = Get-Content -Raw -LiteralPath $clientConfigPath | ConvertFrom-Json
        if ($existing.token -and ([string]$existing.token).Length -ge 32) {
            $token = [string]$existing.token
        }
    }
    catch {
        $token = $null
    }
}

if (-not $token) {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    }
    finally {
        $rng.Dispose()
    }
    $token = [Convert]::ToBase64String($bytes)
}

$config = [ordered]@{
    transport = 'file-spool'
    spool_dir = $spoolDirectory
    token = $token
    request_timeout_seconds = 120
    load_timeout_seconds = 120
    renderdoc_root = (Resolve-Path -LiteralPath $RenderDocRoot).Path
}
$json = $config | ConvertTo-Json
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($serverConfigPath, $json, $utf8NoBom)
[System.IO.File]::WriteAllText($clientConfigPath, $json, $utf8NoBom)

Write-Host "Installed RenderDoc MCP Bridge to: $target"
Write-Host "Created gateway config at: $clientConfigPath"
Write-Host 'Next: open qrenderdoc, then Tools > Manage Extensions.'
Write-Host 'Load "RenderDoc MCP Bridge" and enable "Always Load".'
Write-Host 'Finally set RENDERDOC_MCP_BACKEND=qrenderdoc in the Codex MCP configuration.'
