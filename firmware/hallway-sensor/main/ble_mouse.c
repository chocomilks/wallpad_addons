// BLE 무선 마우스(HID) — 움직임은 보내지 않고, 본딩된 폰(갤럭시)이 다가와 자동 재연결하는 것으로 존재를 감지.
//
// 보안 정책
//  - 새 폰 본딩은 '페어링 모드'(120초)에서만 허용. 평소엔 페어링 요청 거절.
//  - 연결 후 auth_timeout_s 안에 본딩 키로 암호화되지 않으면(모르는 기기) 끊음 → 낯선 기기가 연결을 붙잡고 있지 못하게.
//  - '연결됨'은 암호화(인증) 완료 시점에만 알림 = 본딩된 그 폰만 감지.
//  - HID 연결은 한 번에 1대 (esp_hid 라이브러리 제약).
#include <string.h>
#include <stdio.h>
#include <stdarg.h>
#include "esp_log.h"
#include "esp_bt.h"
#include "esp_bt_main.h"
#include "esp_gap_ble_api.h"
#include "esp_gatts_api.h"
#include "esp_hidd.h"
#include "esp_hidd_gatts.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_bt.h"
#include "esp_system.h"
#include "esp_attr.h"
#include "app.h"

static const char *TAG = "ble";

#define PAIRING_SECONDS 120
#define APPEARANCE_MOUSE 0x03C2

static esp_hidd_dev_t *s_hid;
static volatile bool s_conn, s_auth, s_pairing;
static esp_bd_addr_t s_conn_bda;      // 연결 주소 (끊기용)
static esp_bd_addr_t s_peer;          // 인증된 상대(본딩 주소)
static volatile int s_rssi;
static esp_timer_handle_t s_guard_timer, s_pair_timer;
static bool s_adv_data_ready;

// HA(MQTT) 알림은 블루투스 콜백(작은 스택)에서 하지 않고 별도 작업으로 넘김.
// 0.1.2까지 페어링 완료 순간 콜백 안에서 본딩 목록·센서 등록 메시지를 만들다 스택이 넘쳐 재부팅됨.
typedef enum { N_BLE, N_BONDS, N_PAIRING, N_LOG } note_kind_t;
typedef struct {
    note_kind_t kind;
    bool on;
    char addr[18];
} note_t;
static QueueHandle_t s_noteq;

static void note(note_kind_t kind, bool on, const char *addr)
{
    if (!s_noteq) {
        return;
    }
    note_t n = {.kind = kind, .on = on};
    if (addr) {
        strlcpy(n.addr, addr, sizeof(n.addr));
    }
    if (xQueueSend(s_noteq, &n, 0) != pdTRUE) {
        ESP_LOGW(TAG, "알림 대기열 가득 참");
    }
}

// ---- 블루투스 기록 (원인 추적용): 최근 20개, HA 'BLE 기록' 센서와 웹 상태로 ----
#define BLOG_N 20
typedef struct {
    int64_t t;          // 가동 시간(초)
    char s[96];
} blog_t;
// 재시작해도 지워지지 않는 메모리에 둠 → 끊김→재시작 전후를 이어서 볼 수 있음 (전원을 뽑으면 지워짐)
RTC_NOINIT_ATTR static blog_t s_blog[BLOG_N];
RTC_NOINIT_ATTR static int s_blog_cnt, s_blog_head;
RTC_NOINIT_ATTR static uint32_t s_blog_magic;
#define BLOG_MAGIC 0x484C4F48u   // 기록 형식 바뀌면 값도 바꿈
static SemaphoreHandle_t s_blog_mtx;

static void blog_init(void)
{
    if (s_blog_mtx) {
        return;
    }
    s_blog_mtx = xSemaphoreCreateMutex();
    if (esp_reset_reason() == ESP_RST_POWERON || s_blog_magic != BLOG_MAGIC ||
        s_blog_cnt < 0 || s_blog_cnt > BLOG_N || s_blog_head < 0 || s_blog_head >= BLOG_N) {
        memset(s_blog, 0, sizeof(s_blog));
        s_blog_cnt = s_blog_head = 0;
        s_blog_magic = BLOG_MAGIC;
    } else {
        for (int i = 0; i < BLOG_N; i++) {
            s_blog[i].s[sizeof(s_blog[i].s) - 1] = 0;
        }
    }
}
static int s_last_bonds = -1;

