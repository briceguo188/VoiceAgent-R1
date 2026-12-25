# 接入实体斐讯 R1（2.0 正式版）

这是一套 **Android 客户端 + 局域网双模式网关**（支持 **MOSS Live 1.1 全双工** 与 **传统半双工** 两套模式热切换），不是刷机工具。客户端针对斐讯 R1 的 Android 5.1（API 22）与 `armeabi-v7a` 构建。仅操作自己拥有且已允许安装应用、已授权 ADB 的设备。

## 1. 在网关（电脑或 NAS）初始化身份与配置

```sh
python setup_r1.py --bind <网关的私有IPv4>
cp .env.example .env   # 按需填写 MOSS_API_KEY / R1_CHAT_* / R1_TTS_*
set -a; . ./.env; set +a   # 手动前台启动需先导入；r1_server.py 不会自动读取 .env
python r1_server.py
```

- 把 `<网关的私有IPv4>` 替换为网关电脑或 NAS 的局域网 IP（不是音箱 IP）。HTTPS 与 WSS 共用 `8443` 端口；`setup_r1.py` 会自动生成三份互相独立的 64 位十六进制令牌：`private/admin`（控制台）、`private/pair`（音箱）与 `private/asr`（桌面 GPU 反向 ASR 通道）。
- `.env` 文件供 `deploy/systemd/voice-r1.service.example` 的 `EnvironmentFile` 自动读取；在 Windows PowerShell 手动启动时，请直接用 `$env:MOSS_API_KEY = '...'` 等方式设置当前进程环境变量。
- 生产环境建议在 Linux / NAS 上使用 `systemd` 托管常驻，见下方第 5 节。
- 若使用 **MOSS Live 1.1 全双工**，配置 `MOSS_API_KEY`（并可选设置 `R1_DEFAULT_ENGINE=moss-live`）；控制台与 3D 模拟器支持随时在「传统半双工」与「MOSS Live 全双工」之间热切换。传统半双工模式的无 VAD 流式 ASR（NAS CPU `X-ASR` 与桌面 GPU `Confucius4-R2T2-1.7B` 反向通道）配置见下方第 6 节。

## 2. 在 Windows 构建 R1 客户端 APK

需要 PowerShell 7.3+、JDK 17、Android SDK Platform 36、Build Tools 36.1.0、Platform Tools，以及可用的 `curl.exe` / `tar.exe`。

- 如构建机与网关不是同一台设备，在构建机 `private/` 目录中**仅**复制网关生成的 `gateway.pem` 与 `host.txt`（不要复制 `admin`、`pair` 或 `gateway.key`）。
- **Android 5.1 (API 22) 兼容性**：`r1/build.ps1` 会自动下载并校验 `sherpa-onnx-static-link-onnxruntime-1.12.23.aar`（API 21 静态链接 ONNX Runtime 的 `libsherpa-onnx-jni.so`；常规 AAR 的动态 `libonnxruntime.so` 最低要求 API 27，在 R1 原厂系统上会闪退），同时自动下载并校验端侧 `silero_vad.onnx`（若 `models/silero_vad.onnx` 已存在且哈希一致则直接复用）。

```powershell
./r1/build.ps1
```

产物位于 `r1/build/VoiceAgent-R1.apk`。请妥善保留 `private/r1.p12` 和 `private/sign.txt` 以便后续同签名升级，切勿公开发布内含你私人局域网地址与证书的 APK。

## 3. 安装 APK 并完成 RSA-OAEP 加密配对

v2.0 使用一次性 2048 位 RSA-OAEP 加密交换设备令牌，不会把明文令牌写入 `/sdcard`：

```powershell
./r1/install.ps1 -Serial '<音箱IP或ADB序列号>'
```

