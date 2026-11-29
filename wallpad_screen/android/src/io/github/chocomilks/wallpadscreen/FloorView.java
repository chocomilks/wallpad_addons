package io.github.chocomilks.wallpadscreen;

import android.content.Context;
import android.graphics.Typeface;
import android.os.SystemClock;
import android.util.Log;
import android.util.TypedValue;
import android.view.Choreographer;
import android.view.Gravity;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.TextView;

/**
 * 층수 표시. 값이 바뀌면 이동 방향으로 숫자가 굴러간다.
 *   숫자가 작아지면(내려감): 새 숫자가 위에서 내려오고 옛 숫자는 아래로 빠짐 / 커지면: 그 반대
 *   숫자로 못 읽으면(—): 엘베 방향 값, 그것도 멈춤이면 제자리 교차 페이드
 *
 * 월패드는 시스템 애니메이터 배율(animator_duration_scale)이 꺼져 있어 ValueAnimator/ViewPropertyAnimator 가
 * 곧바로 끝 상태로 건너뛴다. 그래서 Choreographer 프레임마다 경과 시간으로 직접 위치를 계산한다
 * (시스템 설정은 코맥스 화면에도 영향을 주므로 바꾸지 않는다).
 */
final class FloorView extends FrameLayout implements Choreographer.FrameCallback {
    private static final long DURATION = 600;

    private TextView cur;
    private TextView spare;
    private int color;
    // 진행 중인 전환
    private TextView in;
    private TextView out;
    private float from; // in 의 시작 translationY (0 이면 교차 페이드)
    private long start = -1;

    FloorView(Context c, int textPx) {
        super(c);
        setClipChildren(true);
        cur = make(c, textPx);
        spare = make(c, textPx);
        spare.setVisibility(INVISIBLE);
        addView(cur);
        addView(spare);
    }

    private TextView make(Context c, int px) {
        TextView t = new TextView(c);
        t.setTextSize(TypedValue.COMPLEX_UNIT_PX, px);
        t.setTypeface(Typeface.create("sans-serif-light", Typeface.NORMAL));
        t.setIncludeFontPadding(false);
        t.setSingleLine(true);
        t.setGravity(Gravity.CENTER);
        t.setLayoutParams(new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT));
        return t;
    }

    void setColor(int c) {
        if (c == color) {
            return;
        }
        color = c;
        cur.setTextColor(c);
        spare.setTextColor(c);
    }

    /** dir: "up" | "down" | 그 외(멈춤) */
    void setFloor(String text, String dir) {
        if (text.contentEquals(cur.getText())) {
            return;
        }
        String old = cur.getText().toString();
        finishNow();
        int h = getHeight();
        Log.i(LinkServer.TAG, "floor " + old + "→" + text + " " + dir + " h=" + h);
        if (h == 0 || old.length() == 0 || getWindowToken() == null) { // 아직 그려지기 전이면 바로
            cur.setText(text);
            return;
        }
        in = spare;
        out = cur;
        in.setText(text);
        in.setTextColor(color);
        in.setVisibility(VISIBLE);
        // 굴러가는 방향은 숫자 크기로 정한다(도착 순간엔 방향 값이 멈춤·반대로 먼저 바뀌기 때문).
        // 숫자로 못 읽을 때만 엘베 방향 값을 쓴다.
        Integer a = level(old);
        Integer b = level(text);
        String roll = (a != null && b != null) ? (b > a ? "up" : "down") : dir;
        from = "down".equals(roll) ? -h : "up".equals(roll) ? h : 0f;
        cur = in;
        spare = out;
        start = SystemClock.uptimeMillis();
        apply(0f);
        Choreographer.getInstance().postFrameCallback(this);
    }

    @Override
    public void doFrame(long frameTimeNanos) {
        if (start < 0) {
            return;
        }
        float t = (SystemClock.uptimeMillis() - start) / (float) DURATION;
        if (t >= 1f) {
            finishNow();
            return;
        }
        apply(t);
        Choreographer.getInstance().postFrameCallback(this);
    }

    /** t: 0..1 진행률 → 감속 곡선으로 위치·투명도 */
    private void apply(float t) {
        float e = 1f - (1f - t) * (1f - t) * (1f - t); // easeOutCubic
        if (from != 0f) {
            in.setTranslationY(from * (1f - e));
            out.setTranslationY(-from * e);
            in.setAlpha(0.3f + 0.7f * e);
            out.setAlpha(1f - e);
        } else {
            in.setTranslationY(0);
            in.setAlpha(e);
            out.setAlpha(1f - e);
        }
    }

    private void finishNow() {
        if (start < 0) {
            return;
        }
        start = -1;
        Choreographer.getInstance().removeFrameCallback(this);
        in.setTranslationY(0);
        in.setAlpha(1f);
        reset(out);
    }

    @Override
    protected void onDetachedFromWindow() {
        finishNow();
        super.onDetachedFromWindow();
    }

    /** "7" → 7, "B1" → -1, "B2" → -2, 그 외 null (지하는 1층보다 아래로) */
    static Integer level(String f) {
        if (f == null) {
            return null;
        }
        String t = f.trim().toUpperCase();
        try {
            if (t.startsWith("B")) {
                return -Integer.parseInt(t.substring(1));
            }
            return Integer.parseInt(t);
        } catch (NumberFormatException e) {
            return null;
        }
    }

    private static void reset(View v) {
        v.setVisibility(INVISIBLE);
        v.setTranslationY(0);
        v.setAlpha(1f);
    }
}
