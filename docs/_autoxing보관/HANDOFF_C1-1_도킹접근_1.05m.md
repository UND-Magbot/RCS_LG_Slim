# 인계 — 충전소 접근점(C<n>-1)을 "충전기에서 1.05 m · 충전기를 등진 방향"으로 (2026-11-30)

다른 세션이 읽고 바로 적용할 수 있게 정리한 문서. **코드 변경 없이 POI 값만 바꿔도 적용된다(아래 4).**

## 1. 결론

S600 충전 도킹 직전 접근점 `C<n>-1` 을
- **위치: 충전기에서 충전기 축 방향으로 1.05 m**
- **방향: 충전기를 등진 방향** = 충전소 POI(`C<n>`) 의 angle 과 같은 값(후진 도킹 방향)

으로 둔다. 로봇은 C<n>-1 에 도착하며 제자리에서 등지게 돌고, `charge` 명령에서 펌웨어가 **물러나거나 다시 돌지 않고 바로 후진**한다.

## 2. 근거 — .160(S600) · C1 충전기 실측

`tools/s600_dock_compare.py` 로 W1 ↔ C1 왕복하며 W1 출발~충전 시작까지 `/tracked_pose` 0.1 s 기록.

| C1-1 | 횟수 | 성공 | 전체(W1→충전) | **charge 구간** | charge 중 회전 | 후진 방향 틀어짐 | 재진입 |
|---|---|---|---|---|---|---|---|
| 0.91 m · 등짐 (종전 방식) | 3 | 3/3 | 44~105 s | 17~78 s | 53~121° | 3.4~10.9° | 1회 |
| 0.91 m · 바라봄 | 3 | 3/3 | 38~44 s | 25~31 s | 190~226° | 4.6~7.4° | 0 |
| 1.05 m · 바라봄 | 1 | 1/1 | 38.1 s | 22.9 s | 189° | 4.6° | 0 |
| **1.05 m · 등짐 (채택)** | **10** | **10/10** | **37~42 s (평균 38.8)** | **10.0~14.1 s (평균 11.8)** | **14~23° (평균 18)** | **2.9~6.9°** | **0** |

### 펌웨어 도킹 동작 (기록에서 확인한 순서)
1. `charge` 명령을 받으면 먼저 **충전기 축 위 약 1.04~1.06 m 지점**으로 간다(= 펌웨어 도킹 시작점).
   - C1-1 이 0.91 m 면 등짐이든 바라봄이든 **13~15 cm 를 더 움직여** 그 지점으로 간다.
2. 그 지점에서 충전기를 등지도록 방향을 맞춘다(바라보고 있었으면 제자리 180°).
3. **후진**으로 들어가 충전기에서 약 0.60 m(로봇 중심) 에서 접촉 — S600 충전 접점은 뒤쪽(`/device/info` `charge_contact_position: back`, 중심에서 0.503 m).

→ C1-1 을 1.05 m · 등짐으로 두면 1·2 단계가 거의 없어진다.

### 참고
- AutoXing 이 직접 만든 S600 충전기 오버레이(.114 맵 "Charging pile")도 도킹점을 충전기에서 **0.899 m** 에 둔다.
- 후진 중 로봇이 본 충전기(`/detected_features/chargers`) 흔들림은 위치 ≤ 1.4 cm · 방향 ≤ 1.4° 로 안정.
  남는 후진 방향 틀어짐(평균 약 4.5°, 대부분 −쪽)은 인식이 아니라 기구(하중 치우침·바퀴) 또는 펌웨어 제어 쪽.

## 3. 계산식

충전기 위치 `charger`, 충전소 POI angle `yaw`(rad, 충전기→도킹점 방향 = 도킹 시 로봇 방향):

```
u        = (cos yaw, sin yaw)
C<n>-1   = charger + 1.05 · u            angle = yaw
```

충전소 POI(`C<n>`, 도킹 완료 시 로봇 중심)만 있을 때는 서버가 쓰는 충전기 거리 `CHARGER_BEHIND_POI`(map.py, 현재 0.69) 로:

```
C<n>-1   = C<n> + (1.05 − 0.69) · u = C<n> + 0.36 · u     angle = C<n>.angle
```

### C1 (.160 맵 19 기준 — 충전기 (1.211, 7.616), 라이다 감지 (1.213, 7.612) 와 0.5 cm 일치, yaw 128°)
- **C1-1 = (0.565, 8.443), angle = 2.234 rad (128.0°)**  ← 시험에 쓴 값
- 참고: 종전 C1-1 (0.685, 8.49) 은 충전기에서 약 0.99 m · C1-2 (0.1075, 9.27) 는 약 1.96 m(출구·재시도점, 그대로 둠)

⚠️ DB 의 C1 POI (0.8696, 8.2522, 2.22 rad) 로 계산한 충전기는 (1.287, 7.703) 로 .160 맵 값과 약 11 cm 다르다.
**적용 전에 대상 로봇에서 `/detected_features/chargers` 로 실제 충전기 위치를 확인**하고 그 값 기준으로 계산할 것.

