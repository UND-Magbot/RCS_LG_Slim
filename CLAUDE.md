# RCS Slim — 자체개발 slim AMR 관제

> 이 폴더는 **slim AMR(자체개발 로봇) 전용 관제**다. AutoXing 로봇용 LG 관제(`RCS_LG`, `RCS_LG_RC1`)를
> 복사해 와서 **slim 용으로 전환하는 중**이다. 코드 상당 부분이 아직 AutoXing 그대로다 — §3 전환 상태를 먼저 볼 것.

## 0. git — slim 전용 저장소

- 2026-12-07 `origin` = **`UND-Magbot/RCS_LG_Slim`**(slim 전용). 옛 원격(AutoXing 현장 운영 저장소 `RCS_LG_RC1`)은 `rc1` 로 이름만 남겼다 — **`rc1` 로 push 하지 않는다**(운영 중인 RC1 에 slim 작업이 섞인다).
- 커밋·push 는 사용자가 요청할 때만.
- slim 지도는 원래 git 밖(`.gitignore`)이지만 `static/maps/slim_map_1207_1421_*.png`, `data/slim_maps/map_1207_1421.zip` 은 `git add -f` 로 올렸다. 새 지도도 올리려면 `-f`.

## 언어·용어
- 모든 답변·문서·코드 주석은 한국어
- 주행 중 갑자기 속도가 떨어졌다 회복하는 현상 = **비이상적 정지(급감속)**. 처음 한 번만 풀어 쓰고 이후 `비이상적 정지`.
  **"멈칫" · "stutter" 를 사람이 읽는 문장에 쓰지 않는다**(고객사 보고 용어). 파일명·변수명의 `stutter` 는 그대로 둔다
- 확인한 것은 [측정], 해석은 [추정]으로 구분한다

---

## 1. 무엇인가

- RCS(Robot Control System). 현장 공정은 LG 와 같다 — **R(렉 보관)에서 호출 → 렉을 짝 J(작업지점)로 배송 → J 에서 사람이 [확인]** ([docs/08](docs/08_공정시나리오_변경.md))
- 로봇: **slim AMR**(자체개발, 2륜 차동구동, 리프트로 렉을 든다). 로봇 개요는 [docs/14](docs/14_slim_로봇개요.md)
  - 로봇 저장소 https://github.com/UND-Magbot/slim_AMR — 로봇 PC `~/projects/UND_AMR`, Ubuntu 22.04 · ROS2 Humble
  - 로봇 API `http://<로봇IP>:8090` (인증 없음). 사무실 로봇 IP `192.168.30.55`
- 백엔드 FastAPI (Python 3.11) + MariaDB `rcs_lg_db` — 포트 **8002**
- 프론트 Next.js 16 + TypeScript + Three.js — 개발 포트 3000
- 태블릿 Android WebView 셸 + 백엔드 서빙 HTML (콘솔 / 위치별(R·J) / 로봇 부착)
- 현장 망 **LTE(M2M)** — LG 와 같다

### slim 이 이전(AutoXing)과 다른 핵심

| | AutoXing (이전) | slim (지금) |
|---|---|---|
| 렉 진입·정렬 | 관제가 진입점 이동 → `align_with_rack` 재시도 → 잭을 쪼개 지시 | **로봇이 스스로** (`rack_enter` 한 명령) |
| 충전 도킹 | 관제가 접근점·도킹 이동 지시 | **로봇이 스스로** 후진 도킹 (`charge`) |
| 이동·잭 동시 금지 | 관제 `jack_service._motion_lock` | **로봇이 보장** |
| 안전거리 Yellow/Red | 관제가 판정해 속도 0 밀어 넣음 | **로봇이 판정**, 관제는 표시·알림 |
| 경유지 W | 관제가 좌표열 생성 → `along_given_route` | 관제가 **W 이름 목록**만 → 로봇 노드바이노드 |
| POI 원본 | 관제 DB → overlay 로 로봇에 씀 | 관제 DB → `PUT /rcs/pois` 로 통째 교체 |
| 렉 규격 | 관제 `rack_specs.py` → 로봇에 전송 | 로봇 `carts.yaml`. 관제는 **이름만** |
| 통신 | 관제 → 로봇 HTTP + WS 토픽, 여러 경로 | 관제 → 로봇 HTTP 폴링, **`/rcs/*` 네 개만** |

