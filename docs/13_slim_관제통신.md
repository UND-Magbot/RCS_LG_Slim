# slim AMR ↔ 관제(RCS) 통신 규격 — 초안 v0.3 (2026-12-07)

> 관제(이 저장소)와 slim 로봇(`UND-Magbot/slim_AMR`)이 **같이 지키는 단일 문서**다.
> 양쪽 모두 이 문서를 기준으로 고치고, 바꿀 때는 이 문서부터 고친다.
> 로봇의 현재 API 와 배경: 로봇 저장소 `docs/관제연동_로봇API.md`

---

## 0. 확정 사항 (2026-12-07 사용자 결정)

| # | 항목 | 결정 | 뜻 |
|---|---|---|---|
| 1 | **POI 원본** | **관제 DB** | 관제 맵 편집기가 원본이다. 로봇은 관제가 내려준 목록으로만 움직인다. 로봇 웹에서는 POI 를 고치지 않는다 |
| 2 | **렉 작업 단위** | **AutoXing 과 같이 단계별 지시** | 관제가 `렉 진입 → 리프트 올림 → 이동 → 리프트 내림 → 렉 이탈` 을 하나씩 보내고, 단계마다 완료를 확인한다 |
| 3 | **안전거리(Yellow/Red)** | **로봇이 판정** | 관제는 속도를 밀어 넣지 않는다. 로봇이 알려 주는 `zone`·`blocked_s` 를 표시하고 알림만 한다 |
| 4 | **경유지(W) 주행** | **이름 목록만 보냄** | 어떤 W 를 지날지는 관제(`waypoint_route`)가 정하고, 로봇은 받은 순서대로 노드바이노드로 따라간다 |
| 5 | **연결 방향** | **기존과 같이 관제 → 로봇 HTTP(8090) + 폴링** | 현장 망(LTE M2M)이 지금 구성으로 잘 돌고 있어 바꾸지 않는다. WS(로봇이 먼저 접속) 안은 보류 |
| 6 | **충전소·렉 좌표 입력** | **로봇으로 찍기(`poi_capture`)만** | 충전소(V 홈)·렉(다리)은 로봇 실측값만 쓴다. 손으로 옮겨 적는 임시 방법은 두지 않는다. 일반 지점·경유지는 편집기 입력 가능 |
| 7 | **지도 원본** | **관제** (12-07 오후 개정) | 맵핑 시작·저장은 관제 [맵핑 시작]에서 한다(로봇은 사람이 조이스틱·밀기로 움직인다). 저장하면 관제가 지도 묶음을 받아 보관하고, **[맵 동기화] 버튼 하나**로 지도·POI 를 로봇에 내려보낸다. 자동 배포는 하지 않는다(지도를 바꾸면 위치추정이 다시 시작되므로 사람이 확인). §4-3·§4-4 |

> 5번 보류안: 로봇이 관제로 먼저 WebSocket 접속. 서버 → 로봇 방향이 막히거나 로봇 WAN IP 가 다시 유동이 되면
> 그때 꺼낸다(근거: [07 §0-Z](07_LGIT현장설치_LTE.md)). 관제는 로봇 통신을 **드라이버 한 곳**에 모아 두어
> 나중에 바꿔도 배차 로직은 안 바뀌게 한다.

---

## 1. 공통

- 주소 `http://<로봇 IP>:8090`. 로봇 식별은 기존처럼 DB `robots.ip_address`.
- 새로 만드는 관제용 API 는 모두 **`/rcs/` 아래**에 둔다. 기존 API·웹 화면은 그대로 둔다(로봇 웹 관리용).
- 요청·응답 모두 JSON(UTF-8). **오류여도 본문은 JSON** — `{"ok":false,"code":"...","message":"..."}`.
- 인증: 당분간 없음. 넣게 되면 헤더 `X-RCS-Key` 하나로 통일한다(AutoXing 때처럼 세 방식이 섞이지 않게).
- 좌표: 지도(map) 기준 m, yaw 는 rad(반시계 +).
- 시간: 응답마다 `t`(로봇 시각, epoch 초). 판단에는 쓰지 않는다.

### LTE 지연·유실을 위한 규칙

| 규칙 | 왜 |
|---|---|
| **명령마다 관제가 `id` 를 붙인다.** 같은 `id` 가 다시 오면 로봇은 **다시 실행하지 않고** 그 명령의 현재 상태를 돌려준다 | LTE 에서 POST 는 들어갔는데 응답만 잃을 수 있다. 관제가 재전송해도 렉을 두 번 들지 않게 |
| 완료 판정은 **`id` 로 묻는다**(`GET /rcs/cmd/{id}`) | 로봇 `/nav/status` 는 지난 이동의 `done` 이 남아 있어, 보낸 직후 읽으면 **이전 완료를 이번 완료로 착각**한다 |
| 로봇은 끝난 명령 결과를 최근 50개 보관 | 관제가 늦게 물어도 결과를 받게 |
| 상태는 **한 번의 GET** 으로 전부(`/rcs/state`) | LTE 왕복 수를 줄인다(AutoXing 때는 여러 경로 + WS 토픽) |

