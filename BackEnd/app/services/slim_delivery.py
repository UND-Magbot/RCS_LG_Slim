"""slim AMR 배송 동작 — 배송 워커(`dispatch_service._worker_loop_delivery`)가 부르는 네 동작

규격 docs/13 §6 배송 한 건:
    rack_enter(R) → lift up → goto(J) → lift down → rack_exit → charge(충전소)

AutoXing 때 관제가 하던 진입점 이동 · align_with_rack 재시도 · 잭 확인 · 전진 이탈 · 2단계 도킹은
로봇이 스스로 한다(docs/14 §3). 그래서 여기는 **명령을 보내고 결과 code 로 분기하는 것**만 한다.

배송 루프 자체(예약 이어받기 · J 점유 표시 · 작업 기록 · 복귀 중 호출 수락)는 건드리지 않는다.
이 모듈의 함수는 종전 함수(_pickup_at_poi 등)와 **반환·예외 약속이 같다**:
  - pickup    → True(적재) / False(랙 없음 — 루프가 '랙 없음' 처리)
  - move_to_j → True / False(이동 실패 — 루프가 세션 failed + 예약 롤백)
  - dropoff   → None / 예외(멈춤 — no_takeover 를 세우고 올린다)
  - park      → True(복귀를 끊고 worker.divert_to 를 이어받음) / False
  - 사용자 중지(jack_service._stop_flags)는 RuntimeError 로 올린다 — 종전 _check_stop 과 같다

경유지(via) — `waypoint_route.plan_via()` 가 W 이름 목록을 준다(docs/11, 결정 4). 로봇이 노드바이노드로 지난다.
POI — 명령을 보내기 전에 `slim_poi_sync.ensure()` 로 로봇 POI 가 DB 최신인지 맞춘다(docs/13 §4-1).
"""
from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from app.robot_api import slim_driver as sd
from app.services import jack_service, slim_poi_sync, waypoint_route

logger = logging.getLogger(__name__)

# 명령별 제한 시간(초) — 12/04 실측 × 여유. 렉 진입 65~68초, 리프트 10초, 도킹 44초(docs/14)
CMD_TIMEOUT = {
    "rack_enter": 180.0,
    "lift": 30.0,
    "rack_exit": 60.0,
    "goto": 300.0,
    "charge": 300.0,
}
RACK_NOT_FOUND_RETRY = 1          # 규격 §5 제안 — 렉 인식 실패는 1회 재시도
RESERVATION_WATCH_SEC = 3.0       # 복귀 중 대기 예약 확인 주기 (dispatch_service 와 같은 값)

# 로봇 phase → 콘솔·태블릿 진행 문구
PHASE_TEXT = {
    "to_rack": "렉 자리로 이동",
    "rack_enter": "렉 진입",
    "lift_up": "렉 올리는 중",
    "lift_down": "렉 내리는 중",
    "rack_exit": "렉에서 빠져나오는 중",
    "rack_out": "렉 싣고 나오는 중",
    "moving": "이동 중",
    "to_charger": "충전소로 이동",
    "docking": "충전소 도킹 중",
    "charger_out": "충전소에서 나오는 중",
    "waiting": "대기",
}


def _stop_requested(ip: str) -> bool:
    return bool(jack_service._stop_flags.get(ip))


def _progress_to_status(ip: str, prefix: str) -> Callable[[dict], None]:
    def on(st: dict) -> None:
        ph = st.get("phase") or ""
        jack_service.update_job_status(ip, message=f"{prefix} — {PHASE_TEXT.get(ph, ph)}")
    return on


def via_to(ip: str, area_id: Optional[int], x: float, y: float) -> list[str]:
    """지금 로봇 위치 → (x, y) 사이에 거칠 경유지 이름 목록.

    경로강제(strict_route)가 켜져 있는데 위치를 못 읽거나 경로를 못 만들면
    `waypoint_route.RouteUnavailable` — 자율주행으로 내보내지 않는다(종전 규칙과 같다).
    """
    st = sd.get_state(ip) or sd.last_state(ip)
    pose = (st or {}).get("pose") or {}
    if "x" not in pose or "y" not in pose:
        if waypoint_route.strict_route():
            raise waypoint_route.RouteUnavailable("현재 위치를 못 읽음")
        return []
    return waypoint_route.plan_via(area_id, float(pose["x"]), float(pose["y"]), x, y)


