package io.github.chocomilks.wallpadscreen;

import android.app.Activity;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.lang.ref.WeakReference;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

/**
 * 대기 정보 화면 (1024×552 — 아래 48px 는 안드로이드 시스템 바).
 *   ┌ 시계·날씨 ───────────┬ 엘리베이터 ──────┐
 *   │ 시계 / 날씨 / 3일    │  층수 ˅˅˅ [호출]  │
 *   ├ 검침 5칸 ────────────┴──────────────────┤
 *   └ 공과금 합계 · 연결 상태 · [월패드 메뉴] ─┘
 * 화면이 꺼질 때 미리 띄워 두므로(ScreenService.prearm) 켜자마자 이 화면이 보인다.
 * 닫히는 경우: 월패드 메뉴/뒤로, 화면이 켜진 상태에서 홈·코맥스 통화 화면 등에 가려짐(onStop).
 * 화면 꺼짐으로 인한 onStop 에서는 닫지 않는다(다음에 켤 때 그대로 보이도록).
 */
public final class InfoActivity extends Activity implements Model.Listener {
    private static WeakReference<InfoActivity> current = new WeakReference<InfoActivity>(null);

    static final int BG = Color.rgb(14, 16, 19);
    static final int CARD = Color.rgb(28, 31, 36);
    static final int TILE = Color.rgb(36, 40, 46);
    static final int TEXT = Color.rgb(236, 237, 238);
    static final int SUB = Color.rgb(154, 160, 166);
    static final int ACCENT = Color.rgb(77, 163, 255);
    static final int UP = Color.rgb(255, 122, 122);
    static final int DOWN = Color.rgb(91, 209, 139);
    static final int OK = Color.rgb(91, 209, 139);
    static final int MOVING = Color.rgb(126, 200, 255);
    static final int ARRIVED = Color.rgb(124, 220, 140);
    static final int FAILED = Color.rgb(255, 112, 92);
    static final int BTN = Color.rgb(46, 74, 110);
    static final int BTN_CALLING = Color.rgb(112, 76, 24);
    static final int BTN_FAILED = Color.rgb(112, 42, 34);

    private final Handler main = new Handler(Looper.getMainLooper());
    private final SimpleDateFormat timeFmt = new SimpleDateFormat("HH:mm", Locale.KOREA);
    private final SimpleDateFormat dateFmt = new SimpleDateFormat("M월 d일 EEEE", Locale.KOREA);

    private TextView clock, date, temp, cond, hilo;
    private WeatherIcon wIcon;
    private final TextView[][] dayCells = new TextView[3][2];
    private final WeatherIcon[] dayIcons = new WeatherIcon[3];
    private final LinearLayout[] dayBoxes = new LinearLayout[3];
    private FloorView evFloor;
    private ChevronView evDir;
    private TextView evLabel;
    private Button evCall;
    private final TextView[][] tiles = new TextView[5][4];
    private final LinearLayout[] tileBoxes = new LinearLayout[5];
    private TextView footer, status;
    private int pendingCmd = -1;
    private String pendingNote = null;

    private boolean resumed = false;

    static void closeIfOpen() {
        InfoActivity a = current.get();
        if (a != null && !a.isFinishing()) {
            a.finish();
        }
    }

    /** 열려 있음(화면 꺼진 채 미리 띄워 둔 것 포함) */
    static boolean isOpen() {
        InfoActivity a = current.get();
        return a != null && !a.isFinishing();
    }

    /** 맨 앞에서 동작 중(onResume~onPause). 실제로 보이는지는 화면 켜짐까지 봐야 함 → ScreenService.updateVisible */
    static boolean isShowing() {
        InfoActivity a = current.get();
        return a != null && !a.isFinishing() && a.resumed;
    }

