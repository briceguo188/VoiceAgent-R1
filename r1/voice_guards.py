"""Pure-Python + NumPy voice turn-taking guards and transcript filters.

Zero heavy dependencies (stdlib + numpy only). Provides echo suppression,
stop-intent detection, closed-class Chinese backchannel detection,
barge-in classification, ASR degeneration filtering, wake-word mishear
filtering, and PCM16 speech-onset detection.
"""
from __future__ import annotations

import difflib
import re
import unicodedata

import numpy as np

# ---------------------------------------------------------------------------
# Word counting (ignores standalone punctuation)
# ---------------------------------------------------------------------------

_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3400, 0x4DBF),    # CJK Unified Ideographs Extension A
    (0x4E00, 0x9FFF),    # CJK Unified Ideographs
    (0xF900, 0xFAFF),    # CJK Compatibility Ideographs
    (0x3040, 0x30FF),    # Hiragana and Katakana
    (0x31F0, 0x31FF),    # Katakana Phonetic Extensions
    (0xFF66, 0xFF9D),    # Halfwidth Katakana
    (0x20000, 0x2A6DF),  # CJK Unified Ideographs Extension B
    (0x2A700, 0x2B73F),  # CJK Unified Ideographs Extension C
    (0x2B740, 0x2B81F),  # CJK Unified Ideographs Extension D
    (0x2B820, 0x2CEAF),  # CJK Unified Ideographs Extension E
    (0x2CEB0, 0x2EBEF),  # CJK Unified Ideographs Extension F
    (0x2EBF0, 0x2EE5F),  # CJK Unified Ideographs Extension I
    (0x2F800, 0x2FA1F),  # CJK Compatibility Ideographs Supplement
    (0x30000, 0x3134F),  # CJK Unified Ideographs Extension G
    (0x31350, 0x323AF),  # CJK Unified Ideographs Extension H
    (0x323B0, 0x3347F),  # CJK Unified Ideographs Extension J
)


def _is_cjk_word_char(char: str) -> bool:
    """Return True if *char* is a Chinese/Japanese letter (excluding punctuation)."""
    code = ord(char)
    if not any(start <= code <= end for start, end in _CJK_RANGES):
        return False
    return not unicodedata.category(char).startswith("P")


def count_spoken_words(text: str) -> int:
    """Count spoken words: each CJK/kana char = 1 word, each alnum run = 1 word.

    Punctuation and whitespace are ignored.
    """
    if not text:
        return 0
    total = 0
    for token in text.split():
        if not any(_is_cjk_word_char(ch) for ch in token):
            if any(ch.isalnum() for ch in token):
                total += 1
            continue
        in_run = False
        for ch in token:
            if _is_cjk_word_char(ch):
                total += 1
                in_run = False
            elif ch.isalnum():
                if not in_run:
                    total += 1
                    in_run = True
            else:
                in_run = False
    return total


# ---------------------------------------------------------------------------
# Echo detection against spoken assistant clauses
# ---------------------------------------------------------------------------

_ECHO_DROP_RE = re.compile(r"[\s\W_]+")


def normalize_for_echo(text: str) -> str:
    """NFKC normalize, lowercase, and strip punctuation and whitespace."""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).lower()
    return _ECHO_DROP_RE.sub("", s)


def _normalize_with_index(text: str) -> tuple[str, list[int]]:
    """Return (normalized string, mapping from normalized index -> original index)."""
    chars: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text or ""):
        norm_ch = _ECHO_DROP_RE.sub("", unicodedata.normalize("NFKC", ch).lower())
        for c in norm_ch:
            chars.append(c)
            index.append(i)
    return "".join(chars), index


