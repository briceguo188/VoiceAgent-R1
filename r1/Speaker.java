package local.voice.r1;

import android.app.*;
import android.content.*;
import android.media.*;
import android.net.wifi.WifiManager;
import android.os.*;
import android.util.Base64;
import android.util.Log;
import com.k2fsa.sherpa.onnx.*;
import java.io.*;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import java.util.concurrent.*;
import javax.crypto.Cipher;
import javax.net.ssl.*;
import okhttp3.*;
import okio.ByteString;
import org.json.*;

public class Speaker extends Service {
    static final String TAG = "VoiceR1";
    static final int MIC_SAMPLES = 640;
    static final int MONO_BYTES = MIC_SAMPLES * 2;
    static final int PREROLL_FRAMES = 10; // 400ms ring buffer
    static final int KWS_HANG_FRAMES = 50; // 2.0s hangover
    static final int VAD_RESUME_FRAMES = 16; // resume VAD in final 640ms of hangover
    static final int BACKLOG_DROP_FRAMES = 25; // 1.0s max KWS queue before draining stale frames
    static final int BACKLOG_KEEP_FRAMES = 4; // keep latest 160ms after drain
    static final int VAD_WIN = 512;
    static final float DUCK_GAIN = 0.18f;
    static final long FOLLOWUP_MS = 10000L;

    final Handler handler = new Handler(Looper.getMainLooper());
    final ExecutorService speech = Executors.newSingleThreadExecutor();
    final ExecutorService songs = Executors.newSingleThreadExecutor();
    final RefEcho refEcho = new RefEcho();
    final Object arrayLinkLock = new Object();
    final Object arrayWriteLock = new Object();
    final Object speechTrackLock = new Object();
    final Object musicTrackLock = new Object();
    volatile boolean running, speaking, paused, musicOn, connected, arrayBusy, fullDuplex, ducking;
    volatile boolean kwsResetNeeded;
    volatile String micMode = "init";
    volatile ServerSocket arrayServer;
    volatile Socket nextArray, activeArray;
    volatile long micFrames, wakes, bargeIns, kwsSkippedFrames;
    volatile long until, mutedUntil;
    volatile int speechId, musicId;
    volatile WebSocket socket;
    volatile Call download;
    volatile AudioTrack player, musicTrack;
    String token, host;
    OkHttpClient client;
    AudioManager audio;
    PowerManager.WakeLock lock;
    WifiManager.WifiLock wifiLock;
    JSONArray queue = new JSONArray();
    int index;

    public IBinder onBind(Intent i) { return null; }
    static long now() { return SystemClock.elapsedRealtime(); }
    void requestKwsReset() { kwsResetNeeded = true; }

    // Ephemeral RSA-OAEP pairing so the device token never touches shared storage.
    private KeyPair pairingKeys;
    private String challenge;
    private long expiresAt;
    private volatile boolean micReady;
    private int supersededStreak = 0;

    @Override protected void dump(FileDescriptor fd, PrintWriter out, String[] args) {
        if (pairingKeys != null && now() < expiresAt) {
            out.println("R1PAIR " + challenge + " " +
                Base64.encodeToString(pairingKeys.getPublic().getEncoded(), Base64.NO_WRAP));
        } else if (running) {
            out.println("R1STATE connected=" + connected + " listening=" + micReady + " mic=" + micMode +
                " duplex=" + fullDuplex + " duck=" + ducking + " arrayPort=" + (arrayServer==null ? 0 : arrayServer.getLocalPort()) +
                " frames=" + micFrames + " wakes=" + wakes + " bargeIns=" + bargeIns +
                " dropped=" + kwsSkippedFrames);
        }
    }

    private void clearPair() {
        pairingKeys = null;
        challenge = null;
        expiresAt = 0;
    }

    private void beginPair(String nonce, int id) throws Exception {
        if (!nonce.matches("[0-9a-f]{32}")) throw new IOException("bad pairing nonce");
        KeyPairGenerator generator = KeyPairGenerator.getInstance("RSA");
        generator.initialize(2048);
        pairingKeys = generator.generateKeyPair();
        challenge = nonce;
        expiresAt = now() + 90000;
        handler.postDelayed(() -> {
            if (nonce.equals(challenge)) { clearPair(); stopSelf(id); }
        }, 90000);
    }

    private void finishPair(String envelope, SharedPreferences pref) throws Exception {
        KeyPair keys = pairingKeys;
        String prefix = challenge + ":";
        boolean valid = keys != null && now() < expiresAt;
        clearPair(); // Single attempt only; never log the plaintext token.
        if (!valid || envelope.length() > 360) throw new IOException("expired pairing");
        Cipher cipher = Cipher.getInstance("RSA/ECB/OAEPWithSHA-1AndMGF1Padding");
        cipher.init(Cipher.DECRYPT_MODE, keys.getPrivate());
        byte[] data = cipher.doFinal(Base64.decode(envelope, Base64.NO_WRAP));
        try {
            String line = new String(data, "US-ASCII");
            if (!line.startsWith(prefix) || !line.substring(prefix.length()).matches("[0-9a-f]{64}"))
                throw new IOException("invalid pairing");
            if (!pref.edit().putString("key", line.substring(prefix.length())).commit())
                throw new IOException("cannot save pairing");
        } finally {
            java.util.Arrays.fill(data, (byte) 0);
        }
    }

