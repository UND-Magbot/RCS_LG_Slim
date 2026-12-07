# 인계 — S600(48v) / 그 외(24v) 충전기 구분 (2026-11-30)

다른 세션이 이어서 수정할 수 있게 정리한 문서. **커밋 안 된 작업이 하나 있다(아래 3).**

## 1. 목표

로봇이 충전소로 들어갈 때 **자기 기종에 맞는 충전기만 찾게** 한다.
- S600(`crawler_heavy`) 충전기 = **48v**
- 그 외 모든 기종(S300 `crawler_s300_op5`, longjack, hawk 등) = **24v**

## 2. 근거 (실측)

### AutoXing 이 직접 만든 충전기 오버레이 (.114 로봇 맵 42 "2FFF", `GET http://192.168.30.114:8090/maps/42` 의 `overlays`)

| 항목 | S600용 "Charging pile" | 다른 로봇용 "Charging Station" |
|---|---|---|
| type | `"9"` | `"9"` |
| subtype | **`"48v"`** | `"24v"` |
| deviceIds | `["S652510606615IH"]` (.114, crawler_heavy) | `["2352512l06973Ot"]` (hawk_longtray) |
| 충전기 → 도킹점(type 36) 거리 | 0.899 m | 0.899 m |
| 충전기 yaw | `"317.60"` (충전기→도킹점 방향, 도·문자열) | `86` |
| 도킹점 yaw | 충전기 yaw − 180 | 충전기 yaw − 180 |
| 기타 | `chargingPileId: null` | — |

- 종전 서버(`routers/map.py` `_build_charging_overlay_features`)는 **모든 충전기를 `"24v"`, `deviceIds: None`** 으로 보냈다.
- AutoXing 공식 문서에는 `subtype`·24v/48v·충전기 선택 방식이 **없다**(overlays/moves/device 문서 확인).
  rb-admin 번들(`http://<로봇IP>:8090/rb-admin`, 계정은 사용자에게 받을 것)에도 24v/48v 값은 없다.
- 로봇이 라이다로 감지한 충전기: 문서에 없는 WS 토픽 **`/detected_features/chargers`**
  → `{"topic": "/detected_features/chargers", "poses": [{"pos": [x, y], "ori": rad}]}` (rb-admin 이 구독)
- 기종별 충전 접점: `GET /device/info` → `robot.charge_contact.pose_2d[1]` — S600 −0.5033, S300 −0.369.

### .105 충전 실패 (현장 서버가 보낸 충전 명령)
- 13:42 move#513 `charge` failed — `move_timeout`
- 13:53 move#544 `charge` failed — `charge_retry_count_exceeded`

## 3. 지금 작업 상태 — **커밋 안 됨**

파일: `BackEnd/app/routers/map.py` (작업 폴더에만 있음, `git diff BackEnd/app/routers/map.py` 로 확인)

- `CHARGER_SUBTYPE_BY_MODEL = {"crawler_heavy": "48v"}`, `CHARGER_SUBTYPE_DEFAULT = "24v"`
- `_charger_users(db, poi_ids)` — 충전소 POI id → 그 POI 를 `robots.charging_id` 로 지정한 로봇들(**비활성 포함**)
- `_charger_subtype(robots)` — 사용 로봇 중 crawler_heavy 가 있으면 "48v", 아니면 "24v"
- `_build_charging_overlay_features(charging_pois, db=None)`
  - `subtype` = 위 규칙, `deviceIds` = 사용 로봇 중 **활성** 로봇의 `serial_number` (없으면 None)
  - db 를 안 넘기면 종전과 같다("24v", None)
- 호출부 2곳에 `db` 전달: `api_sync_map_to_robot`(약 1489행), `api_sync_overlays_to_robot`(약 1892행)

로컬 DB(rcs_lg_db, 맵 42)로 생성만 확인한 결과 — **로봇에 보내지 않았다**:
```
C1: subtype=48v deviceIds=None                 (RC1 .160 crawler_heavy, 로컬 DB 에서 비활성)
C2: subtype=48v deviceIds=['S655604o08358aO']  (.105 crawler_heavy)
```

