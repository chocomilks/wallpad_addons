// 복도 센서 펌웨어 (ESP32-S3): PIR + BLE 무선 마우스(HID, 갤럭시 재연결 감지) + MQTT(HA) + 웹 설정/OTA
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#define FW_VERSION "0.1.9"

// ---------- 설정 (NVS) ----------
typedef struct {
    char ssid[33];
    char pass[65];
    char mqtt_uri[128];     // 예: mqtt://192.168.0.67:1883
    char mqtt_user[64];
    char mqtt_pass[64];
    char name[32];          // 장치 이름 (HA 표시, BLE 광고 이름)
    char admin_pass[32];    // 웹 설정 페이지 비밀번호 (비우면 없음)
    int  pir_gpio;          // -1이면 PIR 끔
    bool pir_active_high;
    int  auth_timeout_s;    // 연결 후 이 시간 안에 본딩된 폰으로 암호화 안 되면 끊음
    int  ble_tx;            // 블루투스 송신 세기 dBm (-24~+18, 3 단위) — 낮추면 연결 거리가 줄어 집 안에서는 안 붙게
    // 얼굴인식 표시등 (WS2812B)
    int  led_gpio;          // -1이면 끔
    int  led_count;         // LED 개수 (8x8 = 64)
    bool led_serpentine;    // 지그재그 배선 (짝수/홀수 줄 방향이 번갈아 바뀜)
    int  led_rot;           // 회전 0~3 (90도 단위)
    int  led_bri;           // 밝기 상한 0~255
    int  led_wbri;          // 위·아래 흰 줄(보조 조명) 밝기 0~255, 0이면 흰 줄 끔
    int  led_ma;            // 전류 상한 mA (LED 전체, 꺼진 LED 대기전류 포함)
} app_cfg_t;

extern app_cfg_t g_cfg;
extern char g_dev_id[13];   // MAC 기반 장치 ID (소문자 hex 12자리)

void cfg_load(void);
esp_err_t cfg_save(void);

// ---------- 네트워크 ----------
void net_start(void);
bool net_sta_connected(void);
int  net_sta_rssi(void);
bool net_ap_active(void);
void net_ip_str(char *buf, int len);
void net_note_web(void);                              // 설정 페이지 요청 있음 (재시작 미룸 판단용)
void net_wifi_tx_reassert(int *before, int *after);   // 와이파이 송신 세기 기준값으로 다시 맞춤 (0.25dBm 단위)
void tx_guard_arm(int prev);                          // 송신 세기 바꿈: 와이파이가 끊기면 prev로 되돌림
uint32_t dev_take_restart_why(void);
int64_t net_last_event_us(void);                     // 마지막 와이파이 이벤트 시각 (PIR 진단용)                  // 직전 재시작 이유 (읽으면 지움)

// ---------- 웹 ----------
void web_start(void);

// ---------- MQTT / HA ----------
void mqtt_ha_start(void);
bool mqtt_ha_connected(void);
const char *mqtt_ha_error(void);   // 마지막 접속 실패 이유 (없으면 "")
void mqtt_pub_motion(bool on);
void mqtt_pub_ble(bool connected, const char *addr, int rssi);
void mqtt_pub_ble_rssi(int rssi);
void mqtt_pub_pairing(bool on);
void mqtt_pub_bonds(void);   // 본딩 목록 바뀌면 HA 엔티티 다시 등록
void mqtt_pub_blelog(const char *json);   // 블루투스 기록 (최신이 앞인 JSON 배열)
void mqtt_pub_ble_tx(void);
void mqtt_pub_pirlog(const char *json);   // PIR 기록 (최신이 앞인 JSON 배열)

// ---------- BLE 마우스 ----------
void ble_start(void);
void ble_set_pairing(bool on);      // 켜면 120초간 새 폰 본딩 허용
bool ble_pairing(void);
void ble_forget_all(void);
bool ble_connected(char *addr_out, int *rssi_out);  // addr_out: "aa:bb:..." (18바이트)
int  ble_bond_list(char addrs[][18], int max);
int  ble_log_dump(char *out, int len);   // 블루투스 기록 JSON 배열
void dev_log(const char *fmt, ...);      // 기록 한 줄 추가 (블루투스·와이파이·부팅) → HA 'BLE 기록'
void dev_log_publish(void);              // 기록 전체를 HA로 다시 보냄 (MQTT 다시 연결됐을 때)
void ble_apply_tx(void);                 // g_cfg.ble_tx 적용
void dev_restart(uint32_t why);          // 공유기에 나감을 알린 뒤 재시작
void dev_mark_restart(uint32_t why);     // 재시작 직전 이유 남김 (1 와이파이 자동, 2 설정/버튼, 3 와이파이 깊은 재시작)
void ble_set_tx_live(int dbm);
int64_t ble_last_event_us(void);         // 마지막 블루투스 연결 관련 이벤트 시각 (PIR 진단용)           // 송신 세기 바로 적용 + 저장 + 확인 대기

// ---------- PIR ----------
void pir_start(void);
bool pir_state(void);
void pir_log_publish(void);   // PIR 기록 다시 보냄 (MQTT 다시 연결됐을 때)
// 핀 찾기: 후보 GPIO를 풀다운 입력으로 바꾸고 현재 레벨을 비트로 돌려줌
int pinscan_pins(const int **list);
uint64_t pinscan_read(void);

// ---------- 표시등 ----------
void led_start(void);
bool led_active(void);
float led_current_ma(void);
void led_on_progress(const char *json, int len);
bool led_test(void);

// ---------- 공통 ----------
void addr_to_str(const uint8_t *a, char *out);   // 18바이트
int64_t uptime_s(void);
void utf8_trim(char *s);   // 끝에 잘린 UTF-8 글자 조각 제거
