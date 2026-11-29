package io.github.chocomilks.wallpadscreen;

import android.animation.Animator;
import android.animation.AnimatorListenerAdapter;
import android.animation.AnimatorSet;
import android.animation.ObjectAnimator;
import android.content.Context;
import android.graphics.Typeface;
import android.util.Log;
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
 * 엘베 한 층 ≈ 1.5초, 폴링 1초라 0.6초면 다음 값 전에 끝난다. 도중에 새 값이 오면 즉시 정리하고 다시 시작.
 * (0.2.0 은 0.35초 ViewPropertyAnimator 였는데 월패드 LCD 에서 거의 안 보여서 길게·명시적으로 바꿈)
 */
final class FloorView extends FrameLayout {
    private static final long DURATION = 600;

    private TextView cur;
    private TextView spare;
    private AnimatorSet running;
    private int color;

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
        if (running != null) {
            running.end(); // 진행 중이면 끝 상태로 정리 (onAnimationEnd 에서 spare 리셋)
        }
        int h = getHeight();
        Log.i(LinkServer.TAG, "floor " + old + "→" + text + " " + dir + " h=" + h);
        if (h == 0 || old.length() == 0) { // 아직 그려지기 전이면 바로
            cur.setText(text);
            return;
        }
        final TextView in = spare;
        final TextView out = cur;
        in.setText(text);
        in.setTextColor(color);
        in.setVisibility(VISIBLE);
        AnimatorSet set = new AnimatorSet();
        if ("up".equals(dir) || "down".equals(dir)) {
            float from = "down".equals(dir) ? -h : h;
            set.playTogether(
                    ObjectAnimator.ofFloat(in, "translationY", from, 0f),
                    ObjectAnimator.ofFloat(in, "alpha", 0.3f, 1f),
                    ObjectAnimator.ofFloat(out, "translationY", 0f, -from),
                    ObjectAnimator.ofFloat(out, "alpha", 1f, 0f));
        } else {
            in.setTranslationY(0);
            set.playTogether(
                    ObjectAnimator.ofFloat(in, "alpha", 0f, 1f),
                    ObjectAnimator.ofFloat(out, "alpha", 1f, 0f));
        }
        set.setDuration(DURATION);
        set.setInterpolator(new DecelerateInterpolator(1.4f));
        in.setLayerType(LAYER_TYPE_HARDWARE, null);
        out.setLayerType(LAYER_TYPE_HARDWARE, null);
        set.addListener(new AnimatorListenerAdapter() {
            @Override
            public void onAnimationEnd(Animator a) {
                in.setLayerType(LAYER_TYPE_NONE, null);
                out.setLayerType(LAYER_TYPE_NONE, null);
                in.setTranslationY(0);
                in.setAlpha(1f);
                reset(out);
                if (running == a) {
                    running = null;
                }
            }
        });
        cur = in;
        spare = out;
        running = set;
        set.start();
    }

    private static void reset(View v) {
        v.setVisibility(INVISIBLE);
        v.setTranslationY(0);
        v.setAlpha(1f);
    }
}