### C2 (.105)
- **충전기 등록 위치가 실제와 약 0.7 m 어긋나 있다**(감지 (0.376, 6.48) ori 2.21 vs 등록 (0.721, 7.126)).
  C2·C2-1 을 감지 위치 기준으로 다시 잡은 뒤 위 식을 적용. 상세: `docs/HANDOFF_충전기_S600_48v구분.md` 4-1.

## 4. 적용 방법

### 4-1. POI 값만 바꾸기 (코드 변경 없음, 권장)
충전 접근 흐름은 전부 **`<충전소이름>-1` POI 의 (world_x, world_y, angle) 로 접근 → `charge`(충전소 POI)** 순서다.

| 흐름 | 위치 | 접근 방식 |
|---|---|---|
| 배차 충전소 복귀 | `services/dispatch_service.py` 약 1290행 (`_find_entry_poi` → `_move_via_waypoints(..., approach["ori"])` → `safe_move("charge", ..., charge_retry_count=5)`) | 경유지 경로 |
| 하차 후 충전소 복귀 | `services/dispatch_service.py` 약 3860행 | 경유지 경로 |
| 작업 경로(route-job) 충전 | `services/jack_service.py` 약 1990행 (`create_move("standard", sx, sy, syaw)` → `charge`, retry 3) | standard |
| 스케줄러 충전 | `services/scheduler.py` 약 350행 | standard |
| 현장 검증 버튼 1 | `services/field_test.py` `_find_charger` → `_b1_worker` | 경유지 경로, 실패 시 C1-2 → C1-1 재시도 |

→ 맵 관리 화면에서 **C1-1 POI 를 위 3 의 좌표·방향으로 수정 후 로봇에 동기화**하면 모든 흐름에 적용된다.

### 4-2. 충전소를 등록할 때 C<n>-1 · C<n>-2 를 자동 생성 (구현 안)

현재: 충전소 POI 만 맵 화면 "충전소" 도구로 만들고, **C<n>-1 · C<n>-2 는 사람이 직접 찍는다.**
목표: 충전소를 만들 때 진입점·출구점을 **같은 축 위에 자동으로** 만든다.

#### 규칙 (이름·종류는 기존 코드 규약 그대로)
| POI | 이름 | 종류(type) | 위치 (충전기 기준, 축 방향 u) | angle |
|---|---|---|---|---|
| 충전소 | `C<n>` (`nextPoiName` 이 만듦) | `charging` | 충전기 + 0.69 m (도킹 완료 위치, 서버 `CHARGER_BEHIND_POI`) | 도킹 시 로봇 방향 |
| 진입점 | `C<n>-1` | **`waypoint`** | 충전기 + **1.05 m** | 충전소와 같음(충전기를 등짐) |
| 출구·재시도점 | `C<n>-2` | **`waypoint`** | 충전기 + 1.96 m (종전 C1-2 와 같은 거리) | 충전소와 같음 |

- 이름 규약을 지켜야 한다: `_find_entry_poi` 가 `"{충전소}-1"` 을 찾고, `waypoint_route.CHARGER_EXIT_RE = ^(C\d+)-2$` 가
  출구점을 찾는다. `field_test` 재시도도 `-2` → `-1` 순서로 쓴다.
- 종류는 반드시 `waypoint`. `jack`/`standby` 로 만들면 안전존 판정 제외 반경(2 m)이 늘어 통로 감시가 꺼진다
  (`_find_entry_poi` 독스트링).
- 충전소 POI 기준으로 쓰면: `C<n>-1 = C<n> + 0.36·u`, `C<n>-2 = C<n> + 1.27·u` (u = (cos angle, sin angle)).

#### 어디를 고치나 — 프론트 (`frontend/app/map/page.tsx`, 약 903행)
`tool === "chargingPile"` 분기가 충전소 POI 를 만드는 곳이다
(로봇이 도킹한 자세에서 `DOCKING_OFFSET = -0.1` → 로봇 위치에서 0.1 m 앞, angle = 로봇 방향).
여기서 `newPOI` 를 만든 뒤 같은 각도로 두 점을 더 만든다:

