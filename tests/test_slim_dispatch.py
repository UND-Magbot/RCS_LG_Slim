"""slim 배송 흐름 시험 — 배차 워커(dispatch_service) ↔ slim_delivery ↔ slim_driver ↔ 가짜 slim 로봇

2단계(CLAUDE.md §3) 확인용. 진짜 MariaDB 를 쓰되 **전용 빈 DB `rcs_slim_test_db`** 를 매번 새로 만든다
(운영 `rcs_lg_db`, AutoXing 시험용 `rcs_lg_test_db` 는 건드리지 않는다). 로봇은 가짜 로봇(200배속)뿐이다.

시나리오
  1) 정상 배송      rack_enter(R1) → lift up → goto(J1) → lift down → rack_exit → charge(충전소1)
  2) 렉 없음        rack_not_found 2회 → 재시도 1회 뒤 '랙 없음' → 충전소 복귀, J1 점유 안 함
  3) 복귀 중 호출   충전소로 가는 중 J2 호출(예약) → 복귀 취소 → R2→J2 이어서
  4) 렉 든 채 강제 종료  → stop, 그 자리 대기, 배차 제외 → [렉 내리기] → 배차 가능
  5) 렉 없이 강제 종료   → stop → 충전소로
  6) POI 동기화(3단계)   kind 매핑·지도 연결·버전·문제 POI 거절·지도 불일치·[맵 업로드] 거절
  7) 경유지 via         R1→J1 이동에 W1 이 이름으로 실린다
  8) [로봇으로 찍기]     poi_capture 결과가 그대로 돌아온다
  9) 지도·화면(4단계)    로봇 지도 가져오기·맵핑 상태·로봇 목록 상태·위치 WS

실행: BackEnd\\venv\\Scripts\\python.exe tests\\test_slim_dispatch.py   (로컬 MariaDB root/1234 필요)
"""
import json
import math
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "BackEnd"))
sys.path.insert(0, HERE)

TEST_DB = "rcs_slim_test_db"
os.environ["DB_HOST"] = "127.0.0.1"
os.environ["DB_PORT"] = "3306"
os.environ["DB_USER"] = "root"
os.environ["DB_PASSWORD"] = "1234"
os.environ["DB_NAME"] = TEST_DB

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import logging  # noqa: E402
logging.disable(logging.CRITICAL)

import pymysql  # noqa: E402

