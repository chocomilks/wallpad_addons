#include <stdlib.h>
// MQTT + Home Assistant 자동 등록(Discovery)
// 토픽: hallway/<id>/...   등록: homeassistant/<domain>/hallway_<id>/<obj>/config
#include <string.h>
#include <stdio.h>
#include "mqtt_client.h"
#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "app.h"

static const char *TAG = "mqtt";
static esp_mqtt_client_handle_t s_cli;
static volatile bool s_up;
static char s_err[96];
static char s_base[40];     // hallway/<id>
static char s_dev[256];     // HA device 블록

static void pub(const char *sub, const char *payload, bool retain)
{
    if (!s_up) {
        return;
    }
    char t[96];
    snprintf(t, sizeof(t), "%s/%s", s_base, sub);
    esp_mqtt_client_publish(s_cli, t, payload, 0, 1, retain);
}

static void disc(const char *domain, const char *obj, const char *json_body)
{
    char topic[128], msg[900];
    snprintf(topic, sizeof(topic), "homeassistant/%s/hallway_%s/%s/config", domain, g_dev_id, obj);
    snprintf(msg, sizeof(msg),
             "{%s,\"unique_id\":\"hallway_%s_%s\",\"availability_topic\":\"%s/status\",\"device\":%s}",
             json_body, g_dev_id, obj, s_base, s_dev);
    esp_mqtt_client_publish(s_cli, topic, msg, 0, 1, true);
}

static void addr_compact(const char *a, char *out)   // "aa:bb:.." → "aabb.."
{
    int j = 0;
    for (int i = 0; a[i] && j < 12; i++) {
        if (a[i] != ':') {
            out[j++] = a[i];
        }
    }
    out[j] = 0;
}

static char s_bonds_pub[8][13];   // 지난번 등록한 본딩 목록 (삭제된 건 등록 해제)
static int s_bonds_pub_n;

void mqtt_pub_bonds(void)
{
    if (!s_up) {
        return;
    }
    char addrs[8][18];
    int n = ble_bond_list(addrs, 8);
    char now[8][13];
    for (int i = 0; i < n; i++) {
        addr_compact(addrs[i], now[i]);
    }
    // 사라진 본딩은 HA에서 제거
    for (int i = 0; i < s_bonds_pub_n; i++) {
        bool keep = false;
        for (int k = 0; k < n; k++) {
            keep |= strcmp(s_bonds_pub[i], now[k]) == 0;
        }
        if (!keep) {
            char topic[128];
            snprintf(topic, sizeof(topic), "homeassistant/binary_sensor/hallway_%s/phone_%s/config", g_dev_id, s_bonds_pub[i]);
            esp_mqtt_client_publish(s_cli, topic, "", 0, 1, true);
        }
    }
    char my[18];
    bool c = ble_connected(my, NULL);
    char myc[13] = "";
    if (c) {
        addr_compact(my, myc);
    }
    for (int i = 0; i < n; i++) {
        char obj[64], body[400], sub[128];
        snprintf(obj, sizeof(obj), "phone_%s", now[i]);
        snprintf(sub, sizeof(sub), "ble/%s", now[i]);
        snprintf(body, sizeof(body),
                 "\"name\":\"폰 %s 연결\",\"device_class\":\"presence\",\"state_topic\":\"%s/%s\","
                 "\"icon\":\"mdi:cellphone-bluetooth\"",
                 addrs[i], s_base, sub);
        disc("binary_sensor", obj, body);
        pub(sub, (c && strcmp(myc, now[i]) == 0) ? "ON" : "OFF", true);
        strlcpy(s_bonds_pub[i], now[i], 13);
    }
    s_bonds_pub_n = n;
    char cnt[16];
    snprintf(cnt, sizeof(cnt), "%d", n);
    pub("ble/bonds", cnt, true);
}