def _run(ip: str, ctype: str, data: dict, label: str,
         should_stop: Optional[Callable[[], bool]] = None,
         on_progress: Optional[Callable[[dict], None]] = None) -> dict:
    """명령 하나를 보내고 끝날 때까지 기다린다.

    사용자 중지 플래그가 서 있어 취소된 것이면 RuntimeError(종전 _check_stop 과 같은 약속).
    그 밖의 실패는 SlimError 그대로 올린다 — 호출자가 code 로 분기한다.
    """
    stop = should_stop or (lambda: _stop_requested(ip))
    try:
        return sd.run_cmd(ip, ctype, data, timeout=CMD_TIMEOUT[ctype],
                          on_progress=on_progress or _progress_to_status(ip, label),
                          should_stop=stop)
    except sd.SlimError as e:
        if e.code == "canceled" and _stop_requested(ip):
            jack_service._stop_flags.pop(ip, None)   # 종전 _check_stop 처럼 소비한다
            raise RuntimeError(f"사용자 중지 — {label}") from e
        if e.code == "unknown_poi":
            # 규격 §5 — POI 를 다시 보내고 이번 명령은 실패 처리
            slim_poi_sync.ensure(ip)
        raise


# ── 1) R 에서 적재 ────────────────────────────────────────

def pickup(worker, poi: dict) -> bool:
    ip = worker.robot_ip
    name = poi["name"]
    slim_poi_sync.ensure(ip)
    for attempt in range(RACK_NOT_FOUND_RETRY + 1):
        via = via_to(ip, worker.area_id, poi["x"], poi["y"])   # 못 만들면 RouteUnavailable → 워커 실패
        try:
            _run(ip, "rack_enter", {"poi": name, "via": via}, f"{name} 렉 진입")
            break
        except sd.SlimError as e:
            if e.code == "rack_not_found":
                if attempt < RACK_NOT_FOUND_RETRY:
                    logger.warning(f"[slim-delivery] {name} 렉 인식 실패 — 재시도 {attempt + 1}")
                    continue
                logger.warning(f"[slim-delivery] {name} 렉 인식 실패 {attempt + 1}회 — 랙 없음으로 간주")
                return False
            # rack_clearance · rack_too_deep · unknown_poi · estop · unreachable … → 워커가 실패 처리
            logger.error(f"[slim-delivery] {name} 렉 진입 실패: {e}")
            raise

    try:
        _run(ip, "lift", {"action": "up"}, f"{name} 렉 적재")
    except sd.SlimError as e:
        # 리프트가 어중간할 수 있다 — 사람이 보기 전에는 이 로봇에 새 작업을 주지 않는다
        worker.no_takeover = True
        jack_service.update_job_status(ip, status="error",
                                       message=f"{name} 렉 올림 실패 [{e.code}] — 현장 확인 필요")
        raise
    return True


# ── 2) J 로 이동 ──────────────────────────────────────────

def move_to_j(worker, poi: dict) -> bool:
    ip = worker.robot_ip
    try:
        slim_poi_sync.ensure(ip)
        via = via_to(ip, worker.area_id, poi["x"], poi["y"])
        _run(ip, "goto", {"to": poi["name"], "via": via}, f"{poi['name']}(으)로 배송")
        return True
    except waypoint_route.RouteUnavailable as e:
        # 렉을 든 채 그 자리에 선다 — 바쁨 판정(held)이 새 배차를 막는다
        logger.error(f"[slim-delivery] {poi['name']} 경로 없음: {e}")
        jack_service.update_job_status(ip, status="error", message=f"{poi['name']} 경로를 만들 수 없음 — {e}")
        return False
    except sd.SlimUnreachable as e:
        # 로봇은 계속 가고 있을 수 있다. 렉을 든 채이므로 바쁨 판정(held)이 새 배차를 막는다
        logger.error(f"[slim-delivery] {poi['name']} 이동 중 로봇 연결 끊김: {e}")
        return False
    except sd.SlimError as e:
        logger.error(f"[slim-delivery] {poi['name']} 이동 실패: {e}")
        return False


# ── 3) J 에 하차 + 렉에서 빠져나오기 ──────────────────────

def dropoff(worker, poi: dict) -> None:
    ip = worker.robot_ip
    name = poi["name"]
    for ctype, data, label in (("lift", {"action": "down"}, f"{name} 렉 내림"),
                               ("rack_exit", {}, f"{name} 렉에서 이탈")):
        try:
            _run(ip, ctype, data, label)
        except sd.SlimError as e:
            # 반쯤 내려온 렉 · 렉 아래에 남은 로봇 — 움직이면 렉을 끌고 간다. 멈추고 사람을 부른다
            worker.no_takeover = True
            msg = f"{label} 실패 [{e.code}] — 멈춥니다. 현장 확인 필요"
            jack_service.update_job_status(ip, status="error", message=msg)
            raise