# DB 를 매번 비우고 만든다 — 이름이 정확히 TEST_DB 일 때만
_c = pymysql.connect(host="127.0.0.1", port=3306, user="root", password="1234", charset="utf8mb4")
with _c.cursor() as cur:
    cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
    cur.execute(f"CREATE DATABASE `{TEST_DB}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
_c.commit()
_c.close()

import fake_slim_robot as fake  # noqa: E402
from app.database import Base, SessionLocal, engine, DATABASE_URL  # noqa: E402
import app.models  # noqa: E402,F401  — 모든 표를 Base 에 등록
from app.models.map import Business, Area, RobotMap, MapPOI  # noqa: E402
from app.models.robot import Robot, RobotStatus  # noqa: E402
from app.models.dispatch import DispatchSession, JobPoint  # noqa: E402
from app.robot_api import slim_driver as sd  # noqa: E402
from app.services import dispatch_service as ds  # noqa: E402
from app.services import slim_delivery  # noqa: E402
from app.services import slim_poi_sync  # noqa: E402
from app.models.slim import SlimMapLink  # noqa: E402
from app.routers import map as map_router  # noqa: E402
from fastapi import HTTPException  # noqa: E402

assert DATABASE_URL.endswith(f"/{TEST_DB}?charset=utf8mb4"), DATABASE_URL
Base.metadata.create_all(bind=engine)

SPEEDUP = 200.0
MAP = "map_1204_1433"
sd.SEND_RETRY_GAP = 0.05
sd.POLL_RUNNING = 0.02
sd.POLL_IDLE = 0.05
slim_delivery.RESERVATION_WATCH_SEC = 0.05

_passed = 0
_failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  PASS  {name}")
    else:
        _failed += 1
        print(f"  FAIL  {name}   {detail}")


def wait(pred, timeout: float = 20.0, step: float = 0.02) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


# ── 준비: 가짜 로봇 + DB 데이터 ──────────────────────────────

SRV, ROBOT = fake.start(0, SPEEDUP, map_name=MAP)
IP = f"127.0.0.1:{SRV.server_address[1]}"

POIS = {   # 이름: (kind, x, y, yaw, cart)
    "충전소1": ("charger", 0.0, 0.0, 0.0, None),
    "R1": ("cart", 6.0, 0.0, 3.14, "대차1"),
    "J1": ("point", 6.0, 8.0, 1.57, None),
    "R2": ("cart", 10.0, 0.0, 3.14, "대차1"),
    "J2": ("point", 10.0, 8.0, 1.57, None),
    "W1": ("waypoint", 6.0, 4.0, 0.0, None),
}
# 맵 편집기 유형: 충전소=charging, 랙 위치(R)=standby, 작업 위치(J)=jack, 경유지=waypoint
POI_TYPE = {"charger": "charging", "cart": "standby", "point": "jack", "waypoint": "waypoint"}

db = SessionLocal()
biz = Business(name="시험 사업장"); db.add(biz); db.flush()
area = Area(business_id=biz.business_id, name="시험 구역"); db.add(area); db.flush()
rmap = RobotMap(business_id=biz.business_id, area_id=area.area_id, name=MAP); db.add(rmap); db.flush()
PID = {}
for name, (kind, x, y, yaw, cart) in POIS.items():
    p = MapPOI(map_id=rmap.id, name=name, x=0, y=0, world_x=x, world_y=y, angle=yaw,
               poi_type=POI_TYPE[kind], rack_size=cart)
    db.add(p); db.flush()
    PID[name] = p.id
robot = Robot(name="slim-1", serial_number="SLIM-TEST-1", model="slim", ip_address=IP,
              area_id=str(area.area_id), charging_id=PID["충전소1"], standby_id=PID["충전소1"],
              robot_type="lifting")
db.add(robot); db.flush()
RID = robot.id
db.add(RobotStatus(robot_id=RID, battery_level=90, status=0))
db.add(JobPoint(area_id=area.area_id, j_poi_name="J1", r_poi_name="R1"))
db.add(JobPoint(area_id=area.area_id, j_poi_name="J2", r_poi_name="R2"))
db.commit()
AREA = area.area_id
db.close()

# 지도 묶음 보관 폴더 — 시험 중에는 임시 폴더로 (BackEnd/data/slim_maps 를 건드리지 않게)
import tempfile  # noqa: E402
from app.services import slim_map as _slim_map  # noqa: E402
_slim_map.BUNDLE_DIR = __import__("pathlib").Path(tempfile.mkdtemp(prefix="slim_maps_test_"))

_db = SessionLocal()
MAP_ID = _db.query(RobotMap).first().id
_db.close()
# POI 내려보내기 — 처음이라 bind=True 로 로봇 지도에 연결한다(화면 [맵 동기화]는 bind 를 쓰지 않는다)
FIRST_SYNC = slim_poi_sync.sync(MAP_ID, IP, bind=True)
# [slim 지도]로 저장한 맵처럼 관제에 묶음(원본)을 둔다 — [맵 동기화]는 묶음 있는 맵만 보낸다
with ROBOT.lock:
    _files = dict(ROBOT.maps[MAP])
_slim_map._store_bundle(MAP, _files, fake.bundle_sha256(_files), IP)


def log_types(since: int = 0) -> list[str]:
    with ROBOT.lock:
        out = []
        for e in ROBOT.log[since:]:
            t = e["type"]
            d = e["data"]
            arg = d.get("poi") or d.get("to") or d.get("action") or ""
            out.append(f"{t}({arg})" if arg else t)
        return out


def log_len() -> int:
    with ROBOT.lock:
        return len(ROBOT.log)


def session_status(sid: int) -> str:
    db = SessionLocal()
    try:
        s = db.query(DispatchSession).filter(DispatchSession.id == sid).first()
        return s.status if s else "?"
    finally:
        db.close()


def session_error(sid: int) -> str:
    db = SessionLocal()
    try:
        s = db.query(DispatchSession).filter(DispatchSession.id == sid).first()
        return (s.last_error or "") if s else "?"
    finally:
        db.close()


def j_occupied(name: str) -> bool:
    db = SessionLocal()
    try:
        r = db.query(JobPoint).filter(JobPoint.j_poi_name == name).first()
        return bool(r and r.occupied)
    finally:
        db.close()


def set_j_free(name: str) -> None:
    ds._set_j_occupied(AREA, name, False)


def idle() -> bool:
    return not ds.has_active_worker(RID) and not ds.is_followup_running(RID)


def call(j: str) -> tuple[bool, str, int, bool]:
    ds._live_ip_cache.clear()     # 온라인 캐시 비움 — 매번 /rcs/state 로 판정
    return ds.call_to_poi(PID[j])


def session_of_worker() -> int:
    w = ds._get_worker(RID)
    return w.session_id if w else 0


def robot_active() -> tuple:
    with ROBOT.lock:
        if not ROBOT.active:
            return (None, None)
        c = ROBOT.cmds[ROBOT.active]
        return (c["type"], c["phase"])


# ── 시나리오 ────────────────────────────────────────────────

def t1_normal():
    print("\n[1] 정상 배송 R1 → J1 → 충전소")
    n0 = log_len()
    ok, msg, rid, reserved = call("J1")
    check("호출 즉시 배차", ok and rid == RID and not reserved, f"{ok} {msg} {rid} {reserved}")
    sid = session_of_worker()
    check("작업 종료", wait(idle, 30), session_status(sid))
    check("세션 completed", session_status(sid) == "completed", session_status(sid))
    want = ["rack_enter(R1)", "lift(up)", "goto(J1)", "lift(down)", "rack_exit", "charge(충전소1)"]
    got = log_types(n0)
    check("명령 순서", got == want, f"{got}")
    with ROBOT.lock:
        gos = [e["data"] for e in ROBOT.log[n0:] if e["type"] == "goto"]
    check("J1 이동에 경유지 W1 (이름)", gos and gos[0].get("via") == ["W1"], f"{gos}")
    check("J1 점유 표시", j_occupied("J1"))
    check("로봇 충전 중·렉 없음", ROBOT.charging and not ROBOT.carrying and ROBOT.lift == "bottom")


def t2_rack_missing():
    print("\n[2] 렉 없음 — rack_not_found 2회")
    set_j_free("J1")
    with ROBOT.lock:
        ROBOT.inject["rack_enter"] = {"type": "rack_enter", "code": "rack_not_found", "at": 0.9, "count": 2}
    n0 = log_len()
    ok, msg, rid, _ = call("J1")
    check("배차", ok and rid == RID, f"{ok} {msg}")
    sid = session_of_worker()
    check("작업 종료", wait(idle, 30))
    got = log_types(n0)
    check("재시도 1회 뒤 충전소로", got == ["rack_enter(R1)", "rack_enter(R1)", "charge(충전소1)"], f"{got}")
    check("세션 completed(랙 없음)", session_status(sid) == "completed", session_status(sid))
    check("J1 점유 안 함", not j_occupied("J1"))


def t3_divert_on_return():
    print("\n[3] 복귀 중 호출 — 충전소 가는 중 J2 호출")
    set_j_free("J1")
    n0 = log_len()
    ok, _, rid, _ = call("J1")
    check("J1 배차", ok and rid == RID)
    sid = session_of_worker()
    # 충전소로 가는 중(to_charger)에 장애물로 잡아 둔다 → 그 사이 J2 호출
    check("충전소로 출발", wait(lambda: robot_active() == ("charge", "to_charger"), 30), f"{robot_active()}")
    with ROBOT.lock:
        ROBOT.obstacle_until = time.time() + 3.0
    ok2, msg2, rid2, reserved2 = call("J2")
    check("J2 는 예약(로봇 바쁨)", ok2 and reserved2, f"{ok2} {msg2} {rid2} {reserved2}")
    with ROBOT.lock:
        ROBOT.obstacle_until = 0.0
    check("작업 종료", wait(idle, 40))
    got = log_types(n0)
    want_head = ["rack_enter(R1)", "lift(up)", "goto(J1)", "lift(down)", "rack_exit", "charge(충전소1)", "cancel"]
    want_tail = ["rack_enter(R2)", "lift(up)", "goto(J2)", "lift(down)", "rack_exit", "charge(충전소1)"]
    check("복귀 취소 후 R2→J2", got == want_head + want_tail, f"{got}")
    check("같은 세션으로 이어감·completed", session_status(sid) == "completed", session_status(sid))
    check("J1·J2 점유", j_occupied("J1") and j_occupied("J2"))


def t4_force_clear_with_rack():
    print("\n[4] 렉 든 채 강제 종료 → 그 자리 대기 → [렉 내리기]")
    set_j_free("J1"); set_j_free("J2")
    n0 = log_len()
    ok, _, rid, _ = call("J1")
    check("배차", ok and rid == RID)
    sid = session_of_worker()
    check("J1 으로 이동 중", wait(lambda: robot_active() == ("goto", "moving"), 30), f"{robot_active()}")
    with ROBOT.lock:
        ROBOT.obstacle_until = time.time() + 2.0      # 강제 종료 전에 도착하지 않게
    ok, msg = ds.force_clear(RID, after="reserve")
    check("강제 종료 수락", ok, msg)
    check("후속 처리 끝", wait(idle, 15))
    with ROBOT.lock:
        ROBOT.obstacle_until = 0.0
    got = log_types(n0)
    # stop 뒤의 cancel 은 드라이버가 기다리던 명령을 한 번 더 취소한 것(stop 이 유실돼도 멈추게) — 움직이는 명령이 아니다
    check("goto 뒤 stop, 그 뒤 움직임 없음",
          got[:3] == ["rack_enter(R1)", "lift(up)", "goto(J1)"] and "stop" in got[3:]
          and set(got[3:]) <= {"stop", "cancel"}, f"{got}")   # stop·cancel 순서는 스레드 타이밍에 따름
    check("렉 든 채", ROBOT.carrying and ROBOT.lift == "top")
    check("세션 failed", session_status(sid) == "failed", session_status(sid))
    sd.get_state(IP)
    check("배차 제외(held)", ds.is_robot_busy(RID))
    st = ds.jack_service._job_status.get(IP, {})
    check("화면에 [렉 내리기] 안내", "렉 내리기" in (st.get("message") or ""), f"{st}")

    n1 = log_len()
    ok, msg = ds.slim_release_rack(RID)
    check("렉 내리기 성공", ok, msg)
    check("lift down → rack_exit", log_types(n1) == ["lift(down)", "rack_exit"], f"{log_types(n1)}")
    sd.get_state(IP)
    check("배차 가능으로 풀림", not ds.is_robot_busy(RID))


def t5_force_clear_empty():
    print("\n[5] 렉 없이 강제 종료 → 충전소")
    set_j_free("J1")
    n0 = log_len()
    with ROBOT.lock:
        ROBOT.obstacle_until = time.time() + 3.0      # 200배속이면 렉 자리까지 순식간 — 잡아 둔다
    ok, _, rid, _ = call("J1")
    check("배차", ok and rid == RID)
    sid = session_of_worker()
    check("렉 자리로 가는 중", wait(lambda: robot_active() == ("rack_enter", "to_rack"), 30),
          f"{robot_active()} 세션={session_status(sid)}({session_error(sid)}) 화면={ds.jack_service._job_status.get(IP)} "
          f"로그={log_types(n0)} 렉={ROBOT.carrying}/{ROBOT.lift} 충전={ROBOT.charging}")
    ok, msg = ds.force_clear(RID, after="charge")
    with ROBOT.lock:
        ROBOT.obstacle_until = 0.0
    check("강제 종료 수락", ok, msg)
    check("후속 처리 끝", wait(idle, 30))
    got = log_types(n0)
    check("stop 뒤 충전소로", [g for g in got if g != "cancel"] == ["rack_enter(R1)", "stop", "charge(충전소1)"]
          and got.index("stop") < got.index("charge(충전소1)"), f"{got}")
    check("충전 중·렉 없음", ROBOT.charging and not ROBOT.carrying)


def t6_poi_sync():
    print("\n[6] POI 동기화 — PUT /rcs/pois")
    check("처음 동기화 = 로봇 지도에 연결", FIRST_SYNC.get("bound_now") and FIRST_SYNC.get("map") == MAP,
          f"{FIRST_SYNC}")
    with ROBOT.lock:
        pois = dict(ROBOT.pois)
        ver = ROBOT.poi_version
    check("kind 매핑", pois["R1"]["kind"] == "cart" and pois["R1"].get("cart") == "대차1"
          and pois["J1"]["kind"] == "point" and pois["충전소1"]["kind"] == "charger"
          and pois["W1"]["kind"] == "waypoint", f"{pois}")
    check("버전 m<맵>-v1", ver == f"m{MAP_ID}-v1", ver)

    # 저장(버전 올림) → 배송 전 ensure 가 다시 보낸다
    n = slim_poi_sync.bump(MAP_ID)
    check("저장하면 버전 +1", n == 2, f"{n}")
    check("ensure 가 다시 보냄", slim_poi_sync.ensure(IP) and ROBOT.poi_version == f"m{MAP_ID}-v2",
          ROBOT.poi_version)

    # AutoXing 렉 이름이면 보내지 않는다
    db = SessionLocal()
    r1 = db.query(MapPOI).filter(MapPOI.name == "R1").first()
    r1.rack_size = "S600"; db.commit()
    try:
        slim_poi_sync.sync(MAP_ID, IP)
        check("AutoXing 렉 이름 거절", False, "보내 버림")
    except slim_poi_sync.SyncRefused as e:
        check("AutoXing 렉 이름 거절", e.code == "bad_poi" and "R1" in e.message, str(e))
    r1.rack_size = "대차1"; db.commit(); db.close()

    # 로봇 지도가 바뀌어 있으면 POI 만 보내기는 거절(지도는 [맵 동기화]가 바꾼다)
    with ROBOT.lock:
        ROBOT.map = "map_new"
    try:
        slim_poi_sync.sync(MAP_ID, IP)
        check("지도 불일치 거절", False, "보내 버림")
    except slim_poi_sync.SyncRefused as e:
        check("지도 불일치 거절", e.code == "map_mismatch", str(e))
    with ROBOT.lock:
        ROBOT.map = MAP
    db = SessionLocal()
    link_name = db.query(SlimMapLink).filter(SlimMapLink.map_id == MAP_ID).first().robot_map_name
    db.close()
    check("불일치여도 연결은 그대로", link_name == MAP, f"{link_name}")

    # 2026-12-07 사고 재현 — slim 지도가 아닌 맵(AutoXing 맵)을 slim 로봇에 [맵 동기화]
    db = SessionLocal()
    ax = RobotMap(area_id=AREA, name="AutoXing 맵 t6", is_active=False); db.add(ax); db.commit()
    db.add(MapPOI(map_id=ax.id, name="W9", x=0, y=0, world_x=9.0, world_y=9.0, angle=0.0, poi_type="waypoint"))
    nb = RobotMap(area_id=AREA, name="묶음 없는 맵 t6", is_active=False); db.add(nb); db.commit()
    db.add(SlimMapLink(map_id=nb.id, robot_map_name="map_nobundle_t6", poi_version=1)); db.commit()
    ax_id, nb_id = ax.id, nb.id
    db.close()
    with ROBOT.lock:
        ver_before, pois_before = ROBOT.poi_version, dict(ROBOT.pois)
    for mid, label in ((ax_id, "연결 없는 맵"), (nb_id, "묶음 없는 맵")):
        db = SessionLocal()
        try:
            map_router.api_sync_overlays_to_robot(mid, {"robot_ip": IP}, db)
            check(f"[맵 동기화] {label} 거절", False, "보내 버림")
        except HTTPException as e:
            check(f"[맵 동기화] {label} 거절", e.status_code == 400 and "not_slim_map" in str(e.detail), f"{e.detail}")
        finally:
            db.close()
    try:
        slim_poi_sync.sync(ax_id, IP)
        check("연결 없는 맵 sync 거절(처음 연결 안 함)", False, "보내 버림")
    except slim_poi_sync.SyncRefused as e:
        check("연결 없는 맵 sync 거절(처음 연결 안 함)", e.code == "not_slim_map", str(e))
    db = SessionLocal()
    ax_link = db.query(SlimMapLink).filter(SlimMapLink.map_id == ax_id).first()
    db.query(SlimMapLink).filter(SlimMapLink.map_id == nb_id).delete()
    db.commit()
    db.close()
    with ROBOT.lock:
        same = ROBOT.poi_version == ver_before and dict(ROBOT.pois) == pois_before
    check("거절 뒤 로봇 POI·연결 그대로", same and ax_link is None, f"{ax_link}")

    # 라우터 — [POI 동기화] 는 slim 분기, [맵 업로드] 는 거절
    db = SessionLocal()
    try:
        r = map_router.api_sync_overlays_to_robot(MAP_ID, {"robot_ip": IP}, db)
        check("[맵 동기화] 라우터(지도 같음) → PUT /rcs/pois", r.get("ok") and r.get("count") == len(POIS), f"{r}")
        try:
            map_router.api_sync_map_to_robot(MAP_ID, {"robot_ip": IP}, db)
            check("[맵 업로드] slim 거절", False, "통과함")
        except HTTPException as e:
            check("[맵 업로드] slim 거절", e.status_code == 400, f"{e.detail}")
    finally:
        db.close()


def t7_capture():
    print("\n[7] [로봇으로 찍기] — poi_capture")
    with ROBOT.lock:
        ROBOT.pose.update(x=1.25, y=-2.5, yaw=0.75)
    db = SessionLocal()
    try:
        r = map_router.api_slim_capture(MAP_ID, {"robot_id": RID, "kind": "charger"}, db)
        check("실측 좌표 그대로", abs(r["worldX"] - 1.25) < 1e-6 and abs(r["worldY"] + 2.5) < 1e-6
              and abs(r["angle"] - 0.75) < 1e-6 and r["robot_map"] == MAP, f"{r}")
        try:
            map_router.api_slim_capture(MAP_ID, {"robot_id": RID, "kind": "rack"}, db)
            check("잘못된 kind 거절", False, "통과함")
        except HTTPException as e:
            check("잘못된 kind 거절", e.status_code == 400, f"{e.detail}")
        with ROBOT.lock:
            ROBOT.map = "map_other"
        try:
            map_router.api_slim_capture(MAP_ID, {"robot_id": RID, "kind": "point"}, db)
            check("다른 지도에서 찍기 거절", False, "통과함")
        except HTTPException as e:
            check("다른 지도에서 찍기 거절", e.status_code == 409 and "map_mismatch" in str(e.detail), f"{e.detail}")
        with ROBOT.lock:
            ROBOT.map = MAP
    finally:
        db.close()


def t8_map_and_screens():
    print("\n[8] 로봇 지도 가져오기 · 맵핑 상태 · 화면 상태")
    from pathlib import Path
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.services import slim_map
    from app.robot_api import robot_live_service

    sd.get_state(IP)                       # 서버에서는 slim_state_poller 가 하는 일
    v = slim_map.robot_map_view(IP)
    check("맵핑 상태 — 지금 지도 이름·크기", v["active_map"] == MAP and v["map"]["width"] == ROBOT.map_w
          and v["pose"] is not None, f"{v}")

    # 같은 구역·같은 로봇 지도 이름으로 연결된 맵(시험 맵) → 그림·원점만 새로 고침, POI 유지
    r = slim_map.import_map(IP, AREA)
    db = SessionLocal()
    rm = db.query(RobotMap).filter(RobotMap.id == r["map_id"]).first()
    n_poi = db.query(MapPOI).filter(MapPOI.map_id == r["map_id"]).count()
    img = Path(__file__).resolve().parent.parent / "BackEnd" / rm.image_url.lstrip("/")
    check("같은 지도 다시 가져오기 = 새로 고침", r["refreshed"] and r["map_id"] == MAP_ID and n_poi == len(POIS),
          f"{r} poi={n_poi}")
    check("원점·해상도 반영, 원점 바뀜 경고", rm.grid_origin_x == -5.0 and rm.grid_resolution == 0.5
          and r["origin_changed"], f"{rm.grid_origin_x} {rm.grid_resolution} {r['message']}")
    check("그림 파일 저장", img.is_file() and img.read_bytes()[1:4] == b"PNG", str(img))
    db.close()
    try:
        img.unlink()
    except Exception:
        pass

    # 새 구역 + 다른 지도 → 새 맵, 그 구역 다른 맵 비활성
    db = SessionLocal()
    a2 = Area(business_id=db.query(Business).first().business_id, name="시험 구역2"); db.add(a2); db.flush()
    old = RobotMap(area_id=a2.area_id, name="AutoXing 맵", is_active=True); db.add(old); db.commit()
    a2_id, old_id = a2.area_id, old.id
    db.close()
    with ROBOT.lock:
        ROBOT.map = "map_b"
    try:
        r2 = slim_map.import_map(IP, a2_id, deactivate_others=True)
    finally:
        with ROBOT.lock:
            ROBOT.map = MAP
    db = SessionLocal()
    old_active = db.query(RobotMap).filter(RobotMap.id == old_id).first().is_active
    link = db.query(SlimMapLink).filter(SlimMapLink.map_id == r2["map_id"]).first()
    if link:
        db.expunge(link)            # 아래 commit 으로 값이 만료되지 않게
    rb = db.query(Robot).filter(Robot.id == RID).first()
    robot_area = rb.area_id
    rb.area_id = str(AREA)          # 뒤 시험을 위해 되돌린다
    db.commit()
    db.close()
    check("지도 준 로봇의 구역 = 가져온 구역", robot_area == str(a2_id) and r2.get("area_set")
          and "구역" in r2["message"], f"{robot_area} {r2['message']}")
    check("새 지도 = 새 맵 + 연결", not r2["refreshed"] and link and link.robot_map_name == "map_b", f"{r2}")
    check("같은 구역 다른 맵 비활성", old_active is False and r2["deactivated"] == [{"id": old_id, "name": "AutoXing 맵"}],
          f"{r2['deactivated']}")
    try:

        for f in (Path(__file__).resolve().parent.parent / "BackEnd" / "static" / "maps").glob("slim_map_b_*.png"):
            f.unlink()
    except Exception:
        pass

    # 로봇 목록 상태(모니터링·로봇 관리) — /rcs/state 캐시로
    item = robot_live_service.fetch_robot_live(IP, "")
    check("로봇 목록 상태 slim", item.get("SLIM") and item["ONLINE"] == "Online"
          and item["RUNSTATE"] in ("IDLE", "CHARGING", "EXECUTING") and item["POWER(%)"] == f"{ROBOT.soc}%",
          f"{item}")

    # 맵 API·위치 WS — 라우터만 붙인 앱(서버 기동 서비스 없이)
    app = FastAPI()
    app.include_router(map_router.router)
    with TestClient(app) as cli:
        maps = cli.get(f"/api/map/areas/{AREA}/maps").json()
        check("맵 목록에 slim_map", any(m.get("slim_map") == MAP for m in maps.get("items", [])), f"{maps}")
        png = cli.get(f"/api/map/slim/{RID}/map.png")
        check("지도 그림 중계", png.status_code == 200 and png.content[1:4] == b"PNG", f"{png.status_code}")
        ms = cli.get(f"/api/map/slim/{RID}/mapping-status")
        check("맵핑 상태 API", ms.status_code == 200 and ms.json().get("active_map") == MAP, ms.text[:200])
        with cli.websocket_connect(f"/api/map/ws/{IP}?topics=/tracked_pose") as ws:
            msg = ws.receive_json()
        with ROBOT.lock:
            px, py = ROBOT.pose["x"], ROBOT.pose["y"]
        check("위치 WS = /tracked_pose 모양", msg.get("topic") == "/tracked_pose"
              and abs(msg["pos"][0] - px) < 0.5 and abs(msg["pos"][1] - py) < 0.5, f"{msg}")


def t9_register():
    """[로봇 등록](IP) — slim 은 /device/info 로 가리고 SN 은 입력값(없으면 slim-<이름>).
    [POI 동기화] 를 하면 로봇 구역이 맵 구역으로 정해진다. 지도 그림 seq 는 문자열도 받는다(화면 캐시용)."""
    print("t9 로봇 등록·구역 지정")
    from fastapi.testclient import TestClient
    from app.main import app
    srv2, _r2 = fake.start(0, SPEEDUP, name="fake-slim-2", map_name=MAP)
    srv3, _r3 = fake.start(0, SPEEDUP, name="fake-slim-2", map_name=MAP)    # 이름이 같은 로봇
    ip2 = f"127.0.0.1:{srv2.server_address[1]}"
    ip3 = f"127.0.0.1:{srv3.server_address[1]}"
    try:
        with TestClient(app) as cli:
            r = cli.post("/api/robots/register-by-ip", params={"ip": ip2})
            j = r.json()
            check("slim 등록 201·이름·모델 자동", r.status_code == 201 and j.get("name") == "fake-slim-2"
                  and j.get("model") == "und_amr_v1", r.text[:200])
            check("SN 비우면 slim-<이름>", j.get("serial_number") == "slim-fake-slim-2", r.text[:200])
            r = cli.post("/api/robots/register-by-ip", params={"ip": ip2})
            check("같은 IP 다시 등록 = 409", r.status_code == 409, r.text[:200])
            r = cli.post("/api/robots/register-by-ip", params={"ip": ip3})
            check("이름 같은 로봇 SN 없이 = 409(SN 안내)", r.status_code == 409 and "SN" in r.text, r.text[:200])
            r = cli.post("/api/robots/register-by-ip", params={"ip": ip3, "sn": "SLIM-T9-3"})
            check("SN 직접 입력으로 등록", r.status_code == 201 and r.json().get("serial_number") == "SLIM-T9-3",
                  r.text[:200])

            db = SessionLocal()
            try:
                rb = db.query(Robot).filter(Robot.ip_address == ip2).first()
                area_before = rb.area_id
            finally:
                db.close()
            check("등록 직후 구역은 비어 있음", area_before is None, f"{area_before}")
            r = cli.post(f"/api/map/maps/{MAP_ID}/sync-overlays", json={"robot_ip": ip2})
            db = SessionLocal()
            try:
                area_after = db.query(Robot).filter(Robot.ip_address == ip2).first().area_id
            finally:
                db.close()
            check("POI 동기화 → 로봇 구역 = 맵 구역", r.status_code == 200 and area_after == str(AREA)
                  and "구역" in r.json().get("message", ""), f"{r.status_code} {area_after} {r.text[:200]}")
            r = cli.post(f"/api/map/maps/{MAP_ID}/sync-overlays", json={"robot_ip": ip2})
            check("두 번째 동기화엔 구역 문구 없음", r.status_code == 200 and "구역" not in r.json().get("message", ""),
                  r.text[:200])
            png = cli.get(f"/api/map/slim/{RID}/map.png", params={"seq": "3-1796613771"})
            check("지도 그림 seq 문자열 허용(화면 캐시용)", png.status_code == 200, f"{png.status_code}")
    finally:
        srv2.shutdown()
        srv3.shutdown()


def _fake_sound() -> dict:
    import urllib.request
    with urllib.request.urlopen(f"http://{IP}/fake/sound", timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


def t10_voice():
    """주행 음성 안내 — AutoXing 때와 같은 콘솔 설정으로 (docs/13 §4-5).
    음원을 로봇에 올리고 config.voice 를 맞춘다. 미리듣기·정지, 주행 중 재생(로봇 판정), 진행 중 설정 변경."""
    print("t10 주행 음성 안내")
    import tempfile
    from pathlib import Path
    from fastapi.testclient import TestClient
    from app.main import app
    from app.routers import settings as st_mod
    from app.services import slim_voice
    orig = st_mod._SETTINGS_PATH
    st_mod._SETTINGS_PATH = Path(tempfile.mkdtemp()) / "system_settings.json"   # 실제 설정 파일을 건드리지 않는다
    lg01 = slim_voice.STATIC_DIR / "audio" / "lg" / "01_moving.mp3"
    try:
        with TestClient(app) as cli:
            r = cli.patch("/api/settings/voice", json={"enabled": True, "volume": 70, "interval_sec": 4,
                                                       "audio_choice": "/static/audio/lg/01_moving.mp3"})
            check("콘솔 음성 설정 저장", r.status_code == 200, r.text[:200])
            slim_voice.sync(IP, sd.get_state(IP))
            fs = _fake_sound()
            check("음원을 로봇에 올림", fs["files"].get("01_moving") == lg01.stat().st_size, f"{fs['files']}")
            want = {"enabled": True, "sound": "01_moving", "interval_s": 4.0, "stop_delay_s": 3.0, "volume": 70}
            check("안내 설정 = 콘솔 설정", fs["voice"] == want, f"{fs['voice']}")
            check("다시 맞추면 할 일 없음", slim_voice.sync(IP, sd.get_state(IP)) == "")

            r = cli.post(f"/api/robots/voice/test/{IP}", json={"volume": 55})
            last = (_fake_sound()["log"] or [{}])[-1]
            check("[미리듣기] = 한 번 재생", r.status_code == 200 and last.get("name") == "01_moving"
                  and last.get("volume") == 55, f"{r.status_code} {r.text[:150]} {last}")
            r = cli.post(f"/api/robots/voice/stop/{IP}")
            last = (_fake_sound()["log"] or [{}])[-1]
            check("[정지] = 소리 끄기", r.status_code == 200 and last.get("stop") is True, f"{r.text[:150]} {last}")

            pose = (sd.get_state(IP) or {}).get("pose") or {"x": 0, "y": 0}
            far = max(("J1", "J2", "충전소1"),
                      key=lambda n: math.hypot(POIS[n][1] - pose["x"], POIS[n][2] - pose["y"]))
            cid = sd.send_cmd(IP, "goto", {"to": far})
            playing = wait(lambda: ((sd.get_state(IP) or {}).get("sound") or {}).get("playing") is True, 10)
            check("주행 중 안내 재생(로봇이 판정)", playing)
            cli.patch("/api/settings/voice", json={"enabled": False})
            slim_voice.sync(IP, sd.get_state(IP))          # 진행 중 명령이 있어도 config 는 받는다
            st = sd.get_state(IP) or {}
            check("주행 중 끄기 → 바로 꺼짐", (st.get("sound") or {}).get("playing") is False
                  and ((st.get("sound") or {}).get("voice") or {}).get("enabled") is False, f"{st.get('sound')}")
            try:
                sd.wait_cmd(IP, cid, 30)
            except sd.SlimError:
                pass

            cli.patch("/api/settings/voice", json={"audio_choice": "builtin:3512069"})
            d = slim_voice.desired()
            check("내장 음성 골랐으면 slim 은 LG 01", d is not None and d[0]["sound"] == "01_moving", f"{d and d[0]}")
            cli.patch("/api/settings/voice", json={"audio_choice": "/static/audio/lg/01_이동중입니다.mp3"})
            d = slim_voice.desired()
            slim_voice.sync(IP, sd.get_state(IP))
            check("한글 파일 이름 → 해시 이름으로 올림", d is not None and d[0]["sound"].startswith("s_")
                  and d[0]["sound"] in _fake_sound()["files"], f"{d and d[0]}")
            check("밖으로 나가는 경로는 거부", slim_voice._resolve("/static/../app/main.py") is None)
    finally:
        st_mod._SETTINGS_PATH = orig


def t11_map_sync():
    print("\n[11] 지도 원본 = 관제 — 맵핑 저장·지도 묶음·[맵 동기화]")
    from app.models.slim import SlimMapBundle
    from app.services import slim_map
    db = SessionLocal()
    a3 = Area(business_id=db.query(Business).first().business_id, name="시험 구역3"); db.add(a3); db.commit()
    A3 = a3.area_id
    db.close()
    srv2, robot2 = fake.start(0, SPEEDUP, map_name=MAP, name="fake-slim-2")
    ip2 = f"127.0.0.1:{srv2.server_address[1]}"
    try:
        db = SessionLocal()
        try:
            map_router.api_slim_mapping(RID, {"action": "start"}, db)
            check("맵핑 시작 → 로봇 지도 없음", sd.get_state(IP)["map"] is None)
            try:
                map_router.api_slim_mapping(RID, {"action": "save", "name": "map_t11"}, db)
                check("구역 없이 저장 거절", False, "통과함")
            except HTTPException as e:
                check("구역 없이 저장 거절", e.status_code == 400, f"{e.detail}")
            r = map_router.api_slim_mapping(RID, {"action": "save", "name": "map_t11", "area_id": A3}, db)
            m2 = r["import"]["map_id"]
            check("저장 → 이 구역 맵으로 가져옴 + 묶음", r["import"]["bundle"] and not r["import"]["refreshed"],
                  f"{r}")
            try:
                map_router.api_slim_mapping(RID, {"action": "save", "name": "map_t11", "area_id": A3}, db)
                check("관제에 있는 이름으로 저장 거절", False, "통과함")
            except HTTPException as e:
                check("관제에 있는 이름으로 저장 거절", e.status_code == 409 and "map_exists" in str(e.detail),
                      f"{e.detail}")
            map_router.api_slim_mapping(RID, {"action": "stop"}, db)
        finally:
            db.close()
        db = SessionLocal()
        row = db.query(SlimMapBundle).filter(SlimMapBundle.name == "map_t11").first()
        with ROBOT.lock:
            robot_sha = fake.bundle_sha256(ROBOT.maps["map_t11"])
        check("묶음 보관 — 지문·파일", row and row.sha256 == robot_sha
              and str(slim_map.BUNDLE_DIR) in row.path and __import__("os").path.isfile(row.path),
              f"{row and row.path}")
        db.add(MapPOI(map_id=m2, name="충전소9", x=0, y=0, world_x=1.0, world_y=2.0, angle=0.0,
                      poi_type="charging"))
        db.commit()
        db.close()

        # 로봇 1 — 다른 지도로 돌려 둔 뒤 [맵 동기화]: 묶음은 이미 있음 → use_map + POI
        sd.use_map(IP, MAP, timeout=10)
        db = SessionLocal()
        try:
            r = map_router.api_sync_overlays_to_robot(m2, {"robot_ip": IP}, db)
        finally:
            db.close()
        st = sd.get_state(IP)
        with ROBOT.lock:
            pois = dict(ROBOT.pois)
        check("[맵 동기화] 지도 바꿈 + POI", r.get("map_changed") and st["map"] == "map_t11"
              and "충전소9" in pois and st["poi_version"] == f"m{m2}-v1" and "보냄(" not in r["message"],
              r.get("message"))
        db = SessionLocal()
        robot_area = db.query(Robot).filter(Robot.id == RID).first().area_id
        db.close()
        check("[맵 동기화] 로봇 구역 = 맵 구역", robot_area == str(A3), f"{robot_area}")

        # 로봇 2 — 묶음이 없다 → 보냄 → use_map → POI
        r2 = slim_map.push_map(m2, ip2)
        with robot2.lock:
            sha2 = fake.bundle_sha256(robot2.maps.get("map_t11", {})) if "map_t11" in robot2.maps else None
            map2 = robot2.map
        check("다른 로봇에 지도 묶음 보냄", sha2 == robot_sha and map2 == "map_t11" and "보냄(" in r2["message"],
              r2["message"])
        r3 = slim_map.push_map(m2, ip2)
        check("같으면 POI 만", not r3["map_changed"] and "보냄(" not in r3["message"], r3["message"])

        # 렉을 든 로봇에는 지도를 바꾸지 않는다
        sd.use_map(ip2, MAP, timeout=10)
        with robot2.lock:
            robot2.carrying, robot2.lift = True, "top"
        try:
            slim_map.push_map(m2, ip2)
            check("렉 든 로봇 지도 바꾸기 거절", False, "통과함")
        except slim_poi_sync.SyncRefused as e:
            check("렉 든 로봇 지도 바꾸기 거절", e.code == "bad_state", str(e))
    finally:
        srv2.shutdown()
        sd.use_map(IP, MAP, timeout=10)
        slim_poi_sync.sync(MAP_ID, IP)
        db = SessionLocal()
        db.query(Robot).filter(Robot.id == RID).first().area_id = str(AREA)
        db.commit()
        db.close()


def t12_console_manual():
    """콘솔 원격 제어 (2026-12-07) — 단일 이동(goto via)·정지·충전소 복귀(charge)·주행 설정(config speed/zone)."""
    print("t12 콘솔 원격 제어 (slim)")
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as cli:
        r = cli.get(f"/api/dispatch/robot/{RID}/slim/drive")
        b = r.json()
        check("설정 읽기 = 로봇 config", r.status_code == 200 and b.get("zone", {}).get("red_m") == 1.0
              and b.get("speed") is not None, r.text[:200])
        r = cli.put(f"/api/dispatch/robot/{RID}/slim/drive", json={"speed": 0.6, "zone": {"red_m": 0.8, "slow_v": 0.3}})
        with ROBOT.lock:
            got = (ROBOT.speed, ROBOT.zone_cfg.get("red_m"), ROBOT.zone_cfg.get("slow_v"), ROBOT.zone_cfg.get("yellow_m"))
        check("설정 쓰기 → 로봇 config 명령", r.status_code == 200 and got == (0.6, 0.8, 0.3, 3.0)
              and r.json().get("zone", {}).get("red_m") == 0.8, f"{r.status_code} {got} {r.text[:150]}")
        r = cli.put(f"/api/dispatch/robot/{RID}/slim/drive", json={"zone": {"red_m": 4.0}})
        check("로봇이 거절하면 400 (red ≥ yellow)", r.status_code == 400 and "yellow" in r.text, f"{r.status_code} {r.text[:150]}")
        r = cli.get("/api/dispatch/robot/999999/slim/drive")
        check("slim 아닌 로봇 404", r.status_code == 404, str(r.status_code))
        cli.put(f"/api/dispatch/robot/{RID}/slim/drive", json={"speed": 0.45, "zone": {"red_m": 1.0, "slow_v": 0.25}})

        # 단일 이동 — 경유지 경유
        n0 = log_len()
        r = cli.post("/api/dispatch/goto", json={"robot_id": RID, "poi_id": PID["J2"], "mode": "route"})
        check("단일 이동 접수", r.status_code == 200, r.text[:200])
        check("단일 이동 끝", wait(lambda: not ds.goto_status(RID)["running"], 30), str(ds.goto_status(RID)))
        st = ds.goto_status(RID)
        check("결과 = 도착", (st.get("last") or {}).get("ok") is True, f"{st}")
        with ROBOT.lock:
            gos = [e["data"] for e in ROBOT.log[n0:] if e["type"] == "goto"]
        check("goto(J2) 를 경유지 이름 목록과 함께", len(gos) == 1 and gos[0]["to"] == "J2"
              and isinstance(gos[0].get("via"), list), f"{gos}")
        # 직행 + 바로 정지
        n0 = log_len()
        r = cli.post("/api/dispatch/goto", json={"robot_id": RID, "poi_id": PID["충전소1"], "mode": "direct"})
        check("직행 접수", r.status_code == 200, r.text[:200])
        wait(lambda: robot_active()[0] == "goto", 10)
        r2 = cli.post("/api/dispatch/goto", json={"robot_id": RID, "poi_id": PID["J1"], "mode": "direct"})
        check("이동 중 또 누르면 거절", r2.status_code == 409, r2.text[:150])
        cli.post("/api/dispatch/goto/stop", json={"robot_id": RID})
        check("정지 → 끝", wait(lambda: not ds.goto_status(RID)["running"], 15), str(ds.goto_status(RID)))
        st = ds.goto_status(RID)
        with ROBOT.lock:
            kinds = [e["type"] for e in ROBOT.log[n0:]]
            gos = [e["data"] for e in ROBOT.log[n0:] if e["type"] == "goto"]
        check("정지 = 그 명령 cancel", "cancel" in kinds and (st.get("last") or {}).get("message") == "정지함", f"{kinds} {st}")
        check("직행 = via 없음", gos and gos[0].get("via") == [], f"{gos}")

        # 충전소 복귀
        n0 = log_len()
        r = cli.post(f"/api/robots/remote/dock/{IP}")
        check("충전소 복귀 접수(slim)", r.status_code == 200 and "slim" in r.text, f"{r.status_code} {r.text[:150]}")
        check("도킹 완료", wait(lambda: ROBOT.charging, 30), str(robot_active()))
        check("명령 = charge(충전소1)", "charge(충전소1)" in log_types(n0), f"{log_types(n0)}")

        # 화면
        html = cli.get("/api/dispatch/console").text
        check("콘솔: slim 설정 칸 · 현장 검증 패널 숨김 · 작업지점 타일 표시",
              'id="rc-slim-zone-sec"' in html and 'id="ft-panel" style="display:none"' in html
              and '<div id="grid-wrap"><div' in html, "")
        rob = next((x for x in cli.get("/api/dispatch/console/status").json()["robots"] if x.get("robot_id") == RID), {})
        check("콘솔 상태에 zone_m", "zone_m" in rob, f"{list(rob)[:30]}")


def main():
    t0 = time.time()
    for t in (t1_normal, t2_rack_missing, t3_divert_on_return, t4_force_clear_with_rack, t5_force_clear_empty,
              t6_poi_sync, t7_capture, t8_map_and_screens, t9_register, t10_voice, t11_map_sync,
              t12_console_manual):
        try:
            t()
        except Exception:
            global _failed
            _failed += 1
            print(f"  FAIL  {t.__name__} 예외\n{traceback.format_exc()}")
        wait(idle, 15)
    print(f"\n결과: {_passed} 통과 / {_failed} 실패  ({time.time() - t0:.1f}초)")
    SRV.shutdown()
    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
