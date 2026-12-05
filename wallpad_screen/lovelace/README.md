# ev-floor-card (HA 대시보드용 엘리베이터 층수 카드)

월패드 대기화면 앱과 같은 층수 표현을 HA 대시보드에서 쓰기 위한 작은 Lovelace 카드입니다.

- 층수가 바뀌면 숫자가 굴러갑니다. 방향은 숫자 비교(`B1` = -1)로 정해서, 도착 순간 방향 센서가
  먼저 멈춤으로 바뀌어도 올라와 도착하면 아래에서 올라옵니다.
- 현황 보기·호출 추적 중이고 엘베가 움직이면 숫자 오른쪽 셰브론 3개가 이동 방향으로 흐릅니다.
- 숫자 색: 호출 실패 tomato · 도착 lightgreen · 거의 도착 orange · 호출 추적/이동 lightblue · 그 외 기본 글자색.
- 상태 문구(호출 접수 중… / 거의 도착! / 도착했어요 / 올라가는 중 …)도 기존 층수 화면 템플릿과 같은 규칙으로 그립니다.

## 등록

Lovelace 리소스(모듈)로 등록합니다. 파일 없이 인라인(data URI) 리소스로 등록해도 됩니다.

## 사용

층수 화면 가운데 카드 전체(위 라벨 · 층수 · 아래 상태 문구)를 그립니다. vertical-stack 등에 일반 카드로 넣습니다.
**button-card 의 custom_fields 안에 넣지 마세요** — 그 안의 카드는 리소스가 늦게 오면 '구성 오류'로 남고 다시 그려지지 않습니다.

```yaml
type: vertical-stack
cards:
  - type: custom:button-card      # 돌아가기 버튼 등
  - type: custom:ev-floor-card
    weight: 300                   # 숫자 굵기
    label: 엘리베이터 현재 위치
    min_height: calc(100vh - 300px)
  - type: custom:button-card      # 호출 버튼 등
```

엔티티는 `entity`, `direction_entity`, `tracking_timer`, `monitor_timer`, `phase_entity`,
`call_status_entity` 로 바꿀 수 있습니다(기본값은 ev-bridge·현관 대시보드 이름).

## 현재 사용처

현관 대시보드(`entrance-dashboard`) 층수 화면(`floor` 뷰) 가운데 카드 (2026-12-05 적용).
적용 전 원래 button-card 설정은 [`backup/floor-center-card-before-ev-floor-card.json`](backup/floor-center-card-before-ev-floor-card.json) —
되돌리려면 `views[1].cards[0].cards[1]` 을 그 `card` 로 바꾸면 됩니다.
