// BLE 무선 마우스(HID) — 움직임은 보내지 않고, 본딩된 폰(갤럭시)이 다가와 자동 재연결하는 것으로 존재를 감지.
//
// 보안 정책
//  - 새 폰 본딩은 '페어링 모드'(120초)에서만 허용. 평소엔 페어링 요청 거절.
//  - 연결 후 auth_timeout_s 안에 본딩 키로 암호화되지 않으면(모르는 기기) 끊음 → 낯선 기기가 연결을 붙잡고 있지 못하게.
//  - '연결됨'은 암호화(인증) 완료 시점에만 알림 = 본딩된 그 폰만 감지.
//  - HID 연결은 한 번에 1대 (esp_hid 라이브러리 제약).
#include <string.h>
#include <stdio.h>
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
typedef enum { N_BLE, N_BONDS, N_PAIRING } note_kind_t;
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

static void note_task(void *arg)
{
    note_t n;
    while (1) {
        if (xQueueReceive(s_noteq, &n, portMAX_DELAY) != pdTRUE) {
            continue;
        }
        switch (n.kind) {
        case N_BLE:
            mqtt_pub_ble(n.on, n.on ? n.addr : NULL, 0);
            break;
        case N_BONDS:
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
    ESP_LOGI(TAG, "페어링 모드 %s", on ? "켜짐(120초)" : "꺼짐");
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
    ESP_LOGW(TAG, "본딩 %d개 삭제", n);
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

static void gap_cb(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *p)
{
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
        ESP_LOGI(TAG, "페어링 요청 %s → %s", a, s_pairing ? "허용" : "거절(페어링 모드 아님)");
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
            ESP_LOGW(TAG, "인증 실패 %s (0x%x)", a, p->ble_security.auth_cmpl.fail_reason);
            break;
        }
        bool was_bonded = is_bonded(p->ble_security.auth_cmpl.bd_addr);
        memcpy(s_peer, p->ble_security.auth_cmpl.bd_addr, 6);
        s_auth = true;
        esp_timer_stop(s_guard_timer);
        ESP_LOGI(TAG, "폰 연결·인증됨 %s%s", a, s_pairing ? " (새 본딩)" : "");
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
    if (event == ESP_GATTS_CONNECT_EVT) {
        if (!s_conn) {
            s_conn = true;
            s_auth = false;
            memcpy(s_conn_bda, p->connect.remote_bda, 6);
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
            if (was_auth) {
                char a[18];
                addr_to_str(s_peer, a);
                ESP_LOGI(TAG, "폰 연결 끊김 %s (0x%x)", a, p->disconnect.reason);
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
    s_noteq = xQueueCreate(8, sizeof(note_t));
    xTaskCreate(note_task, "ble_note", 6144, NULL, 4, NULL);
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