```ts
// 2026-11-30 실측 근거 — docs/HANDOFF_C1-1_도킹접근_1.05m.md
//   충전소 POI 는 충전기에서 약 0.69 m. 진입점은 충전기에서 1.05 m(= POI + 0.36 m),
//   출구점은 1.96 m(= POI + 1.27 m). 둘 다 waypoint, 방향은 충전소와 같다(충전기를 등짐).
const APPROACH_FROM_POI = 0.36;
const EXIT_FROM_POI = 1.27;
const mk = (d: number, suffix: string): POI => {
  const wx = worldX + d * Math.cos(angle);
  const wy = worldY + d * Math.sin(angle);
  const px = (wx - mapMeta.grid_origin_x) / mapMeta.grid_resolution;
  const py = mapImageSize.h - (wy - mapMeta.grid_origin_y) / mapMeta.grid_resolution;
  return { id: generateId("poi"), x: px - mapImageSize.w / 2, y: py - mapImageSize.h / 2,
           name: `${poiName}${suffix}`, type: "waypoint", angle };
};
// 이미 같은 이름이 있으면 만들지 않는다(사람이 찍어 둔 값을 덮지 않음).
// ※ 이 콜백의 의존성 배열이 pois.length 라 바깥 `pois` 는 낡을 수 있다 — prev 로 검사한다.
const extra = [mk(APPROACH_FROM_POI, "-1"), mk(EXIT_FROM_POI, "-2")];
setPois(prev => [...prev, newPOI,
                 ...extra.filter(e => !prev.some(p => p.name === e.name))]);
```
(기존 `setPois((prev) => [...prev, newPOI]);` 한 줄을 이것으로 바꾼다.)
- `angle`·`worldX`·`worldY`·`mapMeta`·`mapImageSize`·`generateId`·`poiName` 은 그 분기에 이미 있는 값.
- 저장은 기존 맵 저장(`crud/map.py save_map_elements`) 그대로 — 별도 API 필요 없음.
- 화면에서 바로 보이므로 현장에서 위치가 이상하면 사람이 옮길 수 있다.

#### 더 정확하게 (선택) — 충전기 위치를 로봇에게 물어서
도킹 자세 + 고정 오프셋 대신, 도킹한 상태에서 로봇이 계산한 충전기 위치를 쓰면 오차가 줄어든다.
- `GET http://<로봇>:8090/services/query_pose/charger_pose` → `{"pose": {"pos": [x, y], "ori": rad}}` (도킹 중일 때 유효)
- 또는 WS 토픽 `/detected_features/chargers` → `{"poses": [{"pos": [x, y], "ori": rad}]}` (라이다 감지, 도킹 전에도 보임)
- 이 경우 `u = (cos ori, sin ori)` 로 `C<n> = 충전기 + 0.69·u`, `-1 = +1.05·u`, `-2 = +1.96·u`.
  .160 실측: 감지 (1.213, 7.612) ori 2.24 vs 오버레이 등록 (1.211, 7.616) — 0.5 cm 일치.

#### 백엔드 대안 (POI 없이 계산)
POI 를 만들지 않고 쓰는 쪽에서 계산하려면 `<충전소>-1` 을 찾는 4곳
(`dispatch_service._find_entry_poi` 호출부, `scheduler` 약 270행 `approach_name`, `jack_service` 약 1972행,
`field_test._find_charger`)에서 POI 가 없을 때 `C<n> + 0.36·u` 로 대신하는 공용 함수
(예: `waypoint_route.charger_approach(charging_poi)`)를 두면 된다. 단 경유지 경로 계산(`CHARGER_EXIT_RE`)은
`C<n>-2` **POI 가 있어야** 동작하므로, 경로까지 쓰려면 프론트에서 만드는 쪽이 낫다.

#### 이미 있는 맵
기존 맵의 `C1-1`·`C2-1` 은 자동 생성 대상이 아니다(이름이 이미 있음). 4-1 대로 값을 고친다.

## 5. 확인 방법

```
python tools/s600_dock_compare.py --mode b105 --cycles 10
```
- `tools/s600_dock_compare.py` 의 `CHARGER`·`YAW`·`DOCK`·`IP` 를 대상 로봇/충전소에 맞게 바꿔 쓴다(현재 .160 · C1).
- 회차마다 `charge 중` 시간(목표 ≈ 12 s), 회전(≈ 20°), 후진 방향 틀어짐, 재진입 횟수, 충전기 인식 흔들림을 출력.
- 중지: `tools/straight_test_logs/STOP` 파일 생성.

## 6. 주의

- `charge` 이동에는 **`charge_retry_count` 가 필수**(없으면 HTTP 400 `charge_retry_count must be provided`).
- 현장 서버(192.168.30.31)는 `98059e4`(평소 허용치 갈아타기)가 배포돼 `cruise_tolerance 0.05` 로 운영 중이다.
  로봇에 직접 보낸 경유지 이동도 서버가 새 명령으로 **갈아탄다** — 시험 도구는 같은 목표의 새 이동을 따라가게 해 두었다(`wait()`).
- .160 로봇 시계는 실제보다 약 3시간 빠르다(이동 기록 시각 해석 시 주의).
- 사용자 지시: .160 은 이번 C1 도킹 시험에 한해 사용 허락. 그 외 명령은 확인 후.

## 7. 기록

- 시험 도구: `tools/s600_dock_compare.py` (`--mode dir` 등짐 vs 바라봄 0.91 m · `dist` 바라봄 1.05 vs 1.10 · `d105` · `b105`)
- 원본 기록: `tools/straight_test_logs/*_dockNN_*.csv`(로봇 포즈), `*_det.csv`(충전기 감지) — 커밋 안 됨
