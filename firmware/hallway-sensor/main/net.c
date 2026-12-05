// 와이파이: 저장된 공유기로 접속(STA). 설정이 없거나 30초 안에 못 붙으면 설정용 AP를 띄움.
#include <string.h>
#include <stdio.h>
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_ota_ops.h"
#include "nvs.h"
#include "hal/wdt_hal.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "app.h"

static const char *TAG = "net";
static esp_netif_t *s_sta, *s_ap;
static volatile bool s_connected, s_ap_on;
static char s_ip[16] = "-";
static esp_timer_handle_t s_ap_timer;
static int s_last_ch;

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
    ap.ap.channel = s_last_ch ? s_last_ch : 1;   // 공유기와 같은 채널 (다르면 무선부 하나로 두 채널을 오가야 해서 재접속이 어려움)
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

static bool ap_allowed_early(void);

static void ap_timer_cb(void *arg)
{
    if (!s_connected && ap_allowed_early()) {
        start_ap();
    }
}

// ---- 재시작을 넘어 남기는 작은 상태 (NVS "rt") ----
// wf_fail: 와이파이를 못 붙여 자동 재시작한 연속 횟수 (붙으면 0)
// why:     다음 부팅 기록에 남길 재시작 이유
// tx_prev/tx_pend: 블루투스 송신 세기를 바꾼 직후 확인 대기 (와이파이가 안 붙으면 이전 값으로 되돌림)
static int32_t rt_get(const char *k, int32_t def)
{
    nvs_handle_t h;
    int32_t v = def;
    if (nvs_open("rt", NVS_READONLY, &h) == ESP_OK) {
        nvs_get_i32(h, k, &v);
        nvs_close(h);
    }
    return v;
}