static void blog_v(const char *fmt, va_list ap)
{
    blog_init();   // 와이파이 쪽이 블루투스보다 먼저 기록할 수 있어서
    char b[96];
    vsnprintf(b, sizeof(b), fmt, ap);
    utf8_trim(b);   // 한글 중간에서 잘리면 HA가 메시지 전체를 버림 (0.1.6까지 'BLE 기록'이 안 바뀌던 원인)
    ESP_LOGI(TAG, "[기록] %s", b);
    if (!s_blog_mtx || xSemaphoreTake(s_blog_mtx, pdMS_TO_TICKS(50)) != pdTRUE) {
        return;
    }
    blog_t *e = &s_blog[s_blog_head];
    e->t = uptime_s();
    memcpy(e->s, b, sizeof(b));
    s_blog_head = (s_blog_head + 1) % BLOG_N;
    if (s_blog_cnt < BLOG_N) {
        s_blog_cnt++;
    }
    xSemaphoreGive(s_blog_mtx);
    note(N_LOG, false, NULL);
}

static void blog(const char *fmt, ...)   // 블루투스 콜백에서도 호출 — 스택 작게
{
    va_list ap;
    va_start(ap, fmt);
    blog_v(fmt, ap);
    va_end(ap);
}

void dev_log(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    blog_v(fmt, ap);
    va_end(ap);
}

void dev_log_publish(void) { note(N_LOG, false, NULL); }

static void log_boot(void)
{
    const char *r;
    switch (esp_reset_reason()) {
    case ESP_RST_POWERON: r = "전원"; break;
    case ESP_RST_SW: r = "소프트웨어"; break;
    case ESP_RST_PANIC: r = "오류로 멈춤(패닉)"; break;
    case ESP_RST_INT_WDT:
    case ESP_RST_TASK_WDT:
    case ESP_RST_WDT: r = "워치독"; break;
    case ESP_RST_BROWNOUT: r = "전압 부족"; break;
    default: r = "기타"; break;
    }
    uint32_t w = dev_take_restart_why();
    const char *why = w == 1 ? " — 와이파이 끊김 자동 재시작" : w == 2 ? " — 설정 저장/버튼"
                    : w == 3 ? " — 와이파이 깊은 재시작" : "";
    blog("부팅 v%s (이유: %s%s)", FW_VERSION, r, why);
}

static esp_power_level_t tx_level(int dbm)
{
    int l = (dbm + 24) / 3;
    return (esp_power_level_t)(l < 0 ? 0 : l > 14 ? 14 : l);   // -24 ~ +18 dBm
}

void ble_apply_tx(void)
{
    esp_power_level_t l = tx_level(g_cfg.ble_tx);
    esp_ble_tx_power_set(ESP_BLE_PWR_TYPE_DEFAULT, l);
    esp_ble_tx_power_set(ESP_BLE_PWR_TYPE_ADV, l);
    for (int i = 0; i < 3; i++) {   // 이미 연결된 상대에도
        esp_ble_tx_power_set((esp_ble_power_type_t)(ESP_BLE_PWR_TYPE_CONN_HDL0 + i), l);
    }
    // 블루투스와 와이파이가 무선부를 같이 써서, 연결 중에 바꾸면 와이파이 송신 세기까지 내려간 적이 있음(0.1.5, -12)
    // → 와이파이 송신 세기를 기준값으로 다시 맞추고 전후 값을 남김
    int wb, wa;
    net_wifi_tx_reassert(&wb, &wa);
    if (wb) {
        blog("송신 세기 %+d dBm (와이파이 %d→%d dBm)", (int)l * 3 - 24, wb / 4, wa / 4);
    } else {
        blog("송신 세기 %+d dBm", (int)l * 3 - 24);
    }
}

void ble_set_tx_live(int d)
{
    d = d < -24 ? -24 : d > 18 ? 18 : d;
    d = ((d + 24) / 3) * 3 - 24;
    if (d == g_cfg.ble_tx) {
        return;
    }
    int prev = g_cfg.ble_tx;
    tx_guard_arm(prev);   // 먼저 남겨 둠: 바로 끊겨도 45초 뒤 prev로 되돌림
    g_cfg.ble_tx = d;
    ble_apply_tx();
    cfg_save();
}

