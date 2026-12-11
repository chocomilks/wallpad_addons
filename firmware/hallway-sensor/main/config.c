#include <string.h>
#include <stdio.h>
#include "nvs_flash.h"
#include "nvs.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_timer.h"
#include "app.h"

static const char *TAG = "cfg";
app_cfg_t g_cfg;
char g_dev_id[13];

static void get_str(nvs_handle_t h, const char *k, char *dst, size_t n, const char *def)
{
    size_t len = n;
    if (nvs_get_str(h, k, dst, &len) != ESP_OK) {
        strlcpy(dst, def, n);
    }
}

void cfg_load(void)
{
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(g_dev_id, sizeof(g_dev_id), "%02x%02x%02x%02x%02x%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);

    memset(&g_cfg, 0, sizeof(g_cfg));
    nvs_handle_t h;
    bool open = nvs_open("cfg", NVS_READONLY, &h) == ESP_OK;
    if (open) {
        get_str(h, "ssid", g_cfg.ssid, sizeof(g_cfg.ssid), "");
        get_str(h, "pass", g_cfg.pass, sizeof(g_cfg.pass), "");
        get_str(h, "mqtt_uri", g_cfg.mqtt_uri, sizeof(g_cfg.mqtt_uri), "");
        get_str(h, "mqtt_user", g_cfg.mqtt_user, sizeof(g_cfg.mqtt_user), "");
        get_str(h, "mqtt_pass", g_cfg.mqtt_pass, sizeof(g_cfg.mqtt_pass), "");
        get_str(h, "name", g_cfg.name, sizeof(g_cfg.name), "Hallway Sensor");
        get_str(h, "admin", g_cfg.admin_pass, sizeof(g_cfg.admin_pass), "");
        int32_t v;
        g_cfg.pir_gpio = nvs_get_i32(h, "pir_gpio", &v) == ESP_OK ? v : 4;
        g_cfg.pir_active_high = nvs_get_i32(h, "pir_hi", &v) == ESP_OK ? v != 0 : true;
        g_cfg.auth_timeout_s = nvs_get_i32(h, "auth_to", &v) == ESP_OK ? v : 8;
        g_cfg.ble_tx = nvs_get_i32(h, "ble_tx", &v) == ESP_OK ? v : 9;
        g_cfg.led_gpio = nvs_get_i32(h, "led_gpio", &v) == ESP_OK ? v : -1;
        g_cfg.led_count = nvs_get_i32(h, "led_n", &v) == ESP_OK ? v : 64;
        g_cfg.led_serpentine = nvs_get_i32(h, "led_zz", &v) == ESP_OK ? v != 0 : false;
        g_cfg.led_rot = nvs_get_i32(h, "led_rot", &v) == ESP_OK ? v : 0;
        g_cfg.led_bri = nvs_get_i32(h, "led_bri", &v) == ESP_OK ? v : 40;
        g_cfg.led_ma = nvs_get_i32(h, "led_ma", &v) == ESP_OK ? v : 400;
        g_cfg.led_wbri = nvs_get_i32(h, "led_wb", &v) == ESP_OK ? v : 255;
        nvs_close(h);
    } else {
        strlcpy(g_cfg.name, "Hallway Sensor", sizeof(g_cfg.name));
        g_cfg.pir_gpio = 4;
        g_cfg.pir_active_high = true;
        g_cfg.auth_timeout_s = 8;
        g_cfg.ble_tx = 9;
        g_cfg.led_gpio = -1;
        g_cfg.led_count = 64;
        g_cfg.led_bri = 40;
        g_cfg.led_ma = 400;
        g_cfg.led_wbri = 255;
    }
    ESP_LOGI(TAG, "id=%s ssid=%s mqtt=%s pir=%d", g_dev_id, g_cfg.ssid, g_cfg.mqtt_uri, g_cfg.pir_gpio);
}

esp_err_t cfg_save(void)
{
    nvs_handle_t h;
    esp_err_t e = nvs_open("cfg", NVS_READWRITE, &h);
    if (e != ESP_OK) {
        return e;
    }
    nvs_set_str(h, "ssid", g_cfg.ssid);
    nvs_set_str(h, "pass", g_cfg.pass);
    nvs_set_str(h, "mqtt_uri", g_cfg.mqtt_uri);
    nvs_set_str(h, "mqtt_user", g_cfg.mqtt_user);
    nvs_set_str(h, "mqtt_pass", g_cfg.mqtt_pass);
    nvs_set_str(h, "name", g_cfg.name);
    nvs_set_str(h, "admin", g_cfg.admin_pass);
    nvs_set_i32(h, "pir_gpio", g_cfg.pir_gpio);
    nvs_set_i32(h, "pir_hi", g_cfg.pir_active_high ? 1 : 0);
    nvs_set_i32(h, "auth_to", g_cfg.auth_timeout_s);
    nvs_set_i32(h, "ble_tx", g_cfg.ble_tx);
    nvs_set_i32(h, "led_gpio", g_cfg.led_gpio);
    nvs_set_i32(h, "led_n", g_cfg.led_count);
    nvs_set_i32(h, "led_zz", g_cfg.led_serpentine ? 1 : 0);
    nvs_set_i32(h, "led_rot", g_cfg.led_rot);
    nvs_set_i32(h, "led_bri", g_cfg.led_bri);
    nvs_set_i32(h, "led_ma", g_cfg.led_ma);
    nvs_set_i32(h, "led_wb", g_cfg.led_wbri);
    e = nvs_commit(h);
    nvs_close(h);
    return e;
}

void addr_to_str(const uint8_t *a, char *out)
{
    snprintf(out, 18, "%02x:%02x:%02x:%02x:%02x:%02x", a[0], a[1], a[2], a[3], a[4], a[5]);
}

int64_t uptime_s(void)
{
    return esp_timer_get_time() / 1000000;
}

void utf8_trim(char *s)   // 끝에 남은 미완성 UTF-8 글자(바이트 조각) 제거
{
    int n = strlen(s);
    int i = n - 1;
    while (i >= 0 && ((unsigned char)s[i] & 0xC0) == 0x80) {   // 이어지는 바이트
        i--;
    }
    if (i < 0) {
        return;
    }
    unsigned char lead = (unsigned char)s[i];
    int need = lead < 0x80 ? 1 : (lead >> 5) == 6 ? 2 : (lead >> 4) == 14 ? 3 : (lead >> 3) == 30 ? 4 : 1;
    if (n - i < need) {
        s[i] = 0;
    }
}