static void rt_set(const char *k, int32_t v)
{
    nvs_handle_t h;
    if (nvs_open("rt", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_i32(h, k, v);
        nvs_commit(h);
        nvs_close(h);
    }
}

void dev_mark_restart(uint32_t why) { rt_set("why", (int32_t)why); }

// 일부러 재시작할 때(설정 저장·업데이트·버튼): 공유기에 먼저 '나감'을 알리고 재시작.
// 그냥 재시작하면 공유기는 이전 접속이 살아 있는 줄 알고 새 접속을 몇 분씩 거절함(12/6 업데이트 직후 이유205 반복)
void dev_restart(uint32_t why)
{
    dev_mark_restart(why);
    if (s_connected) {
        esp_wifi_disconnect();
        vTaskDelay(pdMS_TO_TICKS(300));
    }
    esp_restart();
}

uint32_t dev_take_restart_why(void)
{
    int32_t w = rt_get("why", 0);
    if (w) {
        rt_set("why", 0);
    }
    return (uint32_t)w;
}

// 전원을 뽑았다 꽂은 것에 가까운 재시작: RTC 워치독으로 RTC 영역(무선 아날로그 포함)까지 초기화
static void deep_restart(void)
{
    wdt_hal_context_t rtc = RWDT_HAL_CONTEXT_DEFAULT();
    wdt_hal_write_protect_disable(&rtc);
    wdt_hal_config_stage(&rtc, WDT_STAGE0, 20000, WDT_STAGE_ACTION_RESET_RTC);   // 저속 클럭 2만 틱 ≈ 0.15~0.6초
    wdt_hal_enable(&rtc);
    wdt_hal_write_protect_enable(&rtc);
    for (;;) {
        vTaskDelay(1);
    }
}

// ---- 와이파이 끊김 기록·단계적 복구 ----
// 접속 실패가 이어지면 공유기가 같은 MAC을 한동안 막는 것으로 보임 — 쉬지 않고 다시 시도하면 막힘이 계속 연장됨.
// 전원을 뽑으면 바로 붙던 것도 그 사이 쉬는 시간 때문. → 실패가 쌓이면 시도 간격을 벌리고, 무선을 30초 꺼 둠
static int s_fail_streak;                // 연속 접속 실패 수 (붙으면 0)
static volatile int64_t s_retry_at;      // 이 시각에 다시 시도 (0 = 바로 시도 중)
static volatile int64_t s_disc_since;   // 끊긴 시각(us), 0 = 연결 중
static volatile int64_t s_conn_since;
static int s_disc_n, s_disc_reason, s_last_rssi = 0;
static bool s_boot_conn = true;          // 부팅 후 첫 연결
static bool s_ever_conn;                 // 이번 부팅에서 한 번이라도 붙었나
static int s_wf_fail;                    // 부팅 때 읽은 연속 실패 재시작 횟수
static volatile int64_t s_web_at;        // 설정 페이지 마지막 요청 시각(us)
static int8_t s_wifi_tx_ref;             // 와이파이 최대 송신 세기 기준값 (0.25dBm 단위)
// 송신 세기 확인 대기
static bool s_tx_pend;
static int s_tx_prev;
static int64_t s_tx_armed;

void net_note_web(void) { s_web_at = esp_timer_get_time(); }

void net_wifi_tx_reassert(int *before, int *after)   // 0.25dBm 단위
{
    int8_t p = 0;
    *before = *after = 0;
    if (esp_wifi_get_max_tx_power(&p) != ESP_OK) {
        return;   // 와이파이 시작 전
    }
    *before = p;
    if (s_wifi_tx_ref > 0) {
        esp_wifi_set_max_tx_power(s_wifi_tx_ref);
    }
    esp_wifi_get_max_tx_power(&p);
    *after = p;
}

void tx_guard_arm(int prev)
{
    rt_set("tx_prev", prev);
    rt_set("tx_pend", 1);
    s_tx_prev = prev;
    s_tx_pend = true;
    s_tx_armed = esp_timer_get_time();
}

static void tx_guard_check(void)
{
    if (!s_tx_pend) {
        return;
    }
    int64_t now = esp_timer_get_time();
    if (s_disc_since && now - s_disc_since >= 45LL * 1000000) {
        int bad = g_cfg.ble_tx;
        g_cfg.ble_tx = s_tx_prev;
        ble_apply_tx();
        cfg_save();
        rt_set("tx_pend", 0);
        s_tx_pend = false;
        dev_log("와이파이 끊겨 송신 세기 되돌림 %+d→%+d", bad, s_tx_prev);
        mqtt_pub_ble_tx();
    } else if (!s_disc_since && now - s_conn_since >= 120LL * 1000000 && now - s_tx_armed >= 120LL * 1000000) {
        rt_set("tx_pend", 0);
        s_tx_pend = false;
        dev_log("송신 세기 %+d 확정 (와이파이 이상 없음)", g_cfg.ble_tx);
    }
}

static bool ap_allowed_early(void)   // 끊긴 지 30초 만에 설정용 AP를 띄워도 되나 (처음 설정할 때만)
{
    return !g_cfg.ssid[0] || (!s_ever_conn && s_wf_fail == 0);
}

static void watch_task(void *arg)   // 5초마다
{
    bool kicked = false;
    int64_t defer_from = 0;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(5000));
        tx_guard_check();
        if (!g_cfg.ssid[0] || s_connected || !s_disc_since) {
            kicked = false;
            defer_from = 0;
            continue;
        }
        int64_t now = esp_timer_get_time();
        int d = (int)((now - s_disc_since) / 1000000);
        if (s_retry_at && now >= s_retry_at) {
            s_retry_at = 0;
            esp_wifi_connect();
        }
        // 1단계 (1분): 무선을 30초 꺼 두었다가 다시 켜기 (전원을 뽑았다 꽂는 것과 같은 쉬는 시간)
        if (d >= 60 && !kicked) {
            kicked = true;
            dev_log("와이파이 30초 쉼 (끊긴지 %ds, 실패%d, 이유%d)", d, s_fail_streak, s_disc_reason);
            s_retry_at = 0;
            esp_wifi_stop();
            vTaskDelay(pdMS_TO_TICKS(30000));
            s_fail_streak = 0;
            esp_wifi_start();
            esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
            continue;
        }
        // 오래 끊겨 있으면 설정용 AP (잠깐 끊긴 정도로는 안 띄움)
        if (d >= 600 && !s_ap_on) {
            start_ap();
        }
        // 2단계 (3분, 연속 실패가 쌓이면 10분): 재시작
        int limit = s_wf_fail < 2 ? 240 : 600;
        if (d < limit) {
            continue;
        }
        // 설정 페이지를 실제로 쓰는 중이면 최대 15분까지만 미룸 (폰이 AP에 붙어 있기만 한 건 무시)
        if (s_ap_on && now - s_web_at < 180LL * 1000000) {
            if (!defer_from) {
                defer_from = now;
            }
            if (now - defer_from < 900LL * 1000000) {
                continue;
            }
        }
        rt_set("wf_fail", s_wf_fail + 1);
        if (s_wf_fail == 0) {
            ESP_LOGW(TAG, "공유기 연결이 %d초 넘게 안 돼서 재시작", d);
            dev_mark_restart(1);
            esp_restart();
        } else {
            ESP_LOGW(TAG, "재시작 후에도 안 붙어서 깊은 재시작 (%d번째)", s_wf_fail + 1);
            dev_mark_restart(3);
            deep_restart();
        }
    }
}

