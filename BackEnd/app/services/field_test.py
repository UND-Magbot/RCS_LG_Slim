"""
현장 검증 버튼 2개 (2026-11-25, 배차 콘솔 본문)

## 무엇
- 버튼 1: 충전소 복귀(경유지 경유) → 도킹까지 — **이동만** (2026-11-25 사용자: Job·Place 는 경로 이동만)
- 버튼 3·4: 기구 동작 명령 — **아직 명령어 준비 중, 기록만** (2026-11-25 추가, 이름은 설정에서)
- 버튼 2: 설정에서 골라 둔 포인트로 이동 (기존 "단일 이동" goto_poi 그대로 사용)
- 버튼 이름 · 대상 로봇 · 버튼 2 목적지 · 대기 시간은 `static/field_test.json` 에 저장
  (서버마다 다른 값이라 git 에 넣지 않는다)

## 설비 명령
- 아직 명령어가 정해지지 않았다 → `equipment_command()` 는 **기록만 남기는 빈 자리**.
  명령이 정해지면 이 함수만 채우면 된다.

## 왜 기존 충전소 복귀(/remote/dock)를 그대로 부르지 않나
- 그 엔드포인트는 도킹 명령(charge)을 보내고 **끝을 기다리지 않는다**. 버튼 1 은
  "도킹이 끝난 뒤" 2~3초를 세야 하므로 charge 이동의 완료(succeeded)까지 봐야 한다.
- 현장에서 검증된 엔드포인트를 고치지 않으려고, 같은 순서(접근점 → 도착 확인 → charge)를
  여기서 따로 돈다. 충전소 찾는 규칙도 그 엔드포인트와 같다(로봇 지정 충전소 → 구역 맵 → 아무거나).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_PATH = Path(__file__).resolve().parent.parent.parent / "static" / "field_test.json"

DEFAULTS = {
    "robot_id": None,          # 대상 로봇 (None 이면 첫 번째 사용 중 로봇)
    "b1_label": "충전소 복귀 + 설비 명령",
    "b2_label": "지정 위치로 이동",
    "b2_poi_id": None,         # 버튼 2 목적지 (맵 편집에서 찍은 포인트)
    "b2_poi_name": None,       # 그 포인트 이름 — 맵을 저장하면 POI 번호가 새로 매겨지므로 이름으로 다시 찾는다
    "b2_mode": "route",        # route(경유지 경유) | direct(직행)
    "delay_sec": 2.5,          # (안 씀) 예전 버튼 1 의 도킹 후 대기 — 설정 파일 호환용으로만 남김
    "b3_label": "기구 동작 1", # 버튼 3·4 — 기구 동작 명령(준비 중). 이름만 바꿀 수 있다
    "b4_label": "기구 동작 2",
    "conv_duration_ms": 12000, # 버튼 3·4 컨베이어 동작 시간(ms) — ✎ 설정에서 바꾼다 (2026-11-25 10000 → 12000)
    "conv_power": 25,          # 버튼 3·4 컨베이어 출력 — ✎ 설정에서 바꾼다
    "show_grid": False,        # 콘솔 본문에 작업지점 타일(자재실·EOL)을 같이 보일지
}

MOVE_TIMEOUT = 300     # 접근 이동 최대 대기(초) — /remote/dock 과 같은 값
CHARGE_TIMEOUT = 180   # 도킹(charge) 이동 최대 대기(초)
POLL_SEC = 1.0

_lock = threading.Lock()
_jobs: dict[int, dict] = {}            # robot_id → 버튼 1 진행 상태
_cancel: dict[int, threading.Event] = {}


# ── 설정 ────────────────────────────────────────────────────

def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        if _PATH.exists():
            saved = json.loads(_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg.update({k: v for k, v in saved.items() if k in DEFAULTS})
    except Exception as e:
        logger.warning(f"[field-test] 설정 읽기 실패(기본값 사용): {e}")
    return cfg


def save(patch: dict) -> dict:
    cfg = load()
    for k, v in patch.items():
        if k not in DEFAULTS:
            continue
        if k in ("b1_label", "b2_label", "b3_label", "b4_label"):
            v = (str(v or "").strip() or DEFAULTS[k])[:40]
        elif k == "conv_duration_ms":
            v = int(max(CONV_MIN_MS, min(CONV_MAX_MS, float(v))))
        elif k == "conv_power":
            v = int(max(CONV_MIN_POWER, min(CONV_MAX_POWER, float(v))))
        elif k == "delay_sec":
            v = max(0.0, min(10.0, float(v)))
        elif k == "b2_mode":
            v = v if v in ("route", "direct") else "route"
        elif k in ("robot_id", "b2_poi_id"):
            v = int(v) if v not in (None, "") else None
        elif k == "show_grid":
            v = bool(v)
        elif k == "b2_poi_name":
            continue            # 이름은 아래에서 b2_poi_id 로부터 채운다(화면이 보낸 값은 쓰지 않음)
        cfg[k] = v
    if "b2_poi_id" in patch:
        cfg["b2_poi_name"] = _poi_name(cfg["b2_poi_id"])
    _PATH.parent.mkdir(parents=True, exist_ok=True)
    _PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(f"[field-test] 설정 저장: {cfg}")
    return cfg


def _poi_name(poi_id: Optional[int]) -> Optional[str]:
    if not poi_id:
        return None
    from app.database import SessionLocal
    from app.models.map import MapPOI
    db = SessionLocal()
    try:
        p = db.query(MapPOI).filter(MapPOI.id == int(poi_id)).first()
        return p.name if p else None
    finally:
        db.close()


def resolve_b2_poi(cfg: dict, robot_id: Optional[int]) -> Optional[int]:
    """버튼 2 목적지의 **지금** POI 번호.

    ★ 2026-11-25 — 맵 편집에서 [저장]하면 POI 를 지우고 새로 넣어 번호가 바뀐다
      (T1: 2021 → 2035). 번호만 저장해 두면 저장할 때마다 버튼 2 목적지가 사라진다.
      → 번호가 살아 있으면 그대로, 없으면 **로봇 구역 최신 맵에서 같은 이름**으로 찾는다.
    """
    from app.database import SessionLocal
    from app.models.map import MapPOI, RobotMap
    from app.models.robot import Robot
    pid, name = cfg.get("b2_poi_id"), cfg.get("b2_poi_name")
    db = SessionLocal()
    try:
        if pid:
            p = db.query(MapPOI).filter(MapPOI.id == int(pid), MapPOI.is_active == True).first()
            if p:
                return p.id
        if not name or robot_id is None:
            return None
        robot = db.query(Robot).filter(Robot.id == robot_id).first()
        if not robot or not robot.area_id:
            return None
        m = db.query(RobotMap).filter(RobotMap.area_id == int(robot.area_id),
                                      RobotMap.is_active == True).order_by(RobotMap.id.desc()).first()
        if not m:
            return None
        p = db.query(MapPOI).filter(MapPOI.map_id == m.id, MapPOI.name == name,
                                    MapPOI.is_active == True).first()
        return p.id if p else None
    finally:
        db.close()


# ── 설비 명령 자리 ───────────────────────────────────────────

# ── 기구(컨베이어) 명령 (2026-11-25 사용자 제공) ─────────────────────
#   버튼 3 (Input)  : POST http://<로봇>:8090/conveyor/motor  {"action":"in","axis":"conv","duration_ms":10000,"power":25}
#                     (2026-11-25 5000 → 10000 ms, 사용자 지시)
#   버튼 4 (Output) : 같은 경로 {"action":"out", ...} — 사용자 확인(2026-11-25): in = Input, out = Output,
#                     stop 은 쓰지 않는다. 시간·출력은 Input 과 같게(10000 ms · 25).
#     (처음 받은 주소 10.20.30.103/motor 는 로봇 안쪽 망이라 RC1 서버에서 닿지 않았다 — ping·80 실패 실측)
#   {ip} 는 대상 로봇 IP 로 바뀐다. 명령을 바꾸려면 여기만 고치면 된다.
#
# ★ 2026-11-26 명령 변경(사용자 제공) — 매거진(MGZ) 시퀀스. 시간·출력은 로봇 쪽 시퀀스가 정한다:
#   MGZ IN : 클램프 open → 컨베이어 IN 12초 → 클램프 close   {"action":"in","axis":"mgz"}
#   MGZ OUT: 클램프 open → 컨베이어 OUT 12초                  {"action":"out","axis":"mgz"}
#   → 본문은 받은 그대로 보낸다(duration_ms·power 안 붙임). 콘솔의 시간·출력 설정 칸은 뺐다.
EQUIP_COMMANDS = {
    3: {"url": "http://{ip}:8090/conveyor/motor", "body": {"action": "in", "axis": "mgz"}},
    4: {"url": "http://{ip}:8090/conveyor/motor", "body": {"action": "out", "axis": "mgz"}},
}
# 시퀀스가 도는 동안(약 12초 + 클램프) 로봇을 움직이지 않게 Job·Place 를 막는 시간(초).
#   로봇 API 가 시퀀스 끝까지 기다렸다 답하는지, 바로 답하는지 모르므로 보낸 시각부터 센다.
EQUIP_BUSY_SEC = 16
CONV_MIN_MS = 500      # 설정 허용 범위 — 0 이나 실수로 큰 값이 들어가지 않게
CONV_MAX_MS = 60000
CONV_MIN_POWER = 1     # 출력 범위 — 컨베이어 쪽 상한 미확인, 0~100 단위로 가정 [추정]
CONV_MAX_POWER = 100
EQUIP_TIMEOUT = 30     # 초. 시퀀스(12초+클램프)가 끝날 때 답하는 경우까지 감안


def equipment_command(robot_id: int, ip: str, button: int) -> str:
    """기구 동작 명령 (버튼 3·4). 로봇 바퀴는 움직이지 않는다 — 컨베이어만.

    실패(접속 실패·HTTP 400 이상)면 예외를 올린다 → 화면 상태 줄에 "실패: …".
    돌려주는 문자열은 설정 모드(?edit=1) 상태 줄에 뜬다(보기 모드에는 "완료"만).
    """
    import requests
    cmd = EQUIP_COMMANDS.get(button)
    if not cmd:
        raise RuntimeError(f"버튼 {button} 명령이 정해지지 않았습니다")
    url = cmd["url"].format(ip=ip)
    body = dict(cmd["body"])
    logger.info(f"[field-test] 기구 동작 {button} 전송 — robot={robot_id} POST {url} {body}")
    r = requests.post(url, json=body, timeout=EQUIP_TIMEOUT)
    text = (r.text or "").strip().replace("\n", " ")[:120]
    logger.info(f"[field-test] 기구 동작 {button} 응답 HTTP {r.status_code} {text}")
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code} {text}")
    return f"전송 완료 (HTTP {r.status_code}) {text}"


_eq: dict[int, dict] = {}       # robot_id → 마지막 기구 동작 {button, result, error, at}


def run_equip(robot_id: int, button: int) -> tuple[bool, str]:
    """버튼 3·4 — 기구 동작. 로봇을 움직이지 않는다.

    ★ 로봇이 이동 중(버튼 1·2·배차·충전소 복귀)이면 거부한다 — 달리는 중에 기구를 움직이지 않게.
    """
    from app.services import dispatch_service as ds
    if button not in (3, 4):
        return False, "button 은 3 또는 4"
    robot = ds._load_robot(robot_id)
    if not robot or not robot.ip_address:
        return False, "로봇 정보 없음 또는 IP 미설정"
    # slim 거절 — 기구 동작 명령(EQUIP_COMMANDS)은 AutoXing 로봇 API 다. slim 은 /rcs/* 만 가진다(docs/13)
    from app.services import slim_robots
    if slim_robots.is_slim_model(robot.model):
        return False, "slim 로봇은 현장 검증 기구 동작을 지원하지 않습니다 — AutoXing 전용 명령입니다(docs/13)"
    why = _busy_reason(robot_id)
    if why:
        return False, f"이동 중에는 기구 동작을 할 수 없습니다 — {why}"
    sent = time.time()
    with _lock:   # 보내는 순간부터 Job·Place 를 막는다 (응답을 기다리는 동안 포함)
        _eq[robot_id] = {"button": button, "result": "전송 중", "error": None, "at": sent, "sent": sent}
    try:
        msg = equipment_command(robot_id, robot.ip_address, button)
        rec = {"button": button, "result": msg, "error": None, "at": time.time(), "sent": sent}
    except Exception as e:
        logger.exception(f"[field-test] 기구 동작 {button} 실패 robot={robot_id}")
        rec = {"button": button, "result": None, "error": str(e), "at": time.time(), "sent": None}
    with _lock:
        _eq[robot_id] = rec
    return (rec["error"] is None), (rec["error"] or "ok")


# ── 상태 ────────────────────────────────────────────────────

def status(robot_id: Optional[int]) -> dict:
    from app.services import dispatch_service
    out = {"robot_id": robot_id, "b1": None, "b2": None, "eq": None}
    if robot_id is None:
        return out
    with _lock:
        j = _jobs.get(robot_id)
        out["b1"] = dict(j) if j else None
        e = _eq.get(robot_id)
        out["eq"] = dict(e) if e else None
    g = dispatch_service.goto_status(robot_id)
    out["b2"] = g if g.get("running") else None
    return out


def _set(robot_id: int, **kw) -> None:
    with _lock:
        if robot_id in _jobs:
            _jobs[robot_id].update(kw, updated=time.time())


def _busy_reason(robot_id: int) -> Optional[str]:
    """다른 동작이 이 로봇을 몰고 있으면 이유를 돌려준다."""
    from app.services import dispatch_service as ds
    with _lock:   # 버튼 1 자신이 수동 이동 표시를 걸므로 먼저 본다 (안내 문구가 정확하게)
        j = _jobs.get(robot_id)
        if j and not j.get("done"):
            return "버튼 1 이 진행 중입니다"
        e = _eq.get(robot_id)
        if e and e.get("sent") and time.time() - e["sent"] < EQUIP_BUSY_SEC:
            left = int(EQUIP_BUSY_SEC - (time.time() - e["sent"])) + 1
            return f"기구 동작 중입니다 (약 {left}초 뒤 가능)"
    with ds._workers_lock:
        w = ds._workers.get(robot_id)
        if w is not None and (w.thread is None or w.thread.is_alive()):
            return "진행 중인 배차가 있습니다. 먼저 종료하세요"
    with ds._goto_lock:
        if robot_id in ds._goto:
            return "단일 이동(버튼 2)이 진행 중입니다"
    with ds._manual_move_lock:
        if robot_id in ds._manual_move_robots:
            return "다른 수동 이동(충전소 복귀 등)이 진행 중입니다"
    return None


# ── 버튼 1 ──────────────────────────────────────────────────

def _find_charger(robot_id: int):
    """충전소 POI + 접근점(<충전소>-1). /remote/dock 과 같은 규칙."""
    from app.database import SessionLocal
    from app.models.robot import Robot
    from app.models.map import MapPOI, RobotMap
    db = SessionLocal()
    try:
        robot = db.query(Robot).filter(Robot.id == robot_id).first()
        q = db.query(MapPOI).filter(MapPOI.poi_type == "charging", MapPOI.is_active == True)
        if robot and robot.charging_id:
            charger = db.query(MapPOI).filter(MapPOI.id == robot.charging_id).first()
        elif robot and robot.area_id:
            m = db.query(RobotMap).filter(RobotMap.area_id == int(robot.area_id),
                                          RobotMap.is_active == True).order_by(RobotMap.id.desc()).first()
            charger = q.filter(MapPOI.map_id == m.id).first() if m else q.first()
        else:
            charger = q.first()
        if not charger or charger.world_x is None or charger.world_y is None:
            return None, None
        c = (charger.name, charger.world_x, charger.world_y, charger.angle or 0)
        ap = db.query(MapPOI).filter(MapPOI.map_id == charger.map_id,
                                     MapPOI.name == f"{charger.name}-1",
                                     MapPOI.is_active == True).first()
        a = None
        if ap and ap.world_x is not None and ap.world_y is not None:
            a = (ap.name, ap.world_x, ap.world_y, ap.angle if ap.angle is not None else c[3])
        return c, a
    finally:
        db.close()


def run_b1(robot_id: int) -> tuple[bool, str]:
    from app.services import dispatch_service as ds
    robot = ds._load_robot(robot_id)
    if not robot or not robot.ip_address:
        return False, "로봇 정보 없음 또는 IP 미설정"
    if not robot.is_active:
        return False, "비활성 로봇"
    # slim 거절 — 버튼 1(충전소 접근·charge 도킹)은 AutoXing 이동 경로다.
    # slim 은 로봇이 스스로 후진 도킹하는 `charge` 명령이며, 이 버튼에는 아직 연결하지 않았다(docs/13)
    from app.services import slim_robots
    if slim_robots.is_slim_model(robot.model):
        return False, "slim 로봇은 현장 검증 버튼 1(충전소 도킹)을 아직 지원하지 않습니다 — 배송(R→J) 호출만 지원"
    why = _busy_reason(robot_id)
    if why:
        return False, why
    charger, approach = _find_charger(robot_id)
    if not charger:
        return False, "충전소 POI를 찾을 수 없습니다 (로봇 관리 [정보]에서 충전소 지정)"
    ds.cancel_followup(robot_id, "현장 검증 버튼 1")
    ev = threading.Event()
    with _lock:
        _cancel[robot_id] = ev
        _jobs[robot_id] = {"phase": "준비", "error": None, "done": False,
                           "charger": charger[0], "started": time.time(), "updated": time.time()}
    t = threading.Thread(target=_b1_worker, args=(robot_id, robot.ip_address, charger, approach, ev),
                         name=f"field-b1-{robot_id}", daemon=True)
    t.start()
    return True, "ok"


def _wait_move(ip: str, move_id, timeout: float, ev: threading.Event) -> str:
    from app.services import jack_service as js
    if move_id is None:
        return "no-id"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ev.is_set():
            return "stopped"
        try:
            st = js.robot_get(ip, f"/chassis/moves/{move_id}").get("state", "")
        except Exception as e:
            logger.warning(f"[field-test] 이동 상태 조회 실패(재시도) {ip}: {e}")
            st = ""
        if st in ("succeeded", "failed", "cancelled"):
            return st
        time.sleep(POLL_SEC)
    return "timeout"


# ── 도킹 멈춤 자동 재시도 (2026-11-26) ─────────────────────────────
#   RC1 실측: 도킹 9번 중 1번, 충전기 앞 약 26 cm 에서 충전기를 못 찾고(/planning_state charger_pose 0,0)
#   3분 넘게 그대로 서 있었다. 손으로 1 m 이상 빼고 다시 시키면 들어갔다.
#   → 도킹 중 STALL_SEC 동안 위치·방향이 거의 안 변하면 실패로 보고:
#     도킹 취소 → C1-2(충전소 정면 1.28 m)로 전진 → C1-1 로 복귀 → 도킹 다시 (최대 DOCK_RETRY 번)
#   C1-1 만으로는 안 된다 — 멈춘 자리가 C1-1 에서 14 cm 라 같은 판단을 반복한다.
#   정상 도킹(9~27초)은 계속 움직이거나 제자리 회전(방향 변화)을 하므로 걸리지 않는다.
STALL_SEC = 10.0       # 이만큼 안 움직이면 멈춘 것으로 본다
STALL_POS_M = 0.03     # 이 안의 위치 변화는 '안 움직임'
STALL_ORI_DEG = 3.0    # 이 안의 방향 변화는 '안 움직임'
DOCK_RETRY = 2         # 다시 시도 횟수


def _read_pose(ip: str):
    """(x, y, ori rad) — 못 읽으면 None. 로봇에 읽기만 한다."""
    try:
        from app.routers.map import _read_tracked_pose
        p = _read_tracked_pose(ip, timeout=2.0)
        if p:
            return float(p["position"][0]), float(p["position"][1]), float(p.get("ori", 0.0))
    except Exception:
        pass
    return None


def _wait_charge(ip: str, move_id, timeout: float, ev: threading.Event) -> str:
    """도킹(charge) 이동 대기. 끝 상태 또는 'stalled'(멈춤) · 'stopped' · 'timeout'."""
    import math
    from app.services import jack_service as js
    if move_id is None:
        return "no-id"
    deadline = time.time() + timeout
    ref, ref_t = None, time.time()          # 마지막으로 '움직였다'고 본 자세와 시각
    while time.time() < deadline:
        if ev.is_set():
            return "stopped"
        try:
            st = js.robot_get(ip, f"/chassis/moves/{move_id}").get("state", "")
        except Exception as e:
            logger.warning(f"[field-test] 도킹 상태 조회 실패(재시도) {ip}: {e}")
            st = ""
        if st in ("succeeded", "failed", "cancelled"):
            return st
        p = _read_pose(ip)
        if p is not None:
            if ref is None:
                ref, ref_t = p, time.time()
            else:
                dpos = math.hypot(p[0] - ref[0], p[1] - ref[1])
                dori = abs(math.degrees(math.atan2(math.sin(p[2] - ref[2]), math.cos(p[2] - ref[2]))))
                if dpos > STALL_POS_M or dori > STALL_ORI_DEG:
                    ref, ref_t = p, time.time()
                elif time.time() - ref_t >= STALL_SEC:
                    logger.warning(f"[field-test] 도킹 멈춤 감지 {ip} — {STALL_SEC:g}초 동안 "
                                   f"위치 ({p[0]:.2f}, {p[1]:.2f}) 그대로")
                    return "stalled"
        time.sleep(POLL_SEC)
    return "timeout"


def _find_exit(charger):
    """충전소 정면 출입 경유지 `<충전소>-2` (x, y). 없으면 None."""
    from app.database import SessionLocal
    from app.models.map import MapPOI
    db = SessionLocal()
    try:
        c = db.query(MapPOI).filter(MapPOI.name == charger[0], MapPOI.poi_type == "charging",
                                    MapPOI.is_active == True).first()
        if not c:
            return None
        p = db.query(MapPOI).filter(MapPOI.map_id == c.map_id, MapPOI.name == f"{charger[0]}-2",
                                    MapPOI.is_active == True).first()
        return (p.world_x, p.world_y) if p and p.world_x is not None else None
    finally:
        db.close()


def _b1_worker(robot_id: int, ip: str, charger, approach, ev: threading.Event) -> None:
    from app.services import dispatch_service as ds
    from app.services import jack_service as js
    # 이 스레드가 도는 동안 로봇은 움직인다 → 배차가 이 로봇을 가용으로 잡지 않게 한다
    ds.manual_move_begin(robot_id, "현장 검증 버튼 1")
    try:
        js._stop_flags.pop(ip, None)
        tgt = approach or charger
        # 2026-11-25 — 접근 이동도 경유지(W)를 따른다 (사용자: "Job 눌렀을 때 경유지 안 찍고 간다").
        #   버튼 2 와 같은 경로 계산(waypoint_route.plan). 예: T1 → W2 → W1 → C1-2 → C1-1.
        #   경로를 못 만들거나 코앞이면 종전처럼 standard 한 번.
        move_type, extra = "standard", {}
        try:
            from app.services import waypoint_route
            xy = ds._current_xy(ip)
            robot = ds._load_robot(robot_id)
            area_id = int(robot.area_id) if (robot and robot.area_id) else None
            if xy is not None:
                move_type, extra = waypoint_route.plan(area_id, xy[0], xy[1], tgt[1], tgt[2])
        except Exception as e:
            logger.warning(f"[field-test] 버튼 1 경유지 경로 계산 실패 — 직행: {e}")
            move_type, extra = "standard", {}
        _set(robot_id, phase=f"충전소로 이동 중 ({tgt[0]}"
                            + (", 경유지 경유)" if extra.get("route_coordinates") else ")"))
        # ★ 2026-11-30 — 안전거리 장애물 정지(이동 일시정지)로 취소되면, 장애물이 비킬 때까지
        #   기다렸다가 **현재 위치부터 자른 경로**로 다시 보낸다(경로 이탈 없이 장애물 앞에서 대기).
        #   종전엔 취소 = 실패로 끝났다. 사용자 정지(ev)는 그대로 즉시 끝낸다.
        while True:
            mv = js.robot_post(ip, "/chassis/moves", {
                "creator": "rcs", "type": move_type,
                "target_x": tgt[1], "target_y": tgt[2], "target_ori": tgt[3],
                **extra,
            })
            st = _wait_move(ip, mv.get("id"), MOVE_TIMEOUT, ev)
            if st != "cancelled" or not js.safety_is_held(ip, include_recent=True):
                break
            _set(robot_id, phase="장애물 감지 — 정지 대기")
            while js.safety_is_held(ip) and not ev.is_set():
                time.sleep(POLL_SEC)
            if ev.is_set():
                st = "stopped"
                break
            p = _read_pose(ip)
            if p is not None and extra.get("route_coordinates"):
                from app.services.waypoint_route import trim_route
                extra = dict(extra, route_coordinates=trim_route(extra["route_coordinates"], p[0], p[1]))
            _set(robot_id, phase=f"충전소로 이동 중 ({tgt[0]}, 장애물 해제 후 재개)")
            logger.info(f"[field-test] 버튼 1 장애물 해제 — 이동 재개 robot={robot_id}")
        if st != "succeeded":
            _set(robot_id, phase="중단", error=f"충전소 접근 이동 미완료 ({st})", done=True)
            return
        exit_pt = _find_exit(charger)
        for attempt in range(DOCK_RETRY + 1):
            _set(robot_id, phase="도킹 중" if attempt == 0 else f"도킹 재시도 {attempt}/{DOCK_RETRY}")
            mv = js.robot_post(ip, "/chassis/moves", {
                "creator": "rcs", "type": "charge",
                "target_x": charger[1], "target_y": charger[2], "target_ori": charger[3],
                "charge_retry_count": 3,
            })
            st = _wait_charge(ip, mv.get("id"), CHARGE_TIMEOUT, ev)
            if st == "succeeded":
                break
            if st != "stalled" or attempt == DOCK_RETRY or not (approach and exit_pt):
                why = "충전기 앞에서 멈춤" if st == "stalled" else st
                if st == "stalled":   # 멈춘 도킹은 로봇 쪽에서도 끝낸다
                    try:
                        js.robot_patch(ip, "/chassis/moves/current", {"state": "cancelled"})
                    except Exception:
                        pass
                extra_msg = "" if (approach and exit_pt) else " — C1-1·C1-2 가 있어야 재시도"
                _set(robot_id, phase="중단", error=f"도킹 미완료 ({why}){extra_msg}", done=True)
                return
            # ── 재시도: 취소 → C1-2 로 전진 → C1-1 로 복귀 ──
            logger.warning(f"[field-test] 도킹 재시도 {attempt + 1}/{DOCK_RETRY} robot={robot_id} — "
                           f"C1-2 로 나갔다가 C1-1 로 다시 붙는다")
            try:
                js.robot_patch(ip, "/chassis/moves/current", {"state": "cancelled"})
            except Exception as e:
                logger.warning(f"[field-test] 도킹 취소 실패(계속): {e}")
            time.sleep(1.0)
            for label, (tx, ty) in (("C1-2 로 나가는 중", exit_pt), ("C1-1 로 다시 붙는 중", approach[1:3])):
                _set(robot_id, phase=f"도킹 재시도 {attempt + 1}/{DOCK_RETRY} — {label}")
                mv = js.robot_post(ip, "/chassis/moves", {
                    "creator": "rcs", "type": "standard",
                    "target_x": tx, "target_y": ty, "target_ori": approach[3],
                })
                st2 = _wait_move(ip, mv.get("id"), MOVE_TIMEOUT, ev)
                if st2 != "succeeded":
                    _set(robot_id, phase="중단", error=f"도킹 재시도 중 이동 미완료 ({st2})", done=True)
                    return
        # 2026-11-25 — 버튼 1 은 이동(경유지 경유 → 도킹)까지만. 기구 동작은 버튼 3·4 로 분리.
        _set(robot_id, phase="완료", result="도킹 완료", done=True)
        logger.info(f"[field-test] 버튼 1 완료 robot={robot_id}")
    except Exception as e:
        logger.exception(f"[field-test] 버튼 1 예외 robot={robot_id}")
        _set(robot_id, phase="중단", error=str(e), done=True)
    finally:
        ds.manual_move_end(robot_id, "현장 검증 버튼 1")


# ── 버튼 2 ──────────────────────────────────────────────────

def run_b2(robot_id: int) -> tuple[bool, str]:
    from app.services import dispatch_service as ds
    cfg = load()
    if not cfg.get("b2_poi_id"):
        return False, "버튼 2 목적지가 없습니다 — ✎ 설정에서 포인트를 고르세요"
    pid = resolve_b2_poi(cfg, robot_id)
    if not pid:
        return False, (f"버튼 2 목적지 '{cfg.get('b2_poi_name') or cfg.get('b2_poi_id')}' 를 맵에서 찾지 못했습니다"
                       " — ✎ 설정에서 다시 고르세요")
    why = _busy_reason(robot_id)
    if why:
        return False, why
    return ds.goto_poi(robot_id, pid, cfg.get("b2_mode") or "route")


# ── 정지 ────────────────────────────────────────────────────

def stop(robot_id: int) -> tuple[bool, str]:
    from app.services import dispatch_service as ds
    from app.services import jack_service as js
    stopped = False
    with _lock:
        ev = _cancel.get(robot_id)
        j = _jobs.get(robot_id)
    if ev and j and not j.get("done"):
        ev.set()
        robot = ds._load_robot(robot_id)
        if robot and robot.ip_address:
            try:   # 지금 이동/도킹 중이면 로봇 쪽 이동도 취소 (/remote/cancel-move 와 같은 호출)
                js.robot_patch(robot.ip_address, "/chassis/moves/current", {"state": "cancelled"})
            except Exception as e:
                logger.warning(f"[field-test] 이동 취소 실패 {robot.ip_address}: {e}")
        stopped = True
    ok, _ = ds.goto_stop(robot_id)
    stopped = stopped or ok
    return (True, "정지") if stopped else (False, "진행 중인 동작이 없습니다")
