#include "nvs_flash.h"
#include "esp_log.h"
#include "app.h"

void app_main(void)
{
    esp_err_t r = nvs_flash_init();
    if (r == ESP_ERR_NVS_NO_FREE_PAGES || r == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }
    cfg_load();
    ESP_LOGI("main", "복도 센서 v%s (%s)", FW_VERSION, g_dev_id);
    net_start();
    ble_start();
    led_start();      // MQTT 접속 시 표시등 구독 여부를 정하므로 먼저
    mqtt_ha_start();
    pir_start();
    web_start();
}
