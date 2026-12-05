// PIR 동작 감지: GPIO 인터럽트 → 30ms 디바운스 → 상태가 바뀌면 MQTT 발행.
// 감지 유지 시간은 PIR 모듈 자체 설정(가변저항 등)을 따름.
#include "driver/gpio.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include <stdio.h>
#include <string.h>
#include "app.h"

static const char *TAG = "pir";
static QueueHandle_t s_q;
static volatile bool s_state;
static volatile uint32_t s_edges;   // 인터럽트 횟수 (30ms보다 짧은 잡음까지 셈)

static void IRAM_ATTR isr(void *arg)
{
    uint32_t v = 1;
    s_edges++;
    xQueueSendFromISR(s_q, &v, NULL);
}

// ---- PIR 기록 (오작동 원인 진단): 감지마다 길이, 그 순간 블루투스·와이파이 상태, 감지 사이 잡음 ----
#define PLOG_N 20
typedef struct {
    int64_t t;
    char s[96];
} plog_t;
static plog_t s_plog[PLOG_N];
static int s_plog_cnt, s_plog_head;
static SemaphoreHandle_t s_plog_mtx;

static void plog_add(const char *s)
{
    if (xSemaphoreTake(s_plog_mtx, pdMS_TO_TICKS(100)) != pdTRUE) {
        return;
    }
    plog_t *e = &s_plog[s_plog_head];
    e->t = uptime_s();
    strlcpy(e->s, s, sizeof(e->s));
    s_plog_head = (s_plog_head + 1) % PLOG_N;
    if (s_plog_cnt < PLOG_N) {
        s_plog_cnt++;
    }
    xSemaphoreGive(s_plog_mtx);
}

void pir_log_publish(void)
{
    static char js[PLOG_N * 112 + 8];
    if (!s_plog_mtx || xSemaphoreTake(s_plog_mtx, pdMS_TO_TICKS(200)) != pdTRUE) {
        return;
    }
    int o = snprintf(js, sizeof(js), "[");
    for (int i = 0; i < s_plog_cnt && o < (int)sizeof(js) - 120; i++) {
        plog_t *e = &s_plog[(s_plog_head - 1 - i + PLOG_N) % PLOG_N];
        o += snprintf(js + o, sizeof(js) - o, "%s\"%llds %s\"", i ? "," : "", e->t, e->s);
    }
    snprintf(js + o, sizeof(js) - o, "]");
    mqtt_pub_pirlog(js);   // 보내는 동안에도 잠금 유지 (공용 버퍼)
    xSemaphoreGive(s_plog_mtx);
}

static int ago_s(int64_t us)   // 몇 초 전 (없으면 -1, 999 넘으면 999)
{
    if (!us) {
        return -1;
    }
    int64_t d = (esp_timer_get_time() - us) / 1000000;
    return d > 999 ? 999 : (int)d;
}

static bool read_active(void)
{
    int lv = gpio_get_level(g_cfg.pir_gpio);
    return g_cfg.pir_active_high ? lv == 1 : lv == 0;
}

static void pir_task(void *arg)
{
    uint32_t v;
    s_state = read_active();
    mqtt_pub_motion(s_state);
    int64_t on_at = 0;
    uint32_t edges_mark = s_edges;   // 직전 감지가 끝난 뒤의 인터럽트 수 기준
    char ctx[48] = "";
    while (1) {
        // 인터럽트를 기다리되, 놓친 변화도 잡도록 1초마다 한 번씩 확인
        xQueueReceive(s_q, &v, pdMS_TO_TICKS(1000));
        vTaskDelay(pdMS_TO_TICKS(30));
        xQueueReset(s_q);
        bool now = read_active();
        if (now != s_state) {
            s_state = now;
            ESP_LOGI(TAG, "동작 %s", now ? "감지" : "없음");
            mqtt_pub_motion(now);
            if (now) {
                // 감지 순간의 무선 상태: 블루투스 연결/마지막 이벤트, 와이파이 신호/마지막 이벤트
                on_at = esp_timer_get_time();
                bool bc = ble_connected(NULL, NULL);
                snprintf(ctx, sizeof(ctx), "BLE%s %d초전 와이%d %d초전", bc ? "연결" : "대기",
                         ago_s(ble_last_event_us()), net_sta_rssi(), ago_s(net_last_event_us()));
            } else if (on_at) {
                int ms = (int)((esp_timer_get_time() - on_at) / 1000);
                // 잡음 = 감지 사이에 들어온 인터럽트 중 실제 감지로 이어지지 않은 것 (감지 1번 = 2번: 켜짐·꺼짐)
                uint32_t e = s_edges;
                int noise = (int)(e - edges_mark) - 2;
                edges_mark = e;
                char line[96];
                snprintf(line, sizeof(line), "%d.%d초 %s 잡음%d", ms / 1000, (ms % 1000) / 100, ctx, noise < 0 ? 0 : noise);
                utf8_trim(line);
                plog_add(line);
                pir_log_publish();
                on_at = 0;
            }
        }
    }
}