static void publish_discovery(void)
{
    char b[512];
    snprintf(b, sizeof(b), "\"name\":\"복도 동작 감지\",\"device_class\":\"motion\",\"state_topic\":\"%s/motion\","
             "\"default_entity_id\":\"binary_sensor.hallway_sensor_motion\"", s_base);
    disc("binary_sensor", "motion", b);
    snprintf(b, sizeof(b), "\"name\":\"BLE 폰 연결\",\"device_class\":\"presence\",\"state_topic\":\"%s/ble/connected\","
             "\"json_attributes_topic\":\"%s/ble/attr\",\"icon\":\"mdi:bluetooth-connect\","
             "\"default_entity_id\":\"binary_sensor.hallway_sensor_ble_connected\"", s_base, s_base);
    disc("binary_sensor", "ble_connected", b);
    snprintf(b, sizeof(b), "\"name\":\"BLE 연결 신호\",\"device_class\":\"signal_strength\",\"unit_of_measurement\":\"dBm\","
             "\"state_class\":\"measurement\",\"state_topic\":\"%s/ble/rssi\",\"entity_category\":\"diagnostic\"", s_base);
    disc("sensor", "ble_rssi", b);
    snprintf(b, sizeof(b), "\"name\":\"BLE 페어링 모드\",\"state_topic\":\"%s/ble/pairing\",\"command_topic\":\"%s/cmd/pairing\","
             "\"icon\":\"mdi:bluetooth-settings\",\"entity_category\":\"config\"", s_base, s_base);
    disc("switch", "pairing", b);
    snprintf(b, sizeof(b), "\"name\":\"BLE 본딩 모두 삭제\",\"command_topic\":\"%s/cmd/forget\",\"payload_press\":\"1\","
             "\"icon\":\"mdi:bluetooth-off\",\"entity_category\":\"config\"", s_base);
    disc("button", "forget", b);
    snprintf(b, sizeof(b), "\"name\":\"재시작\",\"command_topic\":\"%s/cmd/restart\",\"payload_press\":\"1\","
             "\"device_class\":\"restart\",\"entity_category\":\"config\"", s_base);
    disc("button", "restart", b);
    snprintf(b, sizeof(b), "\"name\":\"와이파이 신호\",\"device_class\":\"signal_strength\",\"unit_of_measurement\":\"dBm\","
             "\"state_class\":\"measurement\",\"state_topic\":\"%s/wifi_rssi\",\"entity_category\":\"diagnostic\"", s_base);
    disc("sensor", "wifi_rssi", b);
    snprintf(b, sizeof(b), "\"name\":\"가동 시간\",\"device_class\":\"duration\",\"unit_of_measurement\":\"s\","
             "\"state_topic\":\"%s/uptime\",\"entity_category\":\"diagnostic\"", s_base);
    disc("sensor", "uptime", b);
    snprintf(b, sizeof(b), "\"name\":\"BLE 기록\",\"state_topic\":\"%s/ble/log\",\"value_template\":\"{{ value_json.last }}\","
             "\"json_attributes_topic\":\"%s/ble/log\",\"icon\":\"mdi:text-box-search\",\"entity_category\":\"diagnostic\"",
             s_base, s_base);
    disc("sensor", "ble_log", b);
    snprintf(b, sizeof(b), "\"name\":\"BLE 송신 세기\",\"state_topic\":\"%s/ble/tx\",\"command_topic\":\"%s/cmd/ble_tx\","
             "\"min\":-24,\"max\":18,\"step\":3,\"unit_of_measurement\":\"dBm\",\"mode\":\"slider\","
             "\"icon\":\"mdi:signal-distance-variant\",\"entity_category\":\"config\"", s_base, s_base);
    disc("number", "ble_tx", b);
    snprintf(b, sizeof(b), "\"name\":\"PIR 기록\",\"state_topic\":\"%s/pir/log\",\"value_template\":\"{{ value_json.last }}\","
             "\"json_attributes_topic\":\"%s/pir/log\",\"icon\":\"mdi:motion-sensor\",\"entity_category\":\"diagnostic\"",
             s_base, s_base);
    disc("sensor", "pir_log", b);
}

void mqtt_pub_ble_tx(void)
{
    char v[8];
    snprintf(v, sizeof(v), "%d", g_cfg.ble_tx);
    pub("ble/tx", v, true);
}