def check_echo_against_clauses(
    asr_text: str,
    spoken_clauses: list[str],
    *,
    min_chars: int = 3,
    share_threshold: float = 0.50,
    residual_min_chars: int = 4,
) -> dict:
    """Check whether *asr_text* is acoustic echo of *spoken_clauses*.

    Returns ``{"is_echo": bool, "share": float, "residual": str}``.
    """
    raw = asr_text or ""
    t, idx = _normalize_with_index(raw)
    if not t:
        return {"is_echo": False, "share": 0.0, "residual": ""}

    # Short questions are exempted from echo classification.
    if len(t) <= 8 and ("?" in raw or "？" in raw):
        return {"is_echo": False, "share": 0.0, "residual": ""}

    ref = normalize_for_echo("".join(spoken_clauses or []))
    if not ref:
        return {"is_echo": False, "share": 0.0, "residual": ""}

    n = len(t)
    if n <= 5:
        if t in ref:
            matched_chars = n
            share = 1.0
            last_end = n
        else:
            return {"is_echo": False, "share": 0.0, "residual": ""}
    else:
        matched = [False] * n
        last_end = 0
        for block in difflib.SequenceMatcher(None, t, ref, autojunk=False).get_matching_blocks():
            if block.size >= 2:
                for k in range(block.a, block.a + block.size):
                    matched[k] = True
                if block.a + block.size > last_end:
                    last_end = block.a + block.size
        matched_chars = sum(matched)
        share = matched_chars / float(n)

    if share >= share_threshold and matched_chars >= min_chars:
        tail_norm_len = n - last_end
        if tail_norm_len >= residual_min_chars and last_end < n:
            residual = raw[idx[last_end]:].strip()
            return {"is_echo": False, "share": share, "residual": residual}
        return {"is_echo": True, "share": share, "residual": ""}

    return {"is_echo": False, "share": share, "residual": ""}


# ---------------------------------------------------------------------------
# Stop / interrupt intent detection
# ---------------------------------------------------------------------------

_SEP = r"[\s、。，,.!！?？…~～・\-—:：;；「」『』\"'()（）]"
_SEP_RE = re.compile(rf"{_SEP}+")

_STOP_FILLERS_ZH = (
    "那个", "那個", "哎呀", "哎", "喂", "嗯", "诶", "欸", "唉", "啊", "呃", "哦",
    "好了", "行了", "对", "對", "好", "行",
)
_STOP_FILLERS_EN = ("hey", "ok", "okay", "oh", "um+", "uh+", "please")
_STOP_FILLER_RE = re.compile(
    rf"^(?:{_SEP}+|(?:{'|'.join(_STOP_FILLERS_ZH)})(?={_SEP}|$)|(?:{'|'.join(_STOP_FILLERS_EN)})(?={_SEP}|$|[^a-z]))",
    re.IGNORECASE,
)

# Compounds starting with 停 that must NOT trigger stop intent.
_TING_COMPOUND = (
    "车車电電机機用留顿頓业業课課水牌放靠产產战戰滞滯歇泊工薪职職摆擺火息格映在线線运運吗嗎"
)
_STOP_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(?:先)?暂停(?:一下|吧|啊)?(?!营业|營業|使用|服务|服務|工作|运行|運行|键|鍵)",
        r"(?:先)?停止(?:播放)?(?:吧|啊|一下)?(?:了(?![吗嗎没沒]))?(?!营业|營業|使用|服务|服務|工作|运行|運行|更新|供应|供應|销售|銷售|生产|生產|招生|施工|运营|運營|交易|吗|嗎|了[吗嗎没沒])",
        r"(?:先)?停播(?:吧|啊|呀|嘛|一下)?(?:了(?![吗嗎没沒]))?(?![吗嗎没沒]|了[吗嗎没沒])",
        rf"(?:先)?停(?:{_SEP}*停)*(?:一下|下来|下來|下|住|吧|啊|呀|嘛)?(?:了(?![吗嗎没沒]))?(?![{_TING_COMPOUND}止播]|了[吗嗎没沒])",
        rf"(?:先)?(?:别|別|不要|甭)(?:再)?(?:说话|說話|讲话|講話|说|說|讲|講|念|播|查|找|搜)(?:了|啦|(?={_SEP}|$))",
        r"不用(?:再)?(?:说|說|讲|講|念|播|查|找|搜)(?:了|啦)",
        r"等一下|等一等|等等+",
        rf"(?:等下|等会儿?|等會兒?|稍等(?:一下)?)(?={_SEP}|$|一下)",
        r"闭嘴|閉嘴|安静一下|安靜一下",
        r"算了(?!一|账|帳|出|好|算)",
        r"退下(?:吧|啊)?",
        r"(?:不对|不對)(?!劲|勁|称|稱|号|號|等|比|立|账|帳|题|題)",
        r"打住",
        r"(?:够了|夠了)(?![吗嗎没沒])",
        r"不用了|不要了|不需要了|不想听了|不想聽了",
        r"stop(?![a-z])(?! (?:sign|by|at|on|over|light|watch)\b)(?:(?: it| that| talking| there| now| please)\b)*",
    )
)

