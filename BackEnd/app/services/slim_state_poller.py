"""slim 로봇 상태 폴러 — 모든 slim 로봇의 `/rcs/state` 를 주기적으로 받아 둔다 (docs/13 §2)

규격: 명령 진행 중 0.5초, 평소 2초. 연속 3회 실패 = offline (`slim_driver.is_online`).

받은 상태는 `slim_driver.last_state(ip)` 에 남는다. 화면 쪽은 **로봇에 직접 묻지 않고** 이것만 읽는다
— 모니터링 창·콘솔·태블릿이 여러 개 열려도 로봇(LTE)으로 가는 요청은 로봇당 하나다.
  - 모니터링 위치: routers/map.py `/ws/{ip}` (slim 이면 이 캐시로 `/tracked_pose` 모양을 만들어 보냄)
  - 로봇 목록 상태: robot_api/robot_live_service.py
  - 콘솔·태블릿: routers/dispatch.py
  - 주행 음성 안내: 상태를 받을 때마다 services/slim_voice.maybe_sync (필요할 때만 로봇에 보냄)

배송 워커는 명령을 기다리는 동안 따로 `GET /rcs/cmd/{id}` 를 부른다(slim_driver.wait_cmd) — 이 폴러와 별개다.
"""
from __future__ import annotations

import logging
import threading
import time

from app.robot_api import slim_driver as sd
from app.services import slim_voice

logger = logging.getLogger(__name__)

ROBOT_LIST_TTL = 30.0          # DB 에서 slim 로봇 목록을 다시 읽는 주기

_started = False
_start_lock = threading.Lock()
_threads: dict[str, threading.Thread] = {}
_wanted: set[str] = set()
_wanted_lock = threading.Lock()


def _slim_ips() -> set[str]:
    from app.database import SessionLocal
    from app.models.robot import Robot
    from app.services.slim_robots import is_slim_model
    db = SessionLocal()
    try:
        rows = db.query(Robot.ip_address, Robot.model) \
                 .filter(Robot.is_active == True, Robot.ip_address != None).all()  # noqa: E711,E712
    finally:
        db.close()
    return {ip for ip, model in rows if ip and is_slim_model(model)}


def _interval(ip: str) -> float:
    st = sd.last_state(ip) or {}
    cmd = st.get("cmd") or {}
    return sd.POLL_RUNNING if cmd.get("state") == "running" else sd.POLL_IDLE


def _robot_loop(ip: str) -> None:
    was_online = None
    while True:
        with _wanted_lock:
            if ip not in _wanted:
                break
        st = None
        try:
            st = sd.get_state(ip)
        except Exception as e:              # get_state 는 닿지 않으면 None — 그 밖의 예외만 여기
            logger.warning("[slim-poll] %s 상태 조회 예외: %s", ip, e)
        if st:
            try:
                # 주행 음성 안내 — 음원·설정이 콘솔과 다르면 맞춘다(docs/13 §4-5). 평소엔 비교만
                slim_voice.maybe_sync(ip, st)
            except Exception as e:
                logger.warning("[slim-poll] %s 음성 안내 맞추기 예외: %s", ip, e)
        online = sd.is_online(ip)
        if online != was_online:
            logger.info("[slim-poll] %s %s", ip, "온라인" if online else "오프라인(연속 실패)")
            was_online = online
        time.sleep(_interval(ip))
    with _wanted_lock:
        _threads.pop(ip, None)


def _manager_loop() -> None:
    while True:
        try:
            ips = _slim_ips()
            with _wanted_lock:
                _wanted.clear()
                _wanted.update(ips)
                for ip in ips:
                    t = _threads.get(ip)
                    if t is None or not t.is_alive():
                        t = threading.Thread(target=_robot_loop, args=(ip,), name=f"slim-poll-{ip}",
                                             daemon=True)
                        _threads[ip] = t
                        t.start()
        except Exception as e:
            logger.warning("[slim-poll] 로봇 목록 조회 실패: %s", e)
        time.sleep(ROBOT_LIST_TTL)


def start() -> None:
    """서버 기동 때 한 번. 두 번 불러도 한 번만 돈다."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_manager_loop, name="slim-poll-manager", daemon=True).start()
    logger.info("[slim-poll] 시작")
