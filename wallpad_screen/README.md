# Wallpad Screen 월패드 대기화면 (wallpad_screen)

코맥스 월패드(CDP-1020CB, Android 4.2) 화면이 켜질 때 코맥스 런처 위에 **날씨 · 엘리베이터(현황·호출) · 원격검침** 정보 화면을 띄웁니다.
코맥스 런처는 그대로 두고, 통화·방문자 호출 화면이 항상 우선입니다.

```
[이 애드온] ──SSH -L 터널──▶ [망고 adb forward] ──USB──▶ [월패드 앱 127.0.0.1:18765]
     ▲ HA WebSocket (날씨·엘베·검침 상태, 호출 스크립트, 폴링 타이머)
```

- 망고는 **단순 통로**입니다. 상주 데몬·파일을 두지 않고, 모든 접속은 애드온이 SSH 로 시작합니다.
  (앱 설치·업데이트 때만 APK 를 망고 `/tmp`(RAM)에 잠깐 두고 바로 지웁니다.)
- 월패드 앱은 `127.0.0.1` 에만 포트를 엽니다 — 단지망(10.x)에서는 보이지 않습니다. 네트워크 adb(5555)는 쓰지 않습니다.
- 월패드 앱(APK)은 애드온을 설치할 때 함께 빌드되고, 애드온이 시작할 때 버전이 다르면 adb 로 자동 설치합니다.
  처음 설치(빌드)는 Android SDK 를 받느라 몇 분 걸립니다.

## 앱 동작

| 상황 | 동작 |
|---|---|
| 화면 꺼짐(코맥스 30초) | 1초 뒤 맨 앞이 코맥스 런처(`home_activity`)면 정보 화면을 꺼진 채로 미리 띄워 둠 → 다음에 켜자마자 보임. 엘베 호출 중에는 도착·타임아웃까지 화면을 켜둠 |
| 화면 켜짐 | 미리 띄워 둔 화면이 바로 보임. 미리 못 띄웠으면 0.6초 뒤 맨 앞이 런처일 때만 띄움 |
| 벨·통화로 화면 켜짐 | 코맥스 통화 화면이 위로 올라오고, 정보 화면은 가려지는 순간 닫힘 |
| 엘베 폴링 | 화면이 켜져 있고 정보 화면이 맨 앞일 때만 (꺼진 채 띄워 둔 동안엔 안 함) |
| 월패드 메뉴 / 뒤로 / 홈 | 정보 화면을 닫고 코맥스 화면으로 |
| 애드온이 10분 넘게 연결 안 됨 | 정보 화면을 띄우지 않음(순정 그대로) |

## 설치

1. 애드온 설치 → **구성**에서 `mango_host`(망고 집쪽 IP) 등을 채우고 시작
2. 로그에 나오는 공개키를 망고 `/etc/dropbear/authorized_keys` 에 한 줄로 추가 (wallpad_meter·doorface 와 같은 방식)
3. 로그에 `월패드 앱 서비스 시작` → `월패드 앱 연결됨` 이 나오면 끝. 월패드 화면을 켜 보세요.

## 구성

| 옵션 | 설명 |
|---|---|
| `mango_host` / `mango_port` / `mango_user` | 망고 SSH |
| `link_port` | 앱 포트 (월패드·망고·애드온 모두 127.0.0.1) |
| `home_activity` | 이 화면이 맨 앞일 때만 정보 화면을 띄움 (`dumpsys activity activities` 의 mResumedActivity) |
| `weather_entity` | 날씨 엔티티 (`weather.get_forecasts` 로 일별 예보도 사용) |
| `ev_floor_entity` / `ev_direction_entity` | 엘베 현재 층 / 방향(`up`·`down`·그 외 정지) |
| `ev_call_script` | 호출 버튼이 실행할 스크립트 |
| `ev_watch_timer` | 정보 화면이 보이는 동안 애드온이 10초마다 다시 시작하는 타이머(30초 권장). 엘베 폴링 on/off 자동화가 이 타이머를 조건으로 씀. 연결이 끊기면 저절로 만료 |
| `ev_call_status_entity` | (선택) `idle`/`calling`/`failed` — 버튼 문구, 호출 중 화면 유지 |
| `ev_phase_entity` / `ev_home_floor_entity` | (선택) `arrived` 이고 집 층이면 "도착했어요" 표시 |
| `ev_tracking_timer` | (선택) 활성이면 화면 유지 |
| `meter_prefix` | (선택) Wallpad Meter 원격검침 센서 접두어. 증감률 = 월말 예상 ÷ 지난달 사용량 (두 배 이상이면 '지난달의 N배', 20배 이상이면 표시 안 함) |

## 앱 ↔ 애드온 프로토콜

한 줄에 JSON 하나. 애드온이 `hello{token}` 을 보내고 앱이 `hello{ver,visible}` 로 답하면 연결 성립
(토큰은 애드온이 만들어 `am startservice --es token` 으로 앱에 넣음).

- 애드온 → 앱: `snap{data}` 전체, `patch{data}` 바뀐 섹션(`weather`/`ev`/`meter`), `ping`(10초), `ack{id,ok,msg}`
- 앱 → 애드온: `visible{on}`, `cmd{id,do:"ev_call"}`, `pong`

화면 문구·계산은 전부 애드온(`screen/view.py`)이 만들고 앱은 그리기만 합니다.

## 개발

- 앱: `android/` — Gradle 없이 `build.sh`(aapt2·javac·d8·apksigner). minSdk 17 이라 API 17 jar 로 컴파일하며
  람다·try-with-resources 는 쓰지 않습니다. 버전은 `android/VERSION`(1줄: versionCode, 2줄: versionName) —
  **앱을 고치면 versionCode 를 올려야** 애드온이 업데이트를 설치합니다.
- 서명 키 `android/signing/` 는 공개 키입니다(업데이트 설치에 같은 키가 필요해서 저장소에 둠).
- 테스트: `python3 -m unittest discover -s wallpad_screen/tests` (저장소 루트에서)
