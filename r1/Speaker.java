package local.voice.r1;

import android.app.*;
import android.content.*;
import android.media.*;
import android.os.*;
import android.util.Log;
import com.k2fsa.sherpa.onnx.*;
import java.io.*;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import java.util.concurrent.*;
import javax.net.ssl.*;
import okhttp3.*;
import okio.ByteString;
import org.json.*;

public class Speaker extends Service {
    static final String TAG = "VoiceR1";
    final Handler handler = new Handler(Looper.getMainLooper());
    final ExecutorService speech = Executors.newSingleThreadExecutor();
    final ExecutorService songs = Executors.newSingleThreadExecutor();
    volatile boolean running, speaking, paused, musicOn, connected;
    volatile long until, mutedUntil;
    volatile int speechId, musicId;
    volatile WebSocket socket;
    volatile Call download;
    volatile AudioTrack player;
    String token, host;
    OkHttpClient client;
    AudioManager audio;
    PowerManager.WakeLock lock;
    JSONArray queue = new JSONArray();
    int index;

    public IBinder onBind(Intent i) { return null; }
    static long now() { return SystemClock.elapsedRealtime(); }

    public int onStartCommand(Intent intent, int flags, int id) {
        if (running) return START_STICKY;
        try {
            try (BufferedReader input = new BufferedReader(new InputStreamReader(getAssets().open("host.txt"), "UTF-8"))) {
                host = input.readLine();
                if (host == null || !host.matches("[0-9.]+:8443")) throw new IOException("missing gateway");
            }
            File ext = getExternalFilesDir(null);
            if (ext == null) throw new IOException("storage unavailable");
            File pair = new File(ext, "pair");
            SharedPreferences pref = getSharedPreferences("device", MODE_PRIVATE);
            if (pair.isFile()) {
                String key;
                try (BufferedReader in = new BufferedReader(new FileReader(pair))) {
                    key = in.readLine();
                } finally {
                    if (!pair.delete()) throw new IOException("pair cleanup failed");
                }
                if (key == null || !key.matches("[0-9a-f]{64}") ||
                    !pref.edit().putString("key", key).commit()) throw new IOException("invalid pairing");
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
            startForeground(29,new Notification.Builder(this).setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle("VoiceAgent R1").setContentText("本地唤醒已启用").build());
            running = true;
            connect();
            new Thread(this::listen,"R1-Mic").start();
            return START_STICKY;
        } catch (Exception e) {
            Log.e(TAG, "setup", e);
            stopSelf();
            return START_NOT_STICKY;
        }
    }

    Request request(String path) {
        return new Request.Builder().url("https://"+host+path).header("Authorization","Bearer "+token).build();
    }

    void connect() {
        if (!running) return;
        socket = client.newWebSocket(request("/r1"), new WebSocketListener() {
            public void onMessage(WebSocket ws, String data) {
                if (ws != socket) return;
                try { event(new JSONObject(data)); }
                catch (Exception e) { Log.e(TAG,"event",e); }
            }
            public void onMessage(WebSocket ws, ByteString b) {
                if (socket != ws || !speaking) return;
                int gen = speechId;
                speech.execute(() -> playSpeech(gen,b.toByteArray(),null));
            }
            public void onFailure(WebSocket w, Throwable e, Response r) { lost(w); }
            public void onClosing(WebSocket w, int code, String reason) { w.close(1000,""); lost(w); }
        });
    }

    void lost(WebSocket w) {
        if (socket != w || !running) return;
        connected=false; until=0; gateMusic(false); stopSpeech(); stopSong();
        Log.w(TAG,"reconnecting");
        handler.postDelayed(this::connect,3500);
    }

    void send(String type) {
        if (connected) socket.send("{\"type\":\""+type+"\"}");
    }

    void listen() {
        KeywordSpotterConfig config = new KeywordSpotterConfig();
        OnlineTransducerModelConfig model = config.getModelConfig().getTransducer();
        model.setEncoder("encoder.onnx"); model.setDecoder("decoder.onnx"); model.setJoiner("joiner.onnx");
        config.getModelConfig().setTokens("tokens.txt");
        config.getModelConfig().setNumThreads(2);
        config.setKeywordsFile("keywords.txt"); config.setKeywordsThreshold(0.25f);
        config.setNumTrailingBlanks(1);
        KeywordSpotter spot = new KeywordSpotter(getAssets(),config);
        OnlineStream stream = spot.createStream("");
        int[] sources = {MediaRecorder.AudioSource.MIC, MediaRecorder.AudioSource.VOICE_RECOGNITION, MediaRecorder.AudioSource.DEFAULT};
        int attempt = 0;
        while (running) {
            AudioRecord mic = null;
            try {
                int n = AudioRecord.getMinBufferSize(16000,AudioFormat.CHANNEL_IN_MONO,AudioFormat.ENCODING_PCM_16BIT);
                mic = new AudioRecord(sources[attempt++ % sources.length],16000,AudioFormat.CHANNEL_IN_MONO,
                                      AudioFormat.ENCODING_PCM_16BIT,Math.max(8192,n*2));
                mic.startRecording();
                if (mic.getRecordingState()!=AudioRecord.RECORDSTATE_RECORDING) throw new IOException("mic busy");
                Log.i(TAG,"mic ready");
                short[] raw = new short[640];
                int silent = 0;
                while (running) {
                    int count = mic.read(raw,0,raw.length);
                    if (count <= 0) throw new IOException("mic read failed");
                    float[] samples = new float[count];
                    boolean nonzero = false;
                    for (int j=0;j<count;j++) {
                        nonzero |= raw[j]!=0;
                        samples[j] = raw[j]/32768f;
                    }
                    silent = nonzero ? 0 : silent+count;
                    if (silent>16000*12) throw new IOException("silent mic");
                    if (!connected) continue;
                    if (until>0 && now()>until && !speaking) { until=0; gateMusic(false); send("sleep"); }
                    if (until>now() && !speaking && now()>=mutedUntil) {
                        byte[] pcm = new byte[2*count];
                        for (int j=0;j<count;j++) {pcm[2*j]=(byte)raw[j];pcm[2*j+1]=(byte)(raw[j]>>8);}
                        if (socket.queueSize()<32000) socket.send(ByteString.of(pcm));
                    } else if (now()>=mutedUntil) {
                        stream.acceptWaveform(samples,16000);
                        while (spot.isReady(stream)) {
                            spot.decode(stream);
                            if (!spot.getResult(stream).getKeyword().isEmpty()) {
                                stream.release(); stream = spot.createStream("");
                                stopSpeech(); gateMusic(true); mutedUntil=now()+350;
                                send("wake");
                                Log.i(TAG,"wake");
                                break;
                            }
                        }
                    }
                }
            } catch(Exception e) { Log.w(TAG,"mic retry",e); SystemClock.sleep(2000); }
            finally { if (mic!=null) mic.release(); }
        }
        stream.release(); spot.release();
    }

    void event(JSONObject e) throws Exception {
        switch(e.getString("type")) {
            case "session.ready": connected=true; Log.i(TAG,"gateway ready"); break;
            case "awake":
                until=now()+16000;
                ToneGenerator tone = new ToneGenerator(AudioManager.STREAM_MUSIC,30);
                tone.startTone(ToneGenerator.TONE_PROP_BEEP,90);
                handler.postDelayed(tone::release,250);
                break;
            case "volume":
                int max = audio.getStreamMaxVolume(AudioManager.STREAM_MUSIC);
                int v = Math.round(max*e.getInt("value")/100f);
                if (e.optString("mode").equals("delta")) v+=audio.getStreamVolume(AudioManager.STREAM_MUSIC);
                audio.setStreamVolume(AudioManager.STREAM_MUSIC,Math.max(0,Math.min(max,v)),0);
                break;
            case "speech.start":
                stopSpeech(); speaking=true; gateMusic(true); break;
            case "speech.stream_done":
                int gen=speechId;
                String id=e.getString("play_id");
                speech.execute(()->playSpeech(gen,null,id));
                break;
            case "speech.cancel": stopSpeech(); break;
            case "voice.exit": until=0; gateMusic(false); break;
            case "error": stopSpeech(); gateMusic(false); Log.w(TAG,"server error"); break;
            case "music.play": queue=e.getJSONArray("keys"); select(0); break;
            case "music.control":
                switch(e.getString("action")) {
                    case "play": paused=false; if (!musicOn) select(index); break;
                    case "pause": paused=true; break;
                    case "stop": stopSong(); break;
                    case "next": select(index+1); break;
                    case "previous": select(index-1); break;
                }
                break;
        }
    }

    AudioTrack makeTrack(int rate,int channels) {
        int size=AudioTrack.getMinBufferSize(rate,channels,AudioFormat.ENCODING_PCM_16BIT);
        AudioTrack t=new AudioTrack(AudioManager.STREAM_MUSIC,rate,channels,AudioFormat.ENCODING_PCM_16BIT,
            Math.max(size,8192),AudioTrack.MODE_STREAM);
        t.play(); return t;
    }
    void stopSpeech() {
        speechId++; speaking=false;
        speech.execute(()->{ if(player!=null) { player.release();player=null; } frames=0; });
    }
    int frames;
    void playSpeech(int gen,byte[] bytes,String id) {
        if (gen!=speechId) return;
        if (bytes!=null) {
            if(player==null) player=makeTrack(24000,AudioFormat.CHANNEL_OUT_MONO);
            frames+=Math.max(0,player.write(bytes,0,bytes.length))/2;
            return;
        }
        long deadline=now()+3000;
        while(gen==speechId && player!=null && player.getPlaybackHeadPosition()<frames && now()<deadline)
            SystemClock.sleep(15);
        if (gen!=speechId) return;
        if(player!=null){player.release();player=null;}
        frames=0; mutedUntil=now()+320;
        if (musicOn && !paused) { until=0; send("sleep"); }
        else if (until>0) until=now()+16000;
        gateMusic(false);
        speaking=false;
        socket.send("{\"type\":\"playback.ended\",\"play_id\":"+JSONObject.quote(id)+"}");
    }

    volatile boolean held;
    void gateMusic(boolean hold) { held=hold; }
    void stopSong() {
        musicId++; musicOn=false;
        if (download!=null) download.cancel();
    }
    void select(int at) {
        stopSong();
        if (queue.length()==0) return;
        index=(at+queue.length())%queue.length();
        paused=false; musicOn=true;
        int gen=musicId;
        songs.execute(()->streamMusic(gen));
    }
    void streamMusic(int gen) {
        int failures=0;
        while(running && gen==musicId && failures<queue.length()) {
            AudioTrack track=null;
            long written=0;
            Call call=client.newCall(request("/music/"+queue.optString(index)));
            download=call;
            try (Response response=call.execute()) {
                if (!response.isSuccessful()) throw new IOException("no audio");
                track=makeTrack(44100,AudioFormat.CHANNEL_OUT_STEREO);
                InputStream in=response.body().byteStream();
                byte[] pcm=new byte[8192];
                int n;
                while (gen==musicId && (n=in.read(pcm))>0) {
                    while (gen==musicId && (paused || speaking || held || until>now())) SystemClock.sleep(45);
                    if(gen!=musicId) return;
                    written+=Math.max(0,track.write(pcm,0,n));
                }
            } catch(IOException e) {Log.w(TAG,"song interrupted");}
            finally {if(track!=null)track.release();}
            if(gen!=musicId) return;
            failures=written<4096 ? failures+1 : 0;
            index=(index+1)%queue.length();
        }
        if(gen==musicId) musicOn=false;
    }

    public void onDestroy() {
        running=false; connected=false; stopSong();
        if(socket!=null) socket.cancel();
        stopSpeech(); speech.shutdown();songs.shutdown();
        handler.removeCallbacksAndMessages(null);
        if(lock!=null && lock.isHeld())lock.release();
        super.onDestroy();
    }
}
