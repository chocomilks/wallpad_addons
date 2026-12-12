// 웹 설정 페이지 + 무선 업데이트(OTA). 관리자 비밀번호를 정하면 모든 요청에 Basic 인증 요구.
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <ctype.h>
#include "esp_http_server.h"
#include "esp_ota_ops.h"
#include "esp_log.h"
#include "esp_system.h"
#include "cJSON.h"
#include "mbedtls/base64.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "app.h"

static const char *TAG = "web";
extern const char index_html_start[] asm("_binary_index_html_start");
extern const char index_html_end[] asm("_binary_index_html_end");

static void restart_later(void *arg)
{
    vTaskDelay(pdMS_TO_TICKS(800));
    dev_restart(2);
}

static bool authorized(httpd_req_t *r)
{
    net_note_web();
    if (!g_cfg.admin_pass[0]) {
        return true;
    }
    char hdr[160];
    if (httpd_req_get_hdr_value_str(r, "Authorization", hdr, sizeof(hdr)) == ESP_OK && strncmp(hdr, "Basic ", 6) == 0) {
        unsigned char dec[100];
        size_t n = 0;
        if (mbedtls_base64_decode(dec, sizeof(dec) - 1, &n, (unsigned char *)hdr + 6, strlen(hdr + 6)) == 0) {
            dec[n] = 0;
            char *colon = strchr((char *)dec, ':');
            if (colon && strcmp(colon + 1, g_cfg.admin_pass) == 0) {
                return true;
            }
        }
    }
    httpd_resp_set_status(r, "401 Unauthorized");
    httpd_resp_set_hdr(r, "WWW-Authenticate", "Basic realm=\"hallway-sensor\"");
    httpd_resp_sendstr(r, "인증 필요");
    return false;
}

static esp_err_t h_index(httpd_req_t *r)
{
    if (!authorized(r)) {
        return ESP_OK;
    }
    httpd_resp_set_type(r, "text/html; charset=utf-8");
    return httpd_resp_send(r, index_html_start, index_html_end - index_html_start - 1);
}

static esp_err_t h_status(httpd_req_t *r)
{
    if (!authorized(r)) {
        return ESP_OK;
    }
    cJSON *j = cJSON_CreateObject();
    char ip[16], addr[18];
    int brssi = 0;
    net_ip_str(ip, sizeof(ip));
    cJSON_AddStringToObject(j, "fw", FW_VERSION);
    cJSON_AddStringToObject(j, "id", g_dev_id);
    cJSON_AddStringToObject(j, "ip", ip);
    cJSON_AddNumberToObject(j, "wifi_rssi", net_sta_rssi());
    cJSON_AddBoolToObject(j, "ap", net_ap_active());
    cJSON_AddBoolToObject(j, "mqtt", mqtt_ha_connected());
    cJSON_AddStringToObject(j, "mqtt_err", mqtt_ha_error());
    cJSON_AddBoolToObject(j, "led", led_active());
    cJSON_AddNumberToObject(j, "led_ma_now", (int)led_current_ma());
    cJSON_AddBoolToObject(j, "motion", pir_state());
    cJSON_AddNumberToObject(j, "uptime", (double)uptime_s());
    bool bc = ble_connected(addr, &brssi);
    cJSON *b = cJSON_AddObjectToObject(j, "ble");
    cJSON_AddBoolToObject(b, "connected", bc);
    cJSON_AddStringToObject(b, "address", addr);
    cJSON_AddNumberToObject(b, "rssi", brssi);
    cJSON_AddBoolToObject(b, "pairing", ble_pairing());
    char bonds[8][18];
    int n = ble_bond_list(bonds, 8);
    cJSON *arr = cJSON_AddArrayToObject(b, "bonds");
    for (int i = 0; i < n; i++) {
        cJSON_AddItemToArray(arr, cJSON_CreateString(bonds[i]));
    }
    {
        static char lg[20 * 72 + 8];
        ble_log_dump(lg, sizeof(lg));
        cJSON *la = cJSON_Parse(lg);
        if (la) {
            cJSON_AddItemToObject(b, "log", la);
        }
    }
    cJSON *c = cJSON_AddObjectToObject(j, "cfg");
    cJSON_AddStringToObject(c, "ssid", g_cfg.ssid);
    cJSON_AddStringToObject(c, "mqtt_uri", g_cfg.mqtt_uri);
    cJSON_AddStringToObject(c, "mqtt_user", g_cfg.mqtt_user);
    cJSON_AddStringToObject(c, "name", g_cfg.name);
    cJSON_AddNumberToObject(c, "pir_gpio", g_cfg.pir_gpio);
    cJSON_AddNumberToObject(c, "led_gpio", g_cfg.led_gpio);
    cJSON_AddNumberToObject(c, "led_n", g_cfg.led_count);
    cJSON_AddBoolToObject(c, "led_zz", g_cfg.led_serpentine);
    cJSON_AddNumberToObject(c, "led_rot", g_cfg.led_rot);
    cJSON_AddNumberToObject(c, "led_bri", g_cfg.led_bri);
    cJSON_AddNumberToObject(c, "led_ma", g_cfg.led_ma);
    cJSON_AddNumberToObject(c, "led_wb", g_cfg.led_wbri);
    cJSON_AddBoolToObject(c, "pir_hi", g_cfg.pir_active_high);
    cJSON_AddNumberToObject(c, "auth_to", g_cfg.auth_timeout_s);
    cJSON_AddNumberToObject(c, "ble_tx", g_cfg.ble_tx);
    cJSON_AddBoolToObject(c, "has_admin", g_cfg.admin_pass[0] != 0);
    char *s = cJSON_PrintUnformatted(j);
    httpd_resp_set_type(r, "application/json");
    httpd_resp_sendstr(r, s);
    free(s);
    cJSON_Delete(j);
    return ESP_OK;
}

