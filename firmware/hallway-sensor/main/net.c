// 와이파이: 저장된 공유기로 접속(STA). 설정이 없거나 30초 안에 못 붙으면 설정용 AP를 띄움.
#include <string.h>
#include <stdio.h>
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_ota_ops.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "app.h"

static const char *TAG = "net";
static esp_netif_t *s_sta, *s_ap;
static volatile bool s_connected, s_ap_on;
static char s_ip[16] = "-";
static esp_timer_handle_t s_ap_timer;

#define SETUP_AP_PASS "doorface"

static void start_ap(void)
{
    if (s_ap_on) {
        return;
    }
    wifi_config_t ap = {0};
    snprintf((char *)ap.ap.ssid, sizeof(ap.ap.ssid), "Hallway-Setup-%s", g_dev_id + 8);
    ap.ap.ssid_len = strlen((char *)ap.ap.ssid);
    strlcpy((char *)ap.ap.password, SETUP_AP_PASS, sizeof(ap.ap.password));
    ap.ap.authmode = WIFI_AUTH_WPA2_PSK;
    ap.ap.max_connection = 2;
    ap.ap.channel = 1;
    esp_wifi_set_mode(g_cfg.ssid[0] ? WIFI_MODE_APSTA : WIFI_MODE_AP);
    esp_wifi_set_config(WIFI_IF_AP, &ap);
    s_ap_on = true;
    ESP_LOGW(TAG, "설정용 AP 시작: %s / %s → http://192.168.4.1", ap.ap.ssid, SETUP_AP_PASS);
}

static void stop_ap(void)
{
    if (!s_ap_on || !g_cfg.ssid[0]) {
        return;
    }
    esp_wifi_set_mode(WIFI_MODE_STA);
    s_ap_on = false;
    ESP_LOGI(TAG, "설정용 AP 종료");
}

static void ap_timer_cb(void *arg)
{
    if (!s_connected) {
        start_ap();
    }
}

// 와이파이 끊김 기록·자동 재시작
static int64_t s_disc_since;      // 끊긴 시각(us), 0 = 연결 중
static int s_disc_n, s_disc_reason, s_last_rssi = 0;
static bool s_boot_conn = true;   // 부팅 후 첫 연결
static esp_timer_handle_t s_watch;

static void watch_cb(void *arg)   // 10초마다: 3분 넘게 공유기에 못 붙으면 재시작 (설정용 AP에 누가 붙어 있으면 보류)
{
    if (!g_cfg.ssid[0] || s_connected || !s_disc_since) {
        return;
    }
    if (esp_timer_get_time() - s_disc_since < 180LL * 1000000) {
        return;
    }
    wifi_sta_list_t l;
    if (s_ap_on && esp_wifi_ap_get_sta_list(&l) == ESP_OK && l.num > 0) {
        return;
    }
    ESP_LOGW(TAG, "공유기 연결이 3분 넘게 안 돼서 재시작");
    dev_mark_restart(1);
    esp_restart();
}

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        if (g_cfg.ssid[0]) {
            esp_wifi_connect();
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)data;
        if (s_connected || !s_disc_since) {   // 연결돼 있다가 처음 끊긴 순간만 기록 (재시도마다 남기면 기록이 밀림)
            s_disc_since = esp_timer_get_time();
            s_disc_n = 0;
            dev_log("와이파이 끊김 이유%d 신호%d", d->reason, d->rssi ? d->rssi : s_last_rssi);
        }
        s_disc_n++;
        s_disc_reason = d->reason;
        s_connected = false;
        strlcpy(s_ip, "-", sizeof(s_ip));
        if (g_cfg.ssid[0]) {
            esp_wifi_connect();   // 이벤트 루프를 막지 않도록 지연 없이 재시도 (드라이버가 스캔 간격을 둠)
            // 끊긴 상태가 30초 넘게 이어지면 설정용 AP를 같이 띄움
            if (!esp_timer_is_active(s_ap_timer)) {
                esp_timer_start_once(s_ap_timer, 30 * 1000000LL);
            }
        }
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        snprintf(s_ip, sizeof(s_ip), IPSTR, IP2STR(&e->ip_info.ip));
        s_connected = true;
        esp_timer_stop(s_ap_timer);
        {
            wifi_ap_record_t ap;
            int rssi = 0, ch = 0;
            if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
                rssi = ap.rssi;
                ch = ap.primary;
                s_last_rssi = rssi;
            }
            if (s_boot_conn) {
                dev_log("와이파이 연결 ch%d 신호%d (부팅 후 %ds)", ch, rssi,
                        (int)((esp_timer_get_time() - s_disc_since) / 1000000));
            } else if (s_disc_since) {
                dev_log("와이파이 연결 ch%d 신호%d (끊긴지 %ds, 재시도%d, 이유%d)", ch, rssi,
                        (int)((esp_timer_get_time() - s_disc_since) / 1000000), s_disc_n, s_disc_reason);
            } else {
                dev_log("와이파이 연결 ch%d 신호%d", ch, rssi);
            }
            s_disc_since = 0;
            s_boot_conn = false;
        }
        ESP_LOGI(TAG, "공유기 연결됨: %s", s_ip);
        stop_ap();
        // OTA 후 첫 부팅이면 정상으로 확정 (안 하면 다음 재부팅 때 이전 펌웨어로 되돌아감)
        esp_ota_mark_app_valid_cancel_rollback();
    }
}

void net_start(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    s_sta = esp_netif_create_default_wifi_sta();
    s_ap = esp_netif_create_default_wifi_ap();
    esp_netif_set_hostname(s_sta, "hallway-sensor");

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_event, NULL);
    esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_event, NULL);
    esp_wifi_set_storage(WIFI_STORAGE_RAM);

    const esp_timer_create_args_t ta = {.callback = ap_timer_cb, .name = "ap"};
    esp_timer_create(&ta, &s_ap_timer);
    const esp_timer_create_args_t tw = {.callback = watch_cb, .name = "wifi_watch"};
    esp_timer_create(&tw, &s_watch);
    esp_timer_start_periodic(s_watch, 10 * 1000000LL);
    s_disc_since = esp_timer_get_time();   // 부팅 직후도 '아직 못 붙음'으로 셈 (3분 안에 못 붙으면 재시작)

    if (g_cfg.ssid[0]) {
        wifi_config_t sta = {0};
        strlcpy((char *)sta.sta.ssid, g_cfg.ssid, sizeof(sta.sta.ssid));
        strlcpy((char *)sta.sta.password, g_cfg.pass, sizeof(sta.sta.password));
        sta.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;          // 같은 이름 여럿이면 가장 센 공유기
        sta.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
        esp_wifi_set_mode(WIFI_MODE_STA);
        esp_wifi_set_config(WIFI_IF_STA, &sta);
        esp_timer_start_once(s_ap_timer, 30 * 1000000LL);
    } else {
        start_ap();
    }
    ESP_ERROR_CHECK(esp_wifi_start());
    // BLE와 무선부를 나눠 쓰려면 절전(modem sleep)이 필요
    esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
}

bool net_sta_connected(void) { return s_connected; }
bool net_ap_active(void) { return s_ap_on; }

int net_sta_rssi(void)
{
    wifi_ap_record_t ap;
    if (s_connected && esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
        s_last_rssi = ap.rssi;
        return ap.rssi;
    }
    return 0;
}

void net_ip_str(char *buf, int len) { strlcpy(buf, s_ip, len); }