---

## 2. 통신 — [docs/13_slim_관제통신.md](docs/13_slim_관제통신.md) 가 단일 소스

확정 결정(2026-12-07): ①POI 원본 = 관제 DB ②렉은 **관제가 단계별 지시** ③안전거리 = 로봇 판정
④W = 이름 목록 ⑤연결 = **관제 → 로봇 HTTP(8090) + 폴링** (WS 는 보류안 — 서버→로봇 방향이 막히면 꺼낸다)

```
GET  /rcs/state          상태 전부 한 번에 (진행 중 0.5초, 평소 2초 폴링. 연속 3회 실패 = offline)
POST /rcs/cmd            {id, type, data} — 같은 id 재전송은 로봇이 다시 실행하지 않음(LTE 응답 유실 대비)
GET  /rcs/cmd/{id}       완료 확인은 반드시 id 로 (지난 명령의 done 을 이번 완료로 착각하지 않게)
PUT  /rcs/pois           관제 DB 의 POI 전체를 통째로 내려보냄
```

배송 한 건: `rack_enter(R1)` → `lift up` → `goto(J1, via)` → `lift down` → `rack_exit` → `charge(충전소1, via)`

**관제 코드는 로봇과 `BackEnd/app/robot_api/slim_driver.py` 로만 통신한다.** 다른 곳에서 `requests` 로 로봇을 직접 부르지 않는다.
연결 방식을 바꾸게 되면 이 파일만 고친다.

---

## 3. 전환 상태 (2026-12-07) ★ 먼저 볼 것