static void url_decode(char *s)
{
    char *o = s;
    for (; *s; s++) {
        if (*s == '+') {
            *o++ = ' ';
        } else if (*s == '%' && isxdigit((unsigned char)s[1]) && isxdigit((unsigned char)s[2])) {
            char h[3] = {s[1], s[2], 0};
            *o++ = (char)strtol(h, NULL, 16);
            s += 2;
        } else {
            *o++ = *s;
        }
    }
    *o = 0;
}

// 폼에서 key 값을 꺼냄. 있으면 true
static bool form_get(const char *body, const char *key, char *out, size_t n)
{
    char tmp[200];
    if (httpd_query_key_value(body, key, tmp, sizeof(tmp)) != ESP_OK) {
        return false;
    }
    url_decode(tmp);
    strlcpy(out, tmp, n);
    return true;
}

static esp_err_t h_config(httpd_req_t *r)
{
    if (!authorized(r)) {
        return ESP_OK;
    }
    if (r->content_len > 1500) {
        return httpd_resp_send_err(r, HTTPD_400_BAD_REQUEST, "too large");
    }
    char body[1600];
    int got = 0;
    while (got < r->content_len) {
        int k = httpd_req_recv(r, body + got, r->content_len - got);
        if (k <= 0) {
            return httpd_resp_send_err(r, HTTPD_400_BAD_REQUEST, "recv");
        }
        got += k;
    }
    body[got] = 0;
    char v[130];
    if (form_get(body, "ssid", v, sizeof(v))) strlcpy(g_cfg.ssid, v, sizeof(g_cfg.ssid));
    if (form_get(body, "pass", v, sizeof(v)) && v[0]) strlcpy(g_cfg.pass, v, sizeof(g_cfg.pass));       // 비우면 기존 유지
    if (form_get(body, "mqtt_uri", v, sizeof(v))) strlcpy(g_cfg.mqtt_uri, v, sizeof(g_cfg.mqtt_uri));
    if (form_get(body, "mqtt_user", v, sizeof(v))) strlcpy(g_cfg.mqtt_user, v, sizeof(g_cfg.mqtt_user));
    if (form_get(body, "mqtt_pass", v, sizeof(v)) && v[0]) strlcpy(g_cfg.mqtt_pass, v, sizeof(g_cfg.mqtt_pass));
    if (form_get(body, "name", v, sizeof(v)) && v[0]) strlcpy(g_cfg.name, v, sizeof(g_cfg.name));
    if (form_get(body, "admin", v, sizeof(v)) && v[0]) strlcpy(g_cfg.admin_pass, v, sizeof(g_cfg.admin_pass));
    if (form_get(body, "pir_gpio", v, sizeof(v))) g_cfg.pir_gpio = atoi(v);
    if (form_get(body, "pir_hi", v, sizeof(v))) g_cfg.pir_active_high = v[0] == '1';
    if (form_get(body, "auth_to", v, sizeof(v)) && atoi(v) >= 3) g_cfg.auth_timeout_s = atoi(v);
    int tx_before = g_cfg.ble_tx;
    if (form_get(body, "ble_tx", v, sizeof(v)) && v[0]) {
        int d = atoi(v);
        d = d < -24 ? -24 : d > 18 ? 18 : d;
        g_cfg.ble_tx = ((d + 24) / 3) * 3 - 24;
    }
    if (form_get(body, "led_gpio", v, sizeof(v))) g_cfg.led_gpio = atoi(v);
    if (form_get(body, "led_n", v, sizeof(v)) && atoi(v) >= 1 && atoi(v) <= 64) g_cfg.led_count = atoi(v);
    if (form_get(body, "led_zz", v, sizeof(v))) g_cfg.led_serpentine = v[0] == '1';
    if (form_get(body, "led_rot", v, sizeof(v))) g_cfg.led_rot = atoi(v) & 3;
    if (form_get(body, "led_bri", v, sizeof(v)) && atoi(v) >= 1 && atoi(v) <= 255) g_cfg.led_bri = atoi(v);
    if (form_get(body, "led_wb", v, sizeof(v)) && atoi(v) >= 0 && atoi(v) <= 255) g_cfg.led_wbri = atoi(v);
    // 전류 상한 최대 1000mA (흰 줄을 밝게 쓰려면 2A 이상 어댑터에서 올림)
    if (form_get(body, "led_ma", v, sizeof(v)) && atoi(v) >= 100) g_cfg.led_ma = atoi(v) > 1000 ? 1000 : atoi(v);
    if (g_cfg.led_gpio >= 0 && g_cfg.led_gpio == g_cfg.pir_gpio) {
        httpd_resp_set_status(r, "400 Bad Request");
        cfg_load();
        return httpd_resp_sendstr(r, "PIR과 표시등에 같은 핀을 쓸 수 없습니다");
    }
    // HA 등록 JSON이 깨지지 않게 이름에서 따옴표·역슬래시 제거
    for (char *q = g_cfg.name; *q; q++) {
        if (*q == '"' || *q == '\\') {
            *q = ' ';
        }
    }
    // 설정 페이지 비밀번호 필수: 공유기가 꺼져 설정용 AP가 뜰 때 남이 MQTT 주소를 바꿔
    // HA MQTT 계정을 빼내지 못하게 함
    if (!g_cfg.admin_pass[0]) {
        cfg_load();   // 메모리에 반영한 값 되돌림
        return httpd_resp_send_err(r, HTTPD_400_BAD_REQUEST, "설정 페이지 비밀번호를 정해 주세요");
    }
    if (g_cfg.ble_tx != tx_before) {
        tx_guard_arm(tx_before);   // 재시작 후 와이파이가 안 붙으면 이전 송신 세기로 되돌림
    }
    esp_err_t e = cfg_save();
    httpd_resp_sendstr(r, e == ESP_OK ? "저장됨 — 재시작합니다" : "저장 실패");
    if (e == ESP_OK) {
        xTaskCreate(restart_later, "rst", 2048, NULL, 5, NULL);
    }
    return ESP_OK;
}

