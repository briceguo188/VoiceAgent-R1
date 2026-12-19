package com.unisound.jni;

/**
 * Direct JNI bridge to stock Phicomm R1 /system/lib/libUni4micHalJNI.so
 * (4-mic circular beamforming + 2-ch hardware-loopback AEC via libUniMicArray.so).
 */
public class Uni4micHalJNI {
    private static volatile boolean loaded;

    public static boolean load() {
        if (loaded) return true;
        try {
            System.loadLibrary("Uni4micHalJNI");
            loaded = true;
            return true;
        } catch (UnsatisfiedLinkError | SecurityException e) {
            return false;
        }
    }

    public native int initHal(int use4mic);
    public native int releaseHal();
    public native long openAudioIn(int chNum);
    public native int startRecorder(long handle);
    public native int readData(long handle, byte[] buf, int len);
    public native int stopRecorder(long handle);
    public native int closeAudioIn(long handle);
    public native int set4MicWakeUpStatus(int status);
    public native int close4MicAlgorithm(int flag);
    public native int get4MicDoaResult();
    public native int set4MicDebugMode(int mode);
}
