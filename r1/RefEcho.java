package local.voice.r1;

/**
 * Lightweight 16 kHz software reference echo suppressor for AudioRecord fallback mode.
 * Stores outgoing TTS/music PCM in a ring buffer and cancels correlated loudspeaker echo
 * before feeding frames to the wake-word detector.
 */
final class RefEcho {
    private static final int CAP = 8192; // 512 ms @ 16 kHz
    private static final int MASK = CAP - 1;
    private final short[] ring = new short[CAP];
    private volatile int writePos;
    private volatile long lastFeedMs;
    private int lockedLag = -1;
    private double musicPhase;

    void reset() {
        lockedLag = -1;
        musicPhase = 0;
    }

    /** Downsample 24 kHz mono PCM16 bytes to 16 kHz and push into ring buffer. */
    void feedSpeech24k(byte[] bytes, long nowMs) {
        int n = bytes.length / 2;
        if (n < 3) return;
        int wp = writePos;
        for (int i = 0; i + 2 < n; i += 3) {
            int s0 = (short)((bytes[2*i] & 255) | (bytes[2*i+1] << 8));
            int s1 = (short)((bytes[2*i+2] & 255) | (bytes[2*i+3] << 8));
            int s2 = (short)((bytes[2*i+4] & 255) | (bytes[2*i+5] << 8));
            ring[wp++ & MASK] = (short)s0;
            ring[wp++ & MASK] = (short)((s1 + s2) >> 1);
        }
        writePos = wp;
        lastFeedMs = nowMs;
    }

    /** Downsample 44.1 kHz stereo PCM16 bytes to 16 kHz mono and push into ring buffer. */
    void feedMusic44k(byte[] bytes, int len, long nowMs) {
        int frames = len / 4;
        if (frames <= 0) return;
        int wp = writePos;
        double step = 44100.0 / 16000.0;
        double pos = musicPhase;
        while (pos < frames) {
            int idx = (int)pos * 4;
            int l = (short)((bytes[idx] & 255) | (bytes[idx+1] << 8));
            int r = (short)((bytes[idx+2] & 255) | (bytes[idx+3] << 8));
            ring[wp++ & MASK] = (short)((l + r) >> 1);
            pos += step;
        }
        musicPhase = pos - frames;
        writePos = wp;
        lastFeedMs = nowMs;
    }

    /** Suppress speaker echo in a 16 kHz mono mic block (returns modified float[] for KWS). */
    void cancelForKws(short[] mic, int n, float[] out, long nowMs) {
        if (nowMs - lastFeedMs > 450) {
            lockedLag = -1;
            for (int i = 0; i < n; i++) out[i] = mic[i] / 32768f;
            return;
        }
        int wp = writePos;
        double micPow = 0;
        for (int i = 0; i < n; i += 2) {
            double v = mic[i];
            micPow += v * v;
        }
        if (micPow < n * 200.0) {
            for (int i = 0; i < n; i++) out[i] = mic[i] / 32768f;
            return;
        }
        // Snapshot the last 4096 samples (~256ms) to avoid races while searching lag.
        int win = 4096;
        short[] ref = new short[win];
        int base = wp - win;
        for (int i = 0; i < win; i++) ref[i] = ring[(base + i) & MASK];

        int bestOff = -1;
        double bestRatio = 0.16;
        int maxOff = win - n;
        if (lockedLag >= 0 && lockedLag <= maxOff) {
            int lo = Math.max(0, lockedLag - 32), hi = Math.min(maxOff, lockedLag + 32);
            for (int off = lo; off <= hi; off += 2) {
                double r = corrRatio(mic, n, ref, off, micPow, 2);
                if (r > bestRatio) { bestRatio = r; bestOff = off; }
            }
        }
        if (bestOff < 0) {
            for (int off = 0; off <= maxOff; off += 8) {
                double r = corrRatio(mic, n, ref, off, micPow, 4);
                if (r > bestRatio) { bestRatio = r; bestOff = off; }
            }
        }
        if (bestOff >= 0) {
            int lo = Math.max(0, bestOff - 8), hi = Math.min(maxOff, bestOff + 8);
            double fineBest = 0.18;
            int fineOff = -1;
            double fineGain = 0;
            for (int off = lo; off <= hi; off++) {
                double p = 0, dot = 0, mp = 0;
                for (int i = 0; i < n; i++) {
                    double rv = ref[off + i], mv = mic[i];
                    p += rv * rv;
                    dot += rv * mv;
                    mp += mv * mv;
                }
                if (p < n * 100.0 || mp == 0) continue;
                double ratio = (dot * dot) / (p * mp);
                if (ratio > fineBest) {
                    fineBest = ratio;
                    fineOff = off;
                    fineGain = dot / p;
                }
            }
            if (fineOff >= 0 && Math.abs(fineGain) < 6.0) {
                lockedLag = fineOff;
                for (int i = 0; i < n; i++) {
                    double clean = mic[i] - fineGain * ref[fineOff + i];
                    if (clean > 32767) clean = 32767;
                    else if (clean < -32768) clean = -32768;
                    out[i] = (float)(clean / 32768.0);
                }
                return;
            }
        }
        lockedLag = -1;
        for (int i = 0; i < n; i++) out[i] = mic[i] / 32768f;
    }

    private static double corrRatio(short[] mic, int n, short[] ref, int off, double micPow2, int stride) {
        double p = 0, dot = 0, mp = 0;
        for (int i = 0; i < n; i += stride) {
            double rv = ref[off + i], mv = mic[i];
            p += rv * rv;
            dot += rv * mv;
            mp += mv * mv;
        }
        if (p < n * 50.0 || mp == 0) return 0;
        return (dot * dot) / (p * mp);
    }
}