_STOP_TAIL_BARE = re.compile(
    r"^(?:" + "|".join((
        r"吧", r"啊", r"呀", r"嘛", r"了", r"啦", r"哈", r"一下", r"吧你",
        r"谢谢", r"謝謝", r"好吗", r"好嗎", r"好不好", r"行吗", r"行嗎",
        r"please", r"thanks", r"thank you", r"right now", r"now", r"it", r"that",
    )) + rf")(?={_SEP}|$)",
    re.IGNORECASE,
)


def _strip_stop_fillers(s: str) -> str:
    while s:
        m = _STOP_FILLER_RE.match(s)
        if not m or not m.group(0):
            return s
        s = s[m.end():]
    return s


def _match_stop_pattern(s: str) -> int | None:
    for pat in _STOP_PATTERNS:
        m = pat.match(s)
        if m and m.end() > 0:
            return m.end()
    return None


def detect_stop_intent(text: str) -> dict:
    """Detect explicit stop/interrupt intent at the start of an utterance.

    Returns ``{"is_stop": bool, "kind": "bare" | "redirect" | None, "rest": str}``.
    """
    s = _strip_stop_fillers(unicodedata.normalize("NFKC", text or "").strip().lower())
    if not s:
        return {"is_stop": False, "kind": None, "rest": ""}

    end = _match_stop_pattern(s)
    if end is None:
        return {"is_stop": False, "kind": None, "rest": ""}

    rest = s[end:]
    while True:
        r = _strip_stop_fillers(rest)
        again = _match_stop_pattern(r) if r else None
        if again is not None:
            rest = r[again:]
            continue
        tail_m = _STOP_TAIL_BARE.match(r) if r else None
        if tail_m is not None:
            rest = r[tail_m.end():]
            continue
        rest = r
        break

    rest = rest.strip()
    if not _SEP_RE.sub("", rest):
        return {"is_stop": True, "kind": "bare", "rest": ""}
    return {"is_stop": True, "kind": "redirect", "rest": rest}


# ---------------------------------------------------------------------------
# Closed-class Chinese backchannel detection
# ---------------------------------------------------------------------------

_NEGATION_CHARS: tuple[str, ...] = ("不", "别", "別", "没", "沒", "非", "错", "錯")
_WH_WORDS: tuple[str, ...] = (
    "谁", "誰", "什么", "什麼", "怎么", "怎麼", "哪", "几", "幾", "啥", "咋", "吗", "嗎", "么", "麼",
)
_BACKCHANNEL_FULL_RE = re.compile(
    r"^[哎诶欸哇额哈呀]*"
    r"(?:(?:继续说|繼續說|继续讲|繼續講|接着讲|接著講|接着说|接著說"
    r"|我在听|我在聽|听着呢|聽著呢|在听|在聽"
    r"|可以|知道|明白|了解"
    r"|对|對|好|行|是|嗯|哦|噢|啊|呃|喔)[的啊呀吧哦噢嘛呢啦嘞了]*)+$"
)


def is_closed_backchannel(text: str) -> bool:
    """Return True if *text* is completely consumed by closed-class Chinese backchannels."""
    norm = normalize_for_echo(text)
    if not norm or len(norm) > 8:
        return False
    if any(neg in norm for neg in _NEGATION_CHARS):
        return False
    if any(wh in norm for wh in _WH_WORDS):
        return False
    return bool(_BACKCHANNEL_FULL_RE.match(norm))


# ---------------------------------------------------------------------------
# Unified barge-in text classifier
# ---------------------------------------------------------------------------

