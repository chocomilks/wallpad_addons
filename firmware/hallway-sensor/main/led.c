// 현관 얼굴인식 표시등: WS2812B 8x8 매트릭스(또는 스틱)에 Doorface 진행 상황을 표시
//  - Doorface 애드온이 MQTT doorface/progress 로 보내는 {"s":상태,"n":k,"need":m}를 받아 그림
//  - 전류 상한(기본 400mA)을 넘지 않도록 매 프레임 밝기를 자동으로 낮춤 (1A 어댑터에서 보드와 함께 쓰기 위함)
#include <string.h>
#include <math.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "driver/rmt_tx.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "cJSON.h"
#include "led_strip_encoder.h"
#include "app.h"

static const char *TAG = "led";

#define W 8
#define NPIX 64
#define RES_HZ 10000000
#define MA_PER_CH 20.0f      // WS2812B 채널(R/G/B) 하나를 최대로 켤 때 약 20mA (보수적으로)
#define MA_IDLE_PER_PIX 1.0f // 꺼져 있어도 LED 칩 하나당 약 1mA

typedef enum { S_OFF, S_START, S_READY, S_PROG, S_PASS, S_FAIL, S_SKIP, S_TEST } led_state_t;

static rmt_channel_handle_t s_chan;
static rmt_encoder_handle_t s_enc;
static SemaphoreHandle_t s_mx;
static led_state_t s_state = S_OFF;
static int s_n, s_need = 1;
static int64_t s_since;        // 상태 시작 시각(us)
static int64_t s_last_msg;     // 마지막 메시지 시각(us)
static bool s_on;
static int s_count = NPIX;
static float s_last_ma;

// 8x8 아이콘 (한 줄 = 1바이트, 왼쪽 비트가 왼쪽 픽셀)
static const uint8_t ICON_EYE[8] = {0x00, 0x3C, 0x42, 0x99, 0x99, 0x42, 0x3C, 0x00};
static const uint8_t ICON_CHECK[8] = {0x00, 0x01, 0x03, 0x06, 0x8C, 0xD8, 0x70, 0x20};
static const uint8_t ICON_X[8] = {0x81, 0x42, 0x24, 0x18, 0x18, 0x24, 0x42, 0x81};
static const uint8_t ICON_ARROW_UP[8] = {0x18, 0x3C, 0x7E, 0xDB, 0x18, 0x18, 0x18, 0x18};

static uint8_t s_fb[NPIX][3];   // 논리 좌표 (y*8+x), RGB

static void clear(void) { memset(s_fb, 0, sizeof(s_fb)); }

static void px(int x, int y, uint8_t r, uint8_t g, uint8_t b)
{
    if (x < 0 || x >= W || y < 0 || y >= W) {
        return;
    }
    s_fb[y * W + x][0] = r;
    s_fb[y * W + x][1] = g;
    s_fb[y * W + x][2] = b;
}

static void icon(const uint8_t *ic, uint8_t r, uint8_t g, uint8_t b)
{
    for (int y = 0; y < 8; y++) {
        for (int x = 0; x < 8; x++) {
            if (ic[y] & (0x80 >> x)) {
                px(x, y, r, g, b);
            }
        }
    }
}

// 테두리 28칸을 왼쪽 위부터 시계 방향으로
static void ring_xy(int i, int *x, int *y)
{
    if (i < 7) { *x = i; *y = 0; }
    else if (i < 14) { *x = 7; *y = i - 7; }
    else if (i < 21) { *x = 7 - (i - 14); *y = 7; }
    else { *x = 0; *y = 7 - (i - 21); }
}

// 논리 좌표 → 실제 LED 순서 (회전 + 지그재그 배선)
static int phys_index(int x, int y)
{
    int rx = x, ry = y;
    switch (g_cfg.led_rot & 3) {
    case 1: rx = W - 1 - y; ry = x; break;
    case 2: rx = W - 1 - x; ry = W - 1 - y; break;
    case 3: rx = y; ry = W - 1 - x; break;
    default: break;
    }
    if (g_cfg.led_serpentine && (ry & 1)) {
        rx = W - 1 - rx;
    }
    return ry * W + rx;
}