void pir_start(void)
{
    if (g_cfg.pir_gpio < 0 || !GPIO_IS_VALID_GPIO(g_cfg.pir_gpio)) {
        ESP_LOGW(TAG, "PIR 꺼짐 (GPIO %d)", g_cfg.pir_gpio);
        return;
    }
    gpio_config_t io = {
        .pin_bit_mask = 1ULL << g_cfg.pir_gpio,
        .mode = GPIO_MODE_INPUT,
        .pull_down_en = g_cfg.pir_active_high ? GPIO_PULLDOWN_ENABLE : GPIO_PULLDOWN_DISABLE,
        .pull_up_en = g_cfg.pir_active_high ? GPIO_PULLUP_DISABLE : GPIO_PULLUP_ENABLE,
        .intr_type = GPIO_INTR_ANYEDGE,
    };
    gpio_config(&io);
    s_q = xQueueCreate(4, sizeof(uint32_t));
    s_plog_mtx = xSemaphoreCreateMutex();
    gpio_install_isr_service(0);
    gpio_isr_handler_add(g_cfg.pir_gpio, isr, NULL);
    xTaskCreate(pir_task, "pir", 4096, NULL, 5, NULL);
    ESP_LOGI(TAG, "PIR GPIO %d (%s)", g_cfg.pir_gpio, g_cfg.pir_active_high ? "HIGH=감지" : "LOW=감지");
}

bool pir_state(void) { return s_state; }

// ---- 핀 찾기 ----
// 핀 번호가 안 적힌 보드에서 PIR을 꽂을 핀을 찾기 위한 기능.
// 플래시/PSRAM(26~37), USB(19·20), 시리얼 로그(43·44), 부팅 스트래핑(0·3·45·46)은 건드리지 않음.
static const int s_scan[] = {1, 2, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 21, 38, 39, 40, 41, 42, 47, 48};
static bool s_scan_on;

int pinscan_pins(const int **list)
{
    *list = s_scan;
    return sizeof(s_scan) / sizeof(s_scan[0]);
}

uint64_t pinscan_read(void)
{
    int n = sizeof(s_scan) / sizeof(s_scan[0]);
    if (!s_scan_on) {
        uint64_t mask = 0;
        for (int i = 0; i < n; i++) {
            if (s_scan[i] != g_cfg.pir_gpio && s_scan[i] != g_cfg.led_gpio) {   // 표시등 핀은 건드리지 않음
                mask |= 1ULL << s_scan[i];
            }
        }
        gpio_config_t io = {
            .pin_bit_mask = mask,
            .mode = GPIO_MODE_INPUT,
            .pull_down_en = GPIO_PULLDOWN_ENABLE,
            .pull_up_en = GPIO_PULLUP_DISABLE,
            .intr_type = GPIO_INTR_DISABLE,
        };
        gpio_config(&io);
        s_scan_on = true;
        ESP_LOGI(TAG, "핀 찾기 시작");
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    uint64_t v = 0;
    for (int i = 0; i < n; i++) {
        if (gpio_get_level(s_scan[i])) {
            v |= 1ULL << s_scan[i];
        }
    }
    return v;
}
