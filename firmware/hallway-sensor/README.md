# 복도 센서 펌웨어 (Hallway Sensor)

현관 밖 복도에 다는 ESP32-S3 보드(NMMiner Lottery 보드에서 확인) 하나로:

- **PIR 동작 감지** → HA `binary_sensor.hallway_sensor_motion` (Doorface 스캔 트리거)
- **BLE 무선 마우스(HID)** → 본딩한 갤럭시가 다가오면 자동 재연결 → "폰 연결됨"으로 존재 감지
  (안드로이드는 평소 BLE 광고를 잘 안 해서 ESPresense 거리 방식이 어려움 — 본딩된 마우스로는 백그라운드에서 수 초 안에 재연결)
- **와이파이 + MQTT** → HA 자동 등록(MQTT Discovery)
- **웹 설정 페이지 + 무선 업데이트(OTA)**

ESPHome에는 BLE HID 기능이 없어 ESP-IDF(v5.3.2)로 작성했습니다.

## 설치 (처음 한 번, USB)

1. `dist/hallway-sensor-0.1.0-factory.bin` 을 받습니다.
2. PC 크롬/엣지에서 https://web.esphome.io → 보드 USB 연결 → **Connect** → **Install** → 파일 선택 → Install.
   - 기존 ESPHome 펌웨어를 덮어씁니다. 지울지 물으면 지우는 쪽(Erase)을 권장.
   - 포트가 안 보이면 **boot** 버튼을 누른 채 USB를 다시 꽂으세요.
3. HA의 기존 ESPHome `hallway-sensor` 장치는 더 이상 안 쓰므로 ESPHome 통합에서 삭제합니다.

## 첫 설정

1. 폰 와이파이에서 **`Hallway-Setup-xxxx`** (비밀번호 `doorface`) 에 접속 → 브라우저로 **http://192.168.4.1**
2. 입력 후 **저장 후 재시작**
   - 와이파이: 복도에서 잘 잡히는 공유기 이름 (예: `iptime_r_sub`). 이름이 같은 공유기가 여럿이면 신호 센 쪽에 붙습니다.
   - MQTT 주소: `mqtt://<HA 주소>:1883`, MQTT 사용자/비밀번호(Mosquitto 앱에 등록된 계정)
   - PIR GPIO: PIR OUT을 꽂은 핀 번호 (기본 4, 끄려면 -1)
   - **설정 페이지 비밀번호(필수)**: 이후 설정 페이지·업데이트에 필요. 공유기가 꺼져 설정용 AP가 다시 뜨더라도 남이 설정을 못 바꾸게 함
3. 재시작 후 HA에 **Hallway Sensor** 장치가 자동으로 생깁니다. 설정 페이지는 이후 `http://<보드 IP>` (공유기 접속 목록에서 확인).

공유기에 30초 넘게 못 붙으면 설정용 AP가 다시 켜집니다(공유기에 붙으면 자동으로 꺼짐).

## 갤럭시 등록 (본딩)

1. HA에서 **BLE 페어링 모드** 스위치 켜기 (또는 설정 페이지 버튼) — 120초 동안만 새 폰 등록 허용
2. 폰 **설정 → 연결 → 블루투스 → 검색** → 장치 이름(기본 `Hallway Sensor`, 마우스 아이콘) → 등록
3. HA에 **폰 xx:xx:… 연결** 엔티티가 새로 생기면 완료. 엔티티 이름을 "승원 폰" 등으로 바꿔 쓰세요.

평소(페어링 모드 꺼짐)에는:
- 새 기기의 페어링 요청은 거절, 검색 목록에도 안 보임(등록된 폰은 그래도 재연결)
- 연결 후 8초 안에 등록 키로 암호화되지 않는 기기는 끊음 → 낯선 기기가 연결을 붙잡고 있지 못함
- 마우스 움직임은 보내지 않으므로 폰 화면에 포인터가 생기지 않음
- HID 연결은 **한 번에 1대** (여러 대를 등록할 수는 있지만 동시에 연결되는 건 먼저 온 1대)

## HA 엔티티 (MQTT)

| 엔티티 | 내용 |
|---|---|
| `binary_sensor.hallway_sensor_motion` 복도 동작 감지 | PIR |
| `binary_sensor.hallway_sensor_ble_connected` BLE 폰 연결 | 등록된 폰 중 하나라도 연결 (속성 `address`) |
| 폰 xx:xx:… 연결 (등록 폰마다) | 그 폰이 연결됐는지 |
| BLE 연결 신호 | 연결 중 RSSI(dBm, 2초마다) — 문 앞 근접 판정용 |
| BLE 페어링 모드 (스위치) | 새 폰 등록 120초 |
| BLE 본딩 모두 삭제 / 재시작 (버튼) | |
| 와이파이 신호, 가동 시간 | 진단 |

## 배선 (PIR)

PIR 모듈 `VCC` → 보드 5V(또는 모듈이 3.3V용이면 3.3V), `GND` → GND, `OUT` → 설정한 GPIO.
대부분의 PIR은 감지 시 HIGH(설정 기본값). 감지 유지 시간은 PIR 모듈 쪽 설정을 따릅니다.

## 업데이트

설정 페이지 → **펌웨어 업데이트** → `dist/hallway-sensor-<버전>-ota.bin` 업로드.
새 펌웨어가 공유기에 붙지 못하고 재부팅되면 이전 펌웨어로 자동 복귀(rollback)합니다.

## 빌드

```sh
. $IDF_PATH/export.sh        # ESP-IDF v5.3.2
idf.py set-target esp32s3 && idf.py build
```

플래시 4MB, 파티션: NVS / OTA 2슬롯(각 1.875MB). 앱 약 1.24MB.

## 알려진 점

- 실기 테스트 전 버전(0.1.0). 처음 설치 후 시리얼 로그(115200)로 BLE·와이파이 동작을 확인하는 걸 권장
- 와이파이는 이름 1개만 설정(ESPHome처럼 여러 개 등록은 아직 없음)
- 와이파이와 BLE가 안테나를 나눠 써서 와이파이 절전(modem sleep)이 켜져 있음
