# Use only with an already authorized device on a trusted connection.
param([Parameter(Mandatory = $true)][ValidatePattern('^[a-zA-Z0-9.:-]+$')][string]$Serial)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion -lt '7.3') { throw 'Use PowerShell 7.3+' }
$PSNativeCommandUseErrorActionPreference = $true
$apk = Join-Path $PSScriptRoot 'build/VoiceAgent-R1.apk'
$pair = Join-Path $PSScriptRoot '../private/pair'
$dir = '/sdcard/Android/data/local.voice.r1/files'
if (!(Test-Path $apk) -or !(Test-Path $pair)) { throw 'Initialize and build before installing' }
if ((adb -s $Serial get-state) -ne 'device') { throw 'Expected a connected, authorized device' }
adb -s $Serial install -r $apk
adb -s $Serial shell am force-stop local.voice.r1
adb -s $Serial shell mkdir -p $dir
try {
    adb -s $Serial push $pair "$dir/pair"
    $start = adb -s $Serial shell am startservice -n local.voice.r1/.Speaker
    if ($start -match 'Error|Exception') { throw 'R1 service start failed' }
    foreach ($i in 1..20) {
        Start-Sleep -Milliseconds 500
        if ((adb -s $Serial shell "if [ -f $dir/pair ]; then echo waiting; else echo consumed; fi") -match 'consumed') {
            Write-Output 'Pair file consumed. Check the console for connection status.'
            return
        }
    }
    throw 'Pair file was not consumed. Check Android permissions and storage.'
} finally {
    adb -s $Serial shell rm -f "$dir/pair"
    if ((adb -s $Serial shell "if [ -e $dir/pair ]; then echo leaked; else echo clean; fi") -notmatch '^clean') {
        throw 'Could not verify pair cleanup; check storage and rotate device token'
    }
}
