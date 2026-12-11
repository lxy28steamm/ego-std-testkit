param([int]$Port = 4723)
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot -Parent
$toolRoot = Join-Path $repoRoot 'out/appium-trial-tools'
$nodeExe = Join-Path $toolRoot 'node-v24.22.1-win-x64/node.exe'
$appiumEntry = Join-Path $toolRoot 'server/node_modules/appium/index.js'
if (!(Test-Path -LiteralPath $nodeExe) -or !(Test-Path -LiteralPath $appiumEntry)) {
    throw 'Local Appium runtime missing. Install Appium + UiAutomator2 or use an existing APPIUM_URL server.'
}
$env:APPIUM_HOME = Join-Path $toolRoot 'appium-home'
if (!$env:ANDROID_HOME) {
    $adbCommand = Get-Command adb -ErrorAction Stop
    $env:ANDROID_HOME = Split-Path (Split-Path $adbCommand.Source -Parent) -Parent
}
if (!$env:JAVA_HOME) {
    $javaCommand = Get-Command java -ErrorAction Stop
    $env:JAVA_HOME = Split-Path (Split-Path $javaCommand.Source -Parent) -Parent
}
try {
    $status = Invoke-RestMethod "http://127.0.0.1:$Port/status" -TimeoutSec 2
    if ($status.value.ready) { Write-Host "Appium is ready on port $Port"; exit 0 }
} catch {}
$serverArgs = @('"' + $appiumEntry + '"', '--address', '127.0.0.1', '--port', "$Port", '--log-level', 'warn')
Start-Process -FilePath $nodeExe -ArgumentList $serverArgs -WindowStyle Hidden -WorkingDirectory $repoRoot | Out-Null
$deadline = (Get-Date).AddSeconds(40)
do {
    try {
        $status = Invoke-RestMethod "http://127.0.0.1:$Port/status" -TimeoutSec 2
        if ($status.value.ready) { Write-Host "Appium is ready on port $Port"; exit 0 }
    } catch {}
    Start-Sleep -Milliseconds 500
} while ((Get-Date) -lt $deadline)
throw 'Appium did not become ready within 40 seconds.'