int ble_log_dump(char *out, int len)   // JSON 배열 (최신이 앞) — "가동 12345초 내용"
{
    int o = snprintf(out, len, "[");
    if (s_blog_mtx && xSemaphoreTake(s_blog_mtx, pdMS_TO_TICKS(200)) == pdTRUE) {
        for (int i = 0; i < s_blog_cnt && o < len - 120; i++) {
            blog_t *e = &s_blog[(s_blog_head - 1 - i + BLOG_N) % BLOG_N];
            o += snprintf(out + o, len - o, "%s\"%llds %s\"", i ? "," : "", e->t, e->s);
        }
        xSemaphoreGive(s_blog_mtx);
    }
    o += snprintf(out + o, len - o, "]");
    return o;
}

static int bond_count(void)
{
    int n = esp_ble_get_bond_device_num();
    return n < 0 ? 0 : n;
}

static void note_task(void *arg)
{
    note_t n;
    while (1) {
        if (xQueueReceive(s_noteq, &n, pdMS_TO_TICKS(30000)) != pdTRUE) {
            // 30초마다 본딩 수 확인 — 블루투스 라이브러리가 스스로 지우는 경우도 잡기 위해
            int b = bond_count();
            if (s_last_bonds < 0) {
                s_last_bonds = b;   // 첫 확인은 기준값만
            } else if (b != s_last_bonds) {
                blog("본딩 수 바뀜 %d→%d (펌웨어가 지운 것 아님)", s_last_bonds, b);
                s_last_bonds = b;
                mqtt_pub_bonds();
            }
            continue;
        }
        switch (n.kind) {
        case N_LOG: {
            static char js[BLOG_N * 112 + 8];
            ble_log_dump(js, sizeof(js));
            mqtt_pub_blelog(js);
            break;
        }
        case N_BLE:
            mqtt_pub_ble(n.on, n.on ? n.addr : NULL, 0);
            break;
        case N_BONDS:
            s_last_bonds = bond_count();
            mqtt_pub_bonds();
            break;
        case N_PAIRING:
            mqtt_pub_pairing(n.on);
            break;
        }
    }
}

static esp_ble_bond_dev_t s_bond_buf[8];   // 블루투스 콜백 안의 본딩 확인용(스택 대신)

// 마우스 리포트 맵 (버튼 3개 + X/Y/휠) — 실제로 보내지는 않음
static const uint8_t s_mouse_map[] = {
    0x05, 0x01, 0x09, 0x02, 0xA1, 0x01, 0x09, 0x01, 0xA1, 0x00,
    0x05, 0x09, 0x19, 0x01, 0x29, 0x03, 0x15, 0x00, 0x25, 0x01, 0x95, 0x03, 0x75, 0x01, 0x81, 0x02,
    0x95, 0x01, 0x75, 0x05, 0x81, 0x03,
    0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x09, 0x38, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x03, 0x81, 0x06,
    0xC0, 0xC0,
};

static esp_hid_raw_report_map_t s_maps[] = {{.data = s_mouse_map, .len = sizeof(s_mouse_map)}};

static uint8_t s_hid_uuid128[] = {
    0xfb, 0x34, 0x9b, 0x5f, 0x80, 0x00, 0x00, 0x80, 0x00, 0x10, 0x00, 0x00, 0x12, 0x18, 0x00, 0x00,
};

static esp_ble_adv_params_t s_adv_params = {
    .adv_int_min = 0x30,   // 30ms — 폰이 빨리 찾도록
    .adv_int_max = 0x60,   // 60ms
    .adv_type = ADV_TYPE_IND,
    .own_addr_type = BLE_ADDR_TYPE_PUBLIC,
    .channel_map = ADV_CHNL_ALL,
    .adv_filter_policy = ADV_FILTER_ALLOW_SCAN_ANY_CON_ANY,
};