- **自动连接与定位 ADB**：脚本自动查找 `$env:ADB`、`$ANDROID_HOME\platform-tools\adb.exe` 或 `PATH` 中的 `adb`；传入纯 IPv4 时会自动补全 `:5555` 并执行 `adb connect`。
- **3448 原厂 `adbd` 兼容**：部分斐讯 R1 3448 固件的原厂 `adbd` 会拦截直接 `adb install` / `adb shell pm ...`（报错 `error: closed`）。脚本在直接安装失败时会自动回退到 `adb push /data/local/tmp/voice-r1.apk` + 通过 `adb shell sh` 标准输入执行 `pm install -r` 并在结束后清理临时包。
- 若需手工安装或降级回滚旧版 `versionCode`（加 `-d`）：

  ```sh
  adb -s <音箱IP>:5555 push r1/build/VoiceAgent-R1.apk /data/local/tmp/voice-r1.apk
  printf 'pm install -r /data/local/tmp/voice-r1.apk\nrm -f /data/local/tmp/voice-r1.apk\nexit\n' | adb -s <音箱IP>:5555 shell sh
  ```

- 安装完成后，脚本会拉回 `/data/app/local.voice.r1-*/base.apk` 核验 SHA-256 一致，再执行加密配对并轮询 `dumpsys activity service local.voice.r1/.Speaker` 直到确认 `R1STATE connected=true listening=true`。若仅重做配对，可附加 `-PairOnly`。

## 4. 禁用原厂语音助手以释放麦克风（3448 必做，可逆）

斐讯 R1 原厂语音助手 `com.phicomm.speaker.device` 持有 `RECORD_AUDIO` 权限；若不禁用，会出现 `mic busy` 或 `silent mic`，导致无法拾音。

```sh
adb -s <音箱IP>:5555 shell /system/bin/pm hide com.phicomm.speaker.device
```

说明与踩坑记录：

- **为何必须用 `pm hide`**：在 `uid=2000 (shell)` 下执行 `pm disable-user` 会报 `SecurityException`；仅用 `am force-stop` 会在开机（`BOOT_COMPLETED`）或 Wi-Fi 切换（`CONNECTIVITY_CHANGE`）时自动复活。
- **无损且可逆**：仅隐藏语音助手包，不刷机、不删除原包、不影响 `launcher` / `netctl` / `player`，同时可释放约 60+ MB 内存。随时可执行以下命令恢复原厂助手：

  ```sh
  adb -s <音箱IP>:5555 shell /system/bin/pm unhide com.phicomm.speaker.device
  ```

- 若 3448 原厂 `adbd` 拦截直接 `adb shell /system/bin/pm ...`，同样可通过 `sh` 标准输入执行：

  ```sh
  printf '/system/bin/pm hide com.phicomm.speaker.device\nexit\n' | adb -s <音箱IP>:5555 shell sh
  ```

## 5. 启用硬件 4 麦 AEC 与 Linux / NAS `systemd` 持久化部署

R1 2.0 客户端内建两种拾音模式并支持自动切换：

- **软件 AEC（`sw-aec`，默认开箱即用）**：使用标准 `AudioRecord` + `RefEcho.java` 参考回声消除，适合快速验证与传统半双工模式。
- **硬件 4 麦阵列 AEC（`4mic-aec`，推荐）**：通过 `ArrayRecorder` 接入 R1 原厂阵列库（`/system/usr/uni_4mic_config`），支持放歌时 **18% 平滑 Ducking**、播报结束零聋区与统一 **10 秒免唤醒追问窗**，以及 **MOSS Live 1.1 全双工原生边说边听抢话打断**。

### 手动临时拉起 4 麦阵列采集

```sh
./r1/array-start.sh <音箱IP>:5555
```

（若 `adb` 不在 `PATH` 中，可设置 `ADB=/path/to/adb`。）拉起后执行 `adb -s <音箱IP>:5555 shell dumpsys activity service local.voice.r1/.Speaker | grep R1STATE`，应看到 `connected=true listening=true mic=4mic-aec duplex=true`。

### Linux / NAS 使用 `systemd` 开机自启（推荐）

仓库提供两份脱敏服务模板：

- [deploy/systemd/voice-r1.service.example](../deploy/systemd/voice-r1.service.example)：托管网关 `r1_server.py`（读取 `.env`）。
- [deploy/systemd/voice-r1-array.service.example](../deploy/systemd/voice-r1-array.service.example)：常驻运行 `r1/array-start.sh`，在音箱断电重启或回落 `sw-aec` 时自动重新拉起 `4mic-aec`。

部署步骤（将 `<USER>`、`/opt/voiceagent-r1`、`<R1_IP>` 替换为你的实际值）：