| 단계 | 내용 | 상태 |
|---|---|---|
| 0 | 규격 확정 (docs/13), 로봇 개요 (docs/14), AutoXing 문서 보관 | ✅ |
| 1 | `slim_driver.py` + 가짜 로봇 `tests/fake_slim_robot.py` + 시험 `tests/test_slim_driver.py` | ✅ 15/15 통과 |
| 2 | 배송 모드(R→J)를 드라이버 명령으로 — `services/slim_delivery.py`, `slim_robots.py`, `dispatch_service` 분기, 강제 종료·[렉 내리기] API. 시험 `tests/test_slim_dispatch.py` | ✅ 36/36 통과 (가짜 로봇). 인터랙티브 모드·화면 버튼은 아직 |
| 3 | POI → 로봇 `PUT /rcs/pois`(`services/slim_poi_sync.py`, 표 `slim_map_links`), `waypoint_route.plan_via()` → `via`, 맵 편집기 [로봇으로 찍기](`POST /api/map/maps/{id}/slim/capture`) | ✅ 코드·가짜 로봇 시험 50/50. 실로봇·화면 확인은 아직. [POI 동기화] 버튼은 AutoXing 매핑이 있는 맵에서만 켜짐(4단계에서 지도 연동과 같이) |
| 4 | 맵 편집기 [맵핑 시작](맵핑 진행 화면 + 지도 가져오기, `services/slim_map.py`), 상태 폴러(`services/slim_state_poller.py`) → 모니터링 위치 WS·로봇 목록·콘솔·태블릿, 화면 문구(zone·장애물 정지 N초·알람·연결 끊김)와 [렉 내리기], AutoXing 전용 서비스·API 는 slim 로봇이면 건너뜀/거절(파일은 남김) | ✅ 코드·가짜 로봇 시험 70/70(12-07 [로봇 등록] slim 판별·SN 입력·[POI 동기화] 때 구역 지정 추가). 화면은 데모 DB + 가짜 로봇으로 확인(2026-12-07: 맵 편집기·[맵핑 시작]·[POI 동기화]·[로봇으로 찍기]·콘솔·R/J·로봇 태블릿·로봇 목록·모니터링, 배송 1건 완료). 지도 그림 방향·맵핑 중 `/map.png` 는 실로봇 확인 필요 |
| 5 | 주행 음성 안내(AutoXing 때와 같은 콘솔 설정 — 음원을 로봇에 올리고 로봇이 움직이는 동안 재생, `services/slim_voice.py`), [로봇 등록] slim 판별(`GET /device/info`)·SN 입력·[POI 동기화] 때 구역 지정 | ✅ 코드·가짜 로봇 시험 81/81. 로봇 쪽 구현 전이라 실로봇 소리는 아직 |
| 6 | **지도 원본 = 관제**(12-07 오후 결정 7 개정): [맵핑 시작]에서 맵핑 시작·일시정지·저장·끝(cmd `mapping`, 로봇은 사람이 몬다), 저장하면 지도 묶음(pgm·yaml·posegraph·data …)을 받아 `BackEnd/data/slim_maps/`·표 `slim_map_bundles` 에 보관, 맵 편집기 **[맵 동기화] 하나**로 지도(로봇에 없을 때만 `PUT /rcs/maps`)→`use_map`→POI→구역. slim 맵에서는 [POI 동기화] 버튼을 숨김. 묶음 없는 맵(AutoXing 맵)은 slim 로봇에 보내지 않음(`not_slim_map`). 맵 편집기 [맵핑 시작] 버튼 = slim 맵핑 창(`SlimMapModal`, 새 영역은 [저장] 때 생성) — AutoXing 맵핑 창·[slim 지도] 버튼 없앰 | ✅ 코드·가짜 로봇 시험 드라이버 19/19·관제 114/114. 실로봇은 묶음 받기·보내기만 확인(`mapping`·`use_map` 은 로봇 `/rcs/cmd` 가 생겨야) |
| 콘솔 | 원격 제어 창 slim 연결(12-07): [정지](stop)·[충전소 복귀](charge)·단일 이동(goto, 경유지 경유/직행·정지·결과)·[설정] 탭 속도·안전거리(로봇 `/rcs/state` `config` 를 읽고 `config` 명령으로 씀, `GET·PUT /api/dispatch/robot/{id}/slim/drive`). 본문은 현장 검증 패널을 빼고 작업지점 타일(R 호출→J)을 항상 보임(`field_test.py` 는 남김) | ✅ 가짜 로봇 시험 t12. 실로봇은 설정 읽기만 확인 |
| 로봇 | `/rcs/*` 층, 노드바이노드(`via`), Yellow/Red + `zone`, POI 교체·`poi_capture`, 실패 `code`, 음원 받기·주행 음성 안내 — **로봇 저장소 작업**([docs/15](docs/15_로봇측_구현요청.md)) | 🔶 12-07 로봇 PC 에 직접 넣음(로봇 저장소 미커밋): `GET /rcs/state`(`rcs_state.py`), `GET·PUT /rcs/maps`(`rcs_maps.py` — 22.8 MB 받기 0.6초·지문 일치), `POST /rcs/cmd`·`GET /rcs/cmd/{id}`·`PUT /rcs/pois`(`rcs_cmd.py` — 기존 기능 감쌈, 새 주행 없음). 실로봇은 거절·무동작만 확인, **움직이는 시험(배송·도킹·맵핑·use_map)은 아직**. 주행 음성 안내 넣음(`rcs_sound.py`, 미리듣기 소리 확인). **경유지 통과(`pass`)·회피 없는 정지(`nav_to_pose_hold.xml`, 무한 대기)·Yellow/Red(`rcs_zone.py`)** 로봇 전체 시험 565/567(기존 실패 2), 12-07 로봇 반영·api_node 재시작(옛 파일 `logs/rcs/bak_1207_hold/`) — **실주행 확인 전** — docs/15 §0 |
| 실물 | 가짜 로봇 → 실로봇 연동, 렉 운반·충전·LTE 재접속 시나리오 | ⬜ |

