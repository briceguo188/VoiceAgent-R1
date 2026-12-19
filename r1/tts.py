"""Optional TTS backends: Edge-TTS and OpenAI-compatible /v1/audio/speech."""
import asyncio
import re

import edge_tts
import miniaudio
from aiohttp import ClientSession, ClientTimeout

TARGET_SAMPLE_RATE = 24000

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_CODE_RE = re.compile(r"```.*?```", re.S)
_MD_SYMBOL_RE = re.compile(r"[`*_~#>]+")
_CLAUSE_SPLIT_RE = re.compile(r"([。！？!?；;\n]+)")
_COMMA_SPLIT_RE = re.compile(r"([，,、：:]+)")


def strip_markdown_for_speech(text: str) -> str:
    """Strip basic Markdown syntax so TTS speaks natural prose."""
    cleaned = _MD_CODE_RE.sub(" ", text or "")
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _MD_SYMBOL_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def split_clauses(text: str, *, min_len: int = 6, max_len: int = 80) -> list[str]:
    """Split text into speakable clauses for low-latency streaming synthesis."""
    cleaned = strip_markdown_for_speech(text)
    if not cleaned:
        return []
    parts = _CLAUSE_SPLIT_RE.split(cleaned)
    raw: list[str] = []
    for idx in range(0, len(parts), 2):
        seg = parts[idx].strip()
        punct = parts[idx + 1].strip() if idx + 1 < len(parts) else ""
        if seg or punct:
            raw.append(seg + punct)
    out: list[str] = []
    buf = ""
    for item in raw:
        if len(item) > max_len:
            subparts = _COMMA_SPLIT_RE.split(item)
            for j in range(0, len(subparts), 2):
                s = subparts[j].strip()
                p = subparts[j + 1].strip() if j + 1 < len(subparts) else ""
                piece = s + p
                if not piece:
                    continue
                if buf and len(buf) + len(piece) > max_len:
                    out.append(buf.strip())
                    buf = piece
                else:
                    buf += piece
                if len(buf) >= min_len and p:
                    out.append(buf.strip())
                    buf = ""
            continue
        if buf and len(buf) + len(item) > max_len:
            out.append(buf.strip())
            buf = item
        else:
            buf += item
        if len(buf) >= min_len:
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def pop_ready_clause(buffer: str, *, min_len: int = 6, force: bool = False) -> tuple[str, str]:
    """Pop one complete speakable clause from a streaming LLM text buffer."""
    if not buffer:
        return "", ""
    if force:
        return strip_markdown_for_speech(buffer), ""
    m = _CLAUSE_SPLIT_RE.search(buffer)
    if m and m.end() >= min_len:
        head = strip_markdown_for_speech(buffer[:m.end()])
        tail = buffer[m.end():]
        if head:
            return head, tail
    if len(buffer) >= 28:
        cm = _COMMA_SPLIT_RE.search(buffer, pos=min_len)
        if cm:
            head = strip_markdown_for_speech(buffer[:cm.end()])
            tail = buffer[cm.end():]
            if head:
                return head, tail
    return "", buffer


def _decode_audio_to_pcm24k(audio_bytes: bytes) -> bytes:
    decoded = miniaudio.decode(
        audio_bytes,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=TARGET_SAMPLE_RATE,
    )
    return bytes(decoded.samples)


async def synthesize_edge_pcm(
    text: str,
    voice: str = "zh-CN-XiaoxiaoNeural",
    rate: str = "+8%",
) -> bytes:
    """Synthesize text via Edge-TTS and decode to 24kHz mono Int16 PCM in memory."""
    clean = strip_markdown_for_speech(text)
    if not clean:
        return b""
    comm = edge_tts.Communicate(text=clean, voice=voice, rate=rate)
    mp3_buf = bytearray()
    async for chunk in comm.stream():
        if chunk.get("type") == "audio":
            mp3_buf.extend(chunk["data"])
    if not mp3_buf:
        return b""
    return await asyncio.to_thread(_decode_audio_to_pcm24k, bytes(mp3_buf))


async def synthesize_openai_pcm(
    text: str,
    url: str,
    model: str,
    voice: str,
    api_key: str = "",
    speed: float = 1.0,
) -> bytes:
    """Synthesize text via any OpenAI-compatible /v1/audio/speech endpoint."""
    clean = strip_markdown_for_speech(text)
    if not clean:
        return b""
    headers = {"Authorization": "Bearer " + api_key} if api_key else {}
    payload = {
        "model": model,
        "input": clean,
        "voice": voice,
        "response_format": "pcm",
        "speed": speed,
    }
    async with ClientSession(timeout=ClientTimeout(total=30), trust_env=False) as client:
        async with client.post(url, headers=headers, json=payload, allow_redirects=False) as resp:
            if resp.status != 200:
                raise ValueError(f"Custom TTS unavailable (HTTP {resp.status})")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = await resp.read()
    if not raw:
        return b""
    # Raw PCM16 from OpenAI-compatible endpoints is typically 24kHz mono Int16LE.
    if "audio/pcm" in ctype or "application/octet-stream" in ctype or (not ctype and len(raw) % 2 == 0):
        return raw if len(raw) % 2 == 0 else raw[:-1]
    return await asyncio.to_thread(_decode_audio_to_pcm24k, raw)