# ── 4) 충전소 복귀 (복귀 중 호출 수락) ───────────────────

def park(worker, charging: dict, take_next: Callable) -> bool:
    """충전소로 보낸다. 충전소로 **가는 동안** 대기 예약이 생기면 끊고 이어받는다.

    도킹(phase=docking)에 들어간 뒤에는 끊지 않는다 — 종전 규칙과 같다
    (도크와 겹친 자세로 서면 복구 비용이 크고, 아끼는 시간이 10~30초뿐).
    """
    ip = worker.robot_ip
    worker.divert_to = None
    phase = {"p": None, "checked": 0.0}

    def on_progress(st: dict) -> None:
        phase["p"] = st.get("phase")
        _progress_to_status(ip, "복귀")(st)

    def should_stop() -> bool:
        if _stop_requested(ip):
            return True
        if worker.divert_to is not None:
            return True
        if worker.end_flag or worker.abort_flag:
            return False
        if phase["p"] not in (None, "to_charger", "moving"):
            return False                      # 도킹 중 — 끊지 않는다
        now = time.time()
        if now - phase["checked"] < RESERVATION_WATCH_SEC:
            return False
        phase["checked"] = now
        nxt = take_next(worker)
        if nxt is not None:
            worker.divert_to = nxt
            logger.info(f"[slim-delivery] 복귀 중 호출 감지 — 이동 중단 poi={nxt[0]}")
            return True
        return False

    try:
        slim_poi_sync.ensure(ip)
        via = via_to(ip, worker.area_id, charging["x"], charging["y"])
        _run(ip, "charge", {"to": charging["name"], "via": via}, "충전소 복귀",
             should_stop=should_stop, on_progress=on_progress)
    except waypoint_route.RouteUnavailable as e:
        logger.error(f"[slim-delivery] 충전소 경로 없음: {e}")
        jack_service.update_job_status(ip, status="error", message=f"충전소 경로를 만들 수 없음 — {e}")
    except sd.SlimError as e:
        if e.code == "canceled" and worker.divert_to is not None:
            return True
        logger.warning(f"[slim-delivery] 충전소 복귀 실패: {e}")

    if worker.divert_to is None and not (worker.end_flag or worker.abort_flag):
        nxt = take_next(worker)                # 도킹 직후 — 도킹하는 동안 들어온 호출
        if nxt is not None:
            worker.divert_to = nxt
    return worker.divert_to is not None


# ── 바쁨 판정 · 강제 종료 ─────────────────────────────────

def held(ip: str) -> bool:
    """렉을 든 채이거나 리프트가 바닥에 있지 않은 로봇 — 새 작업을 주지 않는다.

    마지막으로 받은 상태(요청 없음)로 판단한다. 상태를 모르면 False(온라인 판정이 따로 거른다).
    """
    st = sd.last_state(ip)
    if not st:
        return False
    return bool(st.get("carrying")) or st.get("lift") not in ("bottom", None)


def stop_now(ip: str) -> None:
    """강제 종료 — 로봇을 그 자리에 세운다. 닿지 않아도 예외를 올리지 않는다."""
    try:
        sd.stop(ip)
    except sd.SlimError as e:
        logger.warning(f"[slim-delivery] 정지 명령 실패({e.code}) — {ip}")


def charge_to(ip: str, area_id: Optional[int], charging: dict, label: str,
              should_stop: Optional[Callable[[], bool]] = None) -> None:
    """작업 밖에서 충전소로 보낸다(강제 종료 후속 등). 실패는 예외로 올린다."""
    slim_poi_sync.ensure(ip)
    via = via_to(ip, area_id, charging["x"], charging["y"])
    _run(ip, "charge", {"to": charging["name"], "via": via}, label, should_stop=should_stop)


def release_rack(ip: str) -> None:
    """사람이 현장을 확인한 뒤 [렉 내리기] — 그 자리에서 리프트 내림 → 렉에서 빠져나오기.

    결정(2026-12-07): 렉을 든 채 강제 종료하면 로봇은 멈추고, 사람이 내릴지 고른다.
    실패하면 SlimError 를 그대로 올린다(호출자가 화면에 보여 준다).
    """
    _run(ip, "lift", {"action": "down"}, "렉 내림(수동)", should_stop=lambda: False)
    _run(ip, "rack_exit", {}, "렉에서 이탈(수동)", should_stop=lambda: False)
