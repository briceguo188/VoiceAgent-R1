package local.voice.r1;

import android.os.Process;
import android.os.SystemClock;
import android.util.Log;
import com.unisound.jni.Uni4micHalJNI;
import java.io.*;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/** R1 3448 factory array input. PCM stays in the speaker's local socket. */
public final class ArrayRecorder {
    static final String TAG = "R1Array";
    static final int SAMPLES = 640;
    static final int QUEUE_CAP = 25; // 1.0s bounded ring buffer (drop-oldest, never stall HAL)

    public static void main(String[] args) throws Exception {
        Socket link = new Socket();
        try {
            link.setSendBufferSize(8192);
            link.connect(new InetSocketAddress("127.0.0.1", Integer.parseInt(args[0])), 5000);
            link.setTcpNoDelay(true);
            link.setSoTimeout(5000);
            InputStream commands = link.getInputStream();
            OutputStream pcm = link.getOutputStream();
            int proto = commands.read();
            if (proto != 65 && proto != 66) return; // 65=2ch legacy, 66=mono ch0
            final boolean mono = (proto == 66);
            link.setSoTimeout(0); // Command reader blocks indefinitely after handshake.

            if (!Uni4micHalJNI.load()) throw new IOException("array library not present");
            Uni4micHalJNI hal = new Uni4micHalJNI();
            if (hal.initHal(1) != 0) throw new IOException("array initialization failed");
            long handle = 0;
            final Object qLock = new Object();
            final int outBytes = mono ? SAMPLES * 2 : SAMPLES * 4;
            final byte[][] ring = new byte[QUEUE_CAP][outBytes];
            final int[] qState = new int[2]; // [0]=head, [1]=size
            final AtomicBoolean stopped = new AtomicBoolean(false);
            final AtomicInteger pendingWakeCmd = new AtomicInteger(-1);
            final Runnable shutdown = () -> {
                if (!stopped.compareAndSet(false, true)) return;
                synchronized (qLock) { qLock.notifyAll(); }
                try { link.close(); } catch (IOException ignored) {}
            };

            try {
                if (hal.close4MicAlgorithm(0) != 0 || hal.set4MicWakeUpStatus(0) != 0)
                    throw new IOException("array algorithm unavailable");
                hal.set4MicDebugMode(0);
                handle = hal.openAudioIn(2);
                if (handle == 0 || handle == -1 || hal.startRecorder(handle) != 0)
                    throw new IOException("array capture failed");

                Thread cmdThread = new Thread(() -> {
                    try {
                        while (!stopped.get()) {
                            int mode = commands.read();
                            if (mode < 0) break;
                            if (mode == 0 || mode == 1) pendingWakeCmd.set(mode);
                        }
                    } catch (IOException ignored) {
                    } finally {
                        shutdown.run();
                    }
                }, "R1Array-Cmd");
                cmdThread.setDaemon(true);
                cmdThread.start();

                Thread outThread = new Thread(() -> {
                    byte[] sendBuf = new byte[outBytes];
                    try {
                        while (true) {
                            synchronized (qLock) {
                                while (qState[1] == 0 && !stopped.get()) qLock.wait();
                                if (stopped.get()) break;
                                System.arraycopy(ring[qState[0]], 0, sendBuf, 0, outBytes);
                                qState[0] = (qState[0] + 1) % QUEUE_CAP;
                                qState[1]--;
                            }
                            pcm.write(sendBuf, 0, outBytes);
                        }
                    } catch (IOException | InterruptedException ignored) {
                    } finally {
                        shutdown.run();
                    }
                }, "R1Array-Out");
                outThread.setDaemon(true);
                outThread.start();

                try { Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO); }
                catch (RuntimeException ignored) {}

                byte[] frame = new byte[SAMPLES * 4];
                long blocks = 0, dropped = 0, start = SystemClock.elapsedRealtime();
                boolean loggedRms = false;
                while (!stopped.get()) {
                    int cmd = pendingWakeCmd.getAndSet(-1);
                    if (cmd >= 0) {
                        hal.set4MicWakeUpStatus(cmd);
                        if (cmd == 1) Log.i(TAG, "wake direction=" + hal.get4MicDoaResult());
                    }
                    int bytes = hal.readData(handle, frame, frame.length);
                    if (bytes <= 0 || bytes > frame.length || bytes % 4 != 0)
                        throw new IOException("array read=" + bytes);
                    cmd = pendingWakeCmd.getAndSet(-1);
                    if (cmd >= 0) {
                        hal.set4MicWakeUpStatus(cmd);
                        if (cmd == 1) Log.i(TAG, "wake direction=" + hal.get4MicDoaResult());
                    }
                    if (!loggedRms) {
                        double p0 = 0, p1 = 0;
                        int n = bytes / 4;
                        for (int j = 0; j < n; j++) {
                            int s0 = (short)((frame[4 * j] & 255) | (frame[4 * j + 1] << 8));
                            int s1 = (short)((frame[4 * j + 2] & 255) | (frame[4 * j + 3] << 8));
                            p0 += (double)s0 * s0;
                            p1 += (double)s1 * s1;
                        }
                        if (p0 > 0) {
                            loggedRms = true;
                            Log.i(TAG, "array signal mono=" + mono + " rms0=" + (int)Math.sqrt(p0 / n) +
                                " rms1=" + (int)Math.sqrt(p1 / n));
                        }
                    }
                    if (bytes == SAMPLES * 4) {
                        boolean overflow = false;
                        synchronized (qLock) {
                            if (stopped.get()) break;
                            int tail;
                            if (qState[1] == QUEUE_CAP) {
                                tail = qState[0];
                                qState[0] = (qState[0] + 1) % QUEUE_CAP;
                                overflow = true;
                            } else {
                                tail = (qState[0] + qState[1]) % QUEUE_CAP;
                                qState[1]++;
                            }
                            byte[] dst = ring[tail];
                            if (mono) {
                                for (int j = 0; j < SAMPLES; j++) {
                                    dst[2 * j] = frame[4 * j];
                                    dst[2 * j + 1] = frame[4 * j + 1];
                                }
                            } else {
                                System.arraycopy(frame, 0, dst, 0, outBytes);
                            }
                            qLock.notify();
                        }
                        if (overflow && (++dropped == 1 || dropped % 25 == 0)) {
                            Log.w(TAG, "array ring drop total=" + dropped);
                        }
                    } else {
                        Log.w(TAG, "short array read=" + bytes);
                    }
                    if (++blocks == 100) Log.i(TAG, "array running mono=" + mono + ", 100 blocks in " +
                        (SystemClock.elapsedRealtime() - start) + " ms");
                }
            } finally {
                shutdown.run();
                if (handle != 0 && handle != -1) {
                    hal.stopRecorder(handle);
                    hal.closeAudioIn(handle);
                }
                hal.releaseHal();
            }
        } finally {
            try { link.close(); } catch (IOException ignored) {}
        }
    }
}
