package io.github.chocomilks.wallpadscreen;

import android.content.Context;
import android.graphics.Typeface;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.animation.DecelerateInterpolator;
import android.widget.FrameLayout;
import android.widget.TextView;

/**
 * 층수 표시. 값이 바뀌면 이동 방향으로 숫자가 굴러간다.
 *   내려가는 중: 새 숫자가 위에서 내려오고 옛 숫자는 아래로 빠짐 / 올라가는 중: 그 반대
 *   멈춤·모름: 제자리에서 교차 페이드
 * 1초 폴링보다 짧게(0.35초) 끝나도록. 애니메이션 도중 새 값이 오면 즉시 정리하고 다시 시작.
 */
final class FloorView extends FrameLayout {
    private static final long DURATION = 350;

    private TextView cur;
    private TextView spare;
    private int color;

    FloorView(Context c, int textPx) {
        super(c);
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
        color = c;
        cur.setTextColor(c);
        spare.setTextColor(c);
    }

    /** dir: "up" | "down" | 그 외(멈춤) */
    void setFloor(String text, String dir) {
        if (text.contentEquals(cur.getText())) {
            return;
        }
        finishRunning();
        int h = getHeight();
        if (h == 0 || cur.getText().length() == 0) { // 아직 그려지기 전이면 바로
            cur.setText(text);
            return;
        }
        final TextView in = spare;
        final TextView out = cur;
        in.setText(text);
        in.setTextColor(color);
        in.setVisibility(VISIBLE);
        DecelerateInterpolator ease = new DecelerateInterpolator(1.6f);
        if ("up".equals(dir) || "down".equals(dir)) {
            int from = "down".equals(dir) ? -h : h;
            in.setTranslationY(from);
            in.setAlpha(1f);
            in.animate().translationY(0).setDuration(DURATION).setInterpolator(ease).start();
            out.animate().translationY(-from).alpha(0.2f).setDuration(DURATION).setInterpolator(ease)
                    .withEndAction(new Runnable() {
                        @Override
                        public void run() {
                            reset(out);
                        }
                    }).start();
        } else {
            in.setTranslationY(0);
            in.setAlpha(0f);
            in.animate().alpha(1f).setDuration(DURATION).start();
            out.animate().alpha(0f).setDuration(DURATION).withEndAction(new Runnable() {
                @Override
                public void run() {
                    reset(out);
                }
            }).start();
        }
        cur = in;
        spare = out;
    }

    private void finishRunning() {
        cur.animate().cancel();
        spare.animate().cancel();
        cur.setTranslationY(0);
        cur.setAlpha(1f);
        reset(spare);
    }

    private static void reset(View v) {
        v.setVisibility(INVISIBLE);
        v.setTranslationY(0);
        v.setAlpha(1f);
    }
}
