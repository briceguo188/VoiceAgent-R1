# VoiceAgent R1 · 2.0 正式版

**正式进化至 2.0：让斐讯 R1 负责听和说，让你的电脑或 NAS 运行「全双工 + 传统半双工」双模式可热切换语音网关。**

VoiceAgent R1 现已从 1.x 单链路正式进化为 **2.0 正式版**。R1 客户端（v2.0）在端侧完成本地唤醒词检测（「你好小智」/「小智小智」）、可选 Silero VAD 门控、4 麦硬件 AEC（播报结束零聋区 + 统一 10 秒追问窗）或软件回声抑制以及 18% 平滑 Ducking；唤醒后通过 TLS 加密 WebSocket 连接局域网网关。网关原生内置**全双工**与**传统半双工**两套完整模式，并可在控制台与 3D 模拟器中一键热切换：

| 模式 | 链路组成 | 交互特点 | 适用场景 |
| --- | --- | --- | --- |
| **全双工模式（`moss-live` · MOSS Live 1.1）** | 16 kHz PCM16 上行直推 `wss://api.mosi.cn/v1/realtime` ↔ 24 kHz PCM16 下行流式播放 | 端到端低延迟、原生边说边听与随时插话打断、chunk 级精确打断进度上报、首次唤醒防漏答保活、会话复用与本地工具调用（音量 / 本地音乐 / 时间 / 退下待机） | 追求自然全双工对话体验、配合 4 麦硬件 AEC 实机使用 |
| **传统半双工模式（`traditional`）** | 无 VAD 原生流式 ASR（桌面 GPU `Confucius4-R2T2-1.7B` / 本机 CPU `X-ASR 480ms int8`，支持自动降级与 SenseVoice + Silero VAD 回退）→ **SSE 流式 Chat API** → **逐句断句 TTS**（Edge TTS / OpenAI 兼容 `/v1/audio/speech`） | 边说边转写低延迟、自适应环境底噪判停、无需 Silero VAD、按需离线或局域网 GPU 加速；首句生成即播报，断连重入平滑踢旧 | 本地私有部署、NAS 低功耗常驻或桌面 GPU 协同加速、自定义 LLM / TTS 服务、纯文字回声调试 |

[![出发前，问问小智 · 点击观看 54 秒概念短片](docs/film.jpg)](docs/film.mp4?raw=1)

[观看 / 下载原型短片 · 54 秒 · 1080p60 · MP4](docs/film.mp4?raw=1)

> 短片为模拟数据概念原型。本开源仓库仅包含通用语音网关、双引擎协议层、3D 模拟器与 R1 客户端源码，不包含任何私人账号配置、智能家居插件或商业音色权重。视频和封面不在代码 MIT 许可范围内。

## 快速开始（先用浏览器 3D 模拟器体验）

需要 Python 3.11+（建议 3.12）：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe setup_r1.py
.\.venv\Scripts\python.exe r1_server.py
```

Linux / macOS：

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python setup_r1.py
python r1_server.py
```