**2~4 단계 전까지 남아 있는 AutoXing 코드** — 지우지 말고 단계마다 교체한다:
`services/jack_service.py`, `services/safety_zone.py`, `services/rack_detect_service.py`, `services/robot_voice.py`,
`robot_api/robot_live_service.py`, `robot_api/robot_map_service.py`, `constants/rack_specs.py`, `routers/map.py` 의 overlay 동기화,
`autoxing_api/`, `scripts/` 의 AutoXing 진단 스크립트 대부분.
이 파일들의 옛 주의사항(잭 관문, lineType, rack_size 등)은 [docs/_autoxing보관/](docs/_autoxing보관/README.md) 에 있다 — **slim 코드에 적용하지 말 것.**

시험:
```powershell
BackEnd\venv\Scripts\python.exe tests\test_slim_driver.py          # 약 25초, DB·로봇 불필요
BackEnd\venv\Scripts\python.exe tests\test_slim_dispatch.py        # 약 15초, 로컬 MariaDB(root/1234) — rcs_slim_test_db 를 매번 새로 만든다
python tests\fake_slim_robot.py --port 18090 --speedup 10          # 가짜 로봇 단독 실행 → 로봇 IP 를 127.0.0.1:18090 으로
```

---

## 4. 로컬 실행

```powershell
# 백엔드 — DB rcs_lg_db(127.0.0.1), 0.0.0.0:8002
cd BackEnd ; .\run_local.ps1
# 프론트 — http://localhost:3000
cd frontend ; npm run dev
```

- API 문서 `http://localhost:8002/docs`, 헬스체크 `/ping`, `/health`
- `WinError 10013` = 8002 이미 사용 중
- 의존성 — **`requirements.txt` 를 쓰지 말 것**(UTF-16 + 개발 PC 전체 freeze 약 3GB). 필요한 것은:
  ```
  fastapi uvicorn[standard] SQLAlchemy PyMySQL python-jose[cryptography] passlib bcrypt==4.0.1
  requests websocket-client apscheduler
  ```
  `bcrypt` 는 4.0.1 고정(4.1+ 는 passlib 1.7.4 와 충돌), `apscheduler` 는 requirements 에 없음
- DB 덤프 `_db/` (git 밖). 서버 PC 이관은 [docs/03](docs/03_서버PC구축.md)

---

## 5. 디렉토리

```
BackEnd/app/
  robot_api/slim_driver.py   ★ slim 로봇 통신 유일 창구
  services/dispatch_service.py  배차 워커·상태머신 — slim 로봇이면 아래 두 파일로 분기 (모델명 'slim'/'und_amr')
  services/slim_delivery.py     slim 배송 동작(적재·이동·하차·복귀·렉 내리기)
  services/slim_robots.py       이 로봇이 slim 인가 (robots.model, 30초 캐시)
  services/slim_poi_sync.py     관제 POI → 로봇 PUT /rcs/pois (kind 매핑·지도 연결·버전·명령 전 재전송)
  services/slim_map.py          로봇 지도(/mapping/status·/map.png) → 관제 맵 가져오기, 맵핑 화면용 상태
  services/slim_state_poller.py slim 로봇 /rcs/state 폴링(0.5/2초) — 화면은 이 캐시만 읽는다
  services/slim_map.py 는 맵핑 조작·묶음 보관·[맵 동기화](push_map) 도 한다 — 묶음은 BackEnd/data/slim_maps/(git 밖, 서버 이관 때 같이)
  services/slim_voice.py        주행 음성 안내 — 콘솔 음성 설정 → 로봇에 음원(PUT /rcs/sounds)·config.voice
  services/waypoint_route.py    경유지 선택 (3단계에서 이름 목록 반환으로)
  routers/dispatch.py, templates/dispatch_*.html   콘솔·태블릿
  (AutoXing 잔존: jack_service, safety_zone, rack_detect_service, robot_voice, robot_live_service, robot_map_service, rack_specs, autoxing_api/)
frontend/app/monitoring/ · map/ · robots/
TabletApp/   Android WebView 셸 (APK 3종: console / robot / poi — 빌드 TabletApp/APK빌드.bat, JDK 17)
tests/       test_slim_driver.py ★, test_slim_dispatch.py ★, fake_slim_robot.py ★, test_dispatch_lg.py(AutoXing 배차 동시성 — rcs_lg_test_db 에 job_points 표가 없어 지금은 안 돈다)
scripts/ tools/ 현장작업/   대부분 AutoXing 진단용 — slim 에서 쓸지 단계마다 판단
docs/        §6
```

