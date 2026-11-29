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
import android.os.PowerManager;
import android.util.Log;

import org.json.JSONObject;

import java.util.List;

/**
 * 상주 서비스: ① 127.0.0.1 소켓 서버(LinkServer) ② 코맥스 런처 위에 InfoActivity 띄우기.
 *   - 화면 꺼짐 1초 뒤 맨 앞이 런처면 꺼진 채로 미리 띄워 둔다 → 켜는 순간 바로 보임(깜빡임·지연 없음)
 *   - 미리 못 띄운 경우(코맥스가 꺼질 때 런처를 앞으로 가져오는 등)만 켜짐 0.6초 뒤 띄운다(예전 방식)
 *   - 벨·통화로 켜지면 코맥스 통화 화면이 위로 올라오고 InfoActivity 는 가려지는 순간 닫힌다
 * 애드온에 보내는 visible = 화면 켜짐 && InfoActivity 가 맨 앞 (꺼진 채 미리 띄운 동안엔 엘베 폴링 안 함)
 *
 * 애드온이 adb 로 시작한다:
 *   am startservice -n io.github.chocomilks.wallpadscreen/.ScreenService --es token XXX [--es home pkg/cls]
 * token 은 SharedPreferences 에 저장되어 재부팅 뒤(BootReceiver)에도 유지된다.
 */
public final class ScreenService extends Service implements LinkServer.Handler {
    static final String TAG = LinkServer.TAG;
    static final String DEFAULT_HOME = "com.commax.launcher/com.commax.launcher2.Launcher";
    /** (예비 경로) 화면 켜짐 직후 바로 띄우지 않고 기다린다(벨·통화로 켜진 경우 코맥스 화면이 먼저 올라오도록). */
    private static final long SHOW_DELAY_MS = 600;
    /** 화면 꺼짐 뒤 미리 띄우기까지 대기 (코맥스가 꺼질 때 하는 화면 정리가 끝나도록) */
    private static final long PREARM_DELAY_MS = 1000;
    private static final long PREARM_RETRY_MS = 4000;

    private static ScreenService instance;

    private final Handler main = new Handler(Looper.getMainLooper());
    private LinkServer link;
    private SharedPreferences prefs;
    private volatile boolean visible = false;
    private boolean screenOn = true;
    private int cmdSeq = 0;

    static ScreenService get() {
        return instance;
    }

    private final BroadcastReceiver screenReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context c, Intent i) {
            String a = i.getAction();
            if (Intent.ACTION_SCREEN_ON.equals(a)) {
                screenOn = true;
                main.removeCallbacks(prearm);
                if (isOursOnTop()) {
                    if (!Model.worthShowing()) {
                        Log.i(TAG, "screen on: prearmed but no recent data, close");
                        InfoActivity.closeIfOpen();
                    }
                } else {
                    // 미리 띄운 게 없거나, 코맥스가 꺼질 때 런처를 앞으로 가져와 가려진 경우 → 예비 경로
                    main.removeCallbacks(maybeShow);
                    main.postDelayed(maybeShow, SHOW_DELAY_MS);
                }
                updateVisible();
            } else if (Intent.ACTION_SCREEN_OFF.equals(a)) {
                screenOn = false;
                main.removeCallbacks(maybeShow);
                updateVisible();
                main.removeCallbacks(prearm);
                // 코맥스가 꺼진 뒤 조금 늦게 런처를 앞으로 가져올 수 있어 두 번 확인
                main.postDelayed(prearm, PREARM_DELAY_MS);
                main.postDelayed(prearm, PREARM_RETRY_MS);
            }
        }
    };

    /**
     * 화면이 꺼진 동안 맨 앞이 런처면 정보 화면을 (다시) 맨 앞으로.
     * '열려 있는지'가 아니라 '실제로 맨 앞인지'로 판단한다 — 열린 채 런처 뒤로 가려질 수 있기 때문.
     */
    private final Runnable prearm = new Runnable() {
        @Override
        public void run() {
            if (screenOn || !Model.worthShowing()) {
                return;
            }
            String top = topActivity();
            if (ours().equals(top)) {
                Log.i(TAG, "prearm: already on top");
                return;
            }
            if (!home().equals(top)) {
                Log.i(TAG, "prearm: top=" + top + " (not home), skip");
                return;
            }
            Log.i(TAG, "prearm: bring info screen to front while screen off");
            open();
        }
    };

    private final Runnable maybeShow = new Runnable() {
        @Override
        public void run() {
            String top = topActivity();
            if (ours().equals(top)) {
                return;
            }
            if (!Model.worthShowing()) {
                Log.i(TAG, "screen on: no recent data, keep stock screen");
                return;
            }
            if (!home().equals(top)) {
                Log.i(TAG, "screen on: top=" + top + " (not home), skip");
                return;
            }
            Log.i(TAG, "screen on: show info screen (fallback)");
            open();
        }
    };

    private void open() {
        Intent i = new Intent(this, InfoActivity.class);
        i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_NO_ANIMATION);
        startActivity(i);
    }

    private String home() {
        return prefs.getString("home", DEFAULT_HOME);
    }

    private String ours() {
        return getPackageName() + "/" + InfoActivity.class.getName();
    }

    private boolean isOursOnTop() {
        return ours().equals(topActivity());
    }

    @SuppressWarnings("deprecation")
    static boolean screenIsOn(Context c) {
        PowerManager pm = (PowerManager) c.getSystemService(POWER_SERVICE);
        return pm == null || pm.isScreenOn();
    }

    @Override
    public void onCreate() {
        super.onCreate();
        instance = this;
        prefs = getSharedPreferences("cfg", MODE_PRIVATE);
        IntentFilter f = new IntentFilter();
        f.addAction(Intent.ACTION_SCREEN_ON);
        f.addAction(Intent.ACTION_SCREEN_OFF);
        registerReceiver(screenReceiver, f); // SCREEN_ON/OFF 는 매니페스트 등록이 안 되므로 여기서
        screenOn = screenIsOn(this);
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
        main.removeCallbacks(prearm);
        main.removeCallbacks(maybeShow);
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

    /** 화면 켜짐·InfoActivity 상태가 바뀔 때마다 불린다. 바뀐 경우에만 애드온에 알린다. */
    void updateVisible() {
        boolean v = screenOn && InfoActivity.isShowing();
        if (v == visible) {
            return;
        }
        visible = v;
        Log.i(TAG, "visible " + v);
        try {
            link.send(new JSONObject().put("t", "visible").put("on", v));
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