static esp_err_t h_action(httpd_req_t *r)
{
    if (!authorized(r)) {
        return ESP_OK;
    }
    const char *u = r->uri;
    if (strstr(u, "/api/pair_on")) {
        ble_set_pairing(true);
    } else if (strstr(u, "/api/pair_off")) {
        ble_set_pairing(false);
    } else if (strstr(u, "/api/forget")) {
        ble_forget_all();
    } else if (strstr(u, "/api/restart")) {
        httpd_resp_sendstr(r, "재시작");
        xTaskCreate(restart_later, "rst", 2048, NULL, 5, NULL);
        return ESP_OK;
    }
    return httpd_resp_sendstr(r, "ok");
}

static esp_err_t h_led_test(httpd_req_t *r)
{
    if (!authorized(r)) {
        return ESP_OK;
    }
    if (!led_test()) {
        httpd_resp_set_status(r, "400 Bad Request");
        return httpd_resp_sendstr(r, "표시등 GPIO를 설정하고 재시작하세요");
    }
    return httpd_resp_sendstr(r, "ok");
}

// 핀 찾기: 후보 핀의 현재 레벨 {"pins":[1,2,...],"high":[...]}
static esp_err_t h_pins(httpd_req_t *r)
{
    if (!authorized(r)) {
        return ESP_OK;
    }
    const int *list;
    int n = pinscan_pins(&list);
    uint64_t v = pinscan_read();
    cJSON *j = cJSON_CreateObject();
    cJSON *a = cJSON_AddArrayToObject(j, "pins");
    cJSON *h = cJSON_AddArrayToObject(j, "high");
    for (int i = 0; i < n; i++) {
        cJSON_AddItemToArray(a, cJSON_CreateNumber(list[i]));
        if (v & (1ULL << list[i])) {
            cJSON_AddItemToArray(h, cJSON_CreateNumber(list[i]));
        }
    }
    cJSON_AddNumberToObject(j, "pir_gpio", g_cfg.pir_gpio);
    char *s = cJSON_PrintUnformatted(j);
    httpd_resp_set_type(r, "application/json");
    httpd_resp_sendstr(r, s);
    free(s);
    cJSON_Delete(j);
    return ESP_OK;
}