    static void onAck(int id, boolean ok, String msg) {
        InfoActivity a = current.get();
        if (a != null && id == a.pendingCmd) {
            a.pendingCmd = -1;
            a.pendingNote = ok ? null : (msg != null && msg.length() > 0 ? msg : "호출 실패");
            a.render();
        }
    }

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        current = new WeakReference<InfoActivity>(this);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
        setContentView(build());
    }

    @Override
    protected void onResume() {
        super.onResume();
        current = new WeakReference<InfoActivity>(this);
        resumed = true;
        Model.addListener(this);
        render();
        tick.run();
        visibilityChanged();
    }

    @Override
    protected void onPause() {
        super.onPause();
        resumed = false;
        main.removeCallbacks(tick);
        Model.removeListener(this);
        visibilityChanged();
    }

    @Override
    protected void onStop() {
        super.onStop();
        // 화면이 켜진 채로 가려졌다면(홈 버튼·코맥스 통화 화면 등) 닫는다 — 뒤에 남았다가 엉뚱할 때 나타나지 않게.
        // 화면이 꺼져서 멈춘 거면 그대로 둔다(다음에 켜면 바로 이 화면).
        if (ScreenService.screenIsOn(this)) {
            finish();
        }
    }

    @Override
    protected void onDestroy() {
        if (current.get() == this) {
            current = new WeakReference<InfoActivity>(null);
        }
        super.onDestroy();
        visibilityChanged();
    }

    private static void visibilityChanged() {
        ScreenService s = ScreenService.get();
        if (s != null) {
            s.updateVisible();
        }
    }

    @Override
    public void onModelChanged() {
        render();
    }

    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            Date now = new Date();
            clock.setText(timeFmt.format(now));
            date.setText(dateFmt.format(now));
            renderStatus();
            main.postDelayed(this, 1000);
        }
    };

    // ---------- 그리기 ----------

    private void render() {
        JSONObject w = Model.section("weather");
        temp.setText(w.optString("temp", "—"));
        cond.setText(w.optString("cond", ""));
        hilo.setText(w.optString("hilo", ""));
        wIcon.setKind(w.optString("icon"));
        JSONArray d = w.optJSONArray("days");
        for (int i = 0; i < dayBoxes.length; i++) {
            JSONObject o = d != null ? d.optJSONObject(i) : null;
            dayBoxes[i].setVisibility(o == null ? View.INVISIBLE : View.VISIBLE);
            if (o == null) {
                continue;
            }
            dayCells[i][0].setText(o.optString("d"));
            dayCells[i][1].setText(o.optString("t"));
            dayIcons[i].setKind(o.optString("icon"));
        }

        JSONObject ev = Model.section("ev");
        String dir = ev.optString("dir", "stop");
        String call = ev.optString("call", "idle");
        boolean arrived = ev.optBoolean("arrived");
        int floorColor = "failed".equals(call) ? FAILED : arrived ? ARRIVED
                : ("up".equals(dir) || "down".equals(dir)) ? MOVING : TEXT;
        evFloor.setColor(floorColor);
        evFloor.setFloor(ev.optString("floor", "—"), dir);
        evDir.setColor(MOVING);
        evDir.setDirection(dir);
        evLabel.setText(ev.optString("label", ""));
        int btn = BTN;
        if (pendingCmd > 0) {
            evCall.setText("호출 요청…");
        } else if ("calling".equals(call)) {
            evCall.setText("호출 중…");
            btn = BTN_CALLING;
        } else if (arrived) {
            evCall.setText("도착");
        } else if ("failed".equals(call) || pendingNote != null) {
            evCall.setText("호출 실패 · 다시");
            btn = BTN_FAILED;
        } else {
            evCall.setText("호출");
        }
        evCall.setBackgroundDrawable(round(btn, 10));
        if (ev.optBoolean("keep_on")) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        }

        JSONObject m = Model.section("meter");
        JSONArray ts = m.optJSONArray("tiles");
        for (int i = 0; i < tiles.length; i++) {
            JSONObject t = ts != null ? ts.optJSONObject(i) : null;
            tileBoxes[i].setVisibility(t == null ? View.INVISIBLE : View.VISIBLE);
            if (t == null) {
                continue;
            }
            tiles[i][0].setText(t.optString("name"));
            tiles[i][1].setText(t.optString("value", "—"));
            // 3줄: 증감(색) / 4줄: 예상 요금 — 한 줄에 몰면 '지난달의 9.4배 · 예상 5.4만원' 이 잘림
            String delta = t.optString("delta", "");
            String sub = t.optString("sub", "");
            String trend = t.optString("trend", "flat");
            if (delta.length() > 0) {
                tiles[i][2].setText(delta);
                tiles[i][2].setTextColor("up".equals(trend) ? UP : "down".equals(trend) ? DOWN : SUB);
                tiles[i][3].setText(sub);
            } else {
                tiles[i][2].setText(sub);
                tiles[i][2].setTextColor(SUB);
                tiles[i][3].setText("");
            }
        }
        footer.setText(m.optString("footer", ""));
        renderStatus();
    }

    private void renderStatus() {
        if (Model.isLive()) {
            status.setText("● 연결됨");
            status.setTextColor(OK);
        } else {
            status.setText("● 연결 끊김");
            status.setTextColor(SUB);
        }
    }

    // ---------- 레이아웃 (리소스 없이 코드로; 160dpi 라 dp == px) ----------

    private View build() {
        LinearLayout root = col();
        root.setBackgroundColor(BG);
        root.setPadding(14, 14, 14, 10);

        LinearLayout top = row();
        root.addView(top, lp(-1, 0, 1f));

        // 왼쪽: 시계 / 현재 날씨 / 3일 예보
        LinearLayout left = card();
        top.addView(left, lpW(1.35f, 0, 0, 10, 0));
        clock = text(84, TEXT, true);
        date = text(20, SUB, false);
        left.addView(clock);
        left.addView(date);
        left.addView(new View(this), lp(-1, 0, 1f));
        LinearLayout wrow = row();
        wrow.setGravity(Gravity.CENTER_VERTICAL);
        wIcon = new WeatherIcon(this, CARD);
        wrow.addView(wIcon, lp(92, 92, 0));
        LinearLayout wcol = col();
        wcol.setPadding(16, 0, 0, 0);
        LinearLayout trow = row();
        trow.setGravity(Gravity.BOTTOM);
        temp = text(58, TEXT, true);
        cond = text(24, SUB, false);
        cond.setPadding(14, 0, 0, 8);
        trow.addView(temp);
        trow.addView(cond);
        wcol.addView(trow);
        hilo = text(18, SUB, false);
        hilo.setPadding(2, 6, 0, 0);
        wcol.addView(hilo);
        wrow.addView(wcol, lp(0, -2, 1f));
        left.addView(wrow);
        left.addView(new View(this), lp(-1, 0, 1f));
        LinearLayout drow = row();
        for (int i = 0; i < 3; i++) {
            LinearLayout cell = col();
            cell.setGravity(Gravity.CENTER_HORIZONTAL);
            cell.setBackgroundDrawable(round(TILE, 10));
            cell.setPadding(6, 6, 6, 8);
            dayCells[i][0] = text(16, SUB, false);
            dayIcons[i] = new WeatherIcon(this, TILE);
            dayCells[i][1] = text(17, TEXT, false);
            cell.addView(dayCells[i][0]);
            cell.addView(dayIcons[i], lp(38, 38, 0));
            cell.addView(dayCells[i][1]);
            dayBoxes[i] = cell;
            LinearLayout.LayoutParams dl = new LinearLayout.LayoutParams(0, -2, 1f);
            dl.setMargins(0, 0, i < 2 ? 8 : 0, 0);
            drow.addView(cell, dl);
        }
        left.addView(drow);

        // 오른쪽: 엘리베이터
        LinearLayout right = card();
        top.addView(right, lpW(1f, 0, 0, 0, 0));
        right.addView(text(18, SUB, false, "엘리베이터"));
        LinearLayout frow = row();
        frow.setGravity(Gravity.CENTER);
        evFloor = new FloorView(this, 150);
        evDir = new ChevronView(this);
        frow.addView(evFloor, lp(210, -1, 0));
        LinearLayout.LayoutParams dlp = lp(46, 118, 0);
        dlp.leftMargin = 4;
        frow.addView(evDir, dlp);
        right.addView(frow, lp(-1, 0, 1f));
        evLabel = text(18, SUB, false);
        evLabel.setGravity(Gravity.CENTER);
        right.addView(evLabel, lp(-1, -2, 0));
        evCall = new Button(this);
        evCall.setTextSize(TypedValue.COMPLEX_UNIT_PX, 24);
        evCall.setTextColor(TEXT);
        evCall.setBackgroundDrawable(round(BTN, 10));
        evCall.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                callElevator();
            }
        });
        LinearLayout.LayoutParams clp = lp(-1, 64, 0);
        clp.topMargin = 10;
        right.addView(evCall, clp);

        // 검침 5칸
        LinearLayout meter = row();
        LinearLayout.LayoutParams mlp = lp(-1, 108, 0); // 4줄 + 한글 아래 여백
        mlp.topMargin = 10;
        root.addView(meter, mlp);
        for (int i = 0; i < 5; i++) {
            LinearLayout t = col();
            t.setBackgroundDrawable(round(TILE, 10));
            t.setPadding(14, 4, 8, 4);
            tiles[i][0] = text(14, SUB, false);
            tiles[i][1] = text(23, TEXT, true);
            tiles[i][2] = text(15, SUB, false);
            tiles[i][3] = text(14, SUB, false);
            for (TextView tv : tiles[i]) {
                // 한글(DroidSansFallback)은 글꼴 여백을 끄면 아랫부분이 잘린다('예상 5.2만원')
                tv.setIncludeFontPadding(true);
                tv.setEllipsize(android.text.TextUtils.TruncateAt.END);
                t.addView(tv);
            }
            tileBoxes[i] = t;
            meter.addView(t, lpW(1f, 0, 0, i < 4 ? 8 : 0, 0));
        }

        // 아래 줄
        LinearLayout foot = row();
        foot.setGravity(Gravity.CENTER_VERTICAL);
        LinearLayout.LayoutParams flp = lp(-1, 48, 0);
        flp.topMargin = 8;
        root.addView(foot, flp);
        footer = text(17, SUB, false);
        foot.addView(footer, lp(0, -2, 1f));
        status = text(16, SUB, false);
        status.setPadding(0, 0, 16, 0);
        foot.addView(status);
        Button menu = new Button(this);
        menu.setText("월패드 메뉴");
        menu.setTextSize(TypedValue.COMPLEX_UNIT_PX, 18);
        menu.setTextColor(TEXT);
        menu.setBackgroundDrawable(round(TILE, 8));
        menu.setPadding(22, 0, 22, 0);
        menu.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                finish();
            }
        });
        foot.addView(menu, lp(-2, 44, 0));
        return root;
    }

    private void callElevator() {
        if (pendingCmd > 0) {
            return;
        }
        ScreenService s = ScreenService.get();
        int id = s == null ? -1 : s.sendCmd("ev_call");
        if (id < 0) {
            pendingNote = "연결 안 됨";
            evCall.setText("연결 안 됨");
            return;
        }
        pendingCmd = id;
        pendingNote = null;
        render();
        final int mine = id;
        main.postDelayed(new Runnable() { // 응답이 안 오면 10초 뒤 풀기
            @Override
            public void run() {
                if (pendingCmd == mine) {
                    pendingCmd = -1;
                    pendingNote = "응답 없음";
                    render();
                }
            }
        }, 10_000);
    }

    private LinearLayout row() {
        LinearLayout l = new LinearLayout(this);
        l.setOrientation(LinearLayout.HORIZONTAL);
        return l;
    }

    private LinearLayout col() {
        LinearLayout l = new LinearLayout(this);
        l.setOrientation(LinearLayout.VERTICAL);
        return l;
    }

    private LinearLayout card() {
        LinearLayout l = col();
        l.setBackgroundDrawable(round(CARD, 14));
        l.setPadding(22, 16, 22, 18);
        return l;
    }

    private TextView text(int px, int color, boolean light) {
        TextView t = new TextView(this);
        t.setTextSize(TypedValue.COMPLEX_UNIT_PX, px);
        t.setTextColor(color);
        t.setSingleLine(true);
        t.setIncludeFontPadding(false);
        if (light) {
            t.setTypeface(Typeface.create("sans-serif-light", Typeface.NORMAL));
        }
        return t;
    }

    private TextView text(int px, int color, boolean light, String s) {
        TextView t = text(px, color, light);
        t.setText(s);
        return t;
    }

    private static GradientDrawable round(int color, int radius) {
        GradientDrawable g = new GradientDrawable();
        g.setColor(color);
        g.setCornerRadius(radius);
        return g;
    }

    private static LinearLayout.LayoutParams lp(int w, int h, float weight) {
        return new LinearLayout.LayoutParams(w, h, weight);
    }

    private static LinearLayout.LayoutParams lpW(float weight, int l, int t, int r, int b) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(0, -1, weight);
        p.setMargins(l, t, r, b);
        return p;
    }
}
