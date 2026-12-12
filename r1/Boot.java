package local.voice.r1;
import android.content.*;

public class Boot extends BroadcastReceiver {
    public void onReceive(Context c, Intent i) {
        if (Intent.ACTION_BOOT_COMPLETED.equals(i.getAction()))
            c.startService(new Intent(c, Speaker.class));
    }
}
