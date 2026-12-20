# 接入实体斐讯 R1（2.0 正式版）

这是一套 **Android 客户端 + 局域网双模式网关**（支持 **MOSS Live 1.1 全双工** 与 **传统半双工** 两套模式热切换），不是刷机工具。客户端针对 Android 5.1（API 22）及 `armeabi-v7a` 构建。仅操作自己拥有且已允许安装应用、已授权 ADB 的设备。

## 1. 在网关上创建独立身份

```sh
python setup_r1.py --bind <网关的私有IPv4>
python r1_server.py
```

把尖括号替换为网关电脑或 NAS 的私有 IPv4（不是音箱 IP）。HTTPS 与 WSS 共用 `8443` 端口。若需使用 **MOSS Live 1.1 全双工模式**，在启动进程中设置 `MOSS_API_KEY`；控制台与模拟器均可在「传统半双工」和「MOSS Live 全双工」两套模式之间热切换。

## 2. 在 Windows 构建自己的 APK

需要 PowerShell 7.3+、JDK 17、Android SDK Platform 36、Build Tools 36.1.0、Platform Tools，以及可用的 `curl.exe` / `tar.exe`。

如构建机与网关不同，手工在 `private/` 放入**仅** `gateway.pem` 与 `host.txt`（不要复制 `admin`、`pair` 或 `gateway.key`）。如需启用端侧 Silero VAD 门控唤醒（大幅降低待机 CPU 占用并防止误唤醒），可先将 `silero_vad.onnx` 放到 `models/silero_vad.onnx`，构建脚本会自动打包进 APK；缺失时自动退回常开 KWS 模式。

```powershell
./r1/build.ps1
```

产物在 `r1/build/VoiceAgent-R1.apk`。请保留 `private/r1.p12` 和 `private/sign.txt` 以便后续同签名升级，不要公开发布包含你私人地址和证书的 APK。

## 3. 经已授权 ADB 加密配对（RSA-OAEP）

v2.0 默认使用一次性 2048 位 RSA-OAEP 加密交换设备令牌，不会把明文令牌写入 `/sdcard`：

```powershell
./r1/install.ps1 -Serial '<adb devices 中确认的序列号>'
```

脚本会先核验音箱已安装 APK 的 SHA-256 与本地构建一致，再完成加密配对并轮询 `dumpsys activity service local.voice.r1/.Speaker` 直到看到 `R1STATE connected=true listening=true`。若仅重做配对，可加 `-PairOnly`。

## 4. 可选：启用硬件 4 麦 AEC 与全双工抢话打断

R1 2.0 正式版客户端内建两种拾音模式并支持自动切换：

- **软件 AEC（`sw-aec`，默认开箱即用）**：使用标准 `AudioRecord` + `RefEcho.java` 参考回声消除，兼容传统半双工模式及本地音乐唤醒。
- **硬件 4 麦阵列 AEC（`4mic-aec`，可选）**：配合原厂阵列库使用，支持播放音乐时 **18% 平滑 Ducking**、播报结束零聋区与统一 **10 秒免唤醒追问窗**，以及 **MOSS Live 1.1 全双工原生边说边听抢话打断**。

当音箱处于 `mic=sw-aec` 时，可通过附带的辅助脚本拉起 `ArrayRecorder`：

```sh
./r1/array-start.sh <adb-serial-or-ip:port>
```

（若 `adb` 不在 `PATH` 中，可设置 `ADB=/path/to/adb`。）拉起后可通过 `dumpsys activity service local.voice.r1/.Speaker` 确认 `mic=4mic-aec duplex=true`。

## 5. 本地音乐

将有权使用的 **44.1 kHz、双声道、16 位 PCM WAV** 放入网关 `music/` 目录并重启，最多加载 100 首。支持控制台按钮、传统模式语音指令以及 MOSS Live 的 `r1_music` 工具控制。暂停超过 15 秒会主动释放连接但保留当前曲目索引，继续播放时自动恢复。

## 6. 更换凭据与排查

- **更换令牌**：停止网关，替换 `private/pair` 或 `private/admin` 为新的 64 位小写随机十六进制（两者不可相同），重启网关并重新配对。
- **重连退避**：被新连接接管（WebSocket close code `4000`）时，客户端按 4s → 8s → … → 60s 指数退避重连，避免多实例抢麦风暴。