    private void consumeLegacyPairFile(SharedPreferences pref) throws IOException {
        File ext = getExternalFilesDir(null);
        if (ext == null) return;
        File pair = new File(ext, "pair");
        if (!pair.isFile()) return;
        String key;
        try (BufferedReader in = new BufferedReader(new FileReader(pair))) {
            key = in.readLine();
        } finally {
            if (!pair.delete()) throw new IOException("pair cleanup failed");
        }
        if (key == null || !key.matches("[0-9a-f]{64}") ||
            !pref.edit().putString("key", key).commit()) {
            throw new IOException("invalid pairing");
        }
    }

    public int onStartCommand(Intent intent, int flags, int id) {
        if (running) return START_STICKY;
        try {
            try (BufferedReader input = new BufferedReader(new InputStreamReader(getAssets().open("host.txt"), "UTF-8"))) {
                host = input.readLine();
                if (host == null || !host.matches("[0-9.]+:8443")) throw new IOException("missing gateway");
            }
            SharedPreferences pref = getSharedPreferences("device", MODE_PRIVATE);
            consumeLegacyPairFile(pref);
            if (!pref.contains("key") && intent != null) {
                String nonce = intent.getStringExtra("pair_begin");
                if (nonce != null) {
                    beginPair(nonce, id);
                    return START_NOT_STICKY;
                }
                String envelope = intent.getStringExtra("pair_cipher");
                if (envelope != null) finishPair(envelope, pref);
            }
            token = pref.getString("key", "");
            if (token.isEmpty()) throw new IOException("pairing required");
            KeyStore keys = KeyStore.getInstance(KeyStore.getDefaultType());
            keys.load(null);
            try (InputStream in = getAssets().open("gateway.pem")) {
                keys.setCertificateEntry("gateway", CertificateFactory.getInstance("X.509").generateCertificate(in));
            }
            TrustManagerFactory tm = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
            tm.init(keys);
            SSLContext tls = SSLContext.getInstance("TLS");
            tls.init(null, tm.getTrustManagers(), null);
            client = new OkHttpClient.Builder()
                .sslSocketFactory(tls.getSocketFactory(), (X509TrustManager)tm.getTrustManagers()[0])
                .followRedirects(false).pingInterval(15, TimeUnit.SECONDS).readTimeout(40, TimeUnit.SECONDS).build();
            audio = (AudioManager)getSystemService(AUDIO_SERVICE);
            lock = ((PowerManager)getSystemService(POWER_SERVICE)).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, TAG);
            lock.acquire();
            try {
                WifiManager wm = (WifiManager)getApplicationContext().getSystemService(WIFI_SERVICE);
                if (wm != null) {
                    wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, TAG);
                    wifiLock.setReferenceCounted(false);
                    wifiLock.acquire();
                }
            } catch (RuntimeException ex) { Log.w(TAG, "wifi lock unavailable", ex); }
            startForeground(29, new Notification.Builder(this).setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle("VoiceAgent R1").setContentText("本地唤醒已启用").build());
            running = true;
            connect();
            new Thread(this::acceptArray, "R1-Array").start();
            new Thread(() -> {
                try { listen(); }
                catch (LinkageError | RuntimeException e) { Log.e(TAG, "wake engine unavailable", e); }
            }, "R1-Mic").start();
            return START_STICKY;
        } catch (Exception e) {
            Log.e(TAG, "setup", e);
            stopSelf();
            return START_NOT_STICKY;
        }
    }

    Request request(String path) {
        return new Request.Builder().url("https://" + host + path).header("Authorization", "Bearer " + token).build();
    }

    void connect() {
        if (!running) return;
        socket = client.newWebSocket(request("/r1"), new WebSocketListener() {
            public void onMessage(WebSocket ws, String data) {
                if (ws != socket) return;
                try { event(new JSONObject(data)); }
                catch (Exception e) { Log.e(TAG, "event", e); }
            }
            public void onMessage(WebSocket ws, ByteString b) {
                if (socket != ws || !speaking) return;
                int gen = speechId;
                speech.execute(() -> playSpeech(gen, b.toByteArray(), null));
            }
            public void onFailure(WebSocket w, Throwable e, Response r) { lost(w, 0); }
            public void onClosing(WebSocket w, int code, String reason) { w.close(1000, ""); lost(w, code); }
        });
    }

    void lost(WebSocket w, int closeCode) {
        if (socket != w || !running) return;
        socket = null;
        connected = false; fullDuplex = false; ducking = false; until = 0; set4MicWake(0); requestKwsReset();
        gateMusic(false); stopSpeech(); stopSong();
        if (closeCode == 4000) {
            supersededStreak = Math.min(supersededStreak + 1, 5);
            long delayMs = Math.min(60000L, 4000L << (supersededStreak - 1));
            Log.w(TAG, "superseded (code=4000, streak=" + supersededStreak + "), reconnecting in " + delayMs + "ms");
            handler.postDelayed(this::connect, delayMs);
        } else {
            supersededStreak = 0;
            Log.w(TAG, "reconnecting");
            handler.postDelayed(this::connect, 3500);
        }
    }

    boolean send(String type) {
        WebSocket ws = socket;
        return connected && ws != null && ws.send("{\"type\":\"" + type + "\"}");
    }

    void beepWake() {
        try {
            ToneGenerator tone = new ToneGenerator(AudioManager.STREAM_MUSIC, 30);
            tone.startTone(ToneGenerator.TONE_PROP_BEEP, 90);
            handler.postDelayed(tone::release, 250);
        } catch (RuntimeException ignored) {}
    }

    static void closeLink(Socket link) {
        if (link != null) try { link.close(); } catch (IOException ignored) {}
    }

    void acceptArray() {
        try {
            ServerSocket server = new ServerSocket();
            server.setReceiveBufferSize(8192);
            server.bind(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 1);
            arrayServer = server;
            while (running) {
                Socket link = server.accept();
                link.setTcpNoDelay(true);
                synchronized (arrayLinkLock) {
                    if (arrayBusy || activeArray != null || nextArray != null) {
                        closeLink(link);
                    } else {
                        nextArray = link;
                    }
                }
            }
        } catch (IOException ex) { if (running) Log.w(TAG, "array socket", ex); }
    }

    void set4MicWake(int status) {
        synchronized (arrayWriteLock) {
            Socket link = activeArray;
            if (link != null) try {
                OutputStream out = link.getOutputStream();
                out.write(status);
                out.flush();
            } catch (IOException ignored) { closeLink(link); }
        }
    }

    void reportMic() {
        WebSocket ws = socket;
        if (connected && ws != null) {
            ws.send("{\"type\":\"mic.status\",\"mode\":\"" +
                (micReady ? micMode : "waiting") + "\",\"wakes\":" + wakes + ",\"bargeIns\":" + bargeIns + "}");
        }
    }

    private Vad loadSileroVad() {
        try {
            VadModelConfig cfg = new VadModelConfig();
            SileroVadModelConfig sv = cfg.getSileroVadModelConfig();
            sv.setModel("silero_vad.onnx");
            sv.setThreshold(0.20f);
            sv.setMinSilenceDuration(0.5f);
            sv.setMinSpeechDuration(0.03f);
            sv.setWindowSize(VAD_WIN);
            cfg.setSampleRate(16000);
            cfg.setNumThreads(1);
            Vad v = new Vad(getAssets(), cfg);
            Log.i(TAG, "Silero VAD gate enabled");
            return v;
        } catch (RuntimeException | LinkageError e) {
            Log.w(TAG, "Silero VAD unavailable, falling back to always-on KWS", e);
            return null;
        }
    }

    void listen() {
        KeywordSpotterConfig config = new KeywordSpotterConfig();
        OnlineTransducerModelConfig model = config.getModelConfig().getTransducer();
        model.setEncoder("encoder.onnx"); model.setDecoder("decoder.onnx"); model.setJoiner("joiner.onnx");
        config.getModelConfig().setTokens("tokens.txt");
        // Single-thread ONNX avoids spinning worker threads on low-power SoCs.
        config.getModelConfig().setNumThreads(1);
        config.setKeywordsFile("keywords.txt");
        config.setKeywordsScore(1.6f);
        config.setKeywordsThreshold(0.18f);
        config.setNumTrailingBlanks(1);
        KeywordSpotter spot = new KeywordSpotter(getAssets(), config);
        Vad vad = loadSileroVad();
        OnlineStream stream = null;
        int[] sources = {MediaRecorder.AudioSource.MIC, MediaRecorder.AudioSource.VOICE_RECOGNITION, MediaRecorder.AudioSource.DEFAULT};
        int attempt = 0;
        for (int i = 0; running && i < 6 && nextArray == null; i++) SystemClock.sleep(50);

        float[][] preRoll = new float[PREROLL_FRAMES][MIC_SAMPLES];
        int preHead = 0, preCount = 0;
        float[] vadCarry = new float[VAD_WIN];
        int vadCarryLen = 0, vadConsec = 0;
        float[] vadWin = new float[VAD_WIN];
        boolean kwsOpen = false, vadPaused = false;
        int kwsHangFrames = 0;

        try {
            while (running) {
                AudioRecord mic = null;
                Socket link;
                synchronized (arrayLinkLock) {
                    link = nextArray;
                    nextArray = null;
                    if (link != null) arrayBusy = true;
                }
                boolean use4Mic = link != null;
                byte[] bufMono = null;
                InputStream arrayRaw = null;
                DataInputStream array = null;
                micReady = false;
                micFrames = 0;
                float kwsGain = use4Mic ? 4.0f : 1.0f;
                if (stream != null) { stream.release(); stream = null; }
                kwsOpen = false; kwsHangFrames = 0; preHead = 0; preCount = 0;
                vadCarryLen = 0; vadConsec = 0; vadPaused = false; kwsResetNeeded = false;
                if (vad != null) vad.reset();

                try {
                    if (use4Mic) {
                        link.setSoTimeout(6500);
                        arrayRaw = link.getInputStream();
                        array = new DataInputStream(arrayRaw);
                        synchronized (arrayWriteLock) {
                            OutputStream out = link.getOutputStream();
                            out.write(66); // Mono ch0 protocol (32 KB/s)
                            out.flush();
                            activeArray = link;
                        }
                        micMode = "4mic-aec";
                        bufMono = new byte[MONO_BYTES];
                    } else {
                        micMode = "sw-aec";
                        int n = AudioRecord.getMinBufferSize(16000, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
                        mic = new AudioRecord(sources[attempt++ % sources.length], 16000, AudioFormat.CHANNEL_IN_MONO,
                                              AudioFormat.ENCODING_PCM_16BIT, Math.max(8192, n * 2));
                        mic.startRecording();
                        if (mic.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING) throw new IOException("mic busy");
                    }
                    short[] raw = new short[MIC_SAMPLES];
                    float[] kwsSamples = new float[MIC_SAMPLES];
                    int silent = 0;
                    while (running) {
                        boolean duplexSpeaking = speaking && fullDuplex && use4Mic;
                        boolean streamingUp = connected && until > now() && (!speaking || duplexSpeaking) && now() >= mutedUntil;
                        int count;
                        if (use4Mic) {
                            if (!streamingUp) {
                                int avail = arrayRaw.available();
                                if (avail >= MONO_BYTES * BACKLOG_DROP_FRAMES) {
                                    int drop = avail / MONO_BYTES - BACKLOG_KEEP_FRAMES;
                                    for (int d = 0; d < drop; d++) array.readFully(bufMono);
                                    kwsSkippedFrames += drop;
                                    Log.w(TAG, "dropped stale array frames=" + drop + " total=" + kwsSkippedFrames);
                                    if (stream != null) { stream.release(); stream = null; }
                                    kwsOpen = false; kwsHangFrames = 0; preHead = 0; preCount = 0;
                                    vadCarryLen = 0; vadConsec = 0; vadPaused = false;
                                    if (vad != null) vad.reset();
                                }
                            }
                            array.readFully(bufMono);
                            count = MIC_SAMPLES;
                            for (int j = 0; j < count; j++) {
                                raw[j] = (short)((bufMono[2 * j] & 255) | (bufMono[2 * j + 1] << 8));
                            }
                        } else {
                            if (nextArray != null) break;
                            count = mic.read(raw, 0, raw.length);
                            if (count <= 0) throw new IOException("mic read failed");
                        }
                        micFrames += count;
                        boolean nonzero = false;
                        double pow0 = 0;
                        for (int j = 0; j < count; j++) {
                            int v = raw[j];
                            nonzero |= v != 0;
                            pow0 += (double)v * v;
                        }
                        // Factory 4mic-aec DSP aggressively gates silence to exact zeros while armed
                        // (set4MicWakeUpStatus(1)); do not mistake gated wake silence for a dead mic.
                        boolean arrayWakeGated = use4Mic && (until > now() || speaking);
                        silent = (nonzero || arrayWakeGated) ? 0 : silent + count;
                        if (nonzero && !micReady) {
                            micReady = true;
                            reportMic();
                            int rms0 = (int)Math.sqrt(pow0 / count);
                            Log.i(TAG, "mic ready mode=" + micMode + " rms0=" + rms0);
                        }
                        if (silent > (use4Mic ? 16000 * 60 : 16000 * 12)) throw new IOException("silent mic");
                        if (kwsResetNeeded) {
                            kwsResetNeeded = false;
                            if (stream != null) { stream.release(); stream = null; }
                            kwsOpen = false; kwsHangFrames = 0; preHead = 0; preCount = 0;
                            vadCarryLen = 0; vadConsec = 0; vadPaused = false;
                            if (vad != null) vad.reset();
                        }
                        if (!connected) continue;
                        if (until > 0 && now() > until && !speaking) {
                            until = 0; ducking = false; set4MicWake(0); gateMusic(false); send("sleep");
                            if (stream != null) { stream.release(); stream = null; }
                            kwsOpen = false; kwsHangFrames = 0; preHead = 0; preCount = 0;
                            vadCarryLen = 0; vadConsec = 0; vadPaused = false;
                            if (vad != null) vad.reset();
                        }
                        duplexSpeaking = speaking && fullDuplex && use4Mic;
                        streamingUp = connected && until > now() && (!speaking || duplexSpeaking) && now() >= mutedUntil;
                        if (streamingUp) {
                            byte[] pcm = new byte[2 * count];
                            for (int j = 0; j < count; j++) { pcm[2 * j] = (byte)raw[j]; pcm[2 * j + 1] = (byte)(raw[j] >> 8); }
                            WebSocket ws = socket;
                            if (connected && ws != null && ws.queueSize() < 32000) {
                                ws.send(ByteString.of(pcm));
                            }
                        }
                        if ((!streamingUp || duplexSpeaking) && now() >= mutedUntil) {
                            if (!use4Mic && (speaking || musicOn)) {
                                refEcho.cancelForKws(raw, count, kwsSamples, now());
                            } else {
                                for (int j = 0; j < count; j++) kwsSamples[j] = raw[j] / 32768f;
                            }
                            float maxAbs = 0f;
                            double kp = 0;
                            for (int j = 0; j < count; j++) {
                                float a = Math.abs(kwsSamples[j]);
                                if (a > maxAbs) maxAbs = a;
                                kp += kwsSamples[j] * kwsSamples[j];
                            }
                            if (use4Mic) {
                                float ceiling = maxAbs > 1e-4f ? 0.85f / maxAbs : 4.0f;
                                kwsGain = Math.min(ceiling, kwsGain + 0.04f * (4.0f - kwsGain));
                            } else {
                                float rms = (float)Math.sqrt(kp / count);
                                float target = (rms > 0.002f && rms < 0.075f) ? Math.min(1.5f, 0.075f / rms) : 1.0f;
                                float ceiling = maxAbs > 1e-4f ? 0.85f / maxAbs : 1.5f;
                                kwsGain = Math.min(ceiling, kwsGain + (target - kwsGain) * (target < kwsGain ? 0.30f : 0.12f));
                            }
                            if (kwsGain > 1.01f) {
                                for (int j = 0; j < count; j++) {
                                    float v = kwsSamples[j] * kwsGain;
                                    kwsSamples[j] = v > 1f ? 1f : (v < -1f ? -1f : v);
                                }
                            }
                            if (count == MIC_SAMPLES) {
                                System.arraycopy(kwsSamples, 0, preRoll[preHead], 0, MIC_SAMPLES);
                                preHead = (preHead + 1) % PREROLL_FRAMES;
                                if (preCount < PREROLL_FRAMES) preCount++;
                            }

                            boolean forceOpen = (vad == null) || speaking;
                            boolean justOpened = false;
                            if (forceOpen) {
                                if (!kwsOpen) {
                                    stream = spot.createStream("");
                                    int startIdx = (preHead - preCount + PREROLL_FRAMES) % PREROLL_FRAMES;
                                    for (int p = 0; p < preCount; p++) {
                                        stream.acceptWaveform(preRoll[(startIdx + p) % PREROLL_FRAMES], 16000);
                                    }
                                    if (count != MIC_SAMPLES) {
                                        stream.acceptWaveform(java.util.Arrays.copyOf(kwsSamples, count), 16000);
                                    }
                                    kwsOpen = true;
                                    justOpened = true;
                                }
                                kwsHangFrames = Math.max(kwsHangFrames, KWS_HANG_FRAMES);
                                vadPaused = true;
                            } else {
                                boolean runVad = !kwsOpen || kwsHangFrames <= VAD_RESUME_FRAMES;
                                if (runVad) {
                                    if (vadPaused) {
                                        vad.reset();
                                        vadCarryLen = 0;
                                        vadConsec = 0;
                                        vadPaused = false;
                                    }
                                    boolean speechHit = false;
                                    int pos = 0;
                                    while (pos < count) {
                                        int take = Math.min(VAD_WIN - vadCarryLen, count - pos);
                                        System.arraycopy(kwsSamples, pos, vadCarry, vadCarryLen, take);
                                        vadCarryLen += take;
                                        pos += take;
                                        if (vadCarryLen == VAD_WIN) {
                                            double mean = 0;
                                            for (int j = 0; j < VAD_WIN; j++) mean += vadCarry[j];
                                            float dc = (float)(mean / VAD_WIN);
                                            for (int j = 0; j < VAD_WIN; j++) vadWin[j] = vadCarry[j] - dc;
                                            float prob = vad.compute(vadWin);
                                            if (prob >= 0.45f) {
                                                speechHit = true;
                                                vadConsec = 2;
                                            } else if (prob >= 0.20f) {
                                                if (++vadConsec >= 2) speechHit = true;
                                            } else {
                                                vadConsec = 0;
                                            }
                                            vadCarryLen = 0;
                                        }
                                    }
                                    if (speechHit) {
                                        if (!kwsOpen) {
                                            stream = spot.createStream("");
                                            int startIdx = (preHead - preCount + PREROLL_FRAMES) % PREROLL_FRAMES;
                                            for (int p = 0; p < preCount; p++) {
                                                stream.acceptWaveform(preRoll[(startIdx + p) % PREROLL_FRAMES], 16000);
                                            }
                                            if (count != MIC_SAMPLES) {
                                                stream.acceptWaveform(java.util.Arrays.copyOf(kwsSamples, count), 16000);
                                            }
                                            kwsOpen = true;
                                            justOpened = true;
                                        }
                                        kwsHangFrames = KWS_HANG_FRAMES;
                                    }
                                } else {
                                    vadPaused = true;
                                }
                            }

                            if (kwsOpen && stream != null) {
                                if (!justOpened) {
                                    stream.acceptWaveform(count == kwsSamples.length ? kwsSamples : java.util.Arrays.copyOf(kwsSamples, count), 16000);
                                }
                                kwsHangFrames--;
                                boolean woke = false;
                                if (spot.isReady(stream)) {
                                    spot.decode(stream);
                                    if (!spot.getResult(stream).getKeyword().isEmpty()) woke = true;
                                }
                                if (woke) {
                                    stream.release(); stream = null;
                                    kwsOpen = false; kwsHangFrames = 0; preHead = 0; preCount = 0;
                                    vadCarryLen = 0; vadConsec = 0; vadPaused = true;
                                    if (!connected) continue;
                                    Log.i(TAG, "wake via " + micMode + " tts=" + speaking + " music=" + (musicOn && !paused && !held));
                                    wakes++;
                                    if (speaking || (musicOn && !paused && !held)) bargeIns++;
                                    reportMic();
                                    stopSpeech(); ducking = true; gateMusic(true); mutedUntil = 0;
                                    // Keep mic window open while gateway finishes MOSS handshake in parallel.
                                    until = now() + 12000;
                                    set4MicWake(1);
                                    if (send("wake")) {
                                        if (!fullDuplex) beepWake();
                                        Log.i(TAG, "wake");
                                    } else {
                                        until = 0; ducking = false; set4MicWake(0); gateMusic(false);
                                    }
                                } else if (!forceOpen && kwsHangFrames <= 0) {
                                    stream.release(); stream = null;
                                    kwsOpen = false;
                                    kwsHangFrames = 0;
                                }
                            }
                        }
                    }
                } catch (Exception e) {
                    if (running) Log.w(TAG, "mic retry", e);
                    if (!use4Mic) SystemClock.sleep(800);
                } finally {
                    micReady = false;
                    reportMic();
                    if (mic != null) { try { mic.stop(); } catch (IllegalStateException ignored) {} mic.release(); }
                    synchronized (arrayWriteLock) {
                        if (activeArray == link) activeArray = null;
                    }
                    closeLink(link);
                    synchronized (arrayLinkLock) {
                        if (use4Mic) arrayBusy = false;
                    }
                }
            }
        } finally {
            if (stream != null) stream.release();
            if (vad != null) vad.release();
            spot.release();
        }
    }

    void event(JSONObject e) throws Exception {
        String type = e.getString("type");
        switch (type) {
            case "session.ready":
                supersededStreak = 0;
                fullDuplex = e.optBoolean("duplex", false);
                connected = true;
                reportMic();
                Log.i(TAG, "gateway ready duplex=" + fullDuplex);
                break;
            case "awake":
                if (until > 0 || e.optBoolean("force", false)) {
                    until = now() + 16000;
                    set4MicWake(1);
                }
                break;
            case "duplex":
                fullDuplex = e.optBoolean("enabled", false);
                Log.i(TAG, "duplex=" + fullDuplex);
                break;
            case "music.duck": {
                boolean d = e.optBoolean("duck", false);
                ducking = d;
                if (!d && !speaking) gateMusic(false);
                break;
            }
            case "volume": {
                int stream = AudioManager.STREAM_MUSIC;
                String req = e.optString("request_id", "");
                JSONObject reply = new JSONObject().put("type", "volume.result").put("request_id", req).put("ok", false);
                try {
                    int max = audio.getStreamMaxVolume(stream);
                    int before = audio.getStreamVolume(stream);
                    int target = before;
                    String mode = e.optString("mode", "absolute");
                    if (!mode.equals("get")) {
                        int value = e.getInt("value");
                        if (mode.equals("steps") && value >= -3 && value <= 3) target += value;
                        else if (mode.equals("delta") && value >= -100 && value <= 100) target += Math.round(max * value / 100f);
                        else if ((mode.equals("set") || mode.equals("absolute")) && value >= 0 && value <= 100) {
                            target = value == 0 ? 0 : Math.max(1, Math.round(max * value / 100f));
                        } else {
                            throw new IllegalArgumentException();
                        }
                        target = Math.max(0, Math.min(max, target));
                        audio.setStreamVolume(stream, target, 0);
                    }
                    int actual = audio.getStreamVolume(stream);
                    reply.put("max", max).put("index", actual).put("previous", before).put("ok", actual == target);
                } catch (RuntimeException ex) { Log.w(TAG, "volume unavailable"); }
                if (!req.isEmpty() && connected) socket.send(reply.toString());
                break;
            }
            case "input.finalized":
                if (speaking) break;
                final int warmGen = speechId;
                speech.execute(() -> prewarmSpeech(warmGen));
                handler.postDelayed(() -> {
                    if (running && !speaking && speechId == warmGen) speech.execute(() -> {
                        if (!speaking && speechId == warmGen) releaseSpeechTrack();
                    });
                }, 4500);
                break;
            case "speech.start":
                if (speaking) stopSpeech();
                if (until > 0) until = now() + 16000;
                ducking = true; speaking = true; gateMusic(true);
                int preGen = speechId;
                speech.execute(() -> prewarmSpeech(preGen));
                break;
            case "speech.stream_done":
                if (!speaking) break;
                int gen = speechId;
                String id = e.getString("play_id");
                speech.execute(() -> playSpeech(gen, null, id));
                break;
            case "speech.cancel": {
                stopSpeech();
                String rsn = e.optString("reason", "");
                if (!"wake".equals(rsn) && !"barge_in".equals(rsn)) {
                    ducking = false;
                    gateMusic(false);
                } else if ("barge_in".equals(rsn) && !canDuckMusic() && until <= now()) {
                    ducking = false;
                    gateMusic(false);
                }
                break;
            }
            case "voice.exit":
                if (e.optBoolean("immediate", false)) {
                    stopSpeech();
                }
                until = 0;
                set4MicWake(0);
                requestKwsReset();
                if (!speaking) {
                    ducking = false;
                    gateMusic(false);
                }
                break;
            case "error":
                until = 0; ducking = false; set4MicWake(0); requestKwsReset();
                stopSpeech(); gateMusic(false);
                Log.w(TAG, "server error");
                break;
            case "music.play":
                queue = e.getJSONArray("keys");
                select(0);
                break;
            case "music.control":
                switch (e.getString("action")) {
                    case "play": paused = false; if (!musicOn) select(index); break;
                    case "pause": paused = true; pauseMusicTrack(); break;
                    case "stop": stopSong(); break;
                    case "next": select(index + 1); break;
                    case "previous": select(index - 1); break;
                }
                break;
        }
    }

    AudioTrack makeTrack(int rate, int channels, int minBuf) {
        int size = AudioTrack.getMinBufferSize(rate, channels, AudioFormat.ENCODING_PCM_16BIT);
        AudioTrack t = new AudioTrack(AudioManager.STREAM_MUSIC, rate, channels, AudioFormat.ENCODING_PCM_16BIT,
            Math.max(size, minBuf), AudioTrack.MODE_STREAM);
        t.play();
        return t;
    }

    void releaseSpeechTrack() {
        synchronized (speechTrackLock) {
            if (player != null) {
                player.release();
                player = null;
            }
        }
        frames = 0;
    }

    void stopSpeech() {
        speechId++; speaking = false;
        refEcho.reset();
        synchronized (speechTrackLock) {
            if (player != null) {
                try { player.pause(); player.flush(); } catch (IllegalStateException ignored) {}
            }
        }
        speech.execute(this::releaseSpeechTrack);
    }

    int frames;
    void prewarmSpeech(int gen) {
        if (gen != speechId) return;
        AudioTrack track = player;
        if (track == null) {
            track = makeTrack(24000, AudioFormat.CHANNEL_OUT_MONO, 8192);
            synchronized (speechTrackLock) { player = track; }
            // Soft ramp-in padding (~220ms) prevents first-syllable clipping on hardware amps.
            byte[] pad = new byte[24000 * 2 * 220 / 1000];
            frames += Math.max(0, track.write(pad, 0, pad.length)) / 2;
        }
    }

    void playSpeech(int gen, byte[] bytes, String id) {
        if (gen != speechId) return;
        if (bytes != null) {
            if (player == null) prewarmSpeech(gen);
            AudioTrack track = player;
            if (track == null || gen != speechId) return;
            refEcho.feedSpeech24k(bytes, now());
            frames += Math.max(0, track.write(bytes, 0, bytes.length)) / 2;
            return;
        }
        long deadline = now() + 3000;
        AudioTrack track = player;
        while (gen == speechId && track != null && now() < deadline) {
            int head;
            try { head = track.getPlaybackHeadPosition(); }
            catch (IllegalStateException ignored) { break; }
            if (head >= frames) break;
            SystemClock.sleep(15);
        }
        if (gen != speechId) return;
        releaseSpeechTrack();
        // 4mic-aec has hardware echo cancellation: zero post-speech deaf gap so follow-ups never clip.
        mutedUntil = canDuckMusic() ? 0 : now() + 320;
        refEcho.reset();
        ducking = false;
        speaking = false;
        gateMusic(false);
        if (until > 0) {
            if (musicOn && !paused && !canDuckMusic()) {
                until = 0; set4MicWake(0); requestKwsReset(); send("sleep");
            } else {
                until = now() + FOLLOWUP_MS;
            }
        }
        WebSocket ws = socket;
        if (connected && ws != null) {
            ws.send("{\"type\":\"playback.ended\",\"play_id\":" + JSONObject.quote(id) + "}");
        }
    }

    volatile boolean held;
    boolean canDuckMusic() { return "4mic-aec".equals(micMode); }
    boolean musicBlocked() { return paused || (!canDuckMusic() && (speaking || held || until > now())); }

    void pauseMusicTrack() {
        synchronized (musicTrackLock) {
            AudioTrack track = musicTrack;
            if (track != null) {
                try { track.pause(); track.flush(); } catch (IllegalStateException ignored) {}
            }
        }
    }

    void gateMusic(boolean hold) {
        if (canDuckMusic()) {
            held = false;
            if (!hold) ducking = false;
            return;
        }
        held = hold;
        if (hold) pauseMusicTrack();
    }

    void stopSong() {
        musicId++; musicOn = false;
        refEcho.reset();
        pauseMusicTrack();
        if (download != null) download.cancel();
    }

    void select(int at) {
        stopSong();
        if (queue.length() == 0) return;
        index = (at + queue.length()) % queue.length();
        paused = false; musicOn = true;
        int gen = musicId;
        songs.execute(() -> streamMusic(gen));
    }

    void streamMusic(int gen) {
        int failures = 0;
        while (running && gen == musicId && failures < queue.length()) {
            AudioTrack track = null;
            long written = 0;
            Call call = client.newCall(request("/music/" + queue.optString(index)));
            download = call;
            boolean pausedMidStream = false;
            boolean pauseTimedOut = false;
            boolean ioError = false;
            try (Response response = call.execute()) {
                if (!response.isSuccessful()) throw new IOException("no audio");
                track = makeTrack(44100, AudioFormat.CHANNEL_OUT_STEREO, 16384);
                synchronized (musicTrackLock) { musicTrack = track; }
                InputStream in = response.body().byteStream();
                byte[] pcm = new byte[4096];
                byte[] scaled = new byte[4096];
                float curGain = (canDuckMusic() && (speaking || ducking)) ? DUCK_GAIN : 1.0f;
                int n;
                while (gen == musicId && (n = in.read(pcm)) > 0) {
                    while (true) {
                        long pauseStart = 0;
                        while (gen == musicId && musicBlocked()) {
                            if (paused) {
                                pausedMidStream = true;
                                if (pauseStart == 0) pauseStart = now();
                                else if (now() - pauseStart >= 15000L) {
                                    pauseTimedOut = true;
                                    call.cancel();
                                    break;
                                }
                            } else {
                                pauseStart = 0;
                            }
                            SystemClock.sleep(45);
                        }
                        if (gen != musicId) return;
                        if (pauseTimedOut) break;
                        synchronized (musicTrackLock) {
                            if (gen != musicId) return;
                            if (musicBlocked()) continue;
                            if (track.getPlayState() != AudioTrack.PLAYSTATE_PLAYING) {
                                try { track.play(); } catch (IllegalStateException ignored) {}
                            }
                            break;
                        }
                    }
                    if (pauseTimedOut) break;
                    byte[] outBuf = pcm;
                    if (canDuckMusic()) {
                        float target = (speaking || ducking) ? DUCK_GAIN : 1.0f;
                        float nextGain = target < curGain
                            ? Math.max(target, curGain - 0.14f)
                            : Math.min(target, curGain + 0.055f);
                        if (curGain < 0.999f || nextGain < 0.999f) {
                            int frames4 = n / 4;
                            float step = frames4 > 1 ? (nextGain - curGain) / frames4 : 0f;
                            float g = curGain;
                            for (int f = 0; f < frames4; f++, g += step) {
                                int off = f * 4;
                                int l = Math.round(((short)((pcm[off] & 255) | (pcm[off + 1] << 8))) * g);
                                int r = Math.round(((short)((pcm[off + 2] & 255) | (pcm[off + 3] << 8))) * g);
                                scaled[off] = (byte)l; scaled[off + 1] = (byte)(l >> 8);
                                scaled[off + 2] = (byte)r; scaled[off + 3] = (byte)(r >> 8);
                            }
                            for (int i = frames4 * 4; i < n; i++) scaled[i] = pcm[i];
                            outBuf = scaled;
                        }
                        curGain = nextGain;
                    } else {
                        curGain = 1.0f;
                    }
                    refEcho.feedMusic44k(outBuf, n, now());
                    written += Math.max(0, track.write(outBuf, 0, n));
                }
            } catch (IOException e) { ioError = true; Log.w(TAG, "song interrupted"); }
            finally {
                synchronized (musicTrackLock) {
                    if (musicTrack == track) musicTrack = null;
                    if (track != null) track.release();
                }
            }
            if (gen != musicId) return;
            if (pauseTimedOut || paused || (ioError && pausedMidStream)) {
                while (running && gen == musicId && paused) SystemClock.sleep(80);
                if (gen != musicId) return;
                failures = 0;
                continue;
            }
            failures = written < 4096 ? failures + 1 : 0;
            index = (index + 1) % queue.length();
        }
        if (gen == musicId) musicOn = false;
    }

    public void onDestroy() {
        clearPair();
        running = false; connected = false; stopSong();
        closeLink(activeArray);
        closeLink(nextArray);
        if (arrayServer != null) try { arrayServer.close(); } catch (IOException ignored) {}
        if (socket != null) socket.cancel();
        stopSpeech(); speech.shutdown(); songs.shutdown();
        handler.removeCallbacksAndMessages(null);
        if (wifiLock != null && wifiLock.isHeld()) wifiLock.release();
        if (lock != null && lock.isHeld()) lock.release();
        super.onDestroy();
    }
}