static esp_err_t h_ota(httpd_req_t *r)
{
    if (!authorized(r)) {
        return ESP_OK;
    }
    const esp_partition_t *part = esp_ota_get_next_update_partition(NULL);
    if (!part) {
        return httpd_resp_send_err(r, HTTPD_500_INTERNAL_SERVER_ERROR, "no ota partition");
    }
    esp_ota_handle_t h;
    if (esp_ota_begin(part, OTA_SIZE_UNKNOWN, &h) != ESP_OK) {
        return httpd_resp_send_err(r, HTTPD_500_INTERNAL_SERVER_ERROR, "ota begin");
    }
    char *buf = malloc(4096);
    int left = r->content_len, total = 0;
    while (left > 0) {
        int k = httpd_req_recv(r, buf, left < 4096 ? left : 4096);
        if (k == HTTPD_SOCK_ERR_TIMEOUT) {
            continue;
        }
        if (k <= 0 || esp_ota_write(h, buf, k) != ESP_OK) {
            free(buf);
            esp_ota_abort(h);
            return httpd_resp_send_err(r, HTTPD_500_INTERNAL_SERVER_ERROR, "ota write");
        }
        left -= k;
        total += k;
    }
    free(buf);
    if (esp_ota_end(h) != ESP_OK || esp_ota_set_boot_partition(part) != ESP_OK) {
        return httpd_resp_send_err(r, HTTPD_500_INTERNAL_SERVER_ERROR, "펌웨어 검증 실패");
    }
    ESP_LOGI(TAG, "OTA %d바이트 → %s, 재시작", total, part->label);
    httpd_resp_sendstr(r, "업데이트 완료 — 재시작합니다");
    xTaskCreate(restart_later, "rst", 2048, NULL, 5, NULL);
    return ESP_OK;
}

void web_start(void)
{
    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.stack_size = 8192;
    cfg.max_uri_handlers = 12;
    cfg.recv_wait_timeout = 15;
    cfg.uri_match_fn = httpd_uri_match_wildcard;
    httpd_handle_t s;
    if (httpd_start(&s, &cfg) != ESP_OK) {
        ESP_LOGE(TAG, "웹 서버 시작 실패");
        return;
    }
    httpd_uri_t uris[] = {
        {.uri = "/", .method = HTTP_GET, .handler = h_index},
        {.uri = "/api/status", .method = HTTP_GET, .handler = h_status},
        {.uri = "/api/pins", .method = HTTP_GET, .handler = h_pins},
        {.uri = "/api/led_test", .method = HTTP_POST, .handler = h_led_test},
        {.uri = "/api/config", .method = HTTP_POST, .handler = h_config},
        {.uri = "/api/ota", .method = HTTP_POST, .handler = h_ota},
        {.uri = "/api/*", .method = HTTP_POST, .handler = h_action},
    };
    for (size_t i = 0; i < sizeof(uris) / sizeof(uris[0]); i++) {
        httpd_register_uri_handler(s, &uris[i]);
    }
}
