package io.github.chocomilks.wallpadscreen;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Path;
import android.os.SystemClock;
import android.view.View;

/**
 * 이동 방향 표시: 셰브론 3개가 이동 방향으로 차례로 밝아지며 흐른다 (˄˄˄ / ˅˅˅).
 * 멈춤이면 아무것도 그리지 않고 다음 프레임도 요청하지 않는다(유휴 CPU 0).
 * 월패드는 시스템 애니메이터 배율이 꺼져 있어 ValueAnimator 를 쓰지 않고, 그릴 때마다 시각으로 위상을 계산한 뒤
 * postInvalidateOnAnimation() 으로 다음 프레임을 요청한다.
 */
final class ChevronView extends View {
    private static final long PERIOD = 1100; // 한 바퀴 (엘베 한 층 ≈ 1.5초보다 약간 빠르게)
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Path path = new Path();
    private String dir = "stop";

    ChevronView(Context c) {
        super(c);
        paint.setStyle(Paint.Style.STROKE);
        paint.setStrokeCap(Paint.Cap.ROUND);
        paint.setStrokeJoin(Paint.Join.ROUND);
    }

    void setColor(int c) {
        paint.setColor(c);
        invalidate();
    }

    void setDirection(String d) {
        String nd = "up".equals(d) || "down".equals(d) ? d : "stop";
        if (nd.equals(dir)) {
            return;
        }
        dir = nd;
        invalidate();
    }

    @Override
    protected void onDraw(Canvas c) {
        if ("stop".equals(dir)) {
            return;
        }
        float phase = (SystemClock.uptimeMillis() % PERIOD) / (float) PERIOD;
        boolean up = "up".equals(dir);
        float w = getWidth();
        float h = getHeight();
        float cw = w * 0.8f;           // 셰브론 폭
        float ch = cw * 0.45f;         // 셰브론 높이
        float gap = (h - ch) / 3f;     // 3개 간격
        paint.setStrokeWidth(Math.max(3f, w * 0.12f));
        int base = paint.getAlpha();
        for (int i = 0; i < 3; i++) {
            // 흐름 순서: 올라갈 땐 아래(2)부터, 내려갈 땐 위(0)부터
            int order = up ? 2 - i : i;
            float x = phase - order / 3f;
            if (x < 0) {
                x += 1f;
            }
            float glow = x < 0.3f ? x / 0.3f : x < 0.6f ? 1f - (x - 0.3f) / 0.3f : 0f;
            paint.setAlpha((int) (base * (0.18f + 0.82f * glow)));
            float top = gap * i + gap * 0.5f;
            float left = (w - cw) / 2f;
            path.reset();
            if (up) {
                path.moveTo(left, top + ch);
                path.lineTo(w / 2f, top);
                path.lineTo(left + cw, top + ch);
            } else {
                path.moveTo(left, top);
                path.lineTo(w / 2f, top + ch);
                path.lineTo(left + cw, top);
            }
            c.drawPath(path, paint);
        }
        paint.setAlpha(base);
        postInvalidateOnAnimation(); // 움직이는 동안만 다음 프레임
    }
}