static void config_adv(void)
{
    // 평소엔 '검색 안 됨'(일반 검색 플래그 없음) — 본딩된 폰은 그래도 재연결함. 페어링 모드에서만 검색되게.
    esp_ble_adv_data_t adv = {
        .set_scan_rsp = false,
        .include_name = true,
        .include_txpower = false,
        .min_interval = 0x0010,
        .max_interval = 0x0030,
        .appearance = APPEARANCE_MOUSE,
        .service_uuid_len = sizeof(s_hid_uuid128),
        .p_service_uuid = s_hid_uuid128,
        .flag = s_pairing ? (ESP_BLE_ADV_FLAG_GEN_DISC | ESP_BLE_ADV_FLAG_BREDR_NOT_SPT) : ESP_BLE_ADV_FLAG_BREDR_NOT_SPT,
    };
    s_adv_data_ready = false;
    esp_ble_gap_config_adv_data(&adv);
}

static void adv_start(void)
{
    if (!s_conn && s_adv_data_ready) {
        esp_ble_gap_start_advertising(&s_adv_params);
    }
}

static bool is_bonded(const uint8_t *bda)   // 블루투스 콜백에서만 호출
{
    int n = esp_ble_get_bond_device_num();
    if (n <= 0) {
        return false;
    }
    if (n > 8) {
        n = 8;
    }
    esp_ble_get_bond_device_list(&n, s_bond_buf);
    for (int i = 0; i < n; i++) {
        if (memcmp(s_bond_buf[i].bd_addr, bda, 6) == 0) {
            return true;
        }
    }
    return false;
}

int ble_bond_list(char addrs[][18], int max)
{
    int n = esp_ble_get_bond_device_num();
    if (n <= 0) {
        return 0;
    }
    esp_ble_bond_dev_t list[8];
    if (n > 8) {
        n = 8;
    }
    esp_ble_get_bond_device_list(&n, list);
    if (n > max) {
        n = max;
    }
    for (int i = 0; i < n; i++) {
        addr_to_str(list[i].bd_addr, addrs[i]);
    }
    return n;
}

static void guard_cb(void *arg)
{
    if (s_conn && !s_auth) {
        char a[18];
        addr_to_str(s_conn_bda, a);
        ESP_LOGW(TAG, "%s: 본딩된 기기로 확인되지 않아 연결 끊음", a);
        esp_ble_gap_disconnect(s_conn_bda);
    }
}

static void pair_timeout_cb(void *arg)
{
    ble_set_pairing(false);
}

void ble_set_pairing(bool on)
{
    s_pairing = on;
    esp_timer_stop(s_pair_timer);
    if (on) {
        esp_timer_start_once(s_pair_timer, PAIRING_SECONDS * 1000000LL);
    }
    blog("페어링 모드 %s", on ? "켜짐(120초)" : "꺼짐");
    config_adv();   // 광고 플래그 갱신 → 설정 완료 이벤트에서 광고 재시작
    note(N_PAIRING, on, NULL);
}

bool ble_pairing(void) { return s_pairing; }

void ble_forget_all(void)
{
    int n = esp_ble_get_bond_device_num();
    if (n > 0) {
        esp_ble_bond_dev_t list[8];
        if (n > 8) {
            n = 8;
        }
        esp_ble_get_bond_device_list(&n, list);
        for (int i = 0; i < n; i++) {
            esp_ble_remove_bond_device(list[i].bd_addr);
        }
    }
    if (s_conn) {
        esp_ble_gap_disconnect(s_conn_bda);
    }
    blog("본딩 모두 삭제(버튼) %d개", n);
    note(N_BONDS, false, NULL);
}

bool ble_connected(char *addr_out, int *rssi_out)
{
    if (addr_out) {
        if (s_auth) {
            addr_to_str(s_peer, addr_out);
        } else {
            addr_out[0] = 0;
        }
    }
    if (rssi_out) {
        *rssi_out = s_auth ? s_rssi : 0;
    }
    return s_auth;
}

static volatile int64_t s_ble_evt_us;   // 마지막 블루투스 연결 관련 이벤트 시각 (PIR 오작동 진단용)
int64_t ble_last_event_us(void) { return s_ble_evt_us; }