### 1-1. 등록 — `GET /device/info` (로봇에 이미 있는 API, 조회만)

관제 [로봇 등록]은 IP 만 받는다. 관제는 먼저 `GET /device/info` 를 보고 `device.model` 에 `und_amr`·`slim` 이 들어 있으면 slim 으로 등록한다(아니면 AutoXing 경로).
- 2026-12-07 측정: `{"api_version":"0.1.0","device":{"model":"und_amr_v1","name":"und-amr1",...}}` — **SN 이 없다**
- 관제 DB 의 SN 은 등록 창에서 사람이 적는다. 비우면 `slim-<device.name>`. 같은 이름의 로봇 두 대면 SN 을 달리 적어야 한다
- 로봇 쪽 요청: 이 경로와 `device.model`·`device.name` 필드를 바꾸지 말 것. 로봇마다 `name` 을 다르게 해 주면 좋다
- 등록 뒤 구역은 맵 편집기 [맵핑 시작]에서 그 로봇으로 지도를 저장·가져올 때 또는 [맵 동기화]가 정한다(그 맵의 구역). 충전소·대기장소는 로봇 관리 [정보]에서

### 1-2. 렉 규격 — `GET /carts/specs` (로봇에 이미 있는 API, 조회만, 2026-12-07)

맵 편집기 랙 위치의 [렉 이름] 선택지는 로봇 carts.yaml 에서 읽는다(`slim_driver.cart_specs`). POI 의 `cart` 는 이 이름이어야 로봇이 받는다(아니면 `unknown_cart`).
- 2026-12-07 측정: `{"carts":[{"name":"lg_custom","width":0.65,"depth":0.574,...},{"name":"und_1",...},{"name":"ls_origin",...}]}` — width·depth = 다리 중심 간격
- AutoXing 렉 이름(S600·S300·LG·LG2)은 선택지에서 뺐다. DB 에 남아 있으면 [맵 동기화]가 `bad_poi` 로 거절한다
- 로봇 쪽 요청: 이 경로와 `carts[].name·width·depth` 를 바꾸지 말 것. 렉 이름은 10자 이내(관제 DB 칸 길이)

---

## 2. 상태 — `GET /rcs/state`

관제 폴링 주기: **명령 진행 중 0.5초, 평소 2초.**
온라인 판정: 응답 타임아웃 3초, **연속 3회 실패 시 offline**(LTE 한두 번 유실로 끊김 처리하지 않게).

```json
{
  "ok": true, "t": 1796605447.76,
  "robot_name": "und-amr1", "api_version": "rcs-1",
  "map": "map_1204_1433", "poi_version": "2026-12-07T10:31:00#17",

  "mode": "moving", "title": "3번 지점으로 이동 중",
  "pose": {"x": 1.35, "y": 1.33, "yaw": 1.54}, "v": 0.5, "w": 0.0,
  "loc_score": 0.95,
  "battery": {"soc": 96, "charging": false, "voltage": 28.79},
  "lift": "bottom", "carrying": false, "cart": null,
  "estop": false, "control_mode": "auto", "motors_ok": true,
  "zone": "clear", "zone_m": null, "blocked": false, "blocked_s": null,

  "config": {"speed": 0.45,
             "zone": {"enabled": true, "yellow_m": 3.0, "red_m": 1.0, "slow_v": 0.25,
                      "side_m": 0.05, "hyst_m": 0.3, "clear_s": 1.0}},

  "cmd": {"id": "c-0193", "type": "goto", "state": "running", "phase": "moving",
          "code": null, "message": "", "remain_m": 7.2},

  "alarms": [{"code": "lift_alarm", "level": "error", "message": "근접센서 2번 불일치", "since": 1796605400.1}],

  "sound": {"files": ["01_moving"], "playing": false,
            "voice": {"enabled": true, "sound": "01_moving", "interval_s": 5.0, "stop_delay_s": 3.0, "volume": 80}}
}
```