static void render(void)
{
    int64_t now = esp_timer_get_time();
    float t = (now - s_since) / 1e6f;
    clear();
    switch (s_state) {
    case S_OFF:
        break;
    case S_START: {   // 통화 거는 중: 눈 아이콘이 천천히 숨쉬듯
        float k = 0.35f + 0.65f * (0.5f + 0.5f * sinf(t * 4.0f));
        uint8_t v = (uint8_t)(255 * k);
        icon(ICON_EYE, v, v, v);
        break;
    }
    case S_READY:     // 카메라 준비: 흰 눈 + 흐린 흰 테두리
    case S_PROG: {    // 진행: 테두리를 초록으로 n/need 만큼 채움
        icon(ICON_EYE, 255, 255, 255);
        int fill = s_state == S_PROG && s_need > 0 ? (28 * s_n + s_need / 2) / s_need : 0;
        for (int i = 0; i < 28; i++) {
            int x, y;
            ring_xy(i, &x, &y);
            if (i < fill) {
                px(x, y, 0, 255, 0);
            } else {
                px(x, y, 50, 50, 50);
            }
        }
        break;
    }
    case S_PASS:
        icon(ICON_CHECK, 0, 80, 255);
        break;
    case S_FAIL:
        icon(ICON_X, 255, 0, 0);
        break;
    case S_SKIP:      // 문 사용 직후라 건너뜀: 가운데 노란 점
        px(3, 3, 255, 160, 0); px(4, 3, 255, 160, 0);
        px(3, 4, 255, 160, 0); px(4, 4, 255, 160, 0);
        break;
    case S_TEST: {    // 방향 확인: 위쪽 화살표(흰색) + 왼쪽 위 빨강, 오른쪽 위 초록
        icon(ICON_ARROW_UP, 255, 255, 255);
        px(0, 0, 255, 0, 0);
        px(7, 0, 0, 255, 0);
        break;
    }
    }
}

static void flush(void)
{
    // 밝기 상한 → 전류 계산 → 상한 넘으면 비율로 더 낮춤
    float bri = g_cfg.led_bri / 255.0f;
    float sum = 0;
    for (int i = 0; i < NPIX; i++) {
        sum += s_fb[i][0] + s_fb[i][1] + s_fb[i][2];
    }
    float ma = sum * bri / 255.0f * MA_PER_CH;
    float budget = g_cfg.led_ma - MA_IDLE_PER_PIX * s_count;
    if (budget < 10) {
        budget = 10;
    }
    if (ma > budget) {
        bri *= budget / ma;
        ma = budget;
    }
    s_last_ma = ma + MA_IDLE_PER_PIX * s_count;

    static uint8_t out[NPIX * 3];
    memset(out, 0, sizeof(out));
    for (int y = 0; y < W; y++) {
        for (int x = 0; x < W; x++) {
            int p = phys_index(x, y);
            if (p >= s_count) {
                continue;
            }
            const uint8_t *c = s_fb[y * W + x];
            out[p * 3 + 0] = (uint8_t)(c[1] * bri);   // WS2812B는 GRB 순서
            out[p * 3 + 1] = (uint8_t)(c[0] * bri);
            out[p * 3 + 2] = (uint8_t)(c[2] * bri);
        }
    }
    rmt_transmit_config_t tx = {.loop_count = 0};
    rmt_transmit(s_chan, s_enc, out, s_count * 3, &tx);
    rmt_tx_wait_all_done(s_chan, pdMS_TO_TICKS(50));
}

static void set_state(led_state_t st)
{
    s_state = st;
    s_since = esp_timer_get_time();
}

static void led_task(void *arg)
{
    bool was_dark = false;
    while (1) {
        xSemaphoreTake(s_mx, portMAX_DELAY);
        int64_t now = esp_timer_get_time();
        float t = (now - s_since) / 1e6f;
        float quiet = (now - s_last_msg) / 1e6f;
        // 자동으로 끄기: 결과는 4초(건너뜀 1.5초), 진행 중 메시지가 35초 끊기면(애드온 중단 등)
        if ((s_state == S_PASS || s_state == S_FAIL) && t > 4.0f) {
            set_state(S_OFF);
        } else if (s_state == S_SKIP && t > 1.5f) {
            set_state(S_OFF);
        } else if (s_state == S_TEST && t > 8.0f) {
            set_state(S_OFF);
        } else if ((s_state == S_START || s_state == S_READY || s_state == S_PROG) && quiet > 35.0f) {
            set_state(S_OFF);
        }
        bool dark = s_state == S_OFF;
        if (!dark || !was_dark) {     // 꺼진 상태에선 한 번만 보내고 쉼
            render();
            flush();
        }
        was_dark = dark;
        xSemaphoreGive(s_mx);
        vTaskDelay(pdMS_TO_TICKS(dark ? 200 : 40));
    }
}

