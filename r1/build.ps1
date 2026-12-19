$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if ($PSVersionTable.PSVersion -lt '7.3') { throw 'Use PowerShell 7.3+' }
Push-Location $PSScriptRoot
try {
if (!(Test-Path ../private/gateway.pem) -or !(Test-Path ../private/host.txt)) { throw 'Run python setup_r1.py first' }
if ((Get-Content ../private/host.txt -Raw).Trim() -eq '127.0.0.1:8443') { throw 'Initialize with --bind <private LAN IP> for a device build' }
if (Test-Path build) { throw 'Build directory exists. Move it aside before making a fresh build.' }
if (!$env:JAVA_HOME) { $env:JAVA_HOME = 'C:\Program Files\Java\jdk-17' }
$jdk = "$env:JAVA_HOME\bin"
$sdk = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { "$env:LOCALAPPDATA\Android\Sdk" }
$tools = "$sdk\build-tools\36.1.0"
$android = "$sdk\platforms\android-36\android.jar"
New-Item -Force -ItemType Directory -Path build/deps,build/assets,build/lib/armeabi-v7a,build/classes | Out-Null
Set-Location build/deps
function Get-R1Library($url,$sha) {
    $name = Split-Path -Leaf $url
    if (!(Test-Path $name)) { curl.exe -fSL --retry 2 -O $url }
    if ((Get-FileHash $name).Hash -ne $sha) { throw "Checksum error $name" }
}
$repo = 'https://repo.maven.apache.org/maven2'
$release = 'https://github.com/k2-fsa/sherpa-onnx/releases/download'
$model = 'sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01'
Get-R1Library "$repo/com/squareup/okhttp3/okhttp/3.12.13/okhttp-3.12.13.jar" 508234E024EF7E270AB1A6D5B356F5B98E786511239CA986D684FD1E2CF7BC82
Get-R1Library "$repo/com/squareup/okio/okio/1.17.5/okio-1.17.5.jar" 19A7FF48D86D3CF4497F7F250FBF295F430C13A528DD5B7B203F821802B886AD
Get-R1Library "$repo/org/jetbrains/kotlin/kotlin-stdlib/1.9.24/kotlin-stdlib-1.9.24.jar" 858B902696DA9CF585AB9D98FFC1C2712269828354DFE9107E3711B084A36468
Get-R1Library "$release/v1.12.23/sherpa-onnx-1.12.23.aar" 67AA920E08C6FB6D784009AE8C58F8A151C59041BDF77FD90BBBE56EB9522975
Get-R1Library "$release/kws-models/$model.tar.bz2" B2F7C89690DC8CE4C6ED6AFEAB7CD800C36AD1421FB6B6302B4A4B194CF7F35F
tar.exe -xf sherpa-onnx-1.12.23.aar
tar.exe -xf "$model.tar.bz2"
foreach($m in 'encoder','decoder','joiner') { Copy-Item "$model/$m-epoch-12-avg-2-chunk-16-left-64.int8.onnx" "../assets/$m.onnx" }
Copy-Item "$model/tokens.txt",../../keywords.txt,../../../private/gateway.pem,../../../private/host.txt ../assets
if (Test-Path ../../../models/silero_vad.onnx) {
    Copy-Item ../../../models/silero_vad.onnx ../assets/silero_vad.onnx
    Write-Output 'Bundled optional silero_vad.onnx for VAD-gated wake detection.'
} else {
    Write-Output 'Note: models/silero_vad.onnx not found; APK will use always-on KWS.'
}
Copy-Item jni/armeabi-v7a/libonnxruntime.so,jni/armeabi-v7a/libsherpa-onnx-jni.so ../lib/armeabi-v7a
$jars = (Get-Item classes.jar,kotlin-stdlib-1.9.24.jar,okhttp-3.12.13.jar,okio-1.17.5.jar).FullName
Set-Location ..
& "$jdk/javac.exe" -encoding UTF-8 -source 8 -target 8 -bootclasspath "$tools/core-lambda-stubs.jar;$android" -classpath ($jars -join ';') -d classes ../Boot.java ../Speaker.java ../RefEcho.java ../ArrayRecorder.java ../Uni4micHalJNI.java
& "$jdk/jar.exe" cf client.jar -C classes .
& "$tools/d8.bat" --release --min-api 22 --lib $android --output . client.jar @jars
& "$tools/aapt.exe" package -f -M ../AndroidManifest.xml -I $android -A assets -F base.apk
& "$jdk/jar.exe" uf base.apk classes.dex lib
& "$tools/zipalign.exe" -f 4 base.apk aligned.apk
$key = '../../private/r1.p12'
$pass = '../../private/sign.txt'
if (!(Test-Path $key)) {
    $env:R1_SIGN = [guid]::NewGuid().ToString('N')
    Set-Content -Encoding ascii -NoNewline -LiteralPath $pass -Value $env:R1_SIGN
    & "$jdk/keytool.exe" -genkeypair -alias voice -keyalg RSA -keysize 3072 -validity 7300 -keystore $key -storepass:env R1_SIGN -dname "CN=Local R1"
}
$env:R1_SIGN = Get-Content $pass -Raw
& "$tools/apksigner.bat" sign --ks $key --ks-pass env:R1_SIGN --out VoiceAgent-R1.apk aligned.apk
& "$tools/apksigner.bat" verify --verbose VoiceAgent-R1.apk
Get-FileHash VoiceAgent-R1.apk
} finally {
    Remove-Item Env:R1_SIGN -ErrorAction SilentlyContinue
    Pop-Location
}
