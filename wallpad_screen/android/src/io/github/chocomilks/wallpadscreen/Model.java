package io.github.chocomilks.wallpadscreen;

import android.os.SystemClock;

import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;

/**
 * 애드온이 보내준 화면 데이터(뷰 모델)를 들고 있는 곳. 메인 스레드에서만 만진다.
 * 데이터 구조는 애드온(screen/view.py)이 정하고, 앱은 섹션 단위로 받아 그대로 그린다.
 *   weather / ev / meter  — 섹션별 JSON (patch 는 섹션을 통째로 교체)
 */
final class Model {
    interface Listener {
        void onModelChanged();
    }

    /** 마지막 수신 뒤 이 시간이 지나면 '연결 끊김' 으로 본다. 애드온은 10초마다 ping. */
    static final long STALE_MS = 30_000L;
    /** 이 시간 안에 받은 데이터가 없으면 화면을 켜도 내 화면을 띄우지 않는다(애드온이 꺼진 경우 순정 동작). */
    static final long SHOW_WINDOW_MS = 10 * 60_000L;

    private static JSONObject data = new JSONObject();
    private static long lastRx = 0;
    private static boolean connected = false;
    private static final List<Listener> listeners = new ArrayList<Listener>();

    private Model() {
    }

    static JSONObject data() {
        return data;
    }

    static JSONObject section(String name) {
        JSONObject o = data.optJSONObject(name);
        return o != null ? o : new JSONObject();
    }

    static void replaceAll(JSONObject d) {
        data = d != null ? d : new JSONObject();
        touch();
        fire();
    }

    static void merge(JSONObject d) {
        if (d == null) {
            return;
        }
        try {
            Iterator<?> it = d.keys();
            while (it.hasNext()) {
                String k = (String) it.next();
                data.put(k, d.get(k));
            }
        } catch (Exception ignored) {
            // JSONException: 키는 방금 읽은 것이라 실제로는 안 남
        }
        touch();
        fire();
    }

    static void touch() {
        lastRx = SystemClock.elapsedRealtime();
    }

    static void setConnected(boolean c) {
        if (connected != c) {
            connected = c;
            fire();
        }
    }

    static boolean isLive() {
        return connected && lastRx > 0 && SystemClock.elapsedRealtime() - lastRx < STALE_MS;
    }

    /** 화면을 켤 때 내 화면을 띄울 만큼 최근 데이터가 있나. */
    static boolean worthShowing() {
        return lastRx > 0 && data.length() > 0
                && SystemClock.elapsedRealtime() - lastRx < SHOW_WINDOW_MS;
    }

    static void addListener(Listener l) {
        if (!listeners.contains(l)) {
            listeners.add(l);
        }
    }

    static void removeListener(Listener l) {
        listeners.remove(l);
    }

    static void fire() {
        for (Listener l : new ArrayList<Listener>(listeners)) {
            l.onModelChanged();
        }
    }
}