void led_start(void)
{
    if (g_cfg.led_gpio < 0) {
        ESP_LOGI(TAG, "표시등 꺼짐 (GPIO 미설정)");
        return;
    }
    s_count = g_cfg.led_count > 0 && g_cfg.led_count <= NPIX ? g_cfg.led_count : NPIX;
    rmt_tx_channel_config_t cc = {
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .gpio_num = g_cfg.led_gpio,
        .mem_block_symbols = 64,
        .resolution_hz = RES_HZ,
        .trans_queue_depth = 2,
    };
    if (rmt_new_tx_channel(&cc, &s_chan) != ESP_OK) {
        ESP_LOGE(TAG, "RMT 채널 생성 실패 (GPIO %d)", g_cfg.led_gpio);
        return;
    }
    led_strip_encoder_config_t ec = {.resolution = RES_HZ};
    if (rmt_new_led_strip_encoder(&ec, &s_enc) != ESP_OK || rmt_enable(s_chan) != ESP_OK) {
        ESP_LOGE(TAG, "RMT 인코더 실패");
        return;
    }
    s_mx = xSemaphoreCreateMutex();
    s_on = true;
    set_state(S_OFF);
    xTaskCreate(led_task, "led", 3072, NULL, 4, NULL);
    ESP_LOGI(TAG, "표시등 GPIO %d, %d개, 밝기 상한 %d/255, 전류 상한 %dmA",
             g_cfg.led_gpio, s_count, g_cfg.led_bri, g_cfg.led_ma);
}

bool led_active(void) { return s_on; }
float led_current_ma(void) { return s_last_ma; }

void led_on_progress(const char *json, int len)
{
    if (!s_on) {
        return;
    }
    cJSON *j = cJSON_ParseWithLength(json, len);
    if (!j) {
        return;
    }
    const cJSON *s = cJSON_GetObjectItem(j, "s");
    if (cJSON_IsString(s)) {
        xSemaphoreTake(s_mx, portMAX_DELAY);
        const char *v = s->valuestring;
        s_last_msg = esp_timer_get_time();
        if (!strcmp(v, "start")) {
            set_state(S_START);
        } else if (!strcmp(v, "ready")) {
            if (s_state != S_PROG) {
                set_state(S_READY);
            }
        } else if (!strcmp(v, "prog")) {
            const cJSON *n = cJSON_GetObjectItem(j, "n"), *need = cJSON_GetObjectItem(j, "need");
            s_n = cJSON_IsNumber(n) ? n->valueint : 0;
            s_need = cJSON_IsNumber(need) && need->valueint > 0 ? need->valueint : 1;
            if (s_state != S_PROG) {
                set_state(S_PROG);
            }
        } else if (!strcmp(v, "pass")) {
            set_state(S_PASS);
        } else if (!strcmp(v, "fail")) {
            set_state(S_FAIL);
        } else if (!strcmp(v, "skip")) {
            set_state(S_SKIP);
        } else {
            set_state(S_OFF);
        }
        xSemaphoreGive(s_mx);
    }
    cJSON_Delete(j);
}

// 웹 설정 페이지의 "표시등 테스트": 방향 확인 화살표 → 진행 → 통과 → 실패 순으로 보여줌
static void test_task(void *arg)
{
    static const struct { led_state_t st; int n, need, ms; } seq[] = {
        {S_TEST, 0, 1, 3000}, {S_START, 0, 1, 2000}, {S_READY, 0, 1, 1000},
        {S_PROG, 1, 4, 700}, {S_PROG, 2, 4, 700}, {S_PROG, 3, 4, 700}, {S_PROG, 4, 4, 700},
        {S_PASS, 0, 1, 2000}, {S_FAIL, 0, 1, 2000}, {S_SKIP, 0, 1, 1500},
    };
    for (int i = 0; i < (int)(sizeof(seq) / sizeof(seq[0])); i++) {
        xSemaphoreTake(s_mx, portMAX_DELAY);
        s_n = seq[i].n;
        s_need = seq[i].need;
        s_last_msg = esp_timer_get_time();
        set_state(seq[i].st);
        xSemaphoreGive(s_mx);
        vTaskDelay(pdMS_TO_TICKS(seq[i].ms));
    }
    xSemaphoreTake(s_mx, portMAX_DELAY);
    set_state(S_OFF);
    xSemaphoreGive(s_mx);
    vTaskDelete(NULL);
}

bool led_test(void)
{
    if (!s_on) {
        return false;
    }
    xTaskCreate(test_task, "ledtest", 2560, NULL, 3, NULL);
    return true;
}