void mqtt_pub_blelog(const char *json)   // {"last": 최신 한 줄, "log": [...]} — HA 기록에 시각과 함께 남음
{
    if (!s_up) {
        return;
    }
    static char m[20 * 72 + 160];
    const char *q1 = strchr(json, '"');
    const char *q2 = q1 ? strchr(q1 + 1, '"') : NULL;
    int ll = (q1 && q2) ? (int)(q2 - q1 - 1) : 0;
    if (ll > 120) {
        ll = 120;
    }
    snprintf(m, sizeof(m), "{\"last\":\"%.*s\",\"log\":%s}", ll, q1 ? q1 + 1 : "", json);
    pub("ble/log", m, true);
}

void mqtt_pub_pirlog(const char *json)   // {"last": 최신 한 줄, "log": [...]}
{
    if (!s_up) {
        return;
    }
    static char m[20 * 80 + 160];
    const char *q1 = strchr(json, '"');
    const char *q2 = q1 ? strchr(q1 + 1, '"') : NULL;
    int ll = (q1 && q2) ? (int)(q2 - q1 - 1) : 0;
    if (ll > 120) {
        ll = 120;
    }
    snprintf(m, sizeof(m), "{\"last\":\"%.*s\",\"log\":%s}", ll, q1 ? q1 + 1 : "", json);
    pub("pir/log", m, true);
}

static void publish_states(void)
{
    mqtt_pub_motion(pir_state());
    char a[18];
    int r;
    bool c = ble_connected(a, &r);
    mqtt_pub_ble(c, a, r);
    mqtt_pub_pairing(ble_pairing());
    mqtt_pub_bonds();
    mqtt_pub_ble_tx();
    dev_log_publish();   // 끊겨 있던 동안의 기록(와이파이 끊김 등)도 보냄
    pir_log_publish();
}

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    esp_mqtt_event_handle_t e = data;
    switch ((esp_mqtt_event_id_t)id) {
    case MQTT_EVENT_CONNECTED: {
        s_up = true;
        s_err[0] = 0;
        ESP_LOGI(TAG, "연결됨");
        char t[64];
        snprintf(t, sizeof(t), "%s/status", s_base);
        esp_mqtt_client_publish(s_cli, t, "online", 0, 1, true);
        snprintf(t, sizeof(t), "%s/cmd/#", s_base);
        esp_mqtt_client_subscribe(s_cli, t, 1);
        if (led_active()) {
            esp_mqtt_client_subscribe(s_cli, "doorface/progress", 0);   // 얼굴인식 진행 상황 → 표시등
        }
        publish_discovery();
        publish_states();
        break;
    }
    case MQTT_EVENT_DISCONNECTED:
        s_up = false;
        break;
    case MQTT_EVENT_ERROR:
        if (e->error_handle->error_type == MQTT_ERROR_TYPE_CONNECTION_REFUSED) {
            int c = e->error_handle->connect_return_code;
            snprintf(s_err, sizeof(s_err), "%s (코드 %d)",
                     (c == 4 || c == 5) ? "계정 또는 비밀번호가 틀림" : "브로커가 접속을 거부", c);
        } else if (e->error_handle->error_type == MQTT_ERROR_TYPE_TCP_TRANSPORT) {
            snprintf(s_err, sizeof(s_err), "브로커에 접속할 수 없음 (주소·포트 확인, errno %d)",
                     e->error_handle->esp_transport_sock_errno);
        }
        ESP_LOGW(TAG, "MQTT 오류: %s", s_err);
        break;
    case MQTT_EVENT_DATA: {
        if (e->topic_len == 17 && memcmp(e->topic, "doorface/progress", 17) == 0) {
            led_on_progress(e->data, e->data_len);
            break;
        }
        char topic[96], val[16];
        int tl = e->topic_len < 95 ? e->topic_len : 95;
        int dl = e->data_len < 15 ? e->data_len : 15;
        memcpy(topic, e->topic, tl);
        topic[tl] = 0;
        memcpy(val, e->data, dl);
        val[dl] = 0;
        const char *cmd = strstr(topic, "/cmd/");
        if (!cmd) {
            break;
        }
        cmd += 5;
        if (strcmp(cmd, "pairing") == 0) {
            ble_set_pairing(strcmp(val, "ON") == 0);
        } else if (strcmp(cmd, "forget") == 0) {
            ble_forget_all();
        } else if (strcmp(cmd, "ble_tx") == 0) {
            ble_set_tx_live(atoi(val));
            mqtt_pub_ble_tx();
        } else if (strcmp(cmd, "restart") == 0) {
            dev_mark_restart(2);
            pub("status", "offline", true);
            vTaskDelay(pdMS_TO_TICKS(300));
            esp_restart();
        }
        break;
    }
    default:
        break;
    }
}

