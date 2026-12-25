# 授权与来源

本项目的自有源代码按 [MIT](LICENSE) 授权。保留 VoiceAgent-Web 共享模块的版权声明。

- 控制台图标 `r1/console/icons.svg` 来自 [Lucide](https://lucide.dev/)。原始许可声明见 [LICENSE-lucide.txt](r1/console/LICENSE-lucide.txt)。控制台的静态音箱示意图为本项目绘制的 SVG。
- Android 构建时引用 [OkHttp](https://github.com/square/okhttp)、[Okio](https://github.com/square/okio)、[Kotlin](https://github.com/JetBrains/kotlin)、[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 及其依赖。请查看各上游发行版本的许可和声明。仓库不分发已签名 APK、JAR、AAR、原生库或模型二进制。
- Python 网关运行依赖见 [requirements.txt](requirements.txt)（含 `aiohttp`、`cryptography`、`numpy`、`sherpa-onnx`、`edge-tts`、`miniaudio`、`websockets`）；可选桌面 GPU 流式识别服务依赖见 [asr_gpu/requirements-gpu.txt](asr_gpu/requirements-gpu.txt)（含 `torch`、`transformers`、`qwen-asr`、`fastapi`、`uvicorn` 及可选 `torchao`），安装后的许可条款见相应软件包。
- 可选在线语音合成（`edge-tts` 或自定义 OpenAI 兼容 TTS）及可选全双工实时语音引擎（MOSS-Live-1.1 API）均需操作者显式配置并自行确认相应服务条款与数据处理政策。
- 唤醒、语音识别、说话检测、降噪与声纹模型分别遵循各自的授权（包括可选的 `Confucius4-R2T2`、`Qwen3-ASR`、`X-ASR` 480ms 流式 Zipformer、`SenseVoice`、`Silero VAD`、`DPDFNet2` / `GTCRN` 等权重）。构建脚本会下载指定的 WenetSpeech 唤醒模型供本地构建；其余权重均由操作者自行从上游获取。发布衍生包前须独立核验权重、运行库与相关声明，不要把项目的 MIT 许可理解为对这些文件的再授权。
- [原型短片](docs/film.mp4?raw=1) 与 [封面](docs/film.jpg) 仅作演示，不在代码 MIT 许可范围。视频中的界面为模拟场景，相关商标、产品和服务名称归各自权利人所有，不代表授权、赞助或正式合作。