static void gap_cb(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *p)
{
    if (event != ESP_GAP_BLE_ADV_DATA_SET_COMPLETE_EVT && event != ESP_GAP_BLE_ADV_START_COMPLETE_EVT &&
        event != ESP_GAP_BLE_ADV_STOP_COMPLETE_EVT && event != ESP_GAP_BLE_SCAN_RSP_DATA_SET_COMPLETE_EVT) {
        s_ble_evt_us = esp_timer_get_time();
    }
    switch (event) {
    case ESP_GAP_BLE_ADV_DATA_SET_COMPLETE_EVT:
        s_adv_data_ready = true;
        esp_ble_gap_stop_advertising();   // 플래그가 바뀌었으면 새 광고로 다시 시작
        adv_start();
        break;
    case ESP_GAP_BLE_SEC_REQ_EVT: {
        // 상대가 페어링(새 키 교환)을 요청 — 페어링 모드에서만 허용
        char a[18];
        addr_to_str(p->ble_security.ble_req.bd_addr, a);
        blog("페어링 요청 %s %s → %s", a, is_bonded(p->ble_security.ble_req.bd_addr) ? "(본딩된 폰)" : "",
             s_pairing ? "허용" : "거절");
        esp_ble_gap_security_rsp(p->ble_security.ble_req.bd_addr, s_pairing);
        break;
    }
    case ESP_GAP_BLE_NC_REQ_EVT:
        esp_ble_confirm_reply(p->ble_security.key_notif.bd_addr, s_pairing);
        break;
    case ESP_GAP_BLE_AUTH_CMPL_EVT: {
        char a[18];
        addr_to_str(p->ble_security.auth_cmpl.bd_addr, a);
        if (!p->ble_security.auth_cmpl.success) {
            blog("인증 실패 %s 코드0x%x 본딩%d", a, p->ble_security.auth_cmpl.fail_reason, bond_count());
            break;
        }
        bool was_bonded = is_bonded(p->ble_security.auth_cmpl.bd_addr);
        memcpy(s_peer, p->ble_security.auth_cmpl.bd_addr, 6);
        s_auth = true;
        esp_timer_stop(s_guard_timer);
        blog("인증됨 %s%s", a, s_pairing ? " (새 본딩)" : (was_bonded ? "" : " (본딩 목록에 없던 주소)"));
        if (s_pairing) {
            ble_set_pairing(false);
            note(N_BONDS, false, NULL);
        } else if (!was_bonded) {
            note(N_BONDS, false, NULL);
        }
        esp_ble_gap_read_rssi(s_conn_bda);
        note(N_BLE, true, a);
        break;
    }
    case ESP_GAP_BLE_REMOVE_BOND_DEV_COMPLETE_EVT: {
        char a[18];
        addr_to_str(p->remove_bond_dev_cmpl.bd_addr, a);
        blog("본딩 삭제됨 %s (상태 %d)", a, p->remove_bond_dev_cmpl.status);
        break;
    }
    case ESP_GAP_BLE_READ_RSSI_COMPLETE_EVT:
        if (p->read_rssi_cmpl.status == ESP_BT_STATUS_SUCCESS && s_auth) {
            s_rssi = p->read_rssi_cmpl.rssi;
        }
        break;
    default:
        break;
    }
}

static void gatts_cb(esp_gatts_cb_event_t event, esp_gatt_if_t gatts_if, esp_ble_gatts_cb_param_t *p)
{
    esp_hidd_gatts_event_handler(event, gatts_if, p);   // HID 서비스 처리는 라이브러리에 맡김
    if (event == ESP_GATTS_CONNECT_EVT || event == ESP_GATTS_DISCONNECT_EVT) {
        s_ble_evt_us = esp_timer_get_time();
    }
    if (event == ESP_GATTS_CONNECT_EVT) {
        if (!s_conn) {
            s_conn = true;
            s_auth = false;
            memcpy(s_conn_bda, p->connect.remote_bda, 6);
            char a[18];
            addr_to_str(p->connect.remote_bda, a);
            blog("연결 %s", a);
            esp_timer_stop(s_guard_timer);
            int to = s_pairing ? 60 : (g_cfg.auth_timeout_s > 0 ? g_cfg.auth_timeout_s : 8);
            esp_timer_start_once(s_guard_timer, to * 1000000LL);
        }
    } else if (event == ESP_GATTS_DISCONNECT_EVT) {
        if (s_conn && memcmp(s_conn_bda, p->disconnect.remote_bda, 6) == 0) {
            bool was_auth = s_auth;
            s_conn = false;
            s_auth = false;
            s_rssi = 0;
            esp_timer_stop(s_guard_timer);
            char a[18];
            addr_to_str(was_auth ? s_peer : p->disconnect.remote_bda, a);
            blog("끊김 %s 이유0x%x%s", a, p->disconnect.reason, was_auth ? "" : " (인증 전)");
            if (was_auth) {
                note(N_BLE, false, a);
            }
            adv_start();
        }
    }
}