1. 打开 [本机控制台](https://127.0.0.1:8443/console)。核对 `setup_r1.py` 输出的 SHA-256 证书指纹后，仅在自己的浏览器中信任该自签名证书。
2. 用编辑器打开 `private/admin` 获取管理令牌登录。
3. 进入「模拟器」：
   - **传统串联**：点「连接模拟器」，输入文字点「核对并发送」即可测试本地回声或流式 SSE 对话；配置桌面 GPU 流式 ASR、`X-ASR` 或 `SenseVoice` 后支持麦克风转写草稿。
   - **MOSS Live 全双工**：配置 `MOSS_API_KEY` 后切换到「MOSS Live 全双工」标签，点击「启动 MOSS Live」，即可使用浏览器麦克风（或直接打字）体验实时全双工对话、随时插话打断、切换音色与接话灵敏度。

## 斐讯 R1 真机部署

面向已配网并开启 ADB 调试的实体斐讯 R1（Android 5.1 / API 22，`armeabi-v7a`），**无需刷机**，独立安装 APK 并与局域网网关加密配对：

1. **初始化网关（电脑或 NAS）**：用网关的局域网私有 IPv4 生成自签名证书与独立令牌。`r1_server.py` 仅读取进程环境变量（不会自动加载 `.env`）：Linux / NAS 可复制 `.env.example` 为 `.env` 配合 `deploy/systemd/voice-r1.service.example` 开机自启；手动前台启动则先导入 `.env`（或用 PowerShell 设置 `$env:...`）：

   ```sh
   python setup_r1.py --bind <网关私有IPv4>
   # 若已按 .env.example 配置了 .env，手动前台启动前先导入：
   # set -a; . ./.env; set +a
   python r1_server.py
   ```

2. **构建并安装 R1 客户端 APK（Windows PowerShell 7.3+）**：构建脚本使用兼容 Android 5.1 的静态 ONNX Runtime JNI 并自动校验 `silero_vad.onnx`；安装脚本支持直接传音箱 IP（自动补 `:5555` 连接），遇到 3448 原厂 `adbd` 拦截 `adb install` 时自动回退 `adb push` + `sh` 安装，并完成 RSA-OAEP 加密配对：

   ```powershell
   ./r1/build.ps1
   ./r1/install.ps1 -Serial '<音箱IP或ADB序列号>'
   ```

3. **禁用原厂语音助手以释放麦克风（可逆，不刷机）**：原厂助手会独占 `RECORD_AUDIO` 导致 `mic busy` / `silent mic` 并在重启后复活，使用 `pm hide` 隐藏（保留系统桌面、配网与播放器，随时可用 `pm unhide` 恢复）：

   ```sh
   adb -s <音箱IP>:5555 shell /system/bin/pm hide com.phicomm.speaker.device
   ```

4. **启用硬件 4 麦 AEC 与全双工抢话打断（推荐）**：在网关机运行辅助脚本，或部署 `deploy/systemd/voice-r1-array.service.example` 常驻守护，拉起原厂 4 麦阵列采集进程（确认 `mic=4mic-aec duplex=true`）：

   ```sh
   ./r1/array-start.sh <音箱IP>:5555
   ```

完整的构建环境要求、3448 固件实机排障、Android 5.1 单 TCP ADB 连接限制与 NAS `systemd` 部署步骤，见 **[斐讯 R1 真机与 NAS 部署指南](docs/DEVICE.md)**。

## 按需启用外部能力（全部经环境变量显式开启）

默认不访问任何外部推理服务。所有远程地址强制要求 HTTPS / WSS（仅本机回环地址允许 HTTP / WS）。

| 能力 | 环境变量或本地文件 |
| --- | --- |
| 桌面 GPU 流式 ASR（推荐，零显存反向通道） | 在 GPU 电脑部署 `asr_gpu/`（`Confucius4-R2T2-1.7B`，默认 BF16 + CUDA Graph，可选 `DESKTOP_ASR_QUANT=int8`），反向连入网关 `/pc/asr-v1`；网关侧由 `R1_ASR_BACKEND` 控制（默认 `desktop-r2t2`） |
| 本地无 VAD 流式 ASR（NAS / CPU） | `models/x-asr-480ms-int8/{encoder.int8.onnx,decoder.onnx,joiner.int8.onnx,tokens.txt}`（或 `R1_XASR_DIR`），默认 `num_threads=2`，Transducer 内置端点检测，无需 Silero VAD |
| 传统回退本地 ASR / VAD / 声纹 | `models/sensevoice/{model.int8.onnx,tokens.txt}`、`models/silero_vad.onnx`、`models/speaker.onnx` |
| 可选 · 放歌/白噪音流式神经降噪（`4mic-aec`） | 将 `sherpa-onnx` 官方 `speech-enhancement-models` 中的 `dpdfnet2.onnx`（推荐默认，或 `dpdfnet_baseline.onnx` / `dpdfnet4.onnx` / `gtcrn_simple.onnx`）放入 `models/`；默认 `music_denoise="auto"` 仅放歌时自动启用，安静环境直通 |
| 传统链路 · 对话（SSE 流式） | `R1_CHAT_URL`（完整 `/v1/chat/completions` 地址）、`R1_CHAT_MODEL`、可选 `R1_CHAT_KEY` |
| 传统链路 · Edge TTS | `R1_EDGE_TTS=1` |
| 传统链路 · OpenAI 兼容 TTS | `R1_TTS_URL`（完整 `/v1/audio/speech` 地址）、`R1_TTS_MODEL`、可选 `R1_TTS_VOICE`（默认 `alloy`）、`R1_TTS_KEY` |
| **MOSS Live 1.1 全双工** | `MOSS_API_KEY`；可选 `R1_DEFAULT_ENGINE=moss-live`、`MOSS_WS_BASE`、`MOSS_API_BASE` |
| 浏览器唤醒词测试 | 将构建产出的五个 KWS 模型文件放入 `models/kws/`，见 [真机指南](docs/DEVICE.md) |

### 传统模式流式 ASR 引擎与自动降级

传统半双工模式支持 4 种 ASR 后端，可通过环境变量 `R1_ASR_BACKEND` 或控制台「语音识别引擎」下拉框随时切换：

| 后端标识 | 引擎与形态 | 端点检测 | 说明 |
| --- | --- | --- | --- |
| `desktop-r2t2`（默认） | 桌面 GPU `Confucius4-R2T2-1.7B` 流式（BF16 CUDA Graph，可选 `DESKTOP_ASR_QUANT=int8`） | 无 Silero VAD（160 ms 分片 + 自适应环境底噪判停） | 单实例回环 `127.0.0.1:9881` + 零显存反向通道 `/pc/asr-v1` |
| `desktop-qwen3` | 桌面 GPU `Qwen3-ASR` / `Confucius4-R2T2` 整句 | Silero VAD 切句 | 桌面 GPU 离线整句兼容/回退模式 |
| `x-asr-cpu` | 网关本机 / NAS CPU `X-ASR 480ms int8` 流式 | 无 Silero VAD（Transducer 内置端点检测） | 默认 `num_threads=2`，低功耗 CPU 友好 |
| `sensevoice-cpu` | 网关本机 `SenseVoice` 离线整句 | Silero VAD 切句 | 经典传统链路回退选项 |

- **自动降级链路**：默认按 `desktop-r2t2 → x-asr-cpu → sensevoice-cpu` 自动故障切换。逐句锁定后端，桌面 GPU 离线或单句中途断连时，网关会将当前句已采集的完整 PCM 自动重放至本地引擎，不会丢失前半句语音；GPU 恢复后下一句自动切回。
- **桌面 GPU 快速接入**：在网关运行 `python setup_r1.py --init-asr`（新初始化时已自动生成 `private/asr`），将 `private/{gateway.pem,host.txt,asr}` 复制到 GPU 电脑并安装独立依赖 `asr_gpu/requirements-gpu.txt` 后，依次启动 `./asr_gpu/start-asr-gpu.ps1` 与 `./asr_gpu/start-desktop-bridge.ps1`（完整步骤见 [部署指南](docs/DEVICE.md) 第 6 节）。网关主环境 `requirements.txt` 保持轻量，无需安装 PyTorch。

PowerShell 示例：

```powershell
# 传统串联：本地或自建 OpenAI 兼容 SSE 对话 + Edge TTS
$env:R1_CHAT_URL = 'http://127.0.0.1:8000/v1/chat/completions'
$env:R1_CHAT_MODEL = 'your-local-model'
$env:R1_EDGE_TTS = '1'

# 可选：同时启用 MOSS Live 1.1 全双工（控制台可随时热切换）
# $env:MOSS_API_KEY = 'your-moss-api-key'

.\.venv\Scripts\python.exe r1_server.py
```

## 项目边界与安全设计

- **严格本地优先**：默认回声模式 + 本地 WAV 曲库零外发；远程服务仅在你显式设置环境变量后启用。
- **最小权限与无明文配对**：网关仅允许绑定回环或私有 IPv4，管理员令牌（`private/admin`）、音箱令牌（`private/pair`）与桌面 ASR 反向通道令牌（`private/asr`）三者完全独立；R1 v2.0 配对采用临时 RSA-OAEP 加密交换，设备令牌不落盘到外部存储；桌面 GPU 引擎仅绑定 `127.0.0.1` 回环，经 TLSv1.2+ 自签名证书固定（禁止重定向）反向接入 `/pc/asr-v1`。
- **受限工具集**：MOSS Live 仅暴露四个本地安全工具（`r1_volume` 调音量、`r1_music` 控本地 WAV 曲库、`r1_time` 查服务器时间、`r1_exit` 播完告别语后退回待机），不执行任何远程脚本或外部账号操作。
- **不存聊天记录**：消息仅保留在当前会话内存中，断线/重置即清空。

## 测试

```sh
python -m unittest discover -s tests -v
```

测试完全离线运行（回环 TLS、临时证书、模拟 SSE 与 WebSocket 服务端），覆盖：鉴权与配置校验、桌面 GPU 流式 ASR 协议（`ready:asr2` / `sid` 隔离 / `stream.error` / 上下文防复读 / 滚动窗口裁剪）、X-ASR 流式刷新与热重配、逐句故障切换重放与自适应环境底噪判停、传统半双工 SSE 流式与逐句 TTS、`MossLiveClient` 握手/429 退避重试/工具去重、`MossBridge` chunk 级打断上报/防漏答保活/幂等完成/延迟休眠排空/本地工具（含 `r1_exit`）、全双工与传统半双工热切换及 3D 模拟器实时生命周期。

## 目录结构

- `r1_server.py`：HTTPS/WSS 网关入口、双引擎与 ASR 后端环境变量校验、`/pc/asr-v1` 反向通道鉴权、连接重入平滑踢旧与优雅停机
- `r1/session.py`、`r1/audio.py`、`r1/asr_link.py`、`r1/voice_guards.py`、`r1/denoiser.py`：传统串联与 MOSS Live 双引擎会话调度、无 VAD 流式 ASR（`desktop-r2t2` / `x-asr-cpu`）与传统 VAD 回退、桌面反向通道协议、回声/打断/防复读守卫及可选流式神经降噪（DPDFNet2 / GTCRN）
- `asr_gpu/`：`asr_server.py`（桌面 GPU `Confucius4-R2T2-1.7B` / `Qwen3-ASR` CUDA Graph 单实例服务）、`desktop_asr.py`（零显存反向 WS 桥接）、`start-asr-gpu.ps1`、`start-desktop-bridge.ps1` 与 `requirements-gpu.txt`
- `r1/tts.py`：Markdown 清洗、流式断句、Edge TTS 与 OpenAI 兼容 `/v1/audio/speech`
- `r1/moss_client.py`、`r1/moss_bridge.py`：MOSS-Live-1.1 全双工客户端与音箱/模拟器桥接层
- `r1/dashboard.py`、`r1/console/`：管理控制台 API、双引擎切换 UI 与 3D 浏览器模拟器
- `r1/Speaker.java`、`r1/RefEcho.java`、`r1/ArrayRecorder.java`、`r1/Uni4micHalJNI.java`、`r1/build.ps1`、`r1/install.ps1`、`r1/array-start.sh`：R1 Android 5.1 客户端源码、静态 JNI 构建脚本、3448 兼容安装/配对脚本与 4 麦硬件 AEC 辅助脚本
- `.env.example`、`deploy/systemd/voice-r1.service.example`、`deploy/systemd/voice-r1-array.service.example`、`docs/DEVICE.md`：环境变量模板、Linux/NAS `systemd` 守护单元模板与真机部署指南

本项目为非官方社区项目，代码采用 [MIT](LICENSE)；第三方组件、模型与宣传短片的许可边界见 [NOTICE.md](NOTICE.md)。