static volatile int64_t s_wifi_evt_us;
int64_t net_last_event_us(void) { return s_wifi_evt_us; }

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    s_wifi_evt_us = esp_timer_get_time();
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        if (g_cfg.ssid[0]) {
            if (s_boot_conn && s_wf_fail > 0 && esp_timer_get_time() < 5LL * 1000000) {
                s_retry_at = esp_timer_get_time() + 30LL * 1000000;   // 이전 부팅에서 못 붙었으면 30초 쉬고 시작
            } else {
                esp_wifi_connect();
            }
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
            s_fail_streak++;
            if (s_fail_streak < 5) {
                esp_wifi_connect();   // 처음 몇 번은 바로 다시 시도
            } else {
                // 5번째부터 10초, 10번째부터 30초 간격 (감시 작업이 시도)
                s_retry_at = esp_timer_get_time() + (s_fail_streak < 10 ? 10LL : 30LL) * 1000000;
            }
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
                s_last_ch = ch;
            }
            if (s_boot_conn) {
                dev_log("와이파이 연결 ch%d 신호%d (부팅 후 %ds)", ch, rssi,
                        (int)((esp_timer_get_time() - s_disc_since) / 1000000));
            } else if (s_disc_since) {
                dev_log("와이파이 연결 ch%d 신호%d (%ds, 시도%d, 이유%d)", ch, rssi,
                        (int)((esp_timer_get_time() - s_disc_since) / 1000000), s_disc_n, s_disc_reason);
            } else {
                dev_log("와이파이 연결 ch%d 신호%d", ch, rssi);
            }
            s_disc_since = 0;
            s_conn_since = esp_timer_get_time();
            s_boot_conn = false;
            s_ever_conn = true;
            s_fail_streak = 0;
            s_retry_at = 0;
            if (s_wf_fail) {
                s_wf_fail = 0;
                rt_set("wf_fail", 0);
            }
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
    s_wf_fail = rt_get("wf_fail", 0);
    if (rt_get("tx_pend", 0)) {   // 웹에서 송신 세기를 바꾸고 재시작한 경우: 이번 부팅에서 와이파이가 붙는지 확인
        s_tx_pend = true;
        s_tx_prev = rt_get("tx_prev", 9);
        s_tx_armed = esp_timer_get_time();
    }
    s_disc_since = esp_timer_get_time();   // 부팅 직후도 '아직 못 붙음'으로 셈
    xTaskCreate(watch_task, "wifi_watch", 4096, NULL, 3, NULL);   // esp_timer 콜백이 막혀도 돌도록 별도 작업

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
    esp_wifi_get_max_tx_power(&s_wifi_tx_ref);   // 블루투스 송신 세기를 바꾼 뒤 다시 맞출 기준
    if (s_wf_fail) {
        dev_log("이전 부팅에서 와이파이 실패 %d번 — 설정용 AP는 10분 뒤에", s_wf_fail);
    }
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
