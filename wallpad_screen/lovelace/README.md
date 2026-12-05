# ev-floor-card (HA 대시보드용 엘리베이터 층수 카드)

월패드 대기화면 앱과 같은 층수 표현을 HA 대시보드에서 쓰기 위한 작은 Lovelace 카드입니다.

- 층수가 바뀌면 숫자가 굴러갑니다. 방향은 숫자 비교(`B1` = -1)로 정해서, 도착 순간 방향 센서가
  먼저 멈춤으로 바뀌어도 올라와 도착하면 아래에서 올라옵니다.
- 현황 보기·호출 추적 중이고 엘베가 움직이면 숫자 오른쪽 셰브론 3개가 이동 방향으로 흐릅니다.
- 숫자 색: 호출 실패 tomato · 도착 lightgreen · 거의 도착 orange · 호출 추적/이동 lightblue · 그 외 기본 글자색.
- 크기는 부모의 `font-size` 를 따릅니다(1em = 숫자 높이).

## 등록

Lovelace 리소스(모듈)로 등록합니다. 파일 없이 인라인(data URI) 리소스로 등록해도 됩니다.

## 사용 (button-card 안에 넣기)

```yaml
type: custom:button-card
entity: sensor.wallpad_elevator_elevator_floor
custom_fields:
  floor:
    card:
      type: custom:ev-floor-card
      weight: 300          # 숫자 굵기
styles:
  custom_fields:
    floor:
      - font-size: 42vmin  # 숫자 크기
```

엔티티는 `entity`, `direction_entity`, `tracking_timer`, `monitor_timer`, `phase_entity`,
`call_status_entity` 로 바꿀 수 있습니다(기본값은 ev-bridge·현관 대시보드 이름).
