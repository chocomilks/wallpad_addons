// PIR 동작 감지: GPIO 인터럽트 → 30ms 디바운스 → 상태가 바뀌면 MQTT 발행.
// 감지 유지 시간은 PIR 모듈 자체 설정(가변저항 등)을 따름.
#include "driver/gpio.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "app.h"

static const char *TAG = "pir";
static QueueHandle_t s_q;
static volatile bool s_state;

static void IRAM_ATTR isr(void *arg)
{
    uint32_t v = 1;
    xQueueSendFromISR(s_q, &v, NULL);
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
    gpio_install_isr_service(0);
    gpio_isr_handler_add(g_cfg.pir_gpio, isr, NULL);
    xTaskCreate(pir_task, "pir", 3072, NULL, 5, NULL);
    ESP_LOGI(TAG, "PIR GPIO %d (%s)", g_cfg.pir_gpio, g_cfg.pir_active_high ? "HIGH=감지" : "LOW=감지");
}

bool pir_state(void) { return s_state; }