```sh
sudo cp deploy/systemd/voice-r1.service.example /etc/systemd/system/voice-r1.service
sudo cp deploy/systemd/voice-r1-array.service.example /etc/systemd/system/voice-r1-array.service
sudo $EDITOR /etc/systemd/system/voice-r1.service /etc/systemd/system/voice-r1-array.service
sudo systemctl daemon-reload
sudo systemctl enable --now voice-r1.service voice-r1-array.service
```

> **重要：Android 5.1 单 TCP ADB 连接限制**
> 斐讯 R1（Android 5.1）同一时间只允许**一个** TCP ADB 客户端连接。一旦网关机启动了 `voice-r1-array.service`，该服务会持续持有与音箱 `:5555` 的 ADB 会话。之后从另一台电脑直接 `adb connect <音箱IP>:5555` 会失败或互踢；如需升级 APK、查 `logcat` 或执行 `pm` 命令，请先在网关机临时停止 `sudo systemctl stop voice-r1-array.service`（或直接登录网关机复用其 `adb`），操作完毕再启动服务。

## 6. 传统模式流式 ASR 部署（NAS CPU 与桌面 GPU 反向通道）

传统半双工模式默认按 `desktop-r2t2 → x-asr-cpu → sensevoice-cpu` 自动降级，可在 `.env` 中通过 `R1_ASR_BACKEND` 设置默认引擎，或在控制台「语音识别引擎」下拉框随时切换或回退至旧版 `sensevoice-cpu`（Silero VAD + SenseVoice）。

### 6.1 NAS / 本机 CPU 无 VAD 流式识别（`x-asr-cpu`）

适用于直接运行在低功耗 NAS（如 N150）或无独显主机上的常驻识别，无需 Silero VAD：

1. 从 `sherpa-onnx` 上游获取 `X-ASR 480ms int8` 流式 Zipformer Transducer 模型文件，放入网关目录 `models/x-asr-480ms-int8/`（或解压后的 `models/sherpa-onnx-x-asr-480ms-streaming-zipformer-transducer-zh-en-punct-int8-*` 目录，亦可通过环境变量 `R1_XASR_DIR` 指定路径），目录内包含：
   - `encoder.int8.onnx`
   - `decoder.onnx`
   - `joiner.int8.onnx`
   - `tokens.txt`
2. 启动网关后即自动发现；`LocalXAsrEngine` 默认使用 `num_threads=2` 并开启 Transducer 内置端点检测，支持通过控制台静默判停滑块热更新端点超时，无需重启。
3. 如需保留传统回退能力，可将 `models/sensevoice/{model.int8.onnx,tokens.txt}` 与 `models/silero_vad.onnx` 一并放入 `models/`；仅用 CPU 时可在 `.env` 设置 `R1_ASR_BACKEND=x-asr-cpu`（或回退 `sensevoice-cpu`）。

### 6.2 桌面 GPU 流式识别（`desktop-r2t2`，Confucius4-R2T2-1.7B + 零显存反向通道）

适用于局域网内另有独立 GPU 电脑的协同部署：GPU 电脑上以单实例模式（Windows 命名互斥锁防重复加载）仅在 `127.0.0.1:9881` 运行统一推理服务 `asr_gpu/asr_server.py`，再由零显存占用反向桥接 `asr_gpu/desktop_asr.py` 主动经 TLSv1.2+ WSS 接入网关 `/pc/asr-v1`。GPU 电脑休眠或断开时，网关自动无缝降级至 `x-asr-cpu` / `sensevoice-cpu`。

1. **网关侧准备独立 ASR 令牌**：全新初始化已自动生成 `private/asr`；已有旧部署在不改动现有证书与音箱配对的情况下执行：

   ```sh
   python setup_r1.py --init-asr
   ```

