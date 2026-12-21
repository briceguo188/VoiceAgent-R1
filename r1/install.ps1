# Use only with an already authorized device on a trusted connection.
param(
    [Parameter(Mandatory = $true)][Alias('Device')][ValidatePattern('^[a-zA-Z0-9.:-]+$')][string]$Serial,
    [switch]$PairOnly
)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion -lt '7.3') { throw 'Use PowerShell 7.3+' }
$PSNativeCommandUseErrorActionPreference = $true
$sdk = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { "$env:LOCALAPPDATA\Android\Sdk" }
$adb = if ($env:ADB) {
    $env:ADB
} elseif (Test-Path "$sdk\platform-tools\adb.exe") {
    "$sdk\platform-tools\adb.exe"
} else {
    (Get-Command adb -ErrorAction Stop).Source
}
$apk = Join-Path $PSScriptRoot 'build/VoiceAgent-R1.apk'
$pair = Join-Path $PSScriptRoot '../private/pair'
$pkg = 'local.voice.r1'
$component = "$pkg/.Speaker"
if (!(Test-Path $apk) -or !(Test-Path $pair)) { throw 'Initialize and build before installing' }
if ($Serial -match '^\d{1,3}(\.\d{1,3}){3}$') { $Serial = "${Serial}:5555" }
if ($Serial -match ':\d+$') { & $adb connect $Serial | Out-Null }
if ((& $adb -s $Serial get-state).Trim() -ne 'device') { throw 'Expected a connected, authorized device' }
$api = [int]((& $adb -s $Serial shell getprop ro.build.version.sdk) -join '').Trim()
$abi = ((& $adb -s $Serial shell getprop ro.product.cpu.abilist) -join '').Trim()
if ($api -lt 22 -or $abi -notmatch 'armeabi-v7a') { throw "Incompatible Android API/ABI ($api $abi)" }

if (!$PairOnly) {
    $installed = $false
    $prevNativeErr = $PSNativeCommandUseErrorActionPreference
    try {
        $PSNativeCommandUseErrorActionPreference = $false
        $out = (& $adb -s $Serial install -r $apk 2>&1) -join "`n"
        if ($LASTEXITCODE -eq 0 -and $out -match '(?m)^Success\b') {
            $installed = $true
        }
    } finally {
        $PSNativeCommandUseErrorActionPreference = $prevNativeErr
    }
    if (!$installed) {
        Write-Output 'Direct adb install failed (common on stock R1 3448 adbd); falling back to adb push + sh stdin pm install...'
        $tmpApk = '/data/local/tmp/voice-r1.apk'
        & $adb -s $Serial push $apk $tmpApk | Out-Null
        try {
            $pmExit = 0
            $pmOut = ''
            $prevPmErr = $PSNativeCommandUseErrorActionPreference
            try {
                $PSNativeCommandUseErrorActionPreference = $false
                $pmOut = ("pm install -r $tmpApk; exit 0 #" | & $adb -s $Serial shell sh 2>&1) -join "`n"
                $pmExit = $LASTEXITCODE
            } finally {
                $PSNativeCommandUseErrorActionPreference = $prevPmErr
            }
            if ($pmExit -ne 0 -or $pmOut -notmatch '(?m)^Success\b') {
                throw "Fallback pm install failed (exit=$pmExit): $pmOut"
            }
        } finally {
            $prevCleanupErr = $PSNativeCommandUseErrorActionPreference
            try {
                $PSNativeCommandUseErrorActionPreference = $false
                "rm -f $tmpApk; exit 0 #" | & $adb -s $Serial shell sh | Out-Null
            } finally {
                $PSNativeCommandUseErrorActionPreference = $prevCleanupErr
            }
        }
    }
}

# Verify the installed APK bytes match the local build before sending pairing credentials.
$info = (& $adb -s $Serial shell dumpsys package $pkg) -join "`n"
if ($info -notmatch 'installed=true' -or $info -notmatch 'codePath=(/data/app/local\.voice\.r1-\d+)\s') {
    throw 'Installed VoiceAgent R1 package not found on device'
}
$remoteApk = $Matches[1] + '/base.apk'
$verified = [IO.Path]::GetTempFileName()
try {
    & $adb -s $Serial pull $remoteApk $verified | Out-Null
    if ((Get-FileHash $verified).Hash -ne (Get-FileHash $apk).Hash) {
        throw 'Installed APK does not match local build'
    }
} finally {
    Remove-Item -LiteralPath $verified -ErrorAction SilentlyContinue
}

# Ephemeral RSA-OAEP handshake keeps the pairing token off shared external storage.
$nonce = [guid]::NewGuid().ToString('N')
& $adb -s $Serial shell am startservice -n $component --es pair_begin $nonce | Out-Null
$pub = $null
$service = ''
foreach ($attempt in 1..12) {
    Start-Sleep -Milliseconds 800
    $service = (& $adb -s $Serial shell dumpsys activity service $component) -join "`n"
    if ($service -match "R1PAIR $nonce ([a-zA-Z0-9+/=]+)") {
        $pub = [Convert]::FromBase64String($Matches[1])
        break
    }
    if ($service -match 'R1STATE ') { break }
}
if ($pub) {
    $rsa = [Security.Cryptography.RSA]::Create()
    $data = $null
    try {
        $n = 0
        $rsa.ImportSubjectPublicKeyInfo($pub, [ref]$n)
        if ($n -ne $pub.Length -or $rsa.KeySize -ne 2048) { throw 'Invalid ephemeral public key' }
        $data = [Text.Encoding]::ASCII.GetBytes($nonce + ':' + [IO.File]::ReadAllText($pair).Trim())
        if ($data.Length -ne 97) { throw 'Unexpected pairing token format' }
        $cipher = [Convert]::ToBase64String($rsa.Encrypt($data, [Security.Cryptography.RSAEncryptionPadding]::OaepSHA1))
        $response = & $adb -s $Serial shell am startservice -n $component --es pair_cipher $cipher
        if ($response -match 'Error:|Exception') { throw 'Device rejected encrypted pairing' }
    } finally {
        if ($data) { [Array]::Clear($data, 0, $data.Length) }
        $rsa.Dispose()
        $cipher = $response = $null
    }
} elseif ($service -notmatch 'R1STATE ') {
    throw 'Did not receive ephemeral pairing key from device service'
}

$state = ''
foreach ($attempt in 1..12) {
    Start-Sleep -Seconds 2
    $state = (& $adb -s $Serial shell dumpsys activity service $component) -join "`n"
    if ($state -match 'R1STATE connected=true listening=true') {
        Write-Output 'Paired: gateway connected and microphone ready.'
        return
    }
}
if ($state -match 'R1STATE connected=true') {
    throw 'Gateway connected, microphone not ready yet.'
} else {
    throw 'Gateway connection not confirmed; check VoiceR1 logcat.'
}
