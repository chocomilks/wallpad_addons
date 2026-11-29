package io.github.chocomilks.wallpadscreen;

import android.app.ActivityManager;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.Log;

import org.json.JSONObject;

import java.util.List;

/**
 * 상주 서비스: ① 127.0.0.1 소켓 서버(LinkServer) ② 화면 켜짐 감지 → 코맥스 런처 위에 InfoActivity 띄우기.
 *
 * 애드온이 adb 로 시작한다:
 *   am startservice -n io.github.chocomilks.wallpadscreen/.ScreenService --es token XXX [--es home pkg/cls]
 * token 은 SharedPreferences 에 저장되어 재부팅 뒤(BootReceiver)에도 유지된다.
 */
public final class ScreenService extends Service implements LinkServer.Handler {
    static final String TAG = LinkServer.TAG;
    static final String DEFAULT_HOME = "com.commax.launcher/com.commax.launcher2.Launcher";
    /** 화면 켜짐 직후 바로 띄우지 않고 기다린다(벨·통화로 켜진 경우 코맥스 화면이 먼저 올라오도록). */
    private static final long SHOW_DELAY_MS = 600;

    private static ScreenService instance;

    private final Handler main = new Handler(Looper.getMainLooper());
    private LinkServer link;
    private SharedPreferences prefs;
    private volatile boolean visible = false;
    private int cmdSeq = 0;

    static ScreenService get() {
        return instance;
    }

    private final BroadcastReceiver screenReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context c, Intent i) {
            String a = i.getAction();
            if (Intent.ACTION_SCREEN_ON.equals(a)) {
                main.removeCallbacks(maybeShow);
                main.postDelayed(maybeShow, SHOW_DELAY_MS);
            } else if (Intent.ACTION_SCREEN_OFF.equals(a)) {
                main.removeCallbacks(maybeShow);
                InfoActivity.closeIfOpen();
            }
        }
    };

    private final Runnable maybeShow = new Runnable() {
        @Override
        public void run() {
            if (!Model.worthShowing()) {
                Log.i(TAG, "screen on: no recent data, keep stock screen");
                return;
            }
            String top = topActivity();
            String home = prefs.getString("home", DEFAULT_HOME);
            if (top == null || !top.equals(home)) {
                Log.i(TAG, "screen on: top=" + top + " (not home), skip");
                return;
            }
            Intent i = new Intent(ScreenService.this, InfoActivity.class);
            i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_NO_ANIMATION);
            startActivity(i);
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        instance = this;
        prefs = getSharedPreferences("cfg", MODE_PRIVATE);
        IntentFilter f = new IntentFilter();
        f.addAction(Intent.ACTION_SCREEN_ON);
        f.addAction(Intent.ACTION_SCREEN_OFF);
        registerReceiver(screenReceiver, f); // SCREEN_ON/OFF 는 매니페스트 등록이 안 되므로 여기서
        link = new LinkServer(this);
        new Thread(link, "ws-server").start();
        Log.i(TAG, "service created");
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null) {
            SharedPreferences.Editor e = prefs.edit();
            String token = intent.getStringExtra("token");
            if (token != null && token.length() >= 16) {
                e.putString("token", token);
            }
            String home = intent.getStringExtra("home");
            if (home != null && home.contains("/")) {
                e.putString("home", home);
            }
            e.apply();
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        instance = null;
        unregisterReceiver(screenReceiver);
        if (link != null) {
            link.stop();
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    // ---------- InfoActivity 에서 부르는 것 ----------

    void setVisible(boolean on) {
        visible = on;
        try {
            link.send(new JSONObject().put("t", "visible").put("on", on));
        } catch (Exception ignored) {
        }
    }

    /** 명령 전송. 연결이 없으면 -1. */
    int sendCmd(String what) {
        int id = ++cmdSeq;
        try {
            boolean ok = link.send(new JSONObject().put("t", "cmd").put("id", id).put("do", what));
            return ok ? id : -1;
        } catch (Exception e) {
            return -1;
        }
    }

    // ---------- LinkServer.Handler (리더 스레드) ----------

    @Override
    public String token() {
        return prefs.getString("token", "");
    }

    @Override
    public JSONObject helloReply() {
        JSONObject o = new JSONObject();
        try {
            o.put("ver", BuildInfo.versionCode(this));
            o.put("visible", visible);
        } catch (Exception ignored) {
        }
        return o;
    }

    @Override
    public void onConnected(final boolean connected) {
        main.post(new Runnable() {
            @Override
            public void run() {
                Model.setConnected(connected);
            }
        });
    }

    @Override
    public void onMessage(final JSONObject msg) {
        String t = msg.optString("t");
        if ("ping".equals(t)) {
            try {
                link.send(new JSONObject().put("t", "pong"));
            } catch (Exception ignored) {
            }
        }
        main.post(new Runnable() {
            @Override
            public void run() {
                handle(msg);
            }
        });
    }

    private void handle(JSONObject msg) {
        String t = msg.optString("t");
        if ("snap".equals(t)) {
            Model.replaceAll(msg.optJSONObject("data"));
        } else if ("patch".equals(t)) {
            Model.merge(msg.optJSONObject("data"));
        } else if ("ping".equals(t)) {
            Model.touch();
            Model.fire(); // 연결 표시 갱신
        } else if ("ack".equals(t)) {
            InfoActivity.onAck(msg.optInt("id"), msg.optBoolean("ok"), msg.optString("msg"));
        }
    }

    // ---------- 맨 앞 화면 ----------

    @SuppressWarnings("deprecation")
    private String topActivity() {
        try {
            ActivityManager am = (ActivityManager) getSystemService(ACTIVITY_SERVICE);
            List<ActivityManager.RunningTaskInfo> tasks = am.getRunningTasks(1);
            if (tasks == null || tasks.isEmpty()) {
                return null;
            }
            ComponentName c = tasks.get(0).topActivity;
            return c == null ? null : c.getPackageName() + "/" + c.getClassName();
        } catch (Exception e) {
            Log.w(TAG, "topActivity: " + e);
            return null;
        }
    }
}
