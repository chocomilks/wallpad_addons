package io.github.chocomilks.wallpadscreen;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.view.View;

/**
 * HA 날씨 상태(sunny, partlycloudy, rainy …)를 단순한 도형으로 그린다 (이미지 리소스 없음).
 * 좌표는 0..1 단위로 잡고 뷰 크기에 맞춰 늘린다.
 */
final class WeatherIcon extends View {
    static final int SUN = Color.rgb(255, 196, 61);
    static final int MOON = Color.rgb(232, 226, 196);
    static final int CLOUD = Color.rgb(196, 204, 214);
    static final int CLOUD_DARK = Color.rgb(140, 150, 162);
    static final int RAIN = Color.rgb(110, 180, 255);
    static final int SNOW = Color.rgb(240, 244, 250);
    static final int BOLT = Color.rgb(255, 214, 70);

    private final Paint fill = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint line = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Path path = new Path();
    private final RectF rect = new RectF();
    private final int bg;
    private String kind = "";
    private float s; // 한 변 크기
    private float ox, oy;

    WeatherIcon(Context c, int background) {
        super(c);
        bg = background;
        fill.setStyle(Paint.Style.FILL);
        line.setStyle(Paint.Style.STROKE);
        line.setStrokeCap(Paint.Cap.ROUND);
    }

    void setKind(String k) {
        String n = k == null ? "" : k;
        if (!n.equals(kind)) {
            kind = n;
            invalidate();
        }
    }

    @Override
    protected void onDraw(Canvas c) {
        s = Math.min(getWidth(), getHeight());
        ox = (getWidth() - s) / 2f;
        oy = (getHeight() - s) / 2f;
        line.setStrokeWidth(s * 0.06f);
        String k = kind;
        if ("sunny".equals(k)) {
            sun(c, 0.5f, 0.5f, 0.2f);
        } else if ("clear-night".equals(k)) {
            moon(c, 0.5f, 0.5f, 0.27f);
        } else if ("partlycloudy".equals(k)) {
            sun(c, 0.64f, 0.36f, 0.15f);
            cloud(c, 0.44f, 0.6f, 0.78f, CLOUD);
        } else if ("cloudy".equals(k) || "exceptional".equals(k)) {
            cloud(c, 0.62f, 0.42f, 0.6f, CLOUD_DARK);
            cloud(c, 0.46f, 0.6f, 0.8f, CLOUD);
        } else if ("rainy".equals(k) || "pouring".equals(k)) {
            cloud(c, 0.5f, 0.45f, 0.84f, CLOUD);
            int n = "pouring".equals(k) ? 4 : 3;
            line.setColor(RAIN);
            for (int i = 0; i < n; i++) {
                float x = 0.3f + i * (0.4f / (n - 1));
                c.drawLine(px(x), py(0.72f), px(x - 0.06f), py(0.9f), line);
            }
        } else if ("snowy".equals(k) || "snowy-rainy".equals(k) || "hail".equals(k)) {
            cloud(c, 0.5f, 0.45f, 0.84f, CLOUD);
            fill.setColor(SNOW);
            for (int i = 0; i < 3; i++) {
                c.drawCircle(px(0.32f + i * 0.18f), py(i == 1 ? 0.86f : 0.78f), s * 0.045f, fill);
            }
        } else if ("lightning".equals(k) || "lightning-rainy".equals(k)) {
            cloud(c, 0.5f, 0.42f, 0.84f, CLOUD_DARK);
            fill.setColor(BOLT);
            path.reset();
            path.moveTo(px(0.52f), py(0.58f));
            path.lineTo(px(0.4f), py(0.78f));
            path.lineTo(px(0.5f), py(0.78f));
            path.lineTo(px(0.44f), py(0.95f));
            path.lineTo(px(0.62f), py(0.7f));
            path.lineTo(px(0.52f), py(0.7f));
            path.lineTo(px(0.58f), py(0.58f));
            path.close();
            c.drawPath(path, fill);
        } else if ("fog".equals(k)) {
            line.setColor(CLOUD);
            for (int i = 0; i < 4; i++) {
                float y = 0.3f + i * 0.14f;
                c.drawLine(px(0.18f + (i % 2) * 0.08f), py(y), px(0.82f - ((i + 1) % 2) * 0.08f), py(y), line);
            }
        } else if ("windy".equals(k) || "windy-variant".equals(k)) {
            line.setColor(CLOUD);
            line.setStyle(Paint.Style.STROKE);
            for (int i = 0; i < 3; i++) {
                float y = 0.32f + i * 0.18f;
                float end = i == 1 ? 0.82f : 0.68f;
                path.reset();
                path.moveTo(px(0.16f), py(y));
                path.lineTo(px(end), py(y));
                path.quadTo(px(end + 0.12f), py(y), px(end + 0.1f), py(y - 0.08f));
                c.drawPath(path, line);
            }
        }
    }

    private float px(float x) {
        return ox + x * s;
    }

    private float py(float y) {
        return oy + y * s;
    }

    private void sun(Canvas c, float cx, float cy, float r) {
        fill.setColor(SUN);
        c.drawCircle(px(cx), py(cy), r * s, fill);
        line.setColor(SUN);
        for (int i = 0; i < 8; i++) {
            double a = Math.PI / 4 * i;
            float r1 = r * 1.35f;
            float r2 = r * 1.75f;
            c.drawLine(px(cx + (float) Math.cos(a) * r1), py(cy + (float) Math.sin(a) * r1),
                    px(cx + (float) Math.cos(a) * r2), py(cy + (float) Math.sin(a) * r2), line);
        }
    }

    private void moon(Canvas c, float cx, float cy, float r) {
        fill.setColor(MOON);
        c.drawCircle(px(cx), py(cy), r * s, fill);
        fill.setColor(bg); // 배경색 원으로 깎아 초승달
        c.drawCircle(px(cx + r * 0.55f), py(cy - r * 0.35f), r * 0.85f * s, fill);
    }

    /** 가운데 아래(cx, cy) 기준 폭 w 짜리 구름: 둥근 바닥 + 봉우리 2개. */
    private void cloud(Canvas c, float cx, float cy, float w, int color) {
        fill.setColor(color);
        float h = w * 0.3f;
        rect.set(px(cx - w / 2f), py(cy - h / 2f), px(cx + w / 2f), py(cy + h / 2f));
        c.drawRoundRect(rect, h / 2f * s, h / 2f * s, fill);
        c.drawCircle(px(cx - w * 0.14f), py(cy - h * 0.45f), w * 0.22f * s, fill);
        c.drawCircle(px(cx + w * 0.14f), py(cy - h * 0.55f), w * 0.28f * s, fill);
    }
}
