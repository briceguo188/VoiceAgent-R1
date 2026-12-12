# VoiceAgent R1

**让斐讯 R1 负责听和说，让你的电脑或 NAS 负责识别与对话。**

R1 端在本机检测「你好小智」和「小智小智」。唤醒后才通过加密连接发送语音。浏览器里有一台可旋转的虚拟 R1，没有音箱也能先试。

[![出发前，问问小智 · 点击观看 54 秒概念短片](docs/film.jpg)](docs/film.mp4?raw=1)

[观看 / 下载原型短片 · 54 秒 · 1080p60 · MP4](docs/film.mp4?raw=1)

> 短片使用模拟数据展示完整原型，不是开源版的功能清单。此版本没有米家、网易云 / QQ 音乐、Jev、后台任务、长期记忆、历史记录、商业音色及变速。声纹、语音识别与在线合成需要另行配置。视频和封面不在代码 MIT 许可范围内。

| 从哪里开始 | 能做什么 | 需要什么 |
| --- | --- | --- |
| 浏览器模拟器 | 旋转 3D 音箱、观察灯效、滑动顶环调整网页音量，确认后发送文字 | Python 和现代浏览器；默认是本地回声，不调用大模型 |
| 语音与声纹 | 麦克风转写、检查草稿、录音或上传 WAV 进行临时声纹匹配、自定义文本试听 | 分别配置 SenseVoice、说话人模型、Edge TTS |
| 实体 R1 | 本机唤醒、语音问答、打断、调节音量、播放本地音乐 | 可安装应用的 R1、下方模型和网关；有声回复须启用 TTS |

## 先用浏览器试

需要 Python 3.11+，建议 3.12。以下命令在项目根目录执行。Windows PowerShell：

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

1. 打开 [本机控制台](https://127.0.0.1:8443/console)。初次生成的是自签名证书。核对初始化时显示的 SHA-256 指纹，按系统或浏览器的证书管理流程仅信任自己的网关。不要关闭 TLS 校验。麦克风需要可信的 HTTPS 上下文。
2. 在本机用文本编辑器读取 `private/admin`，作为管理令牌登录。它不是设备配对密钥。不要将其放在网址、命令行参数或截图里。
3. 选择「模拟器 → 连接模拟器」，输入一句话，点「核对并发送」。出现「本地回声」即表示往返链路可用。试试「音量30」。模拟器不会调节实体音箱。
4. 如果准备直接接入真机，请在**首次初始化**时把 `setup_r1.py` 那一步换成 [真机指南](docs/DEVICE.md) 的局域网命令。已有 `private/` 时脚本拒绝覆盖。

## 按需开启语音和对话

默认不会请求外部推理服务。选择你信任的模型，确认权重和服务的使用条款后，再按下表放入文件并重启网关。模型路径相对于仓库根目录。

| 能力 | 文件或开关 |
| --- | --- |
| 浏览器转写、真机语音识别 | [SenseVoice Small 的 sherpa-onnx 版本](https://k2-fsa.github.io/sherpa/onnx/sense-voice/pretrained.html)，同一版本的 `models/sensevoice/model.int8.onnx` 和 `models/sensevoice/tokens.txt` |
| 实体音箱说话检测 | [Silero VAD](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/index.html) → `models/silero_vad.onnx` |
| 可选声纹 | [sherpa-onnx 模型](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/index.html)中的 3D-Speaker ERes2NetV2 16 kHz 说话人嵌入模型，重命名为 `models/speaker.onnx`。在「语音与声纹」启用，使用本人同意的样本，匹配结果只供模拟器参考 |
| 可选浏览器唤醒词测试 | 从本机构建目录复制五个文件，见 [真机指南](docs/DEVICE.md)。不影响模拟器手动连接 |
| 有声回复与试听 | 在启动网关的进程中设 `R1_EDGE_TTS=1`。通过 edge-tts 把回复或试听文本发给微软，依赖网络和服务可用性 |
| 可选智能对话 | 同时设 `R1_CHAT_URL` 和 `R1_CHAT_MODEL`。前者是兼容 Chat Completions 的完整地址，后者是模型标识。鉴权令牌通过进程环境变量 `R1_CHAT_KEY` 注入，不放在 URL 或源码中。只允许 HTTPS，或本机回环 HTTP |

例如，已在同一电脑启动兼容的推理服务时，在 **PowerShell 当前窗口**中配置后再启动网关。按实际服务更改地址与模型标识。不设聊天接口也能测试回声。

```powershell
$env:R1_CHAT_URL = 'http://127.0.0.1:8000/v1/chat/completions'
$env:R1_CHAT_MODEL = 'your-local-model'
# 按需启用：回复或试听文字会发送给微软
# $env:R1_EDGE_TTS = '1'
.\.venv\Scripts\python.exe r1_server.py
```

## 项目边界

- **本地处理**：唤醒、VAD、转写和声纹计算使用本机或自建网关。不开外部服务时，不会向云端推送音频或文字。浏览器录音需主动操作，转写草稿要确认才进入对话。
- **临时状态**：网关不主动保存录音、聊天历史或声纹文件。声纹特征、别名与设置保存在进程内，重启清空。模拟器断开时清除网关的对话上下文，当前页面可见的消息在离开模拟器后清除；真机重新唤醒或休眠时清除。对话接口启用后，每次最多附带最近五轮上下文。外部服务的处理和留存不受本项目控制。
- **受限控制**：仅提供音量和本地音乐等固定协议命令，不会执行模型返回的脚本、访问家庭账号或操作其他设备。声纹不能用于身份验证。
- **网络**：只在可信内网运行，不做公网端口映射。音箱与管理员使用两个独立的随机密钥。详细的配对、证书轮换和部署限制见 [真机指南](docs/DEVICE.md)。

## 开发与测试

```sh
python -m unittest discover -s tests -v
```

测试使用回环地址、临时证书和合成 PCM，覆盖管理会话、模拟器确认、设备鉴权、音量、音乐流与模拟语音回传。不会访问真实音箱或调用在线模型。通过这些测试不等于验证了特定固件的拾音、回声消除或唤醒率。

- `r1_server.py`：HTTPS、WSS、播放流与鉴权
- `r1/audio.py`、`r1/session.py`、`r1/tts.py`：语音处理、会话与合成
- `r1/dashboard.py`、`r1/console/`：控制台 API 与浏览器界面
- `r1/Speaker.java`、`r1/Boot.java`：Android 客户端

本项目为非官方社区项目，与斐讯及片中出现的第三方服务无隶属关系。代码采用 [MIT](LICENSE)；图标、模型、相关依赖及宣传素材的授权边界见 [第三方说明](NOTICE.md)。