| 필드 | 값 |
|---|---|
| `mode` / `cmd.phase` | 로봇 `/display/status` 의 `mode` 와 같다: `idle` `moving` `to_rack` `rack_enter` `rack_exit` `rack_out` `lift_up` `lift_down` `to_charger` `docking` `charger_out` `charging` `waiting` `estop` `error` |
| `lift` | `top` `bottom` `up` `down` `stopped` |
| `zone` | `clear` · `yellow`(서행) · `red`(정지) — **결정 3, 로봇 판정 결과.** 경유 주행(`goto` 와 각 명령의 `via` 구간) 동안 로봇이 **nav2 경로 위** 장애물을 앞끝 기준으로 재서: `red_m`(기본 1.0m) 안 = 정지, `yellow_m`(3.0m) 안 = 서행(`slow_v` 0.25 m/s). 멀어질 때는 0.3m 더·1초 이어져야 내려감. 그 밖 주행에서도 충돌 감시로 서 있으면(`blocked`) `red` |
| `zone_m` | 경유 주행 중 경로 위 앞 장애물까지 거리[m](앞끝 기준). 판정이 돌지 않거나 장애물이 없으면 `null` |
| `blocked_s` | 장애물로 멈춘 지 몇 초째. 관제는 20초 넘으면 콘솔·태블릿에 알림 |
| `config` | 지금 로봇에 걸려 있는 설정 — `speed`(주행 속도 m/s), `zone`(안전거리, §3 `config.zone` 과 같은 키). 관제 콘솔 [설정] 탭이 이 값을 보여 주고 바꾸면 `config` 명령을 보낸다. 없으면 관제는 그 항목을 숨긴다 |
| `cmd` | 진행 중이거나 마지막으로 끝난 **작업 명령**(`goto` `rack_enter` `lift` `rack_exit` `charge` `poi_capture`). 제어 명령(`cancel` `stop` `estop` `set_pose` `config`)은 여기를 바꾸지 않는다 — 취소 뒤에도 취소된 작업의 결과가 보이게. 없으면 `null`. `state`: `running` `done` `failed` |
| `alarms` | 지금 걸려 있는 알람만. 풀리면 목록에서 빠진다. 코드: `motor_fault` `lift_alarm` `loc_lost` `estop` `battery_low` |
| `sound` | 주행 음성 안내(§4-5). `files` = 로봇에 올라와 있는 음원 이름, `voice` = 지금 적용된 안내 설정(받은 적 없으면 `null`), `playing` = 지금 소리 나는 중. **없으면 관제는 이 로봇에 음성 안내를 보내지 않는다** |
| `map` | 관제 DB 의 활성 지도와 다르면 **관제는 명령을 보내지 않고** "지도 불일치"를 띄운다(2026-09-22 맵 번호 사고 재발 방지) |

---

## 3. 명령 — `POST /rcs/cmd`

```json
{"id": "c-0193", "type": "goto", "data": {"to": "J1", "via": ["W3", "W4", "W5"]}}
```

응답:
- 받음 `200 {"ok":true,"id":"c-0193","state":"running"}`
- 거절 `409 {"ok":false,"id":"c-0193","code":"busy","message":"..."}` (코드는 5장)
- 같은 `id` 재전송 → 실행하지 않고 그 명령의 현재 상태를 `200` 으로

결과 조회: `GET /rcs/cmd/{id}` → `{"ok":true,"id":..,"type":..,"state":"running|done|failed","phase":..,"code":..,"message":..,"result":{...}}`
모르는 `id` 면 `404 {"ok":false,"code":"unknown_cmd"}`.

**동시에 하나만.** 이동·렉·리프트·도킹 명령은 진행 중인 명령이 있으면 `busy` 로 거절한다. `cancel`·`stop`·`estop` 은 언제든 받는다.
**이동과 리프트가 같이 돌지 않는 것은 로봇이 보장한다.** 관제 `jack_service` `_motion_lock` 의 역할을 로봇이 넘겨받는다(2026-09-29 사고 재발 방지).

| type | data | 로봇이 하는 일 | 연결되는 로봇 기존 기능 |
|---|---|---|---|
| `goto` | `{"to":"J1","via":["W3","W4"]}` | `via` 를 순서대로 **서지 않고 지나** `to` 로 직선 도착(경유지 0.6m 안에 들면 다음 목표로 넘김, 경유지에서 방향 맞추기 없음). `via` 가 비면 바로 감. 렉을 들고 있으면 렉 자세로 주행. **주행 중 장애물은 돌아가지 않고 서서 기다렸다가 같은 경로로 이어 간다**(시간 제한 없음, 12-07 사용자 결정) | `/pois/goto` (**via 신규**) |
| `rack_enter` | `{"poi":"R1","via":[...]}` | 경유지를 지나(**마지막 경유지에서는 선다** — 방향 맞추기 없이) 렉 앞 대기 자리 → 렉 확인 → 돌아서 후진 진입 | `/job/start` (**via 신규**) |
| `lift` | `{"action":"up"\|"down"}` | 리프트. 끝 판정은 `top`/`bottom` + 근접센서 | `/lift/up`, `/lift/down` |
| `rack_exit` | `{}` | 렉을 내린 뒤 곧게 빠져나옴 | `/job/exit` |
| `charge` | `{"to":"충전소1","via":[...]}` | 경유지를 지나(마지막 경유지에서 선다) 대기 자리 → 후진 도킹 → 충전 확인 | `/charger/dock` (**via 신규**) |
| `cancel` | `{"target_id":"c-0193"}` | 진행 중 명령 취소. 대상은 `failed{code:"canceled"}` | `/nav/cancel` 등 |
| `stop` | `{}` | 모두 정지 | `/services/stop` |
| `estop` | `{"enable":true\|false}` | 소프트웨어 비상정지 | `/services/estop` |
| `set_pose` | `{"x":..,"y":..,"yaw":..}` 또는 `{"auto":true,"radius":2.0}` | 위치 다시 잡기 | `/localization/manual`, `/auto` |
| `config` | `{"speed":0.6}`, `{"voice":{...}}`, `{"zone":{...}}` | 주행 속도 등. `voice` = 주행 음성 안내 설정(§4-5). `zone` = 안전거리 `{"enabled","yellow_m","red_m","slow_v","side_m","hyst_m","clear_s"}` 중 바꿀 것만(범위 밖·`red_m ≥ yellow_m` 이면 `bad_request`, 로봇이 저장) — **진행 중 명령이 있어도 받는다** | `/nav/speed` |
| `play_sound` | `{"name":"01_moving","volume":80}` 또는 `{"stop":true}` | 음원 한 번 재생(콘솔 [미리듣기]) / 지금 소리 끄기. 제어 명령 — `busy` 없음, `cmd` 안 바꿈. 없는 이름이면 `409 unknown_sound` | `/sound/play`·`/sound/stop` (**음원 받기 신규**) |
| `poi_capture` | `{"kind":"charger"\|"cart"\|"point","cart":"대차1"}` | 지금 자리에서 POI 를 실측. `result = {"x","y","yaw","note"}` | 로봇 웹의 POI 등록 측정 (**신규 노출**) |
| `mapping` | `{"action":"start"\|"pause"\|"resume"\|"save"\|"stop","name":"map_1207_1530"}` | 맵핑 조작(§4-4). **로봇은 스스로 움직이지 않는다.** `save` 는 `name` 필수 — 이미 있는 이름이면 `409 map_exists`. 끝나면 `done`(save 는 파일을 다 쓴 뒤) | `/mapping/start·pause·resume·save·stop` |
| `use_map` | `{"name":"map_1207_1530"}` | 받아 둔 지도로 바꾼다 — 위치추정을 그 지도로 다시 시작. **정지·리프트 bottom·렉 없음·맵핑 중 아님**일 때만(아니면 `bad_state`), 없는 지도면 `unknown_map`. `done` = 위치추정이 다시 돈다. 위치는 로봇이 마지막 자리(`.last_pose`)로 잡고, 어긋나면 사람이 `set_pose` | `/maps/{name}/load` |