2. **桌面 GPU 电脑安装独立依赖并放置模型**（网关主环境 `requirements.txt` 保持轻量，无需安装 `torch`）：

   ```powershell
   # 在桌面 GPU 电脑为 asr_gpu/ 创建独立虚拟环境，安装 PyTorch CUDA 与 GPU 服务依赖
   py -3.12 -m venv asr_gpu/.venv
   .\asr_gpu\.venv\Scripts\python.exe -m pip install -r asr_gpu/requirements-gpu.txt
   ```

   - 下载 `Confucius4-R2T2-1.7B` 权重至 `models/confucius4-r2t2/`（推荐，支持 `/ws/stream` 原生流式与无 VAD 160 ms 分片识别）；或下载 `Qwen3-ASR-0.6B` 至 `models/qwen3-asr-0.6b/`（整句模式 `desktop-qwen3`）。也可通过环境变量 `DESKTOP_ASR_DIR` 指定自定义模型目录。
   - 从网关 `private/` **仅**复制 `gateway.pem`、`host.txt` 与 `asr` 三份文件到桌面 GPU 电脑的 `private/` 目录（不要复制 `admin`、`pair` 或 `gateway.key`）。也可以改为显式设置环境变量 `R1_ASR_ENDPOINT=wss://<网关私有IPv4>:8443/pc/asr-v1`、`R1_CA_CERT`、`R1_ASR_TOKEN_FILE`（或 `R1_ASR_TOKEN`）。

3. **启动 GPU 推理引擎与反向通道（Windows PowerShell）**：

   ```powershell
   # 1) 启动单实例 GPU 引擎（默认 BF16 + CUDA Graph，仅监听 127.0.0.1:9881）
   # 可选：显存紧张时启用 decoder 权重量化（保持 audio_tower BF16）：
   #   $env:DESKTOP_ASR_QUANT = 'int8'
   # 可选：指定模型目录或本机回环端口：
   #   $env:DESKTOP_ASR_DIR = './models/confucius4-r2t2'
   #   $env:DESKTOP_ASR_PORT = '9881'
   ./asr_gpu/start-asr-gpu.ps1

   # 2) 启动零显存反向通道，主动连入局域网网关 /pc/asr-v1
   ./asr_gpu/start-desktop-bridge.ps1

   # 可选：仅校验本机 /health 与配置，不常驻连接
   ./asr_gpu/start-desktop-bridge.ps1 -CheckOnly
   ```

4. **确认在线与故障切换**：打开网关控制台，在服务状态中确认桌面 ASR 在线且活跃后端为 `desktop-r2t2`（以及实际加载的模型与精度）；关闭桌面端后控制台会明确显示已降级至本地引擎，不会误报 GPU 在线。

## 7. 本地音乐

将有权使用的 **44.1 kHz、双声道、16 位 PCM WAV** 放入网关 `music/` 目录并重启，最多加载 100 首。支持控制台按钮、传统模式语音指令以及 MOSS Live 的 `r1_music` 工具控制。暂停超过 15 秒会主动释放连接但保留当前曲目索引，继续播放时自动恢复。

## 8. 更换凭据与常见排查

- **更换管理员令牌（`private/admin`）**：停止网关，替换为新的 64 位小写随机十六进制（不可与 `private/pair` 或 `private/asr` 相同），重启网关即可生效，无需重配对音箱。
- **更换桌面 ASR 反向通道令牌（`private/asr`）**：停止网关与桌面桥接进程，将 `private/asr` 替换为新的 64 位小写随机十六进制（不可与 `private/admin` 或 `private/pair` 相同），同步至桌面 GPU 电脑并重启两端即可，无需重配对音箱。
- **更换音箱配对令牌（`private/pair`）**：停止网关并替换为新的 64 位小写随机十六进制后重启网关。由于已配对的客户端在 `running` 或已保存旧令牌时会忽略 `pair_begin`，需先清除音箱端应用数据再执行 `-PairOnly`：
  ```sh
  printf 'pm clear local.voice.r1\nexit\n' | adb -s <音箱IP>:5555 shell sh
  ./r1/install.ps1 -Serial '<音箱IP>' -PairOnly
  ```
- **更换证书**：网关更换自签名证书后，须把新的 `private/gateway.pem` 同步至构建机重新打包安装 APK。
- **重连退避**：被新连接接管（WebSocket close code `4000`）时，客户端按 4s → 8s → … → 60s 指数退避重连，避免多实例抢麦风暴。
- **查看音箱实时状态与日志**：
  ```sh
  adb -s <音箱IP>:5555 shell dumpsys activity service local.voice.r1/.Speaker
  adb -s <音箱IP>:5555 logcat -s VoiceR1:I
  ```
- **卸载客户端**：
  ```sh
  printf 'pm uninstall local.voice.r1\nexit\n' | adb -s <音箱IP>:5555 shell sh
  ```