static void hidd_cb(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    switch ((esp_hidd_event_t)id) {
    case ESP_HIDD_START_EVENT:
        ESP_LOGI(TAG, "HID 시작");
        config_adv();
        break;
    case ESP_HIDD_DISCONNECT_EVENT:
        adv_start();
        break;
    default:
        break;
    }
}

static void rssi_task(void *arg)
{
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(2000));
        if (s_auth) {
            esp_ble_gap_read_rssi(s_conn_bda);
            vTaskDelay(pdMS_TO_TICKS(200));
            mqtt_pub_ble_rssi(s_rssi);
        }
    }
}

void ble_start(void)
{
    blog_init();
    s_noteq = xQueueCreate(12, sizeof(note_t));
    xTaskCreate(note_task, "ble_note", 6144, NULL, 4, NULL);
    log_boot();
    const esp_timer_create_args_t g = {.callback = guard_cb, .name = "ble_guard"};
    esp_timer_create(&g, &s_guard_timer);
    const esp_timer_create_args_t pt = {.callback = pair_timeout_cb, .name = "ble_pair"};
    esp_timer_create(&pt, &s_pair_timer);

    ESP_ERROR_CHECK(esp_bt_controller_mem_release(ESP_BT_MODE_CLASSIC_BT));
    esp_bt_controller_config_t bt_cfg = BT_CONTROLLER_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_bt_controller_init(&bt_cfg));
    ESP_ERROR_CHECK(esp_bt_controller_enable(ESP_BT_MODE_BLE));
    ESP_ERROR_CHECK(esp_bluedroid_init());
    ESP_ERROR_CHECK(esp_bluedroid_enable());
    ble_apply_tx();
    ESP_ERROR_CHECK(esp_ble_gap_register_callback(gap_cb));
    ESP_ERROR_CHECK(esp_ble_gatts_register_callback(gatts_cb));

    // 보안: 본딩 + Secure Connections, 입력·출력 없음(Just Works). 새 본딩은 페어링 모드에서만.
    esp_ble_auth_req_t auth = ESP_LE_AUTH_REQ_SC_BOND;
    esp_ble_io_cap_t iocap = ESP_IO_CAP_NONE;
    uint8_t key_size = 16;
    uint8_t init_key = ESP_BLE_ENC_KEY_MASK | ESP_BLE_ID_KEY_MASK;
    uint8_t rsp_key = ESP_BLE_ENC_KEY_MASK | ESP_BLE_ID_KEY_MASK;
    esp_ble_gap_set_security_param(ESP_BLE_SM_AUTHEN_REQ_MODE, &auth, 1);
    esp_ble_gap_set_security_param(ESP_BLE_SM_IOCAP_MODE, &iocap, 1);
    esp_ble_gap_set_security_param(ESP_BLE_SM_MAX_KEY_SIZE, &key_size, 1);
    esp_ble_gap_set_security_param(ESP_BLE_SM_SET_INIT_KEY, &init_key, 1);
    esp_ble_gap_set_security_param(ESP_BLE_SM_SET_RSP_KEY, &rsp_key, 1);
    esp_ble_gap_set_device_name(g_cfg.name);

    esp_hid_device_config_t hid_cfg = {
        .vendor_id = 0x16C0,
        .product_id = 0x05DF,
        .version = 0x0100,
        .device_name = g_cfg.name,
        .manufacturer_name = "wallpad_addons",
        .serial_number = g_dev_id,
        .report_maps = s_maps,
        .report_maps_len = 1,
    };
    ESP_ERROR_CHECK(esp_hidd_dev_init(&hid_cfg, ESP_HID_TRANSPORT_BLE, hidd_cb, &s_hid));
    xTaskCreate(rssi_task, "ble_rssi", 3072, NULL, 3, NULL);
    ESP_LOGI(TAG, "BLE 마우스 준비 (본딩 %d개)", esp_ble_get_bond_device_num());
}
