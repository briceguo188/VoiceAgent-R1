"""Shared R1 and simulator protocol (Traditional streaming pipeline)."""
import asyncio
import json
import re
import secrets
import time

import numpy as np
from aiohttp import ClientSession, ClientTimeout, WSMsgType

from .audio import samples
from .tts import pop_ready_clause, synthesize_edge_pcm, synthesize_openai_pcm

_VOLUME_ABS_RE = re.compile(r"音量(?:调到|设置为|调至)?\s*(100|\d{1,2})%?[。！]?")
_MUSIC_CMD_MAP = {
    "暂停音乐": "pause", "暂停播放": "pause", "暂停": "pause",
    "继续播放": "play", "继续音乐": "play", "恢复播放": "play",
    "下一首": "next", "切歌": "next",
    "上一首": "previous",
    "停止播放": "stop", "停止音乐": "stop",
}


class Runtime:
    def __init__(
        self,
        models,
        tracks,
        chat_url="",
        model="",
        api_key="",
        online_tts=False,
        *,
        tts_url="",
        tts_model="",
        tts_voice="alloy",
        tts_key="",
    ):
        self.models = models
        self.tracks = tracks
        self.chat_url, self.model, self.api_key = chat_url, model, api_key
        self.online_tts = online_tts
        self.tts_url = tts_url
        self.tts_model = tts_model
        self.tts_voice = tts_voice
        self.tts_key = tts_key
        self.device = None
        self.settings = {
            "speaker_enabled": False,
            "speaker_threshold": 0.58,
            "vad_threshold": 0.5,
            "vad_silence_s": 0.55,
            "edge_voice": "zh-CN-XiaoxiaoNeural",
        }

    @property
    def tts_ready(self) -> bool:
        return bool(self.online_tts or self.tts_url)

    async def speak(self, text: str) -> bytes:
        snippet = (text or "")[:500]
        if self.tts_url:
            async with asyncio.timeout(30):
                return await synthesize_openai_pcm(
                    snippet,
                    self.tts_url,
                    self.tts_model,
                    self.tts_voice,
                    api_key=self.tts_key,
                )
        if not self.online_tts:
            raise ValueError("TTS disabled")
        async with asyncio.timeout(30):
            return await synthesize_edge_pcm(snippet, voice=self.settings["edge_voice"])

    async def reply(self, messages) -> str:
        chunks = []
        async for delta in self.stream_reply(messages):
            chunks.append(delta)
        return "".join(chunks).strip()[:1000]

    async def stream_reply(self, messages):
        if not self.chat_url:
            yield "本地回声：" + messages[-1]["content"]
            return
        headers = {"Authorization": "Bearer " + self.api_key} if self.api_key else {}
        payload = {"model": self.model, "messages": messages, "max_tokens": 320, "stream": True}
        async with ClientSession(timeout=ClientTimeout(total=45), trust_env=False) as client:
            async with client.post(self.chat_url, headers=headers, json=payload, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError("Chat service unavailable")
                ctype = (response.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in ctype:
                    emitted = 0
                    async for raw_line in response.content:
                        line = raw_line.decode("utf-8", errors="ignore").strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            obj = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        delta = (choices[0].get("delta") or {}).get("content")
                        if isinstance(delta, str) and delta:
                            remaining = 1000 - emitted
                            if remaining <= 0:
                                break
                            piece = delta[:remaining]
                            emitted += len(piece)
                            yield piece
                    if emitted == 0:
                        raise ValueError("Empty reply")
                    return
                body = await response.json()
                answer = body["choices"][0]["message"]["content"]
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("Empty reply")
                yield answer.strip()[:1000]


class Session:
    def __init__(self, ws, runtime, browser=False):
        self.ws = ws
        self.rt = runtime
        self.browser = browser
        self.task = self.vad = self.play_id = None
        self.until = 0
        self.messages = []
        self.mic_mode = ""
        self.array_gain = 4.0
        self._superseded = False

    async def emit(self, kind, **data):
        await self.ws.send_json({"type": kind, **data})

    async def cancel(self, reason=""):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.play_id and not self.ws.closed:
            extra = {"reason": reason} if reason else {}
            await self.emit("speech.cancel", **extra)
        self.play_id = self.vad = None

    async def _stream_audio_clauses(self, turn_id: str, clauses_q: asyncio.Queue):
        started = False
        while True:
            clause = await clauses_q.get()
            if clause is None:
                break
            pcm = await self.rt.speak(clause)
            if not pcm:
                continue
            if not started:
                self.play_id = turn_id
                await self.emit("speech.start", play_id=turn_id)
                started = True
            for offset in range(0, len(pcm), 8192):
                await self.ws.send_bytes(pcm[offset:offset + 8192])
                await asyncio.sleep(0)
        if started:
            await self.emit("speech.stream_done", play_id=turn_id)
        return started

    async def recognize(self, audio):
        models = self.rt.models
        if not models.asr_ready:
            await self.emit("error", message="未配置 SenseVoice，可直接输入文字。")
            return
        start = time.monotonic()
        text = await asyncio.to_thread(models.transcribe, audio)
        if not text:
            await self.emit("input.ignored")
            if not self.browser:
                await self.emit("music.duck", duck=False)
        elif self.browser:
            name = None
            if self.rt.settings["speaker_enabled"] and models.members:
                vector = await asyncio.to_thread(models.embedding, audio)
                name = models.identify(vector, self.rt.settings["speaker_threshold"])
            await self.emit("draft", text=text, speaker=name, asr_ms=round((time.monotonic() - start) * 1000))
        else:
            await self.respond(text[:500])

    async def respond(self, text):
        turn_id = secrets.token_hex(8)
        if self.browser:
            await self.emit("input.finalized", text=text)

        stripped = text.strip().rstrip("。！!？?")
        volume = _VOLUME_ABS_RE.fullmatch(text)
        music_act = _MUSIC_CMD_MAP.get(stripped) if not self.browser else None

        if volume:
            await self.emit("volume", mode="absolute", value=int(volume[1]))
            answer = "音量已设为百分之" + volume[1] + "。"
            if self.browser:
                await self.emit("assistant.done", turn_id=turn_id, text=answer)
            if self.rt.tts_ready:
                q: asyncio.Queue = asyncio.Queue()
                await q.put(answer)
                await q.put(None)
                if not await self._stream_audio_clauses(turn_id, q):
                    raise ValueError("No audio")
            elif not self.browser:
                await self.emit("voice.exit")
            return

        if music_act and self.rt.tracks:
            await self.emit("music.control", action=music_act)
            labels = {"pause": "已暂停播放。", "play": "已继续播放。", "next": "已切到下一首。",
                      "previous": "已切到上一首。", "stop": "已停止播放。"}
            answer = labels[music_act]
            if self.rt.tts_ready:
                q = asyncio.Queue()
                await q.put(answer)
                await q.put(None)
                await self._stream_audio_clauses(turn_id, q)
            else:
                await self.emit("voice.exit")
            return

        prompt = {"role": "user", "content": text}
        history = self.messages[-10:] + [prompt]
        tts_enabled = self.rt.tts_ready
        clauses_q: asyncio.Queue = asyncio.Queue()
        synth_task = asyncio.create_task(self._stream_audio_clauses(turn_id, clauses_q)) if tts_enabled else None

        parts: list[str] = []
        tts_buf = ""
        try:
            async for delta in self.rt.stream_reply(history):
                parts.append(delta)
                if self.browser and self.rt.chat_url:
                    await self.emit("assistant.delta", turn_id=turn_id, delta=delta)
                if synth_task is not None:
                    tts_buf += delta
                    while True:
                        clause, tts_buf = pop_ready_clause(tts_buf)
                        if not clause:
                            break
                        await clauses_q.put(clause)
            answer = "".join(parts).strip()[:1000]
            if not answer:
                raise ValueError("Empty reply")
            self.messages = self.messages[-10:] + [prompt, {"role": "assistant", "content": answer}]
            if self.browser:
                await self.emit("assistant.done", turn_id=turn_id, text=answer)
            if synth_task is not None:
                tail_clause, _ = pop_ready_clause(tts_buf, force=True)
                if tail_clause:
                    await clauses_q.put(tail_clause)
                await clauses_q.put(None)
                started = await synth_task
                if not started:
                    raise ValueError("No audio")
            elif not self.browser:
                await self.emit("voice.exit")
        except BaseException:
            if synth_task is not None and not synth_task.done():
                synth_task.cancel()
                await asyncio.gather(synth_task, return_exceptions=True)
            raise

    async def run_turn(self, fn, arg):
        try:
            await fn(arg)
        except Exception:
            self.play_id = None
            if not self.ws.closed:
                await self.emit("error", message="请求失败，请检查模型、接口或语音合成配置。")
        finally:
            if self.browser and not self.ws.closed:
                await self.emit("turn.idle")
            if not self.browser and not self.play_id and self.until:
                self.until = time.monotonic() + 18
                self.vad = None

    def busy(self):
        return self.play_id is not None or (self.task is not None and not self.task.done())

    def _normalize_array_pcm(self, data: bytes) -> bytes:
        if self.mic_mode != "4mic-aec":
            return data
        block = np.frombuffer(data, dtype="<i2")
        if block.size == 0:
            return data
        peak = int(max(abs(int(block.min())), abs(int(block.max()))))
        ceiling = 29000 / max(1, peak)
        self.array_gain = min(ceiling, self.array_gain + 0.04 * (5.0 - self.array_gain))
        return (block.astype(np.float32) * self.array_gain).astype("<i2").tobytes()

    async def frame(self, data):
        models = self.rt.models
        if self.busy():
            return
        if self.browser:
            if data.startswith(b"KWS1"):
                word = ""
                if models.kws_ready:
                    audio = samples(data[4:], maximum=96000)
                    word = await asyncio.to_thread(models.keyword, audio)
                await self.emit("wake.result", unavailable=not models.kws_ready, word=word)
            else:
                self.task = asyncio.create_task(self.run_turn(self.recognize, samples(data)))
        elif time.monotonic() < self.until and 0 < len(data) <= 8192 and not len(data) % 2:
            if not models.vad_ready or not models.asr_ready:
                self.until = 0
                await self.emit("error")
                await self.emit("voice.exit")
                return
            data = self._normalize_array_pcm(data)
            if self.vad is None:
                self.vad = models.vad(self.rt.settings)
            self.vad.accept_waveform(np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768)
            if not self.vad.empty():
                segment = np.array(self.vad.front.samples, dtype=np.float32, copy=True)
                self.vad = None
                self.task = asyncio.create_task(self.run_turn(self.recognize, segment))

    async def command(self, cmd):
        if not isinstance(cmd, dict):
            return
        kind = cmd.get("type")
        if kind == "mic.status" and not self.browser:
            mode = str(cmd.get("mode") or "")
            if mode in ("4mic-aec", "sw-aec", "waiting"):
                self.mic_mode = mode
        elif kind == "playback.ended" and self.play_id and cmd.get("play_id") == self.play_id:
            self.play_id = None
            if self.until:
                self.until = time.monotonic() + 18
        elif not self.browser and kind == "wake":
            await self.cancel(reason="wake")
            self.messages.clear()
            self.until = time.monotonic() + 18
            await self.emit("awake")
        elif not self.browser and kind == "sleep":
            await self.cancel()
            self.messages.clear()
            self.until = 0
            self.vad = None
        elif self.browser and kind == "stop":
            await self.cancel()
            await self.emit("turn.idle")
        elif self.browser and kind == "submit":
            text = cmd.get("text")
            if cmd.get("confirmed") is not True or not isinstance(text, str) or not 1 <= len(text.strip()) <= 500:
                await self.emit("notice", message="请核对并确认要发送的内容")
                return
            await self.cancel()
            self.task = asyncio.create_task(self.run_turn(self.respond, text.strip()))

    async def serve(self, authorized=lambda: True):
        await self.emit("session.ready", rate=24000, kws=self.rt.models.kws_ready, duplex=False)
        try:
            async for msg in self.ws:
                if not authorized():
                    await self.ws.close(code=1008)
                    break
                try:
                    if msg.type == WSMsgType.BINARY:
                        await self.frame(msg.data)
                    elif msg.type == WSMsgType.TEXT:
                        await self.command(json.loads(msg.data))
                except Exception:
                    await self.emit("error", message="请检查音频格式和模型配置。")
        finally:
            await self.cancel()