static void stats_task(void *arg)
{
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(60000));
        char v[16];
        snprintf(v, sizeof(v), "%d", net_sta_rssi());
        pub("wifi_rssi", v, false);
        snprintf(v, sizeof(v), "%lld", uptime_s());
        pub("uptime", v, false);
    }
}

void mqtt_pub_motion(bool on) { pub("motion", on ? "ON" : "OFF", true); }

void mqtt_pub_ble(bool connected, const char *addr, int rssi)
{
    pub("ble/connected", connected ? "ON" : "OFF", true);
    char attr[96];
    snprintf(attr, sizeof(attr), "{\"address\":\"%s\"}", (connected && addr) ? addr : "");
    pub("ble/attr", attr, true);
    // 본딩별 센서
    char addrs[8][18];
    int n = ble_bond_list(addrs, 8);
    for (int i = 0; i < n; i++) {
        char c[13], sub[128];
        addr_compact(addrs[i], c);
        snprintf(sub, sizeof(sub), "ble/%s", c);
        bool me = connected && addr && strcmp(addr, addrs[i]) == 0;
        pub(sub, me ? "ON" : "OFF", true);
    }
    if (!connected) {
        pub("ble/rssi", "None", false);
    }
}

void mqtt_pub_ble_rssi(int rssi)
{
    char v[8];
    snprintf(v, sizeof(v), "%d", rssi);
    pub("ble/rssi", v, false);
}

void mqtt_pub_pairing(bool on) { pub("ble/pairing", on ? "ON" : "OFF", true); }

bool mqtt_ha_connected(void) { return s_up; }
const char *mqtt_ha_error(void) { return s_err; }

void mqtt_ha_start(void)
{
    snprintf(s_base, sizeof(s_base), "hallway/%s", g_dev_id);
    snprintf(s_dev, sizeof(s_dev),
             "{\"identifiers\":[\"hallway_%s\"],\"name\":\"%s\",\"manufacturer\":\"wallpad_addons\","
             "\"model\":\"Hallway Sensor (ESP32-S3)\",\"sw_version\":\"%s\"}",
             g_dev_id, g_cfg.name, FW_VERSION);
    if (!g_cfg.mqtt_uri[0]) {
        strlcpy(s_err, "MQTT 주소가 비어 있음", sizeof(s_err));
        ESP_LOGW(TAG, "MQTT 주소 미설정");
        return;
    }
    // "192.168.0.67:1883"처럼 mqtt:// 없이 넣어도 동작하게
    static char uri[140];
    if (strstr(g_cfg.mqtt_uri, "://")) {
        strlcpy(uri, g_cfg.mqtt_uri, sizeof(uri));
    } else {
        snprintf(uri, sizeof(uri), "mqtt://%s", g_cfg.mqtt_uri);
    }
    static char lwt_topic[64];
    snprintf(lwt_topic, sizeof(lwt_topic), "%s/status", s_base);
    esp_mqtt_client_config_t cfg = {
        .broker.address.uri = uri,
        .credentials.username = g_cfg.mqtt_user[0] ? g_cfg.mqtt_user : NULL,
        .credentials.authentication.password = g_cfg.mqtt_pass[0] ? g_cfg.mqtt_pass : NULL,
        .credentials.client_id = s_base,
        .session.last_will.topic = lwt_topic,
        .session.last_will.msg = "offline",
        .session.last_will.retain = true,
        .session.last_will.qos = 1,
        .network.reconnect_timeout_ms = 5000,
        .buffer.size = 1024,
    };
    s_cli = esp_mqtt_client_init(&cfg);
    esp_mqtt_client_register_event(s_cli, ESP_EVENT_ANY_ID, on_event, NULL);
    esp_mqtt_client_start(s_cli);
    xTaskCreate(stats_task, "stats", 3072, NULL, 2, NULL);
}