---

## 6. 문서 지도

| 문서 | 언제 |
|---|---|
| [docs/13_slim_관제통신.md](docs/13_slim_관제통신.md) | **관제↔로봇 통신 규격.** 로봇·관제 양쪽이 이것을 기준으로 고친다 |
| [docs/15_로봇측_구현요청.md](docs/15_로봇측_구현요청.md) | 로봇 개발자에게 줄 `/rcs/*` 구현 요청서(docs/13 + 관제 구현 중 정한 것, 시험 순서) |
| [docs/16_인수인계_2026-12-07_첫실주행.md](docs/16_인수인계_2026-12-07_첫실주행.md) | **여기서 이어받기.** 첫 실주행 배송 결과, 남은 주행 모양 문제(코너 정지·직선)와 고칠 방향
| [docs/14_slim_로봇개요.md](docs/14_slim_로봇개요.md) | slim 로봇이 무엇을 스스로 하나, 아직 없는 것, 미해결, 로봇 다룰 때 규칙 |
| [docs/01_시스템구조.md](docs/01_시스템구조.md) | 프론트·백엔드·DB·로봇이 어떻게 맞물리나, 상태머신·API·DB |
| [docs/06_테스트현황과_이슈.md](docs/06_테스트현황과_이슈.md) | 지금 어디까지 됐고 뭐가 남았나 |
| [docs/08_공정시나리오_변경.md](docs/08_공정시나리오_변경.md) | 현장 공정(R→J 배송) 사양 단일 소스 |
| [docs/11_경유지주행.md](docs/11_경유지주행.md) | 경유지 W 규약과 관제·로봇 역할 분담 |
| [docs/02_네트워크.md](docs/02_네트워크.md) · [07](docs/07_LGIT현장설치_LTE.md) | 망·LTE·포트포워딩, LG 현장 실측 이력 |
| [docs/03_서버PC구축.md](docs/03_서버PC구축.md) · [04](docs/04_현장절차_맵핑과테스트.md) | 서버 PC 구축, 맵핑·현장 시험 절차 |
| [docs/_autoxing보관/](docs/_autoxing보관/README.md) | AutoXing 시절 문서(랙 인식·음성·도킹·안전거리 실측). 안전거리 기준값은 로봇 구현 때 참고 |
| 로봇 저장소 `docs/인수인계_2026-11-23.md`, `docs/관제연동_로봇API.md` | 로봇 내부 |

---

## 7. 개발 규칙