- 하드웨어 ESTOP 이 풀리면 로봇은 **이동·도킹은 스스로 이어 가고**, 렉 작업·리프트 중이었으면 이어 가지 않는다(로봇 현재 동작). 이어 갈 때 `cmd.id` 는 그대로다.

---

## 4. POI — 결정 1

### 4-1. `PUT /rcs/pois` — 관제가 전체 목록을 내려보냄

```json
{"map": "map_1204_1433", "version": "2026-12-07T10:31:00#17",
 "pois": [
   {"name":"충전소1","kind":"charger","x":-0.1316,"y":0.0318,"yaw":-0.0002,"standoff":0.8},
   {"name":"R1","kind":"cart","x":-2.556,"y":-3.309,"yaw":-0.217,"cart":"대차1"},
   {"name":"J1","kind":"point","x":4.174,"y":-1.928,"yaw":-0.351,"narrow":false},
   {"name":"W1","kind":"waypoint","x":2.0,"y":-1.0}
 ]}
```

- **통째로 교체**(부분 수정 없음). 응답 `200 {"ok":true,"version":"..."}`.
- 거절: 명령 진행 중 `409 busy`, 지도 이름이 다르면 `409 map_mismatch`, 모르는 렉 규격 이름 `400 unknown_cart`.
- `kind`: `point` 지점 · `cart` 렉 자리 · `charger` 충전소 · `waypoint` 경유지(W).
- `cart` 는 **렉 규격 이름**만 보낸다. 규격 수치(다리 위치·폭·깊이)는 로봇 `carts.yaml` 이 가진다(로봇 실측값).
- yaw 규약은 로봇 것을 따른다: `point`·`charger` = 로봇 머리 방향, `cart` = 렉 중심 → 로봇이 설 쪽.
- 관제가 보내는 때: POI 저장 직후, 그리고 `/rcs/state` 의 `poi_version` 이 DB 와 다를 때(로봇 재부팅 등).
- 관제 구현(2026-12-07, `services/slim_poi_sync.py`):
  - `version` = `m<관제 맵 id>-v<번호>`. [저장]마다 번호 +1. 로봇이 이 문자열을 돌려주므로 관제는 어느 맵인지 안다
  - `map` = 표 `slim_map_links` 의 로봇 지도 이름. [맵핑 시작]로 저장·가져올 때만 정해진다. 로봇 지도가 다르면 [맵 동기화]가 지도 묶음을 먼저 보내 맞춘다.
    **관제에 묶음(원본)이 없는 맵(AutoXing 맵·옛 맵)은 `not_slim_map` 으로 거절**한다 — 로봇의 지금 지도에 '처음 연결'·'다시 연결'하던 방식은 없앴다(2026-12-07: AutoXing 맵 #42 의 POI 9개가 로봇 지도 map_1204_1433 에 잘못 연결돼 들어간 사고. 로봇 POI 는 백업에서 되돌림). 화면도 slim 로봇 + slim 지도가 아닌 맵이면 [맵 동기화] 실행을 막는다
  - `kind` = 맵 편집기 유형: 충전소→`charger`, 랙 위치→`cart`, 작업 위치→`point`, 경유지(`W*`, `C<n>-2`)→`waypoint`. 가상벽은 보내지 않는다
  - `cart` = DB `map_pois.rack_size`(최대 10자). AutoXing 크기 이름(`S600`·`S300`·`LG`·`LG2`)이거나 비어 있으면 **보내지 않고** 이유를 돌려준다
  - `charger` 의 `standoff` 는 보내지 않는다 — 로봇 기본값을 쓴다

### 4-2. 좌표를 로봇이 재야 하는 POI

충전소(V 홈 측정)·렉(다리 측정)은 로봇이 재야 정확하다. 맵 편집기의 [로봇으로 찍기] 버튼:
`POST /rcs/cmd {"type":"poi_capture",...}` → 완료 결과를 **관제가 DB 에 저장** → `PUT /rcs/pois` 로 다시 내려보냄. 로봇은 직접 저장하지 않는다.

### 4-3. 지도 — 원본은 관제 (결정 7, 12-07 오후 개정)

로봇의 위치추정(slam_toolbox localization)은 **지도 그림이 아니라 포즈그래프(`.posegraph`·`.data`)** 로 한다 [측정 — 로봇 `_slam_spawn`].
포즈그래프는 로봇이 레이저로 맵핑할 때만 생긴다. 그래서 **처음 지도는 로봇이 그리고**, 그 뒤 원본은 관제가 가진다.

```
① 관제 [맵핑 시작] — 맵핑 시작(cmd mapping start), 사람이 로봇을 몰거나 밀며 돈다, [저장](cmd mapping save, name)
② 관제가 지도 묶음을 받아 보관            GET  /rcs/maps/{name}
③ 맵 편집기에서 POI 를 찍는다(충전소·렉은 [로봇으로 찍기])
④ [맵 동기화] (로봇마다)
     지도 묶음 — 로봇에 같은 것(sha256)이 있으면 건너뜀   PUT  /rcs/maps/{name}
     그 지도로 바꾸기 — 이미 그 지도면 건너뜀             cmd use_map
     POI 전체                                               PUT  /rcs/pois
     로봇 구역 = 이 맵의 구역(관제 DB)
```

**지도 묶음** = 같은 이름의 파일들(로봇 지도 폴더 `~/ros2_ws/maps/`, 2026-12-07 측정):

| 파일 | | 크기(map_1204_1433) |
|---|---|---|
| `<name>.pgm` · `<name>.yaml` | 필수 — 격자지도(yaml 의 `image:` 는 파일 이름만) | 336 KB · 129 B |
| `<name>.posegraph` · `<name>.data` | 필수 — 위치추정 | 20 MB · 2.1 MB |
| `<name>.slam.yaml` · `<name>.info.json` · `<name>.edits.json` | 있으면 같이 — SLAM 설정 사본, 기록, 지도 지우기 편집 | 수 KB |
| `<name>.bag/` · `<name>.pois.json` | **보내지 않음** — 센서 녹화(크다), POI(원본은 관제 §4-1) | |

```
GET  /rcs/maps              → {"ok":true,"maps":[{"name":"map_1204_1433","sha256":"…","bytes":22841213,"t":1796600000.0}],
                               "active":"map_1204_1433"}
GET  /rcs/maps/{name}       → 200 application/zip (위 표의 파일, zip 안 이름 = 파일 이름 그대로), 헤더 X-Map-Sha256
                              없으면 404 unknown_map
PUT  /rcs/maps/{name}       본문 = zip, 헤더 X-Map-Sha256 → 200 {"ok":true,"name":..,"sha256":..,"bytes":..}
                              로봇은 파일만 저장하고 지금 지도는 바꾸지 않는다(바꾸기는 cmd use_map).
                              같은 이름·같은 sha256 이 이미 있으면 아무것도 안 하고 200.
                              거절: sha256 불일치·필수 파일 없음·이름 이상 400 bad_map, 같은 이름인데 내용이 다르면 409 map_exists
```

- **sha256** = 묶음 *내용*의 지문(zip 바이트가 아니다 — zip 은 만들 때마다 시각이 달라진다). 파일 이름을 가나다(바이트)순으로
  `파일이름 + "\n" + 길이 + "\n" + 내용` 을 이어 붙여 sha256. 관제·로봇이 같은 방식으로 계산한다(`slim_driver.bundle_sha256`).
- **지도 이름은 다시 쓰지 않는다.** 내용이 바뀌면(다시 맵핑) 새 이름. 같은 이름 = 같은 지도 = 같은 좌표계 — POI 를 그대로 쓸 수 있다는 뜻이다.
- 용량: 약 20 MB(대부분 posegraph). LTE 로 수십 초~수 분 [추정] — 관제는 묶음 받기·보내기에 300초까지 기다린다.
- `/rcs/state.map` 은 지금 쓰는 지도 이름. 관제 DB 의 맵과 다르면 관제는 작업 명령을 보내지 않고 "지도 불일치 — [맵 동기화]"를 띄운다.
- 그림·원점(화면용)은 지금처럼 `/mapping/status`(이름·원점·해상도·`seq`) + `/map.png` 로 받는다. 원점 회전(`origin.yaw`≠0) 지도는 거절(화면 좌표 변환이 회전을 모름).
- 관제 구현: `services/slim_map.py`(맵핑 조작·가져오기·[맵 동기화]), 묶음 보관 `BackEnd/data/slim_maps/`(웹으로 내보내지 않는 곳, git 밖 — 서버 PC 이관 때 같이 옮김), 표 `slim_map_bundles`.

### 4-4. 맵핑 — 관제에서 조작하고 실시간으로 본다 (결정 7)

```
관제 [맵핑 시작] 창
  [맵핑 시작] [일시정지] [이어서] [저장(이름)] [맵핑 끝]   → POST /rcs/cmd  mapping {action, name}
  폴링 2초  GET /mapping/status  → slam_mode, paused, map.seq, 크기·해상도·원점
            GET /map.png         → seq 가 바뀌었을 때만 (현재 지도 12.8 KB [측정])
            GET /rcs/state       → pose 를 지도 위에 겹쳐 그림
  [저장] 이 끝나면 관제가 바로 GET /rcs/maps/{name} 으로 묶음을 받고 이 구역의 맵으로 만든다(§4-3 ②)
```

- 맵핑 중 로봇 이동은 **사람**이 한다(로봇 웹 조이스틱 또는 손으로 밀기). 관제는 조종하지 않는다.
- 맵핑 중에는 작업 명령(`goto`·`rack_enter`·`charge`·`use_map`)을 `bad_state` 로 거절한다(로봇).
- [추정] 맵핑 중 `/map.png` 가 진행 지도를 실시간으로 돌려주는지는 **실제 맵핑에서 확인 필요**(`seq` 가 있어 가능성 높음).

### 4-5. 주행 음성 안내 — AutoXing 때와 같은 동작 (2026-12-07 사용자 결정)

AutoXing 때 관제가 하던 것: 로봇이 **실제로 움직이는 동안** 콘솔에서 고른 음원(LG 멘트 `static/audio/lg/`)을 `interval_s` 마다 다시 틀고,
`stop_delay_s` 넘게 서 있으면 끈다. 음원·음량·주기·켜기는 콘솔 [직접 제어 → 설정 → 주행 음성 안내] 하나로 정한다(로봇 전체 공통).

slim 은 **재생 시점을 로봇이 정한다**(LTE 지연으로 소리가 밀리지 않게). 관제는 음원을 올리고 설정만 보낸다.

```
PUT  /rcs/sounds/{name}      본문 = 음원 파일 그대로(mp3, Content-Type audio/mpeg). name = [A-Za-z0-9_-]{1,40}
     → 200 {"ok":true,"name":"01_moving","bytes":24576}   거절 400 bad_sound(재생 못 하는 형식·2 MB 초과)
POST /rcs/cmd  config {"voice": {"enabled":true,"sound":"01_moving","interval_s":5.0,"stop_delay_s":3.0,"volume":80}}
     → 받은 대로 적용. sound 가 files 에 없으면 409 unknown_sound
POST /rcs/cmd  play_sound {"name":"01_moving","volume":80} | {"stop":true}     — 미리듣기·끄기
```

로봇이 할 일:
- **움직임 판정은 실제 바퀴 속도**: `|v| > 0.02 m/s` 또는 `|w| > 0.05 rad/s`(제자리 회전 포함). 명령 상태(`moving` 등)로 보지 않는다
  — AutoXing 때 경로만 잡히고 서 있는 로봇이 계속 안내를 외친 일이 있었다(2026-09-03)
- 움직이기 시작하면 바로 한 번, 계속 움직이면 `interval_s` 마다 다시. 멈춘 지 `stop_delay_s` 지나면 재생 중인 소리도 끈다
- `enabled:false` 를 받으면 즉시 끈다. 소리 버튼 음소거가 켜져 있으면 안 난다(로봇 현재 동작 그대로)
- 받은 음원·설정은 재부팅 뒤에도 남기면 좋다. 못 남겨도 관제가 `/rcs/state` 의 `sound` 를 보고 다시 보낸다

관제 구현(`services/slim_voice.py`): 상태 폴링 때 `sound.files` 에 고른 음원이 없으면 올리고, `sound.voice` 가 콘솔 설정과 다르면 `config` 를 보낸다.
음원 이름 = 파일 이름(확장자 뺌, 영문·숫자·`_`·`-` 아니면 해시). 로봇 내장 음성(`builtin:`)과 서버 주소 설정은 AutoXing 전용이라 slim 에서는 LG 01번("이동중입니다")을 쓴다.

---

## 5. 실패·거절 코드

| code | 뜻 | 관제 동작(제안) |
|---|---|---|
| `busy` | 다른 명령 진행 중 | 대기열 유지 |
| `unknown_poi` | 목록에 없는 이름 | `PUT /rcs/pois` 다시 보내고 실패 처리 |
| `bad_poi_kind` | POI 종류가 명령과 안 맞음(예: `rack_enter` 에 `point`) | 실패(관제 버그) |
| `unknown_cart` | 렉 규격 이름을 로봇이 모름 | POI 저장 거절, 사람 확인 |
| `bad_state` | 순서 위반 — 렉 진입 없이 리프트 올림, 리프트 올린 채 렉 이탈·충전 등 | 실패(관제 버그 또는 상태 어긋남) — 사람 확인 |
| `map_mismatch` | 지도 불일치 | 명령 중단, 사람 확인 |
| `loc_unsure` | 위치 점수 < 0.30 이라 출발 거부 | 알림, 사람이 `set_pose` |
| `no_path` | 경로 없음 | 실패 |
| `blocked_timeout` | 막힌 채 시간 초과 | 실패, 사람 확인. **지금 로봇은 내지 않는다** — 경유 주행은 무한 대기(12-07 사용자 결정), 관제는 `blocked_s` 20초 알림으로 사람을 부른다 |
| `rack_not_found` | 렉 인식 실패 | 재시도 1회 → 실패 |
| `rack_clearance` | 진입 여유 부족·안전 정지 | 실패 |
| `rack_too_deep` | 리프트 구간보다 깊은 렉 | 실패(재시도 금지) |
| `lift_alarm` | 리프트 센서 불일치 | 실패, 사람 확인 |
| `motor_fault` | 모터 이상 잠금 | 실패, 사람 확인 |
| `estop` | 비상정지 눌림 | 대기(풀리면 이동·도킹은 로봇이 이어 감) |
| `dock_failed` | 도킹·충전 확인 실패 | 재시도 1회 |
| `canceled` | 취소됨 | — |
| `unknown_sound` | 올라와 있지 않은 음원 이름 | 음원을 올린 뒤 다시 보냄 |
| `bad_sound` | 재생 못 하는 음원·크기 초과 | 음성 안내 보내지 않음, 기록 |
| `unknown_map` | 받아 둔 적 없는 지도 이름(`use_map`·`GET /rcs/maps/{name}`) | 묶음을 먼저 보냄 |
| `bad_map` | 지도 묶음이 깨짐(sha256 불일치·필수 파일 없음) | 다시 보냄 1회 → 실패 |
| `map_exists` | 같은 이름인데 내용이 다른 지도가 이미 있음 / 저장 이름 중복 | 실패, 사람 확인(이름을 바꿔 다시 저장) |

`message` 는 사람이 읽는 한글 문장이고, **관제는 `code` 로만 분기한다.**

관제 드라이버가 스스로 만드는 코드(로봇이 보내지 않음): `unreachable`(연속 3회 닿지 않음 — **로봇은 계속 수행 중일 수 있다**), `timeout`(관제가 정한 시간 초과 → `cancel` 을 보냄), `bad_response`(JSON 아님 — 규격 위반).

**거절 우선순위**: `busy`(진행 중 명령) → `estop` → 명령별 검사(`unknown_poi`·`bad_poi_kind`·`bad_state`…).

---

## 6. 배송 한 건 — 관제가 보내는 순서 (결정 2)

R1 호출 → R1 렉을 J1 에 내려놓고 → 대기 예약이 없으면 충전소로.

```
#  POST /rcs/cmd                                       완료 확인 (GET /rcs/cmd/{id})
1  rack_enter {"poi":"R1","via":[W..]}                 done   (12/04 실측 65~68초)
2  lift       {"action":"up"}                          done   lift=top, carrying=true (10초)
3  goto       {"to":"J1","via":[W..]}                  done   렉 든 채. R1 에서 출발 시 렉 축 따라 1m 곧게 나옴
4  lift       {"action":"down"}                        done   lift=bottom
5  rack_exit  {}                                       done   → J1 점유 표시
6  charge     {"to":"충전소1","via":[W..]}             done   또는 다음 예약의 R 로 1번부터
```

- 관제 상태 머신(`dispatch_sessions.status`)은 그대로 둔다. 단계마다 보내는 명령만 위 표로 바뀐다.
- AutoXing 때 관제가 하던 **진입점 이동·`align_with_rack` 재시도·서버 안전존**은 로봇 안으로 들어가 관제에서 빠진다.

---

## 7. 관제 쪽 변경 요약

| 영역 | 바꾸는 것 |
|---|---|
| 드라이버 | 로봇 통신을 `SlimDriver` 한 곳에 모은다(`send_cmd`·`get_cmd`·`get_state`·`put_pois`). 나중에 WS 로 바꿔도 여기만 고친다 |
| 상태 | `robot_live_service` 를 `/rcs/state` 폴링 하나로 교체. 온라인 = 연속 3회 실패 전까지 |
| 배차 | `dispatch_service` 의 이동·잭 호출을 3장 명령으로 교체. 렉 정렬 재시도·진입점 이동·`safety_zone` 은 뺀다 |
| 경유지 | `waypoint_route.plan()` 은 그대로 쓰되 **좌표열 대신 W 이름 목록**을 돌려주게 |
| POI | DB 원본 유지. 저장할 때마다 `version` 올리고 `PUT /rcs/pois`. kind 매핑(R→`cart`, J→`point`, C→`charger`, W→`waypoint`). 맵 편집기에 [로봇으로 찍기] |
| 맵 | `/map.png` + `/map/info` 를 받아 저장. 프론트 좌표 변환을 원점·해상도에 맞춤 |
| 화면 | `mode`/`phase` → 콘솔·태블릿·모니터링 문구. `zone`·`blocked_s`·`alarms` 표시 |
| 빼는 것 | `jack_service` 의 AutoXing 호출, `safety_zone`, `rack_specs`/`rack_detect`, 음성(9000), overlay 동기화, `/robot-params` 속도 강제, WS 토픽 구독 |
| 시험 | **가짜 로봇**(이 규격대로 응답하는 HTTP 서버)로 로봇 없이 배차 흐름 시험 |

## 8. 로봇 쪽 변경 요약 (slim_AMR — 참고용)

1. `/rcs/state`, `/rcs/cmd`, `/rcs/cmd/{id}`, `/rcs/pois` — 기존 기능을 감싸는 얇은 층. 명령 `id` 중복 방지, 결과 50개 보관
2. `goto`·`rack_enter`·`charge` 의 `via` — **노드바이노드 주행 신규**(결정 4)
3. Yellow/Red 안전거리와 `zone` 보고(결정 3)
4. POI 를 관제 목록으로 교체·로봇 웹 POI 편집 잠금(결정 1), `poi_capture`
5. 실패 `code` 정리(5장)
6. 가짜 관제(시험용)

---

## 9. 아직 정할 것

| | 내용 |
|---|---|
| A | 진입점(`<작업지점>-1`) 규약을 slim 에서도 쓸지. slim 은 직선 진입을 스스로 하므로 **안 써도 될 가능성이 크다** — 로봇 쪽 의견 필요 |
| B | ~~맵핑 조작·지도 전환을 관제에서 할지~~ → **결정 7 개정으로 확정**(관제에서 한다, §4-3·§4-4) |
| C | 인증 키를 넣을지(`X-RCS-Key`) |
| D | 여러 대 운영 시 로봇끼리 길 양보(지금은 1대 전제) |

## 10. 시험 도구 (관제 쪽)

- `tests/fake_slim_robot.py` — 이 규격대로 응답하는 가짜 로봇. `--speedup` 배속, `/fake/*` 로 실패 주입·LTE 응답 유실·단절·장애물·ESTOP 흉내
- `tests/test_slim_driver.py` — 드라이버 ↔ 가짜 로봇 15개 (배송 한 건, 중복 실행 방지, 지난 완료 착각 방지, 단절, 실패 코드, ESTOP 규칙). 약 25초

## 변경 이력

| 날짜 | 내용 |
|---|---|
| 2026-12-07 | v0.1 — 사용자 결정 4가지(POI=DB, 렉=단계 지시, 안전거리=로봇, W=이름 목록), WS 안 |
| 2026-12-07 | **v0.2 — 연결은 기존 방식(관제 → 로봇 HTTP + 폴링) 유지**(사용자: 현장 망이 잘 세팅돼 있음). WS 는 보류안으로. 명령 `id` 중복 방지·`id` 로 완료 조회·단일 상태 GET 을 LTE 대비로 추가 |
| 2026-12-07 | v0.2 보완 — `state.cmd` 는 작업 명령만 가리킴, 코드 `bad_poi_kind`·`unknown_cart`·`bad_state` 추가, 관제 내부 코드·거절 우선순위 명시, 시험 도구(§10) |
| 2026-12-07 | 결정 6 추가 — 충전소·렉 좌표는 `poi_capture` 로만 |
| 2026-12-07 | 결정 7 추가 — 맵핑 진행 화면을 관제에서도 본다(§4-4), 관제는 지도를 로봇에 넣지 않음 |
| 2026-12-07 | **v0.3 — 결정 7 개정: 지도 원본 = 관제.** 맵핑 조작을 관제에서(cmd `mapping`), 지도 묶음 `GET·PUT /rcs/maps/{name}`·`GET /rcs/maps`, cmd `use_map`, 코드 `unknown_map`·`bad_map`·`map_exists`. [POI 동기화] 버튼을 없애고 [맵 동기화] 하나로(지도+POI+구역) |
| 2026-12-07 | 상태에 `config`(speed·zone)·`zone_m` 추가 — 콘솔 [설정] 탭이 로봇 값을 읽고 바꾼다 |
| 2026-12-07 | **경유지 통과·회피 없는 정지·Yellow/Red** (사용자: "경유지는 그냥 지나치기만", "장애물 회피 말고 정지", 오래 막히면 "무한대기") — `goto` via 는 서지 않고 지남, `rack_enter`·`charge` 는 마지막 경유지에서만 섬. 경유 주행은 경로를 목표가 바뀔 때만 그리고 막히면 같은 경로로 기다림. `zone` 판정 기준(경로 위, 1.0/3.0m), `config.zone`, `blocked_timeout` 은 지금 안 냄 |
| 2026-12-07 | [맵 동기화]는 관제에 지도 묶음이 있는 slim 맵만 — 없으면 `not_slim_map`. 로봇 지금 지도에 처음 연결·[다시 연결]하던 방식 삭제(AutoXing 맵 POI 가 로봇에 잘못 들어간 사고) |