def classify_barge_in_text(
    text: str,
    spoken_clauses: list[str],
    *,
    min_words: int = 3,
) -> dict:
    """Classify user speech overlapping assistant playback.

    Returns ``{"action": "stop" | "echo" | "backchannel" | "interrupt" | "insufficient",
               "residual": str, "word_count": int}``.
    """
    raw = (text or "").strip()
    if not raw:
        return {"action": "insufficient", "residual": "", "word_count": 0}

    stop = detect_stop_intent(raw)
    if stop["is_stop"]:
        return {
            "action": "stop",
            "residual": stop["rest"],
            "word_count": count_spoken_words(raw),
        }

    echo = check_echo_against_clauses(raw, spoken_clauses)
    if echo["is_echo"]:
        return {
            "action": "echo",
            "residual": "",
            "word_count": count_spoken_words(raw),
        }

    residual = echo["residual"]
    target = residual if residual else raw
    if residual:
        stop_tail = detect_stop_intent(target)
        if stop_tail["is_stop"]:
            return {
                "action": "stop",
                "residual": stop_tail["rest"] or target,
                "word_count": count_spoken_words(target),
            }

    wc = count_spoken_words(target)
    if is_closed_backchannel(target):
        return {"action": "backchannel", "residual": residual, "word_count": wc}
    if wc >= min_words:
        return {"action": "interrupt", "residual": residual, "word_count": wc}
    return {"action": "insufficient", "residual": residual, "word_count": wc}


# ---------------------------------------------------------------------------
# ASR degeneration and wake-word mishear filters
# ---------------------------------------------------------------------------

_DEGENERATE_REPEAT_RE = re.compile(r"(.{2,8}?)\1{5,}|(.)\2{9,}", re.S)
_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def is_degenerate_transcript(text: str, seg_sec: float) -> bool:
    """Return True when *text* looks like ASR decoding repetition or runaway hallucination."""
    norm = normalize_for_echo(text)
    if not norm:
        return False
    if _DEGENERATE_REPEAT_RE.search(norm):
        return True
    if seg_sec > 0.3 and len(norm) >= 24:
        han_count = len(_HAN_RE.findall(norm))
        if han_count * 2 >= len(norm) and (len(norm) / float(seg_sec)) > 12.0:
            return True
    return False


_WAKE_MISHEARS = frozenset({"小猪", "小智障", "小志", "小治", "小芝", "你好小猪", "你好小志"})


def is_wake_mishear(text: str) -> bool:
    """Return True if *text* normalizes to <=4 chars matching common wake-word crosstalk."""
    norm = normalize_for_echo(text)
    return bool(norm) and len(norm) <= 4 and norm in _WAKE_MISHEARS


# ---------------------------------------------------------------------------
# Speech onset detection (10ms window, 1ms hop, RMS dBFS)
# ---------------------------------------------------------------------------

def detect_speech_onset_ms(
    pcm16_bytes: bytes,
    sample_rate: int = 24000,
    *,
    threshold_db: float = -40.0,
    min_voiced_ms: int = 50,
) -> int:
    """Return onset time in ms where 10ms RMS dBFS stays > *threshold_db* for >= *min_voiced_ms*.

    Returns 0 if buffer is insufficient or completely silent.
    """
    if not pcm16_bytes or sample_rate <= 0:
        return 0
    samples = np.frombuffer(pcm16_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    win_samples = max(1, int(round(sample_rate * 0.010)))
    hop_samples = max(1, int(round(sample_rate * 0.001)))
    if samples.size < win_samples:
        return 0

    starts = np.arange(0, samples.size - win_samples + 1, hop_samples)
    need_frames = max(1, int(min_voiced_ms))
    if starts.size < need_frames:
        return 0

    sq = np.square(samples, dtype=np.float64)
    csum = np.empty(sq.size + 1, dtype=np.float64)
    csum[0] = 0.0
    np.cumsum(sq, out=csum[1:])
    mean_sq = (csum[starts + win_samples] - csum[starts]) / float(win_samples)
    rms = np.sqrt(np.maximum(mean_sq, 0.0))

    with np.errstate(divide="ignore"):
        db = np.where(rms > 1e-12, 20.0 * np.log10(rms), -120.0)

    above = db > threshold_db
    if not np.any(above):
        return 0

    if need_frames == 1:
        idx = int(np.argmax(above))
        return int(round(starts[idx] * 1000.0 / sample_rate))

    ac = np.empty(above.size + 1, dtype=np.int32)
    ac[0] = 0
    np.cumsum(above.astype(np.int32), out=ac[1:])
    run_sums = ac[need_frames:] - ac[:-need_frames]
    hits = np.flatnonzero(run_sums == need_frames)
    if hits.size == 0:
        return 0
    first_frame = int(hits[0])
    return int(round(starts[first_frame] * 1000.0 / sample_rate))