- **코드 수정 전 계획을 먼저 보여 주고 승인받는다** (단순 오타·1~2줄 제외)
- 수정 후 문법 검사 + `tests/test_slim_driver.py` + `tests/test_slim_dispatch.py`. 안전 관련 값이 바뀌면 기존값과 비교해 보고
- **로봇과의 통신은 `slim_driver` 로만.** 새 명령이 필요하면 docs/13 을 먼저 고치고 → 가짜 로봇 → 드라이버 → 시험 순서
- **관제는 `code` 로만 분기한다.** 로봇 `message`(한글 문장)로 분기하지 않는다
- **이동과 리프트 순서·동시 금지는 로봇이 보장한다** — 관제에 잠금을 다시 만들지 말 것. 관제는 이전 명령의 `done` 을 받은 뒤 다음 명령을 보낸다
- 로봇이 `unreachable` 이어도 **로봇은 명령을 계속 수행 중일 수 있다.** 다시 닿으면 `/rcs/state` 의 `cmd` 로 이어서 판단한다
- **실로봇을 움직이는 시험은 사람이 보고 있을 때만.** 리프트·왕복은 로봇 담당자에게 요청한다(로봇 저장소 규칙)
- 로봇 조사는 GET 만. 로봇 PC 에 파일을 쓰는 일은 사용자에게 먼저 묻는다
- POI world 좌표는 DB `world_x`, `world_y` (pixel 좌표와 별도). 지도 원점·해상도는 로봇 `/map/info` 기준
- CSS `@import` 금지 (Turbopack — `globals.css` 에 인라인)
- 경유지 체인은 **번호 순서**로만 잇는다 — 번호 순서 = 통로 순서. 작업지점마다 전용 경유지를 두는 것이 안전하다 ([docs/11](docs/11_경유지주행.md))

---

## 8. 현장 서버 운영 (LG 현장 기준 — slim 현장도 같은 방식 예정 [추정])

- 서버PC 에 **사용폴더**(실행, git ❌)와 **업로드폴더**(git ⭕)가 따로 있다. 동기화 = 업로드폴더 `git pull` → `현장작업\0_서버PC동기화.bat`
- 현장은 방진복 구역 + **인터넷 없음**. 필요한 자료는 zip 에 넣어 간다. 나오기 전에 `현장작업\1_망측정.bat`
- **덮으면 안 되는 파일**: `BackEnd/default_area.json`(현재 맵 번호 — 2026-09-22 사고), `BackEnd/static/robot_speed.json`, `BackEnd/config.env`
- 로봇을 새로 등록하면 **충전소·대기장소를 반드시 지정** (NULL 이면 마지막 복귀만 조용히 안 된다)

---

## 9. 인수인계 — 처음 받았을 때

```
1. 이 파일 §0(git) §1(무엇) §3(전환 상태)
2. docs/13 (통신 규격) → docs/14 (로봇)
3. docs/01 (구조) → docs/06 (현황) → docs/08 (공정)
4. tests/test_slim_driver.py 돌려 보기, 가짜 로봇 띄워 보기
5. §4 로 관제 띄워 보기
```

**폴더째 복사해야 한다** — git 에 없는 것: `BackEnd/static/maps/`(맵 이미지), `BackEnd/data/slim_maps/`(slim 지도 묶음 원본 — 잃으면 다시 맵핑), `_db/`(DB 덤프), `venv/`·`node_modules/`, `.claude/daily/`(사용자 홈, 일자별 기록).

`.claude/agents/` 의 영역별 에이전트 4종(`rcs-lg-*`)은 **AutoXing 기준으로 쓰여 있다** — slim 작업에 그대로 쓰지 말고 고쳐서 쓸 것.

### 업무일지
`C:\Users\<사용자>\.claude\daily\<날짜>.md` (git 밖). 양식 "Noah 일일 업무 보고 <YYYY.MM.DD>" — 코드 말고 역할·시험·결과 중심.

---

## 변경 이력

| 날짜 | 내용 |
|---|---|
| 2026-08-14 ~ 09-11 | (AutoXing LG 관제 시절 — `RCS_LG` 저장소 CLAUDE.md 참고) |
| 2026-12-07 | **slim 관제로 전면 개정.** git 경고(§0), slim vs AutoXing 비교(§1), 통신 결정 5가지(§2), 전환 상태표(§3), slim 개발 규칙(§7). AutoXing 전용 규칙(잭 관문·lineType·rack_size·9000 음성 등)은 docs/_autoxing보관 으로 |
