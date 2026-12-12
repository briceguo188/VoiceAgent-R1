"""Optional online synthesis, invoked only after owner opt-in."""
import asyncio

import edge_tts
import miniaudio

TARGET_SAMPLE_RATE = 24000


async def synthesize_edge_pcm(
    text: str,
    voice: str = "zh-CN-XiaoxiaoNeural",
    rate: str = "+8%",
) -> bytes:
    """Synthesize text via Edge-TTS and decode to 24kHz mono Int16 PCM in memory."""
    comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    mp3_buf = bytearray()
    async for chunk in comm.stream():
        if chunk.get("type") == "audio":
            mp3_buf.extend(chunk["data"])
    if not mp3_buf:
        return b""

    def _decode() -> bytes:
        decoded = miniaudio.decode(
            bytes(mp3_buf),
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=TARGET_SAMPLE_RATE,
        )
        return bytes(decoded.samples)

    return await asyncio.to_thread(_decode)
