"""Shared R1 and simulator protocol without external tools or persistent chat logs."""
import asyncio
import json
import re
import secrets
import time

import numpy as np
from aiohttp import ClientSession, ClientTimeout, WSMsgType

from .audio import samples
from .tts import synthesize_edge_pcm


class Runtime:
    def __init__(self, models, tracks, chat_url="", model="", api_key="", online_tts=False):
        self.models = models
        self.tracks = tracks
        self.chat_url, self.model, self.api_key = chat_url, model, api_key
        self.online_tts = online_tts
        self.device = None
        self.settings = {"speaker_enabled": False, "speaker_threshold": .58,
                         "vad_threshold": .5, "vad_silence_s": .55,
                         "edge_voice": "zh-CN-XiaoxiaoNeural"}

    async def speak(self, text):
        if not self.online_tts:
            raise ValueError("Cloud TTS disabled")
        async with asyncio.timeout(30):
            return await synthesize_edge_pcm(text[:500], voice=self.settings["edge_voice"])

    async def reply(self, messages):
        if not self.chat_url:
            return "本地回声：" + messages[-1]["content"]
        headers = {"Authorization": "Bearer " + self.api_key} if self.api_key else {}
        payload = {"model": self.model, "messages": messages, "max_tokens": 320, "stream": False}
        async with ClientSession(timeout=ClientTimeout(total=30), trust_env=False) as client:
            async with client.post(self.chat_url, headers=headers, json=payload, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError("Chat service unavailable")
                body = await response.json()
                answer = body["choices"][0]["message"]["content"]
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("Empty reply")
                return answer.strip()[:1000]


class Session:
    def __init__(self, ws, runtime, browser=False):
        self.ws = ws
        self.rt = runtime
        self.browser = browser
        self.task = self.vad = self.play_id = None
        self.until = 0
        self.messages = []

    async def emit(self, kind, **data):
        await self.ws.send_json({"type": kind, **data})

    async def cancel(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.play_id and not self.ws.closed:
            await self.emit("speech.cancel")
        self.play_id = self.vad = None

    async def recognize(self, audio):
        models = self.rt.models
        if not models.asr_ready:
            await self.emit("error", message="未配置 SenseVoice，可直接输入文字。")
            return
        start = time.monotonic()
        text = await asyncio.to_thread(models.transcribe, audio)
        if not text:
            await self.emit("input.ignored")
        elif self.browser:
            name = None
            if self.rt.settings["speaker_enabled"] and models.members:
                vector = await asyncio.to_thread(models.embedding, audio)
                name = models.identify(vector, self.rt.settings["speaker_threshold"])
            await self.emit("draft", text=text, speaker=name, asr_ms=round((time.monotonic()-start)*1000))
        else:
            await self.respond(text[:500])

    async def respond(self, text):
        turn_id = secrets.token_hex(8)
        if self.browser:
            await self.emit("input.finalized", text=text)
        volume = re.fullmatch(r"音量(?:调到|设置为|调至)?\s*(100|\d{1,2})%?[。！]?", text)
        if volume:
            await self.emit("volume", mode="absolute", value=int(volume[1]))
            answer = "音量已设为百分之" + volume[1] + "。"
        else:
            prompt = {"role": "user", "content": text}
            answer = await self.rt.reply(self.messages[-10:] + [prompt])
            self.messages = self.messages[-10:] + [prompt, {"role":"assistant", "content":answer}]
        if self.browser:
            await self.emit("assistant.done", turn_id=turn_id, text=answer)
        if not self.rt.online_tts:
            if not self.browser:
                await self.emit("voice.exit")
            return
        pcm = await self.rt.speak(answer)
        if not pcm:
            raise ValueError("No audio")
        self.play_id = turn_id
        await self.emit("speech.start", play_id=turn_id)
        for offset in range(0, len(pcm), 8192):
            await self.ws.send_bytes(pcm[offset:offset + 8192])
            await asyncio.sleep(0)
        await self.emit("speech.stream_done", play_id=turn_id)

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
        if kind == "playback.ended" and self.play_id and cmd.get("play_id") == self.play_id:
            self.play_id = None
            if self.until:
                self.until = time.monotonic() + 18
        elif not self.browser and kind == "wake":
            await self.cancel()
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
        await self.emit("session.ready", rate=24000, kws=self.rt.models.kws_ready)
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
