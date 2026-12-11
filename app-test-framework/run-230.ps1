param([Parameter(Mandatory=$true)][string]$Serial,
      [ValidateSet('entry','guest','usb','settings','tasks')][string]$Suite='entry',
      [ValidateSet(111,176)][int]$Build=176)
$ErrorActionPreference='Stop'
$oldSerial=$env:ANDROID_UDID
Push-Location $PSScriptRoot
try {
    $env:ANDROID_UDID=$Serial
    if ($Suite -eq 'entry' -and $Build -ne 176) { throw 'entry is verified for build 176; choose a legacy suite for build 111.' }
    $files=@{entry='tests/test_livflow_176.py';guest='tests/test_livflow_guest.py';usb='tests/test_livflow_usb.py';settings='tests/test_livflow_workflows.py';tasks='tests/test_livflow_workflows.py'}
    $argsForSuite=@()
    if ($Suite -ne 'entry') { $argsForSuite=@('-m', "flow_$Suite") }
    & "$PSScriptRoot/.venv/Scripts/python.exe" -m pytest $files[$Suite] --device --release-230-build $Build --app-config "$PSScriptRoot/config/livflow.yaml" @argsForSuite
    $resultCode=$LASTEXITCODE
} finally {
    $env:ANDROID_UDID=$oldSerial
    Pop-Location
}
exit $resultCode