## 4. 남은 문제 / 결정할 것

1. **C2 위치가 실제 충전기와 약 0.7 m 어긋남** (가장 큰 문제일 수 있다)
   - `/detected_features/chargers` 로 본 충전기: (0.376, 6.48) ori 2.21
   - `charger_pose`: (0.21, 6.627) ori 2.14
   - 서버가 등록한 C2 충전기(POI C2 (0.2872, 7.6628) yaw 2.25 에서 `CHARGER_BEHIND_POI` 0.69 뒤): (0.721, 7.126)
   - 실패 후 .105 는 감지된 충전기의 도킹 위치 근처 (-0.115, 7.135) 에 서 있었다.
   - 사용자에게 (0.376, 6.48) 충전기가 C2 가 맞는지 확인 필요. 맞으면 C2 를 감지 위치 기준으로 재등록.
   - 제안: 충전소 등록 시 `/detected_features/chargers` 로 위치를 자동 보정하는 기능.
2. **지정 안 된 충전소는 24v** 로 나간다 → S600 충전기인데 `robots.charging_id` 지정이 빠지면 S600 이 못 찾을 수 있다.
   대안: POI 테이블의 `robot_sns`(JSON, 현재 미사용) 나 별도 필드로 충전기 종류를 직접 지정.
3. **충전기 → 도킹점 거리**: 서버 `CHARGER_BEHIND_POI = 0.69`(S600 도킹 완료 시 로봇 중심, 11-26 실측, 전역 상수),
   AutoXing 은 0.899. 의미가 다를 수 있다(AutoXing 쪽은 도킹 시작 위치로 추정). 48v 적용 후에도 도킹 실패하면 검토.
   기종별로 다르게 하려면 S300 0.55 / S600 0.69 (map.py 주석의 공식: |접점| + 0.099 + 약 0.09).
4. **S300 = 24v 는 사용자 확인 사항**(실측 비교는 hawk_longtray 만 했다).
5. `deviceIds` 가 실제로 다른 로봇의 사용을 막는지는 미검증.
6. 로봇에 있던 AutoXing 제작 충전기(예: .114 "Charging pile")는 DB 에 충전소 POI 가 있으면 sync 때 **교체된다**(종전 동작 그대로).

## 5. 확인 방법

1. 맵 관리 화면(또는 `api_sync_overlays_to_robot`)으로 .105 에 오버레이 재전송 — **로봇 맵이 바뀌므로 사용자 확인 후**
2. `GET http://192.168.30.105:8090/maps/19` 의 overlays 에서 C2 가 `subtype: "48v"`, `deviceIds: ["S655604o08358aO"]` 인지 확인
3. 충전 이동(`type: charge`) 후 `GET /chassis/moves/{id}` 의 state·fail_reason 확인 (오늘 2건 실패와 비교)

## 6. 환경 메모

- 시험 로봇: **.105** S600 `S655604o08358aO` (펌웨어 2.14.11, 맵 id 19 "2FFF"). **.160 에는 명령 보내지 말 것**(사용자 지시).
- .114 S600 `S652510606615IH` (펌웨어 2.12.23, 맵 id 42 "2FFF") — AutoXing 이 S600 충전기를 넣은 로봇.
- 현장 RCS 서버 **192.168.30.31:8002** 가 .105 를 운영 중(예전 코드). 로컬 서버(localhost:8002, `BackEnd/run_local.ps1`)와
  동시에 같은 로봇을 다루면 안전존·명령이 충돌한다.
- 로컬 DB: MariaDB `root/1234`, `rcs_lg_db` (오늘 현장 DB 에서 복사, 메인 맵 area 42 로 지정).

## 7. 오늘 커밋된 것 (참고)

- `b1d5dc1` (다른 세션) S600 속도 0 거부 → 장애물 정지 = 이동 일시정지 + 경로 이어 가기
- `98059e4` S600 직선 조향 — 평소 허용치 0.05 ↔ 장애물 근처 0 갈아타기 (`docs/S600_조향_평소허용치.md`), origin/main 에 push 완료
