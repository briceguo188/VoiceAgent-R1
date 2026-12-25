"""R1 reverse ASR channel supporting BOTH legacy one-shot (ASR1) and true streaming (STM1/R2T2).

No audio is written to disk or logged.
"""
from __future__ import annotations

import asyncio
import re
import secrets
import time
from typing import Awaitable, Callable

import numpy as np
from aiohttp import WSMsgType, web

from .audio import AsrResult

MAX_SAMPLES = 16000 * 30
PREFIX_ONESHOT = b"ASR1"
PREFIX_STREAM = b"STM1"


class DesktopStreamHandle:
    """Single active streaming utterance bound to the paired desktop R2T2 engine."""

    def __init__(
        self,
        parent: DesktopAsr,
        sid: str,
        on_delta: Callable[[dict], Awaitable[None]] | None = None,
        on_error: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.parent = parent
        self.sid = sid
        self.sid_bytes = bytes.fromhex(sid)
        self.on_delta = on_delta
        self.on_error = on_error
        self.final_future: asyncio.Future[dict | None] = asyncio.get_running_loop().create_future()
        self.closed = False
        self.failed = False
        self.latest_text = ""
        self.latest_fixed = ""
        self.trailing_silent_ms = 0
        self.last_asr_ms = 0

    def _fail(self, reason: str) -> None:
        self.failed = True
        self.closed = True
        if not self.final_future.done():
            self.final_future.set_result(None)
        if self.parent.stream_active is self:
            self.parent.stream_active = None
        if self.on_error is not None:
            try:
                asyncio.create_task(self.on_error(reason))
            except RuntimeError:
                pass

    async def feed_pcm16(self, raw_pcm16: bytes, timeout: float = 0.8) -> bool:
        if self.closed or self.failed or not raw_pcm16 or not self.parent.streaming_available:
            return False
        if self.parent.stream_active is not self:
            return False
        try:
            async with asyncio.timeout(timeout):
                await self.parent.ws.send_bytes(PREFIX_STREAM + self.sid_bytes + raw_pcm16)
            return True
        except Exception:
            self._fail("send_timeout")
            return False

    async def finish(self, timeout: float = 2.0) -> dict | None:
        """Finish stream and await explicit final from GPU.

        Returns:
          - ``{"ok": True, "text": ..., "asr_ms": ...}`` on valid GPU final (even if text == "")
          - ``None`` on transport error / disconnect / timeout so caller can fallback locally
        """
        if self.failed:
            return None
        if self.closed:
            return self.final_future.result() if self.final_future.done() else None
        self.closed = True
        if self.parent.stream_active is self and self.parent.streaming_available:
            try:
                async with asyncio.timeout(timeout):
                    await self.parent.ws.send_json({"op": "stream.finish", "sid": self.sid})
                    res = await self.final_future
                return res
            except Exception:
                self.failed = True
                return None
            finally:
                if self.parent.stream_active is self:
                    self.parent.stream_active = None
        if self.parent.stream_active is self:
            self.parent.stream_active = None
        return None

    async def cancel(self, timeout: float = 0.5) -> None:
        if self.closed:
            return
        self.closed = True
        if not self.final_future.done():
            self.final_future.set_result(None)
        if self.parent.stream_active is self:
            self.parent.stream_active = None
            if self.parent.ws is not None and not self.parent.ws.closed:
                try:
                    async with asyncio.timeout(timeout):
                        await self.parent.ws.send_json({"op": "stream.cancel", "sid": self.sid})
                except Exception:
                    pass


class DesktopAsr:
    def __init__(self) -> None:
        self.ws = None
        self.ready = False
        self.supports_streaming = False
        self.model_label = ""
        self.is_r2t2 = False
        self.quant = ""
        self.active = None
        self.stream_active: DesktopStreamHandle | None = None
        self.oneshot_cooldown = 0.0
        self.stream_cooldown = 0.0
        self._lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        return (
            self.ready
            and self.ws is not None
            and not self.ws.closed
            and time.monotonic() >= self.oneshot_cooldown
        )

    @property
    def streaming_available(self) -> bool:
        return (
            self.ready
            and self.supports_streaming
            and self.ws is not None
            and not self.ws.closed
            and time.monotonic() >= self.stream_cooldown
        )

    async def shutdown(self, app=None) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.close(code=1001)

    @staticmethod
    def _clean_text_valid(phrase: object, *, max_len: int = 640) -> bool:
        return (
            isinstance(phrase, str)
            and len(phrase) <= max_len
            and not any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in phrase)
        )

    async def handle(self, request):
        # Middleware already required the ASR-specific bearer over the existing TLS listener.
        if self.ws is not None:
            raise web.HTTPConflict()
        ws = web.WebSocketResponse(heartbeat=6, max_msg_size=8192, compress=False)
        self.ws = ws
        try:
            await ws.prepare(request)
            hello = await ws.receive(timeout=4)
            if hello.type != WSMsgType.TEXT or hello.data not in ("ready:asr1", "ready:asr2"):
                return ws
            self.supports_streaming = (hello.data == "ready:asr2")
            self.is_r2t2 = self.supports_streaming
            self.model_label = ""
            self.quant = ""
            self.ready = True
            self.oneshot_cooldown = 0.0
            self.stream_cooldown = 0.0
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                data = msg.json()
                if not isinstance(data, dict):
                    break

                # Streaming events & metadata (ready:asr1 / ready:asr2)
                if "op" in data:
                    op = data.get("op")
                    # Optional capability/model metadata frame has no sid
                    if op == "stream.hello":
                        model = data.get("model", "")
                        quant = data.get("quant", "")
                        if self._clean_text_valid(model, max_len=128):
                            self.model_label = model.strip()
                        if self._clean_text_valid(quant, max_len=32):
                            self.quant = quant.strip()
                        if isinstance(data.get("is_r2t2"), bool):
                            self.is_r2t2 = data["is_r2t2"]
                        continue

                    sid = data.get("sid")
                    if not isinstance(sid, str) or not re.fullmatch("[a-f0-9]{32}", sid):
                        break
                    h = self.stream_active
                    if h is None or not secrets.compare_digest(sid, h.sid):
                        continue
                    if op == "stream.delta":
                        text = data.get("text", "")
                        fixed = data.get("fixed", "")
                        if not self._clean_text_valid(text) or not self._clean_text_valid(fixed):
                            break
                        h.latest_text = text.strip()
                        h.latest_fixed = fixed.strip()
                        h.trailing_silent_ms = int(data.get("trailing_silent_ms") or 0)
                        h.last_asr_ms = int(data.get("asr_ms") or 0)
                        if h.on_delta is not None:
                            try:
                                await h.on_delta(data)
                            except Exception:
                                pass
                    elif op == "stream.final":
                        text = data.get("text", "")
                        if not self._clean_text_valid(text):
                            break
                        h.latest_text = text.strip()
                        h.last_asr_ms = int(data.get("asr_ms") or 0)
                        if not h.final_future.done():
                            h.final_future.set_result(
                                {"ok": True, "text": h.latest_text, "asr_ms": h.last_asr_ms}
                            )
                    elif op == "stream.error":
                        reason = str(data.get("reason") or "remote_error")
                        h._fail(reason)
                    continue

                # Legacy one-shot response (ready:asr1 / ASR1)
                if set(data) != {"id", "text"}:
                    break
                ident, phrase = data["id"], data["text"]
                if not isinstance(ident, str) or not re.fullmatch("[a-f0-9]{32}", ident):
                    break
                if not self._clean_text_valid(phrase):
                    break
                if self.active and secrets.compare_digest(ident, self.active[0]):
                    waiter = self.active[1]
                    if not waiter.done():
                        waiter.set_result(phrase.strip())
                del data, phrase, msg
        except (TimeoutError, ValueError, ConnectionError):
            pass
        finally:
            self.ready = False
            self.supports_streaming = False
            self.is_r2t2 = False
            self.model_label = ""
            self.quant = ""
            self.ws = None
            if self.active and not self.active[1].done():
                self.active[1].set_result(None)
            if self.stream_active is not None:
                h = self.stream_active
                h._fail("ws_closed")
        return ws

    async def start_stream(
        self,
        *,
        context: str = "",
        language: str = "",
        chunk_ms: int = 160,
        lookahead_ms: int = 160,
        unfixed_token_num: int = 1,
        on_delta: Callable[[dict], Awaitable[None]] | None = None,
        on_error: Callable[[str], Awaitable[None]] | None = None,
        timeout: float = 0.8,
    ) -> DesktopStreamHandle | None:
        if not self.streaming_available:
            return None
        if self.stream_active is not None:
            await self.stream_active.cancel()
        sid = secrets.token_bytes(16).hex()
        handle = DesktopStreamHandle(self, sid, on_delta=on_delta, on_error=on_error)
        self.stream_active = handle
        try:
            async with asyncio.timeout(timeout):
                await self.ws.send_json({
                    "op": "stream.start",
                    "sid": sid,
                    "context": context[:1024],
                    "language": language[:32],
                    "chunk_ms": int(chunk_ms),
                    "lookahead_ms": int(lookahead_ms),
                    "unfixed_token_num": int(unfixed_token_num),
                })
            return handle
        except Exception:
            if self.stream_active is handle:
                self.stream_active = None
            handle.failed = True
            handle.closed = True
            self.stream_cooldown = time.monotonic() + 3
            return None

    @staticmethod
    def budget(sec: float) -> float:
        return min(2.2, 0.85 + 0.05 * sec)

    async def transcribe(self, samples: np.ndarray, hotwords: dict[str, str] | None = None) -> AsrResult | None:
        if not self.available or not 800 <= samples.size <= MAX_SAMPLES:
            return None
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=0.6)
        except TimeoutError:
            return None
        try:
            if not self.available or self.active is not None:
                return None
            start = time.monotonic()
            ident = secrets.token_bytes(16)
            waiter: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
            self.active = (ident.hex(), waiter)
            try:
                sec = samples.size / 16000.0
                if samples.ndim != 1 or not np.all(np.isfinite(samples)):
                    return None
                audio = np.clip(samples * 32768.0, -32768, 32767).astype("<i2").tobytes()
                async with asyncio.timeout(self.budget(sec)):
                    await self.ws.send_bytes(PREFIX_ONESHOT + ident + audio)
                    text = await waiter
                if not text:
                    return None
                clean = text
                for src, dst in (hotwords or {}).items():
                    if src and dst:
                        clean = clean.replace(src, dst)
                return AsrResult(
                    text=clean,
                    raw_text=text,
                    emotion=None,
                    emotion_raw="QWEN3_OK",
                    language="zh",
                    event="SPEECH",
                    elapsed_ms=round((time.monotonic() - start) * 1000),
                    seg_sec=sec,
                    seg_rms=float(np.sqrt(np.mean(samples * samples))),
                    seg_peak=float(np.max(np.abs(samples))),
                )
            except Exception:
                # One-shot failure only cools down one-shot path; never interrupts live streaming
                self.oneshot_cooldown = time.monotonic() + 5
                return None
            finally:
                if not waiter.done():
                    waiter.cancel()
                self.active = None
        finally:
            self._lock.release()
