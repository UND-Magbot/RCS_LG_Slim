"""
잭킹 작업 공용 서비스
- 로봇 REST API 헬퍼 함수
- 잭킹 흐름 실행 (align_with_rack → jack_up → to_unload_point → jack_down → standby)
"""
import logging
import math
import time
from typing import Callable, Optional

import requests

logger = logging.getLogger(__name__)

ROBOT_PORT = 8090
HTTP_TIMEOUT = 15  # LTE 지연 대응 (명령/조회 유실 방지). WiFi 복귀 시 10으로 낮춰도 됨
import json as _json


def get_docking_point_coords(ip: str, charger_name: str):
    """로봇 맵에서 충전소 도킹포인트(type=36) 좌표 조회 → (x, y, yaw) 또는 None"""
    try:
        r = requests.get(f"http://{ip}:{ROBOT_PORT}/chassis/current-map", timeout=HTTP_TIMEOUT)
        map_id = r.json().get("id")
        if not map_id:
            return None
        r = requests.get(f"http://{ip}:{ROBOT_PORT}/maps/{map_id}", timeout=HTTP_TIMEOUT)
        overlays = _json.loads(r.json().get("overlays", "{}"))
        features = overlays.get("features", [])

        # 충전소(type=9)에서 도킹포인트 ID 찾기
        docking_point_id = None
        for feat in features:
            props = feat.get("properties", {})
            if str(props.get("type")) == "9" and props.get("name") == charger_name:
                docking_point_id = props.get("dockingPointId")
                break

        if not docking_point_id:
            return None

        # 도킹포인트(type=36) 좌표 조회
        for feat in features:
            if feat.get("id") == docking_point_id:
                coords = feat.get("geometry", {}).get("coordinates", [])
                props = feat.get("properties", {})
                yaw = float(props.get("yaw", 0))
                if len(coords) >= 2:
                    logger.info(f"[{ip}] '{charger_name}' 도킹포인트: ({coords[0]}, {coords[1]}, yaw={yaw})")
                    return (coords[0], coords[1], yaw)
        return None
    except Exception as e:
        logger.warning(f"[{ip}] 도킹포인트 좌표 조회 실패: {e}")
        return None
# 이동 상태 폴링 주기(초) — "다 갔니?" 를 묻는 간격이다.
#
# ★ 2.0 → 0.5 (2026-09-15). 이 값은 안전 파라미터가 아니라 **관찰 주기**다.
#   로봇이 폴링 사이에 도착하면 그동안 다음 명령이 없어 **그냥 서 있는다.**
#   평균 대기 = 주기/2 이므로 2.0 은 이동 경계마다 평균 1초를 버렸다.
#   배송 1사이클은 이동 명령 13개로 쪼개져 있어(회전·경유지체인·진입점·
#   align·잭·이탈·복귀) 누적 평균 약 13초, 최악 26초가 '멈칫' 으로 보였다.
#
# ⚠️ 종전 2.0 의 근거는 "LTE 데이터·부하 절감" 이었다. GET 횟수가 4배가 되므로
#    현장(M2M 전용망) 이관 전에 **요금제 데이터 한도를 반드시 확인할 것.**
#    되돌리려면 이 값만 2.0 으로 되돌리면 된다(다른 로직 변경 없음).
POLL_INTERVAL = 0.5

# 짧은 이동 전용 주기 — 제자리 회전 · 진입점 · 랙 자리 이탈 · 하차 이탈.
# 이런 이동은 실제 소요가 1~5초라 0.5 주기로도 대기 비중이 5~25% 로 크다.
# 원래 폴링 횟수가 적은 구간이라 더 조여도 트래픽 증가는 미미하다.
POLL_INTERVAL_SHORT = 0.2
MOVE_TIMEOUT = 180     # LTE 지연 감안해 이동 완료 대기 상향 (120 → 180초)

# 실행 중인 작업 추적 (robot_ip → stop flag)
_stop_flags: dict[str, bool] = {}

# 일시정지 플래그 (robot_ip → bool). True 인 동안 wait_move/safe_move/_interruptible_sleep 가 대기.
_paused_flags: dict[str, bool] = {}

# 실행 중인 작업 상태 (robot_ip → job info)
_job_status: dict[str, dict] = {}

# 수동 확인 대기 (robot_ip → threading.Event)
import threading as _threading
_confirm_events: dict[str, _threading.Event] = {}

# 다음 포인트 (robot_ip → poi dict or "return")
_next_poi: dict[str, dict | str | None] = {}

# ── 자동 재시도용 작업 메타데이터 ──────────────────────────────
# 진행 중인 route 작업의 입력값 (양보 후 재실행 가능하도록 보관)
# robot_ip → {robot_id, waypoints, manual_confirm, area_id, work_mode}
_active_route_jobs: dict[str, dict] = {}
# 양보로 일시정지된 작업 (deadlock_monitor 가 시간 경과 후 재실행)
# robot_ip → {**meta, paused_at, retries_left}
_paused_route_jobs: dict[str, dict] = {}
# create_move 의 zone 사전 락에 robot_id 를 라우팅하기 위한 매핑
# (한 로봇은 동시에 한 route 작업만 실행되도록 보장되므로 안전)
_running_robot_id_by_ip: dict[str, int] = {}


def _get_standby_poi(area_id: int | None = None, robot_ip: str | None = None) -> dict | None:
    """로봇의 standby_id 우선, 없으면 영역의 standby POI(W1) 조회"""
    from app.database import SessionLocal
    from app.models.map import MapPOI, RobotMap
    from app.models.robot import Robot
    db = SessionLocal()
    try:
        # 1) 로봇에 standby_id가 지정되어 있으면 그것 사용
        if robot_ip:
            robot = db.query(Robot).filter(Robot.ip_address == robot_ip).first()
            if robot and robot.standby_id:
                poi = db.query(MapPOI).filter(
                    MapPOI.id == robot.standby_id, MapPOI.is_active == True
                ).first()
                if poi and poi.world_x is not None:
                    return {"name": poi.name, "x": poi.world_x, "y": poi.world_y, "ori": poi.angle or 0}

        # 2) 폴백: area_id 또는 최신 맵의 standby POI
        if area_id:
            active_map = db.query(RobotMap).filter(
                RobotMap.area_id == area_id, RobotMap.is_active == True
            ).order_by(RobotMap.id.desc()).first()
        else:
            active_map = db.query(RobotMap).filter(RobotMap.is_active == True).order_by(RobotMap.id.desc()).first()
        if not active_map:
            return None
        poi = db.query(MapPOI).filter(
            MapPOI.map_id == active_map.id,
            MapPOI.poi_type == "standby",
            MapPOI.is_active == True,
        ).first()
        if poi and poi.world_x is not None:
            return {"name": poi.name, "x": poi.world_x, "y": poi.world_y, "ori": poi.angle or 0}
        return None
    finally:
        db.close()


# 사용자 확인 대기 기본 한도 (좀비 작업 방지)
CONFIRM_TIMEOUT_SEC = 1800  # 30분


def wait_for_confirm(robot_ip: str, timeout: int | None = None) -> bool:
    """사용자 확인 버튼을 기다림.
    timeout=None 이면 CONFIRM_TIMEOUT_SEC(30분) 적용 — 무한 대기 방지.

    반환:
      - True  : 정상 confirm 또는 stop 신호로 깨어남
                (stop 으로 깬 경우 호출자는 이어지는 _check_stop 에서 RuntimeError 로 종료됨)
      - False : 타임아웃

    Event 객체는 try/finally 로 _confirm_events 에서 정리 보장 — 예외 시 좀비 entry 누적 방지.
    """
    evt = _threading.Event()
    _confirm_events[robot_ip] = evt
    effective_timeout = timeout if timeout is not None else CONFIRM_TIMEOUT_SEC
    try:
        result = evt.wait(timeout=effective_timeout)
        if not result:
            logger.warning(f"[wait_for_confirm] {robot_ip} 확인 대기 타임아웃 ({effective_timeout}s)")
        return result
    finally:
        _confirm_events.pop(robot_ip, None)


def confirm_robot(robot_ip: str):
    """사용자가 확인 버튼을 눌렀을 때 호출"""
    evt = _confirm_events.get(robot_ip)
    if evt:
        evt.set()
        logger.info(f"[jack_service] confirm received for {robot_ip}")


def set_next_poi(robot_ip: str, poi: dict | str):
    """다음 포인트 설정 (poi dict 또는 'return') + confirm 트리거"""
    _next_poi[robot_ip] = poi
    confirm_robot(robot_ip)
    logger.info(f"[jack_service] next poi set for {robot_ip}: {poi if isinstance(poi, str) else poi.get('name')}")


def get_next_poi(robot_ip: str) -> dict | str | None:
    """다음 포인트 가져오기 (한 번 읽으면 제거)"""
    return _next_poi.pop(robot_ip, None)


def is_stopping(robot_ip: str) -> bool:
    """이 로봇이 **중지 요청을 받고 정리 중**인가.

    `stop_robot_job` 이 세운 플래그를 그대로 읽는다. 워커가 실제로 빠져나가기까지
    수 초가 걸리는데(폴링 0.5초 + LTE 왕복 0.45초 + safe_move 재시도 대기 5초),
    그동안 로봇은 **진짜로 바쁘다.** 가용으로 세면 안 된다.
    다만 화면에는 "곧 비워진다" 고 알려줘야 작업자가 예약을 잘못 걸지 않는다.
    """
    return bool(_stop_flags.get(robot_ip))


def stop_robot_job(robot_ip: str):
    """특정 로봇의 진행 중인 작업에 중지 플래그 설정 + 상태 제거.

    wait_for_confirm 안에서 대기 중인 작업도 즉시 깨우기 위해 _confirm_events 의 event 를 set.
    깨어난 작업은 곧이은 _check_stop() 에서 RuntimeError 로 정상 종료된다.
    (set 안 하면 최대 CONFIRM_TIMEOUT_SEC=30분 좀비 thread 가 됨)
    """
    _stop_flags[robot_ip] = True
    _job_status.pop(robot_ip, None)
    _next_poi.pop(robot_ip, None)
    evt = _confirm_events.get(robot_ip)
    if evt is not None:
        evt.set()
    logger.info(f"[jack_service] stop flag set for {robot_ip}")


def yield_robot_job(robot_ip: str, retries: int = 1) -> bool:
    """양보 — 현재 작업을 멈추되, 재시도용 메타를 _paused_route_jobs 로 옮김.
    deadlock_monitor 가 N초 후 같은 입력으로 run_route_job 을 다시 호출하게 된다.
    반환: 양보 가능 여부 (메타가 있으면 True).
    """
    meta = _active_route_jobs.get(robot_ip)
    if meta is None:
        # 등록된 메타가 없으면 일반 stop 으로 폴백
        stop_robot_job(robot_ip)
        return False
    _paused_route_jobs[robot_ip] = {
        **meta,
        "paused_at": time.time(),
        "retries_left": retries,
    }
    stop_robot_job(robot_ip)
    logger.info(f"[jack_service] yielded {robot_ip} (retries_left={retries})")
    return True


def get_paused_jobs() -> dict[str, dict]:
    """양보로 일시정지된 작업 스냅샷 (deadlock_monitor 가 폴링)."""
    return dict(_paused_route_jobs)


def consume_paused_job(robot_ip: str) -> dict | None:
    """양보된 메타를 꺼내가며 제거 (재실행 직전 호출)."""
    return _paused_route_jobs.pop(robot_ip, None)


def force_return_and_dock(robot_ip: str, robot_id: int | None = None):
    """강제 종료 — 현재 진행 중 작업을 중단하고 충전소 도킹까지 수행.

    work_mode 별 분기:
      - rack_pickup        : 현재 위치에서 잭 업 → 랙 위치(standby POI) 복귀 → 잭 다운 → 충전소
      - delivery_no_rack   : 안전을 위해 잭 다운 한 번 시도 → 충전소
      - simple_move        : 잭 조작 없이 곧장 충전소 복귀

    work_mode 가 명시되지 않으면 _active_route_jobs 메타에서 추정, 그것도 없으면
    rack_pickup 으로 폴백(랙을 들고 있을 가능성을 가정 — 안전한 디폴트).
    """
    from app.services.scheduler import _return_to_charger

    # work_mode 캡쳐 — stop_robot_job 전에 메타에서 읽어둠 (작업 스레드가 finally 에서 pop 할 수 있어 선캡쳐)
    meta = _active_route_jobs.get(robot_ip) or {}
    work_mode = (meta.get("work_mode") or "rack_pickup")
    is_rack_pickup = (work_mode == "rack_pickup")
    is_delivery_no_rack = (work_mode == "delivery_no_rack")

    logger.warning(f"[force_return] {robot_ip} 강제 종료 시작 (work_mode={work_mode})")

    # 1) 진행 중 작업 중단 (현재 thread 가 RuntimeError 로 빠져나옴)
    stop_robot_job(robot_ip)
    # 2) 진행 중 이동 cancel
    try:
        cancel_current_move(robot_ip)
    except Exception:
        pass
    # 3) 진행 중 thread 가 정리될 시간 확보 + paused 풀기
    time.sleep(3)
    _stop_flags.pop(robot_ip, None)
    _paused_flags.pop(robot_ip, None)

    try:
        if is_rack_pickup:
            update_job_status(robot_ip, status="returning", message="강제 종료 — 랙 보관 후 충전소 복귀")

            # 4) 현재 위치에서 잭 업 (이미 들고 있으면 일부 펌웨어는 noop, 일부는 에러 — 무시)
            try:
                jack_up(robot_ip)
                time.sleep(JACK_WAIT_SEC)
            except Exception as e:
                logger.warning(f"[force_return] jack_up: {e}")

            # 5) 랙 위치(standby POI) 로 이동 + 잭 다운
            standby = _get_standby_poi(robot_ip=robot_ip)
            if standby:
                update_job_status(robot_ip, status="moving",
                                  message=f"랙 위치({standby['name']})로 복귀 중")
                try:
                    safe_move(robot_ip, "to_unload_point",
                              standby["x"], standby["y"], standby.get("ori", 0),
                              max_attempts=30, timeout=120)
                except Exception as e:
                    logger.warning(f"[force_return] standby 이동 실패: {e}")
                try:
                    update_job_status(robot_ip, status="jacking_down",
                                      message=f"랙 위치({standby['name']}) 잭 내리는 중")
                    jack_down(robot_ip)
                    time.sleep(JACK_WAIT_SEC)
                except Exception as e:
                    logger.warning(f"[force_return] jack_down: {e}")
            else:
                logger.info(f"[force_return] {robot_ip} 랙 위치 POI 없음 — 충전소만 복귀")
        elif is_delivery_no_rack:
            # delivery_no_rack — 잭이 들려 있을 수 있어 안전을 위해 한 번 잭다운 시도 후 충전소
            update_job_status(robot_ip, status="jacking_down",
                              message="강제 종료 — 잭 내리는 중")
            try:
                jack_down(robot_ip)
                time.sleep(JACK_WAIT_SEC)
            except Exception as e:
                logger.warning(f"[force_return] jack_down: {e}")
            update_job_status(robot_ip, status="returning",
                              message="강제 종료 — 충전소로 복귀")
        else:
            # simple_move — 잭 조작 없이 곧장 충전소
            update_job_status(robot_ip, status="returning",
                              message=f"강제 종료 — 충전소로 복귀 ({work_mode})")

        # 6) 충전소 복귀
        try:
            _return_to_charger(robot_ip, [])
        except Exception as e:
            logger.warning(f"[force_return] 충전소 복귀 실패: {e}")

        from app.crud.activity_log import log_activity
        log_activity("robot", "force_return",
                     f"강제 종료 완료: {robot_ip} (work_mode={work_mode})",
                     source="force_return_and_dock")
    finally:
        # 7) 락/상태 정리
        if robot_id is not None:
            try:
                from app.services import poi_lock as _pl, zone_lock as _zl
                _pl.release_all_by_robot(robot_id)
                _zl.release_all_by_robot(robot_id)
            except Exception:
                pass
        clear_job_status(robot_ip)
        _stop_flags.pop(robot_ip, None)
        _paused_flags.pop(robot_ip, None)
        _active_route_jobs.pop(robot_ip, None)
        _running_robot_id_by_ip.pop(robot_ip, None)
        logger.info(f"[force_return] {robot_ip} 강제 종료 종료")


def _check_stop(robot_ip: str):
    """중지 플래그 확인 — True면 예외 발생"""
    if _stop_flags.get(robot_ip):
        _stop_flags.pop(robot_ip, None)
        raise RuntimeError(f"작업 중지됨 (robot={robot_ip})")


def is_paused(robot_ip: str) -> bool:
    return bool(_paused_flags.get(robot_ip))


def _wait_if_paused(robot_ip: str, poll: float = 1.0):
    """paused 동안 폴링 대기 — 중지가 들어오면 즉시 RuntimeError."""
    while _paused_flags.get(robot_ip):
        _check_stop(robot_ip)
        time.sleep(poll)


def pause_robot_job(robot_ip: str):
    """일시정지 — 현재 이동 즉시 cancel + paused 플래그 set.
    재개될 때까지 safe_move/wait_move/_interruptible_sleep 가 대기."""
    _paused_flags[robot_ip] = True
    try:
        cancel_current_move(robot_ip)
    except Exception:
        pass
    update_job_status(robot_ip, message="일시정지됨")
    logger.info(f"[pause] {robot_ip} 일시정지")


# ── 장애물 정지(이동 일시정지) — 속도 0 을 거부하는 로봇용 (2026-11-30, RC1·S600) ──
#   S600 은 `max_forward_velocity = 0` 을 HTTP 500 으로 거부한다(2026-11-25·11-30 실측).
#   그래서 안전거리 RED 의 "속도 0" 정지가 동작하지 않았다. 대신 **현재 이동을 취소하고
#   일시정지 플래그**를 건다 → safe_move 가 재개될 때까지 기다렸다가 같은 이동을
#   (현재 위치부터 자른 경로로) 다시 보낸다. 장애물 앞에서 서서 기다리는 동작이 된다.
#   사용자가 이미 일시정지해 둔 상태면 플래그는 건드리지 않는다(해제도 하지 않는다).
_safety_held: dict[str, bool] = {}


def safety_hold(robot_ip: str) -> bool:
    """장애물 정지 — 현재 이동 취소 + 일시정지. 취소 명령이 로봇에 들어가면 True."""
    if not _paused_flags.get(robot_ip):
        _paused_flags[robot_ip] = True
        _safety_held[robot_ip] = True
    try:
        cancel_current_move(robot_ip)
        ok = True
    except Exception as e:
        # 404 = 지금 이동이 없음 — 이미 서 있으므로 정지로 본다
        ok = "404" in str(e)
        if not ok:
            logger.warning(f"[safety-hold] {robot_ip} 이동 취소 실패: {e}")
    update_job_status(robot_ip, message="장애물 감지 — 정지 대기")
    logger.warning(f"[safety-hold] {robot_ip} 장애물 정지 — 이동 일시정지")
    return ok


def safety_release(robot_ip: str) -> None:
    """장애물 정지 해제 — 이 기능이 건 일시정지만 푼다. safe_move 가 이동을 다시 보낸다."""
    if _safety_held.pop(robot_ip, False):
        _paused_flags.pop(robot_ip, None)
        _safety_released_at[robot_ip] = time.time()
        update_job_status(robot_ip, message="장애물 해제 — 주행 재개")
        logger.info(f"[safety-hold] {robot_ip} 장애물 해제 — 주행 재개")


# 해제가 너무 빨라(장애물이 1초 안에 비킴) 기다리는 쪽이 '취소' 결과를 해제 뒤에 읽는 경우가 있다.
# 그 취소도 장애물 정지 때문이었다고 보도록 해제 시각을 잠깐 기억한다.
_safety_released_at: dict[str, float] = {}
SAFETY_RECENT_SEC = 5.0


def safety_is_held(robot_ip: str, include_recent: bool = False) -> bool:
    if _safety_held.get(robot_ip):
        return True
    return include_recent and (time.time() - _safety_released_at.get(robot_ip, 0.0) < SAFETY_RECENT_SEC)


# ── 달리는 중 허용치 갈아타기 (2026-11-30) ──────────────────────────
#   새 이동 명령을 **취소 없이** POST 하면 로봇은 이전 명령을 스스로 cancelled 로 끝내고
#   새 명령으로 **멈추지 않고** 이어 간다(.105 실측: 전환 전후 21~42 cm/s 유지, 방향 ±1°).
#   안전존이 이걸로 detour_tolerance 를 바꾼다 — 평소 cruise_tolerance, 장애물 근처 0.
#   wait_move 는 이전 id 가 cancelled 로 끝나면 이 표를 보고 새 id 로 갈아타서 기다린다.
_move_replaced: dict[str, dict[int, int]] = {}


def preempt_move(robot_ip: str, tolerance: float) -> Optional[int]:
    """진행 중인 경유지 이동을 **지금 위치부터 + 허용치 tolerance** 로 다시 보낸다.

    목표·종류·도착 방향은 그대로. 경유지 좌표열이 없는 이동·정밀 동작은 건드리지 않는다.
    반환: 새 move id (갈아타지 않았으면 None).
    """
    try:
        cur = requests.get(robot_url(robot_ip, "/chassis/moves/current"), timeout=3)
        if cur.status_code != 200:
            return None
        d = cur.json()
        if str(d.get("state")) != "moving" or not d.get("route_coordinates"):
            return None
        if d.get("type") in ("align_with_rack", "charge", "to_unload_point"):
            return None
        from app.routers.map import _read_tracked_pose
        from app.services.waypoint_route import trim_route
        p = _read_tracked_pose(robot_ip, timeout=2.0)
        if not (p and p.get("position")):
            return None
        rc = trim_route(str(d["route_coordinates"]),
                        float(p["position"][0]), float(p["position"][1]))
        body = {"creator": d.get("creator") or "rcs", "type": d.get("type"),
                "target_x": d.get("target_x"), "target_y": d.get("target_y"),
                "target_ori": d.get("target_ori"),
                "route_coordinates": rc, "detour_tolerance": float(tolerance)}
        if d.get("properties"):
            body["properties"] = d["properties"]
        new_id = robot_post(robot_ip, "/chassis/moves", body).get("id")
        if new_id:
            _move_replaced.setdefault(robot_ip, {})[int(d["id"])] = int(new_id)
        return new_id
    except Exception as e:
        logger.warning(f"[preempt] {robot_ip} 허용치 갈아타기 실패(무시): {e}")
        return None


def _follow_replaced(robot_ip: str, move_id: int) -> Optional[int]:
    """`preempt_move` 로 바뀐 이동이면 마지막 새 id. 아니면 None."""
    table = _move_replaced.get(robot_ip) or {}
    new_id = None
    while move_id in table:
        move_id = table.pop(move_id)
        new_id = move_id
    return new_id


def resume_robot_job(robot_ip: str):
    """일시정지 해제 — 이전에 cancel 된 이동은 safe_move 가 자동 재시도."""
    _paused_flags.pop(robot_ip, None)
    update_job_status(robot_ip, message="작업 재개")
    logger.info(f"[resume] {robot_ip} 재개")


def clear_stop_flag(robot_ip: str) -> None:
    """중지 플래그를 **소비 없이** 걷어낸다.

    `_check_stop()` 은 플래그를 pop 하면서 RuntimeError 를 던진다. 그래서 강제
    종료 뒤에 새 이동을 걸려면 그 전에 플래그를 비워야 한다 — 안 그러면
    새로 건 이동이 첫 체크에서 바로 취소된다 (2026-09-17 강제 종료 후속 동작).
    """
    _stop_flags.pop(robot_ip, None)
    _paused_flags.pop(robot_ip, None)


def _interruptible_sleep(robot_ip: str, seconds: float):
    """중지/일시정지 가능한 대기 — 1초 간격으로 plain check.
    paused 중에는 elapsed 가 진행되지 않음 (재개 시점부터 다시 카운트)."""
    elapsed = 0.0
    while elapsed < seconds:
        _check_stop(robot_ip)
        _wait_if_paused(robot_ip)
        sleep_time = min(1.0, seconds - elapsed)
        time.sleep(sleep_time)
        elapsed += sleep_time


def update_job_status(robot_ip: str, **kwargs):
    """작업 상태 업데이트"""
    if robot_ip not in _job_status:
        _job_status[robot_ip] = {}
    _job_status[robot_ip].update(kwargs)


def clear_job_status(robot_ip: str):
    """작업 상태 제거"""
    _job_status.pop(robot_ip, None)


def get_job_status(robot_ip: str) -> dict | None:
    """작업 상태 조회"""
    return _job_status.get(robot_ip)


def get_all_job_status() -> dict:
    """모든 로봇 작업 상태 조회"""
    return dict(_job_status)


# ── 로봇 REST API 헬퍼 ──

def robot_url(ip: str, path: str) -> str:
    return f"http://{ip}:{ROBOT_PORT}{path}"


def robot_get(ip: str, path: str, retries: int = 3) -> dict:
    for attempt in range(retries):
        try:
            r = requests.get(robot_url(ip, path), timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            return r.json()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if attempt < retries - 1:
                time.sleep(3)
            else:
                raise


def robot_post(ip: str, path: str, json_body: dict | None = None, retries: int = 3) -> dict:
    # ★ 이동 명령은 반드시 '잭 정지' 확인을 거친다 (2026-09-29 현장 사고 — _motion_lock 주석).
    #   이동을 보내는 곳이 여러 갈래라 여기 한 곳에서 막아야 빠짐이 없다.
    if path == "/chassis/moves":
        with _motion_guard(ip, "이동 명령"):
            return _robot_post_raw(ip, path, json_body, retries)
    return _robot_post_raw(ip, path, json_body, retries)


def _robot_post_raw(ip: str, path: str, json_body: dict | None = None, retries: int = 3) -> dict:
    for attempt in range(retries):
        try:
            r = requests.post(robot_url(ip, path), json=json_body or {}, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            return r.json()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if attempt < retries - 1:
                time.sleep(3)
            else:
                raise


def robot_patch(ip: str, path: str, json_body: dict, timeout: Optional[float] = None) -> dict:
    r = requests.patch(robot_url(ip, path), json=json_body,
                       timeout=(HTTP_TIMEOUT if timeout is None else timeout))
    r.raise_for_status()
    return r.json()


class ZoneBlocked(Exception):
    """이동 경로의 zone 이 다른 로봇에 점유되어 이동을 보류해야 함 (safe_move 재시도 대상)."""


def create_move(ip: str, move_type: str, target_x: float, target_y: float,
                target_ori: float = 0, retries: int = 5, **extra) -> int:
    # Zone 사전 락 — 이번 이동이 zone(좁은 통로 등)을 지나가면 다른 로봇 점유 해제까지 대기.
    rid = _running_robot_id_by_ip.get(ip)
    if rid is not None and move_type != "charge":
        proceed = True
        try:
            from app.services.zone_guard import acquire_zones_for_move
            proceed, _zones = acquire_zones_for_move(
                ip, rid, target_x, target_y,
                is_stop_fn=lambda: _stop_flags.get(ip, False),
            )
        except Exception as e:
            logger.warning(f"[zone_guard] acquire 실패(무시): {e}")
            proceed = True  # zone 가드 자체 오류는 이동을 막지 않음(기존 동작 보존)
        if not proceed:
            # 점유 미해제(타임아웃) 또는 중지 요청 — 강제 진입하지 않는다.
            if _stop_flags.get(ip, False):
                raise RuntimeError("zone 대기 중 중지 요청")
            raise ZoneBlocked(f"zone 점유 — 이동 보류 (robot {rid})")
    body = {
        "creator": "rcs",
        "type": move_type,
        "target_x": target_x,
        "target_y": target_y,
        "target_ori": target_ori,
        **extra,
    }
    for attempt in range(retries):
        try:
            resp = robot_post(ip, "/chassis/moves", body)
            return resp.get("id")
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 400 and attempt < retries - 1:
                logger.warning(f"[move] 400 에러, {5}초 후 재시도 ({attempt+1}/{retries})")
                time.sleep(5)
            else:
                from app.crud.activity_log import log_activity
                log_activity("robot", "move_error", f"이동 명령 실패 ({move_type}): {str(e)}", source="jack_service")
                raise


# 좌표 자체가 잘못된 경우 영원히 도는 것 방지용 대형 한도 (≈ 200 * 5s = 17분)
SAFE_MOVE_DEFAULT_MAX_ATTEMPTS = 200

# 이동 실패 코드 — 로봇 펌웨어 값.
# 재시도가 잦은데(2026-09-07 실측: 2~5회차) 사유가 로그에 안 남아 원인을 못 짚었다.
# 재시도 1회는 retry_delay 5초를 그냥 버리므로, 무엇 때문인지 보이게 한다.
MOVE_FAIL_REASONS = {
    0: "없음", 1: "알 수 없음", 2: "맵 획득 실패",
    3: "출발점이 맵 밖", 4: "도착점이 맵 밖",
    5: "출발점이 이동 불가 영역", 6: "도착점이 이동 불가 영역",
    7: "출발점과 도착점이 동일", 8: "글로벌 경로 확장데이터 계산 실패",
    9: "경로 연결 안 됨", 10: "경로 계산 타임아웃", 11: "글로벌 경로 없음",
    12: "글로벌 경로에서 출발점 잡기 실패", 13: "글로벌 경로에서 도착점 잡기 실패",
    14: "경로 계획 장시간 실패", 15: "이동 타임아웃",
    16: "센서 데이터 이상", 17: "충전 케이블 연결됨", 18: "회전 타임아웃",
    100: "충전 재시도 초과", 101: "충전독 감지 오류", 102: "도킹 신호 미수신",
    103: "유효하지 않은 충전독 위치", 104: "이미 충전 중", 105: "충전 전류 미감지",
    400: "유효하지 않은 트랙 포인트", 401: "트랙 시작점에서 너무 멀리 있음",
    500: "유효하지 않은 랙 감지 위치", 501: "랙 감지 오류",
    502: "랙 도킹 재시도 초과", 503: "언로드 지점 점유됨", 504: "언로드 지점 도달 불가",
}


def describe_fail(result: dict) -> str:
    """이동 결과에서 실패 사유를 사람이 읽을 수 있게. 없으면 빈 문자열."""
    fr = result.get("fail_reason")
    if fr in (None, 0):
        return ""
    name = MOVE_FAIL_REASONS.get(fr, "정의되지 않은 코드")
    extra = result.get("fail_reason_str")
    tail = f" / {extra}" if extra and extra != "None - None" else ""
    return f" fail_reason={fr}({name}){tail}"


def safe_move(ip: str, move_type: str, target_x: float, target_y: float,
              target_ori: float = 0, retry_delay: float = 5.0,
              max_attempts: int | None = None, timeout: int = MOVE_TIMEOUT,
              poll: float | None = None, **extra) -> dict:
    """create_move + wait_move 통합 + 자동 재시도.

    "작업이 무조건 이어가도록" 설계:
      - 통신 실패(ConnectionError 등) → 짧은 대기 후 재시도
      - wait_move 결과 'failed' / 'timeout' → 대기 후 재시도
      - 사용자 중지(_check_stop) → RuntimeError 로 즉시 빠져나감
      - 'succeeded' / 'cancelled' → 결과 반환
      - max_attempts=None 이면 SAFE_MOVE_DEFAULT_MAX_ATTEMPTS(200회 ≈ 17분) 까지 재시도.
        그 이상은 좌표 자체 오류 가능성 — 영원히 도는 것 방지.
    """
    if max_attempts is None:
        max_attempts = SAFE_MOVE_DEFAULT_MAX_ATTEMPTS
    attempt = 0
    last_result: dict = {}
    while True:
        _check_stop(ip)
        _wait_if_paused(ip)
        attempt += 1
        # ★ 2026-11-30 — 다시 보낼 때는 경유지 좌표열을 **현재 위치부터** 자른다.
        #   장애물 정지(이동 취소) 뒤 재개하거나 실패 후 재시도할 때, 처음 좌표열을 그대로 주면
        #   로봇이 출발점으로 되돌아가거나 401(트랙 시작점에서 너무 멂)로 실패한다.
        if attempt > 1 and extra.get("route_coordinates"):
            try:
                from app.routers.map import _read_tracked_pose
                from app.services.waypoint_route import trim_route
                p = _read_tracked_pose(ip, timeout=3.0)
                if p and p.get("position"):
                    extra = dict(extra)
                    extra["route_coordinates"] = trim_route(
                        extra["route_coordinates"], float(p["position"][0]), float(p["position"][1]))
                    logger.info(f"[safe_move] {ip} 재발행 — 경로를 현재 위치부터 자름: "
                                f"{extra['route_coordinates']}")
            except Exception as e:
                logger.warning(f"[safe_move] {ip} 경로 자르기 실패(원래 경로로 재발행): {e}")
        # 1) 이동 명령 발행
        try:
            move_id = create_move(ip, move_type, target_x, target_y, target_ori, **extra)
        except RuntimeError:
            raise
        except ZoneBlocked as e:
            # 통로 점유 — 강제 진입 대신 보류 후 재시도 (통로가 빌 때까지 대기)
            logger.info(f"[safe_move] {ip} 통로 점유로 이동 보류 (시도 {attempt}): {e}")
            update_job_status(ip, message=f"통로 혼잡 — 양보 대기 중 ({attempt}회차)")
            if max_attempts is not None and attempt >= max_attempts:
                return {"state": "failed", "fail_message": "zone 점유 지속 — 이동 보류 한도 초과"}
            _interruptible_sleep(ip, retry_delay)
            continue
        except Exception as e:
            logger.warning(f"[safe_move] {ip} create_move 실패 (시도 {attempt}): {e}")
            update_job_status(ip, message=f"통신 오류 — 재시도 중 ({attempt}회차)")
            if max_attempts is not None and attempt >= max_attempts:
                return {"state": "failed", "fail_message": f"create_move 통신 실패: {e}"}
            _interruptible_sleep(ip, retry_delay)
            continue
        # 2) 이동 완료 대기
        try:
            result = wait_move(ip, move_id, timeout=timeout, poll=poll)
        except RuntimeError:
            raise
        except Exception as e:
            logger.warning(f"[safe_move] {ip} wait_move 통신 실패 (시도 {attempt}): {e}")
            update_job_status(ip, message=f"통신 오류 — 재시도 중 ({attempt}회차)")
            if max_attempts is not None and attempt >= max_attempts:
                return {"state": "failed", "fail_message": f"wait_move 통신 실패: {e}"}
            _interruptible_sleep(ip, retry_delay)
            continue
        last_result = result
        state = str(result.get("state", "")).lower()
        if state == "succeeded":
            if attempt > 1:
                logger.info(f"[safe_move] {ip} {attempt}회차 만에 성공 ({move_type})")
                update_job_status(ip, message=f"재시도 {attempt}회차에 이동 성공")
            return result
        if state == "cancelled":
            # paused/resumed 로 인한 cancel — 재개 후 같은 이동 재시도
            # (2026-11-30) 안전거리 장애물 정지가 막 풀린 경우의 취소도 같은 이동을 이어 간다
            if (result.get("_paused_cancel") or _paused_flags.get(ip)
                    or safety_is_held(ip, include_recent=True)):
                logger.info(f"[safe_move] {ip} pause/resume 으로 cancel — 같은 이동 재시도")
                _wait_if_paused(ip)
                _check_stop(ip)
                continue
            return result
        # 3) failed / timeout / unknown → 재시도
        fail_msg = result.get("fail_message") or state or "unknown"
        logger.warning(
            f"[safe_move] {ip} 이동 미완료 (시도 {attempt}, state={state}, "
            f"type={move_type}, id={move_id}, 목표=({target_x:.2f},{target_y:.2f})): "
            f"{fail_msg}{describe_fail(result)}")
        update_job_status(ip, message=f"이동 미완료 ({fail_msg}) — 재시도 중 ({attempt}회차)")
        if max_attempts is not None and attempt >= max_attempts:
            return last_result
        _interruptible_sleep(ip, retry_delay)


def wait_move(ip: str, move_id: int, timeout: int = MOVE_TIMEOUT,
              poll: float | None = None) -> dict:
    """`poll` 은 상태 확인 주기(초). None 이면 POLL_INTERVAL.

    짧은 이동은 `POLL_INTERVAL_SHORT` 를 넘겨 경계 대기를 줄인다.
    """
    poll = POLL_INTERVAL if poll is None else float(poll)
    deadline = time.time() + timeout
    saw_pause = False  # 이번 wait 동안 paused 들어간 적 있는지 추적
    while time.time() < deadline:
        _check_stop(ip)
        if _paused_flags.get(ip):
            saw_pause = True
        _wait_if_paused(ip)
        resp = robot_get(ip, f"/chassis/moves/{move_id}")
        state = resp.get("state", "")
        if state == "cancelled":
            # 안전존이 허용치를 바꾸려고 새 명령으로 갈아탔다 — 새 id 를 이어서 기다린다
            nid = _follow_replaced(ip, move_id)
            if nid:
                logger.info(f"[wait_move] {ip} move#{move_id} → #{nid} 로 갈아탐(허용치 변경) — 계속 대기")
                move_id = nid
                continue
        if state in ("succeeded", "failed", "cancelled"):
            # paused 때문에 발생한 cancel 임을 표시 — safe_move 가 재시도하도록
            if state == "cancelled" and saw_pause:
                resp["_paused_cancel"] = True
            return resp
        time.sleep(poll)
    return {"state": "timeout", "fail_message": f"Move {move_id} timed out after {timeout}s"}


# 잭 상태 판정 임계값
#
# ⚠️ 2026-09-28 실측으로 종전 해석이 뒤집혔다 — **`weight` 는 랙 무게가 아니다.**
#   crawler_s300_op5 에서 **랙 없이** 잭업만 했는데 weight=87 이 나왔다
#   (progress 1.0 / weight 87 / state hold). 잭 기구 자체 하중이다.
#   2026-08-18 에 "랙 적재 weight=85" 로 적어둔 것은 랙과 무관한 값이었다.
#   → 따라서 아래 두 값으로는 **랙 유무를 가릴 수 없다.** 실질적으로 판정하는 것은
#     `progress` 하나이고, 그 의미는 "랙이 있나" 가 아니라 **"잭이 올라가 있나"** 다.
#   값은 그대로 둔다(잭업 상태면 weight 조건은 항상 충족되므로 무해).
JACK_UP_PROGRESS_MIN = 0.9      # 이 이상이면 잭이 올라간 것
JACK_LOADED_WEIGHT_MIN = 10.0   # 하중이 실렸는가 — 잭업이면 랙 유무와 무관하게 충족된다

# 잭 동작 '완료' 판정 (wait_jack_settled)
#   실측 — 잭업은 progress 0.03 → 1.0 까지 약 11.8초, 1초 간격으로 발행된다.
#   상한은 실측의 2배로 잡았다. 랙을 들면 더 걸릴 수 있다.
JACK_SETTLED_UP = 0.95          # 이 이상 + state 가 jacking_* 이 아니면 잭업 완료
JACK_SETTLED_DOWN = 0.05        # 이 이하 + 같은 조건이면 잭다운 완료
JACK_SETTLE_TIMEOUT = 25.0      # 완료 확인 상한(초). 넘으면 경고만 남기고 진행한다


# ── 적재 여부(랙을 들고 있는가) — LGIT 요청 1번 2단 속도용 ──────
#
# ★ 여기(jack_service)에서 갱신하는 것이 핵심이다.
#   잭을 올리는 경로가 배차 워커·원격제어·잭 테스트로 여러 갈래인데, 전부 아래
#   jack_up/jack_down 을 거친다. 여기서 한 번 갱신하면 **모든 호출자가 자동으로
#   커버된다.** 호출부마다 플래그를 세우면 언젠가 한 군데를 빠뜨린다.
#
# 서버 재시작 시 이 값은 사라진다 → boot_recovery 가 is_rack_loaded() 로 1회 보정한다.
_laden_flags: dict[str, bool] = {}


def is_laden(ip: str) -> bool:
    """지금 랙을 들고 있는 것으로 보는가. 모르면 False(= 공차, 종전 속도)."""
    return bool(_laden_flags.get(ip, False))


def set_laden(ip: str, laden: bool, *, apply_speed: bool = True) -> None:
    """적재 상태를 바꾸고, 바뀌었으면 그 즉시 해당 속도를 로봇에 1회 적용한다.

    안전존(safety_zone)이 꺼져 있을 수도 있으므로 여기서도 직접 보낸다.
    켜져 있으면 안전존이 `_base_speed()` 로 같은 값을 계속 유지한다.
    """
    before = _laden_flags.get(ip)
    _laden_flags[ip] = bool(laden)
    if before == bool(laden) or not apply_speed:
        return
    logger.info(f"[speed] {ip} 적재 상태 변경: {before} → {bool(laden)}")
    apply_state_speed(ip)


def apply_angular_speed(ip: str) -> bool:
    """회전 속도 상한을 로봇에 적용한다 (2026-11-25). 실패해도 예외를 올리지 않는다.

    직진 속도와 **따로 보낸다** — 이 로봇(RC1)은 직진 속도 0 을 HTTP 500 으로 거부했다.
    회전 키도 거부할 수 있으므로, 같이 보내다 직진 속도까지 못 들어가는 일이 없게 분리한다.
    """
    try:
        from app.services import speed_settings
        v = speed_settings.angular_for(ip)
        r = requests.post(robot_url(ip, "/robot-params"),
                          json={"/wheel_control/max_angular_velocity": float(v)},
                          timeout=5)
        ok = r.status_code < 400
        why = "성공" if ok else f"거부(HTTP {r.status_code} {r.text[:80]})"
        logger.info(f"[speed] {ip} 회전 속도 {v} rad/s 적용 {why}")
        return ok
    except Exception as e:
        logger.warning(f"[speed] {ip} 회전 속도 적용 실패(무시): {e}")
        return False


def apply_state_speed(ip: str) -> bool:
    """지금 적재 상태에 맞는 속도를 로봇에 적용한다. 실패해도 예외를 올리지 않는다."""
    try:
        from app.services import speed_settings
        v = speed_settings.speed_for(ip, is_laden(ip))
        r = requests.post(robot_url(ip, "/robot-params"),
                          json={"/wheel_control/max_forward_velocity": float(v)},
                          timeout=5)
        ok = r.status_code < 400
        logger.info(f"[speed] {ip} {'적재' if is_laden(ip) else '공차'} 속도 "
                    f"{v} m/s 적용 {'성공' if ok else f'거부(HTTP {r.status_code})'}")
        return ok
    except Exception as e:
        logger.warning(f"[speed] {ip} 속도 적용 실패(무시): {e}")
        return False


def wait_jack_settled(ip: str, want_up: bool, timeout: float = JACK_SETTLE_TIMEOUT) -> Optional[bool]:
    """잭이 실제로 끝까지 움직였는지 `progress` 로 확인한다. 판정 불가면 None.

    ★ 왜 필요한가 (2026-09-28 실측)
      종전에는 명령을 보낸 뒤 **고정 10초**(JACK_WAIT_SEC)만 기다리고 다음 단계로 갔다.
      그런데 잭업 완료까지 **11.8초**가 걸린다(랙 없이 측정. 랙을 들면 더 걸린다).
      즉 10초 시점에는 `progress 0.8~0.9` 로 아직 올라가는 중이었다.
      그 상태로 이동을 시작해서
        · 랙이 부분적으로만 들린 채 끌려가고 (흔들림·낙하 위험)
        · 서버가 잭 상태를 물으면 `progress < 0.9` 라 **"랙 없음"** 으로 답해
          강제 종료가 랙을 안 내려놓고 충전소까지 랙을 들고 갔다.

      ※ `/jack_state` 는 **변화가 있을 때만** 발행되는 저빈도 토픽이라
        동작 중에는 1초 간격으로 오고, 멈추면 더 안 온다. 그래서 스트림을
        계속 읽되 목표에 닿으면 즉시 끝낸다.

    반환: True=완료 확인 / False=상한까지 못 닿음 / None=통신 실패로 판정 불가
    """
    import websocket  # 선택 의존성 — read_jack_state 와 같은 방식
    target = "올라감" if want_up else "내려감"
    ws = None
    last: Optional[float] = None
    try:
        ws = websocket.create_connection(f"ws://{ip}:{ROBOT_PORT}/ws/v2/topics", timeout=6)
        ws.send(_json.dumps({"enable_topic": "/jack_state"}))
        ws.settimeout(2.0)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                pkt = _json.loads(ws.recv())
            except Exception:
                continue          # 수신 타임아웃 — 상한까지는 계속 본다
            if pkt.get("topic") != "/jack_state":
                continue
            try:
                progress = float(pkt.get("progress") or 0)
            except (TypeError, ValueError):
                continue
            last = progress
            state = str(pkt.get("state") or "")
            moving = state.startswith("jacking")
            done = (progress >= JACK_SETTLED_UP if want_up else progress <= JACK_SETTLED_DOWN)
            if done and not moving:
                logger.info(f"[jack] {ip} 잭 {target} 완료 확인 — progress={progress}")
                return True
        logger.warning(f"[jack] {ip} 잭 {target} 완료 확인 실패 — {timeout:.0f}초 안에 "
                       f"목표에 못 닿음 (마지막 progress={last})")
        return False
    except Exception as e:
        logger.warning(f"[jack] {ip} 잭 {target} 완료 확인 불가(통신): {e}")
        return None
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


# ══════════════════════════════════════════════════════════════════
#  잭 동작 ↔ 이동 상호 배제 (2026-09-29 현장 사고)
#
#  무슨 일이 있었나 — 로봇 bag 의 /jack_state 와 바퀴 명령을 겹쳐 본 결과
#    14:58:56~59:06  잭 내림 92% → 0% (10초) 동안 **0.80 m/s 로 주행**
#    14:45:01~09     잭 내림 중 0.28~0.30 m/s 로 이동·회전
#    14:37:14~22     잭 내림 중 0.54 m/s 로 주행
#  강제 종료 뒤 '잭 내림(후속 처리)' 과 '다음 작업 이동(워커)' 이 서로를 기다리지
#  않고 각자 로봇에 명령을 보낸 것이 원인이다(dispatch_service 쪽 수정 참조).
#
#  그쪽을 고쳐도 같은 모양의 경로가 또 생길 수 있다. 그래서 **로봇 단위 잠금**을
#  하나 두고, 잭 명령(보내기 ~ 완료 확인)과 이동 명령(보내기)이 같은 잠금을 쓴다.
#    · 잭이 움직이는 동안에는 이동 명령이 **나갈 수 없다** (잠금 대기)
#    · 잭 완료를 확인하지 못했으면 이동 직전에 로봇에 잭 상태를 **다시 묻고**,
#      멈춘 것이 확인될 때만 보낸다. 끝내 확인이 안 되면 **보내지 않는다** (JackBusy)
#    · 반대로 로봇이 이동 중이면 잭 명령을 보내지 않는다 (MoveActive)
#  이동을 보내는 곳이 여러 갈래(워커·후속 처리·충전 복귀·도킹·원격 제어)라서
#  robot_post 한 곳에 걸었다 — 호출부를 하나씩 고치면 언젠가 하나를 빠뜨린다.
# ══════════════════════════════════════════════════════════════════
class JackBusy(RuntimeError):
    """잭이 움직이는 중(또는 멈춤을 확인 못 함)이라 이동 명령을 보내지 않았다.

    RuntimeError 를 상속한다 — 호출부들이 '사용자 중지' 처럼 즉시 빠져나가게 하려는 것이다
    (safe_move 는 RuntimeError 를 재시도하지 않고 그대로 올린다). 로봇은 그 자리에 선다.
    """


class MoveActive(RuntimeError):
    """로봇이 이동 명령을 수행 중이라 잭 명령을 보내지 않았다."""


# 이동 명령 직전 잭 정지 확인 상한(초). 잭 한 번 동작(약 10~12초)의 3배.
JACK_GUARD_WAIT = 35.0
# 잭 명령 직전 '로봇이 이동 중인가' 확인 상한(초).
MOVE_IDLE_WAIT = 10.0

_motion_locks: dict[str, "_threading.RLock"] = {}
_motion_locks_guard = None      # 아래에서 초기화 (threading import 가 파일 뒤쪽에 있다)
# 잭 명령을 보냈는데 '멈춤' 을 아직 확인하지 못한 로봇
_jack_unconfirmed: set[str] = set()


def _motion_lock(ip: str):
    global _motion_locks_guard
    import threading
    if _motion_locks_guard is None:
        _motion_locks_guard = threading.Lock()
    with _motion_locks_guard:
        lk = _motion_locks.get(ip)
        if lk is None:
            lk = threading.RLock()
            _motion_locks[ip] = lk
        return lk


class _motion_guard:
    """`with _motion_guard(ip, why):` — 이동 명령(또는 직접 제어)을 보내기 전 관문."""

    def __init__(self, ip: str, why: str):
        self.ip, self.why = ip, why
        self.lk = _motion_lock(ip)

    def __enter__(self):
        # 잭 명령이 진행 중이면 그 명령이 끝날(완료 확인까지) 때까지 기다린다
        if not self.lk.acquire(timeout=JACK_SETTLE_TIMEOUT + JACK_GUARD_WAIT):
            raise JackBusy(f"{self.why} 보류 — 잭 동작이 끝나지 않았다 (robot={self.ip})")
        try:
            _wait_jack_still(self.ip, self.why)
        except BaseException:
            self.lk.release()
            raise
        return self

    def __exit__(self, *exc):
        self.lk.release()
        return False


def _wait_jack_still(ip: str, why: str) -> None:
    """잭 멈춤을 확인하지 못한 로봇이면, 로봇에 직접 물어 멈춘 것을 확인한다."""
    if ip not in _jack_unconfirmed:
        return
    deadline = time.time() + JACK_GUARD_WAIT
    last = "응답 없음"
    while time.time() < deadline:
        st = read_jack_state(ip, timeout=4.0)
        if st:
            state = str(st.get("state") or "")
            last = f"state={state} progress={st.get('progress')}"
            if not state.startswith("jacking"):
                _jack_unconfirmed.discard(ip)
                logger.info(f"[jack-guard] {ip} {why} 전 잭 정지 확인 — {last}")
                return
        time.sleep(1.0)
    logger.error(f"[jack-guard] ★ {ip} {why} 거부 — 잭 정지를 {JACK_GUARD_WAIT:.0f}초 안에 "
                 f"확인하지 못했다 ({last}). 로봇을 움직이지 않는다")
    raise JackBusy(f"{why} 거부 — 잭 정지 확인 불가 ({last})")


def _ensure_not_moving(ip: str, why: str) -> None:
    """로봇이 이동 명령을 수행 중이면 잭을 움직이지 않는다 (잠시 기다린 뒤에도 그러면 거부)."""
    deadline = time.time() + MOVE_IDLE_WAIT
    while True:
        try:
            cur = robot_get(ip, "/chassis/moves/current", retries=1)
            state = str((cur or {}).get("state") or "").lower()
        except requests.exceptions.HTTPError:
            return                      # 현재 이동 없음(404 등)
        except Exception as e:
            # 조회 실패 — 잭 명령도 같은 망을 타므로 판단을 미루지 않는다.
            # 이동 쪽은 _motion_guard 가 이미 막고 있다(같은 잠금 안이다).
            logger.warning(f"[jack-guard] {ip} {why} 전 이동 상태 조회 실패(진행): {e}")
            return
        if state != "moving":
            return
        if time.time() >= deadline:
            logger.error(f"[jack-guard] ★ {ip} {why} 거부 — 로봇이 이동 중이다 "
                         f"({MOVE_IDLE_WAIT:.0f}초 기다려도 끝나지 않음)")
            raise MoveActive(f"{why} 거부 — 로봇이 이동 중")
        time.sleep(0.5)


def _confirm_jack(ip: str, want_up: bool, extra: float = 15.0) -> bool:
    """wait_jack_settled 가 확인하지 못했을 때 한 번 더 — 로봇에 직접 물어본다."""
    deadline = time.time() + extra
    while time.time() < deadline:
        st = read_jack_state(ip, timeout=4.0)
        if st:
            try:
                p = float(st.get("progress") or 0)
            except (TypeError, ValueError):
                p = None
            state = str(st.get("state") or "")
            if p is not None and not state.startswith("jacking") and \
                    (p >= JACK_SETTLED_UP if want_up else p <= JACK_SETTLED_DOWN):
                logger.info(f"[jack] {ip} 재확인으로 잭 {'올라감' if want_up else '내려감'} "
                            f"완료 확인 — progress={p}")
                return True
        time.sleep(1.0)
    return False


def jack_settled(ip: str) -> bool:
    """마지막 잭 명령이 끝까지 움직인 것을 확인했는가."""
    return ip not in _jack_unconfirmed


def jack_up(ip: str) -> dict:
    with _motion_lock(ip):
        _ensure_not_moving(ip, "잭업")
        _jack_unconfirmed.add(ip)      # 확인 전까지는 '움직이는 중' 으로 본다
        # robot_post 는 실패하면 예외를 던진다 → 여기까지 오면 명령이 접수된 것이다
        res = robot_post(ip, "/services/jack_up")
        # ★ 명령 '접수' 와 잭이 '다 올라간 것' 은 다르다 — 끝까지 기다린다.
        #   여기서 기다리므로 호출부(25곳)는 손대지 않아도 전부 커버된다.
        #   완료를 못 봤어도(False/None) 적재로 본다 — 랙이 부분이라도 들려 있을 수
        #   있고, "들고 있는데 없다고 보는 것" 이 훨씬 위험하다.
        settled = wait_jack_settled(ip, want_up=True)
        if settled is not True:
            settled = _confirm_jack(ip, want_up=True)
        if settled is True:
            _jack_unconfirmed.discard(ip)
        else:
            logger.warning(f"[jack] {ip} 잭업 완료를 확인하지 못했다 — 적재로 간주. "
                           f"다음 이동 전에 잭 정지를 다시 확인한다")
        set_laden(ip, True)
        return res


def jack_down(ip: str) -> dict:
    with _motion_lock(ip):
        _ensure_not_moving(ip, "잭다운")
        _jack_unconfirmed.add(ip)
        res = robot_post(ip, "/services/jack_down")
        # 잭다운은 반대다 — 다 내려간 것을 못 봤으면 **아직 들고 있다고 본다.**
        #   공차로 잘못 세우면 랙을 든 채 공차 속도로 달리고, 강제 종료가
        #   "내릴 것 없다" 고 판단해 그대로 지나간다.
        settled = wait_jack_settled(ip, want_up=False)
        if settled is not True:
            settled = _confirm_jack(ip, want_up=False)
        if settled is not True:
            logger.warning(f"[jack] {ip} 잭다운 완료를 확인하지 못했다 — 적재 플래그를 유지하고, "
                           f"다음 이동 전에 잭 정지를 다시 확인한다")
            return res
        _jack_unconfirmed.discard(ip)
        set_laden(ip, False)
        return res


def read_jack_state(ip: str, timeout: float = 6.0) -> Optional[dict]:
    """WS /jack_state 로 잭 상태 1건 읽기. 실패 시 None.

    반환 예: {'state':'hold', 'progress':1.0, 'weight':85}
    실측(2026-09-28, crawler_s300_op5): 잭업 progress=1.0 weight=87 / 잭다운 0.0/0
      — **랙 유무와 무관**하다. weight 해석은 is_rack_loaded 의 주석을 볼 것.
    state 는 멈춘 뒤 두 경우 모두 'hold' 라 구분에 쓸 수 없다.
      단 움직이는 중에는 'jacking_up' / 'jacking_down' 이 온다.

    ★ 첫 패킷이 아니라 **짧은 창 안의 마지막 패킷**을 쓴다(2026-09-28).
      잭이 움직이는 중에는 1초 간격으로 발행되므로, 첫 패킷을 그대로 쓰면
      이미 지나간 중간값(예: progress 0.6)으로 판정할 수 있다.
    """
    import websocket  # 선택 의존성 — 여기서만 사용
    ws = None
    latest = None
    try:
        ws = websocket.create_connection(f"ws://{ip}:{ROBOT_PORT}/ws/v2/topics", timeout=timeout)
        ws.send(_json.dumps({"enable_topic": "/jack_state"}))
        deadline = time.time() + timeout
        # 첫 패킷을 받은 뒤 이 시간만 더 보고, 더 새 것이 있으면 그것을 쓴다.
        #   토픽이 저빈도라 길게 기다리면 호출부가 그만큼 멈춘다.
        settle_window = 1.2
        window_end = None
        while time.time() < deadline:
            if window_end is not None and time.time() >= window_end:
                break
            try:
                ws.settimeout(max(0.2, min(1.5, deadline - time.time())))
                pkt = _json.loads(ws.recv())
            except Exception:
                break           # 더 올 게 없다 — 지금까지 받은 것 중 최신을 쓴다
            if pkt.get("topic") == "/jack_state":
                latest = pkt
                if window_end is None:
                    window_end = time.time() + settle_window
        if latest is not None:
            return latest
    except Exception as e:
        logger.warning(f"[jack] /jack_state 읽기 실패 ({ip}): {e}")
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
    return None


def is_rack_loaded(ip: str, timeout: float = 6.0) -> Optional[bool]:
    """**잭이 올라가 있는가?** 판정 불가(통신 실패)면 None.

    ⚠️ 이름이 `rack_loaded` 지만 **랙 유무는 판정하지 못한다**(2026-09-28 실측).
      랙 없이 잭업만 해도 weight=87 이 나오므로 `weight` 조건은 랙을 구분하지 않고,
      실제로 보는 것은 `progress` 하나다. 호출부는 이 함수의 False 를
      "랙이 없다" 로 읽지 말고 **"잭이 올라가 있지 않다"** 로 읽어야 한다.
      랙을 들었는지는 서버가 잭업을 보냈는지(`is_laden`)와 함께 봐야 한다 —
      잭업이 미완이면 랙이 부분적으로 들려 있어도 여기서는 False 가 나온다.

    ★ 종전 주석("잭만 올리고 랙이 없으면 weight 가 0 에 가깝다")은 틀렸다.
    """
    st = read_jack_state(ip, timeout=timeout)
    if not st:
        return None
    try:
        progress = float(st.get("progress") or 0)
        weight = float(st.get("weight") or 0)
    except (TypeError, ValueError):
        return None
    return progress >= JACK_UP_PROGRESS_MIN and weight >= JACK_LOADED_WEIGHT_MIN


def cancel_current_move(ip: str, timeout: Optional[float] = None) -> dict:
    return robot_patch(ip, "/chassis/moves/current", {"state": "cancelled"}, timeout=timeout)


# 감속 정지 (decelerate_to_stop)
#   멈춘 것으로 볼 속도. 위치추정이 정지 중에도 몇 cm 씩 흔들리므로 0 으로 두면 안 된다.
STOP_SPEED_EPS = 0.06      # m/s
STOP_WAIT_SEC = 6.0        # 감속 대기 상한(초).
#   계산상 1.2 m/s ÷ 2.0 m/s² = 0.6초면 되지만, 현장에서 2.5초 안에 못 멈췄다
#   (2026-09-28 16:44:30 — 마지막 0.08 m/s). LTE 지연으로 속도 0 명령이 늦게
#   닿고, 포즈 차분으로 재는 속도에도 지연이 섞인다. 넉넉히 준다.
STOP_POLL_SEC = 0.15


def _speed_now(ip: str, dt: float = STOP_POLL_SEC) -> Optional[float]:
    """연속 두 포즈의 위치 차분으로 속도(m/s)를 구한다.

    ※ `/tracked_pose` 에는 speed 필드가 없다(AutoXing 문서 명시). 차분이 유일한 수단이다.
    """
    from app.routers.map import _read_tracked_pose
    a = _read_tracked_pose(ip, timeout=2.0)
    if not a or not a.get("position"):
        return None
    t0 = time.time()
    time.sleep(dt)
    b = _read_tracked_pose(ip, timeout=2.0)
    if not b or not b.get("position"):
        return None
    el = max(1e-3, time.time() - t0)
    return math.hypot(float(b["position"][0]) - float(a["position"][0]),
                      float(b["position"][1]) - float(a["position"][1])) / el


def decelerate_to_stop(ip: str, why: str = "") -> bool:
    """**이동 명령을 살려둔 채** 속도 상한을 0 으로 걸어 로봇이 스스로 감속해 서게 한다.

    왜 이렇게 세우는가 (2026-09-28 현장 지적 — 종료 시 급정거)
      종전에는 곧바로 `cancel_current_move` 를 보냈다. 그건 주행 명령 자체를
      버리는 것이라 로봇이 제동으로 선다. 랙을 들고 있으면 더 위험하다.

      반면 `safety_zone` 은 서행도 정지도 **속도로만** 건다 — RED 진입 시
      `max_forward_velocity = 0`. 로봇이 자기 감속도(`max_forward_decel` = -2.0 m/s²)
      를 따라 감속해서 서고, 실기에서 0.7 m/s 에서 0.27 m 만에 섰다(2026-09-07).
      **같은 방식을 종료에도 쓴다.**

    ★ `max_forward_decel` 은 건드리지 않는다. 그 값이 장애물 앞 정지 거리를
      결정하므로, 완화하면 RED 정지까지 같이 둔해진다.

    ★ 호출부는 반드시 **`apply_state_speed(ip)` 로 속도를 되돌려야** 한다.
      0 으로 둔 채 두면 뒤따르는 이동(랙 이탈·복귀)이 한 발도 못 나간다.

    ※ `safety_zone` 과 충돌하지 않는다 — 그쪽은 **존이 전이할 때만** 명령을
      보내므로, 여기서 0 을 걸어도 존 전이가 없으면 되돌리지 않는다.

    반환: 정지를 확인했으면 True. 상한까지 못 멈췄거나 판정 불가면 False.
    """
    tag = f" ({why})" if why else ""

    def _zero() -> bool:
        try:
            r = requests.post(robot_url(ip, "/robot-params"),
                              json={"/wheel_control/max_forward_velocity": 0.0},
                              timeout=5)
            return r.status_code < 400
        except Exception as e:
            logger.warning("[stop] %s 속도 0 전송 실패: %s", ip, e)
            return False

    if not _zero():
        logger.warning("[stop] %s 감속 정지 — 속도 0 거부 — 그대로 취소한다%s", ip, tag)
        return False

    t0 = time.time()
    last = None
    while time.time() - t0 < STOP_WAIT_SEC:
        # ★ 속도 0 을 **매 바퀴 다시 보낸다**.
        #   safety_zone 은 존이 YELLOW/RED 면 `SPEED_REASSERT_SEC`(3초)마다 서행
        #   속도를 재전송한다("화면엔 정지, 실제로는 주행" 을 막으려는 것). 그게
        #   감속 도중에 겹치면 0 이 서행 속도로 덮여 **감속이 완료되지 않는다.**
        #   여기 주기(약 0.15초)가 훨씬 잦으므로 이 창에서는 이쪽이 이긴다.
        _zero()
        v = _speed_now(ip)
        if v is None:
            continue                  # 포즈를 못 읽으면 상한까지 계속 본다
        last = v
        if v <= STOP_SPEED_EPS:
            logger.info("[stop] %s 감속 정지 완료 — %.2f 초%s", ip, time.time() - t0, tag)
            return True
    logger.warning("[stop] %s 감속 정지 — %.1f 초 안에 못 멈췄다(마지막 %s m/s)%s",
                   ip, STOP_WAIT_SEC,
                   f"{last:.2f}" if last is not None else "판정 불가", tag)
    return False


JACK_WAIT_SEC = 10  # 잭 업/다운 고정 대기 시간(초)
JACK_IDLE_TIMEOUT = 30  # 잭 다운 후 로봇 idle 대기 최대 시간


def recover_positioning(ip: str, max_wait_sec: int = 15) -> bool:
    """SLAM 위치 복구 — start_global_positioning 호출 후 global_positioning_state 구독.

    1) start_global_positioning (use_barcode+use_base_map_match)
    2) /global_positioning_state WebSocket 구독하여 성공 대기
    3) 실패 시 current-map 재선택 후 재시도

    반환: True=성공, False=실패
    """
    import websocket as _ws
    import json as _json

    def _attempt() -> bool:
        try:
            requests.post(
                f"http://{ip}:{ROBOT_PORT}/services/start_global_positioning",
                json={"use_barcode": True, "use_base_map_match": True},
                timeout=5,
            )
        except Exception as e:
            logger.warning(f"[recover] start_global_positioning 호출 실패: {e}")
            return False

        # /global_positioning_state 또는 /slam/state 구독
        deadline = time.time() + max_wait_sec
        try:
            ws = _ws.create_connection(f"ws://{ip}:{ROBOT_PORT}/ws/v2/topics", timeout=3)
            try:
                ws.send(_json.dumps({"enable_topic": "/global_positioning_state"}))
                ws.send(_json.dumps({"enable_topic": "/slam/state"}))
            except Exception:
                pass
            ws.settimeout(2)
            while time.time() < deadline:
                try:
                    raw = ws.recv()
                except Exception:
                    continue
                try:
                    pkt = _json.loads(raw)
                except Exception:
                    continue
                topic = pkt.get("topic", "")
                if topic == "/global_positioning_state":
                    state = pkt.get("state", "")
                    if state in ("succeeded", "success", "done"):
                        ws.close()
                        logger.info(f"[recover] 위치 복구 성공 ({ip})")
                        return True
                    if state in ("failed", "error"):
                        ws.close()
                        logger.warning(f"[recover] 위치 복구 실패 state={state}")
                        return False
                elif topic == "/slam/state":
                    if pkt.get("lidar_matched") or pkt.get("reliable"):
                        ws.close()
                        logger.info(f"[recover] SLAM 매칭 확인 ({ip})")
                        return True
            ws.close()
        except Exception as e:
            logger.warning(f"[recover] WebSocket 오류: {e}")
        return False

    # 1차 시도
    if _attempt():
        return True

    # 2차: current-map 재선택 후 재시도
    try:
        cur = requests.get(f"http://{ip}:{ROBOT_PORT}/chassis/current-map", timeout=5)
        if cur.status_code == 200:
            map_id = cur.json().get("id")
            if map_id:
                requests.post(
                    f"http://{ip}:{ROBOT_PORT}/chassis/current-map",
                    json={"map_id": map_id}, timeout=10,
                )
                time.sleep(3)
                logger.info(f"[recover] current-map 재선택 후 재시도")
    except Exception as e:
        logger.warning(f"[recover] current-map 재선택 실패: {e}")

    return _attempt()


# 랙 인식 실패 방어용 — 단계별 회복 후 재시도
ALIGN_MAX_RETRIES = 4
# (2026-09-08 제거) ALIGN_BACKOFF_M / ALIGN_LATERAL_OFFSET_M
#   랙 인식 실패 시 후진 0.5m·측면 0.3m 로 물러나던 값이다.
#   좁은 통로에서 뒤로 물러나는 동작 자체가 위험하다는 현장 판단으로 제거했다.
#   지금은 제자리에서 기다렸다 다시 시도한다.
ALIGN_WAIT_SEC = 10              # 재시도 전 제자리 대기 (초)


# ── 도킹(랙 정렬) 실패 알림 — LGIT 요청 2번 ───────────────────
# 동작(4회 재시도 후 충전소 복귀)은 **바꾸지 않는다.** 알림만 얹는다.
#
# ★ 알림은 배송 모드의 R 픽업에서만 켠다(`notify_ctx` 를 준 호출만).
#   인터랙티브 모드·경유지 순회의 align 에서도 뜨면 "대차를 정위치해 주세요" 가
#   랙과 상관없는 화면에 뜬다.
DOCK_NOTICE_TTL_SEC = 1800.0     # 해제 코드가 어떤 이유로 안 돌아도 30분이면 스스로 사라진다


def _dock_notice_key(ip: str) -> str:
    """로봇 1대당 도킹 알림 1건. 회차가 올라가면 같은 키로 갈아끼운다."""
    return f"dock_fail:{ip}"


def clear_dock_notice(ip: str) -> None:
    """도킹 실패 알림 해제. 정렬 성공·충전소 복귀 완료 시 호출한다."""
    try:
        from app.services import notice_service
        notice_service.clear(_dock_notice_key(ip))
    except Exception:
        pass


def set_dock_outcome_notice(ip: str, poi_id, where: str, text: str) -> None:
    """4회 실패 뒤 **실제로 무엇을 하는지**를 같은 자리에 덮어쓴다.

    `_push_dock_notice(final=True)` 는 "이 작업을 중단합니다" 까지만 말한다.
    그다음 행선지(다음 작업 / 충전소)는 배차 쪽만 알기 때문에 거기서 부른다.
    같은 key 를 쓰므로 줄이 늘지 않고 갈아끼워진다.
    """
    try:
        from app.services import notice_service
        targets = [notice_service.TARGET_CONSOLE]
        if poi_id:
            targets.append(notice_service.poi_target(poi_id))
        head = f"[{where}] " if where else ""
        notice_service.push(notice_service.KIND_DOCK_FAIL_FINAL,
                            f"{head}{text}", targets=targets,
                            key=_dock_notice_key(ip), ttl_sec=DOCK_NOTICE_TTL_SEC)
    except Exception:
        logger.warning(f"[align_retry] {ip}: 도킹 결과 알림 전송 실패(무시)")


def _push_dock_notice(ip: str, ctx: dict, attempt: int, max_retries: int,
                      final: bool = False) -> None:
    """도킹 실패 안내를 콘솔 + 그 위치 태블릿에 띄운다. 실패해도 주행에 영향 없음."""
    try:
        from app.services import notice_service
        targets = [notice_service.TARGET_CONSOLE]
        poi_id = ctx.get("poi_id")
        if poi_id:
            targets.append(notice_service.poi_target(poi_id))
        where = ctx.get("poi_label") or ctx.get("poi_name") or ""
        head = f"[{where}] " if where else ""
        if final:
            # 여기서 목적지를 단정하지 않는다. 재시도를 다 쓴 뒤 로봇이 어디로
            # 갈지는 **대기 예약 유무**에 따라 갈리는데(dispatch_service 가 판단),
            # 이 함수는 그걸 모른다. 예전 문구는 항상 "충전소로 복귀합니다" 라
            # 대기 호출이 있어 다음 작업으로 넘어간 경우 화면이 거짓말을 했다.
            # 실제 목적지는 dispatch_service 가 곧바로 덮어쓴다(같은 key).
            msg = f"{head}⚠ Docking 4회 실패 — 이 작업을 중단합니다."
            kind = notice_service.KIND_DOCK_FAIL_FINAL
        else:
            msg = (f"{head}⚠ Docking에 실패했습니다. 대차를 정위치해 주세요. "
                   f"({attempt}/{max_retries}회)")
            kind = notice_service.KIND_DOCK_FAIL
        notice_service.push(kind, msg, targets=targets,
                            key=_dock_notice_key(ip), ttl_sec=DOCK_NOTICE_TTL_SEC)
    except Exception:
        logger.warning(f"[align_retry] {ip}: 도킹 실패 알림 전송 실패(무시)")


def align_with_retry(ip: str, x: float, y: float, ori: float = 0,
                     max_retries: int = ALIGN_MAX_RETRIES,
                     notify_ctx: Optional[dict] = None) -> dict:
    """align_with_rack 재시도 — "정말 랙이 없는 게 아닌 한 인식되도록" 방어 로직.

    단계:
      1차) 그대로 시도
      2차) 재로컬화 후 시도       — 위치 추정 오류 대응 (로봇은 움직이지 않는다)
      3차) 제자리 대기 후 재시도
      4차) 제자리 대기 후 재시도
    모든 단계 실패 시 마지막 결과 반환. cancel(중지)은 즉시 반환.

    ★ 2026-09-08 현장 요구 — **랙을 못 찾아도 뒤로 물러나지 않는다.**
      예전 3차 후진 0.5m·4차 측면 0.3m 우회를 제거했다.
      다 쓰고도 실패하면 호출부가 '랙 없음' 으로 처리한다 —
      대기 예약이 있으면 그 작업으로 넘어가고, 없으면 충전소로 복귀한다(기존 그대로).
    """
    last_result: dict = {}
    for attempt in range(1, max_retries + 1):
        # 같은 시도 내에서 paused/resumed 로 인한 cancel 은 재시도 (attempt 카운트 X)
        while True:
            _check_stop(ip)
            _wait_if_paused(ip)
            try:
                move_id = create_move(ip, "align_with_rack", x, y, ori)
                result = wait_move(ip, move_id, timeout=120)
            except RuntimeError:
                raise
            except Exception as e:
                result = {"state": "failed", "fail_message": str(e)}
            # paused 로 인한 cancel 이면 resume 대기 후 같은 시도 그대로 다시
            if result.get("state") == "cancelled" and result.get("_paused_cancel"):
                logger.info(f"[align_retry] {ip}: pause/resume — 같은 시도 재실행")
                continue
            break
        last_result = result

        state = result.get("state", "")
        if state == "succeeded":
            if attempt > 1:
                logger.info(f"[align_retry] {ip}: 재시도 {attempt}회차에 성공")
                update_job_status(ip, message=f"랙 정렬 재시도 {attempt}회차에 성공")
            if notify_ctx:
                clear_dock_notice(ip)      # 성공 = 즉시 해제
            return result
        if state == "cancelled":
            return result

        fail_msg = result.get("fail_message") or state
        logger.warning(f"[align_retry] {ip}: 시도 {attempt}/{max_retries} 실패 — {fail_msg}")
        # 실패 회차를 화면에 알린다(같은 키로 갈아끼우므로 줄이 쌓이지 않는다)
        if notify_ctx:
            _push_dock_notice(ip, notify_ctx, attempt, max_retries,
                              final=(attempt >= max_retries))

        if attempt >= max_retries:
            break

        # 단계별 회복 액션
        _check_stop(ip)
        try:
            if attempt == 1:
                # 2차 시도 전: 재로컬화만
                update_job_status(ip, message="랙 인식 실패 — 위치 재보정 후 재시도")
                _interruptible_sleep(ip, 2)
                try:
                    recover_positioning(ip, max_wait_sec=10)
                except Exception:
                    pass
                _interruptible_sleep(ip, 2)
            else:
                # 3·4차: **제자리에서 대기 후 재시도.** 로봇을 움직이지 않는다.
                #   (2026-09-08 현장 요구 — 후진 0.5m·측면 우회 0.3m 제거)
                #   좁은 통로에서 뒤로 물러나는 동작 자체가 위험하다는 판단이다.
                update_job_status(
                    ip,
                    message=f"랙 인식 실패 — 제자리 대기 후 재시도 ({attempt + 1}회차)")
                logger.info(f"[align_retry] {ip}: 제자리에서 {ALIGN_WAIT_SEC}초 대기 후 재시도")
                _interruptible_sleep(ip, ALIGN_WAIT_SEC)
        except RuntimeError:
            raise

    return last_result


def wait_robot_idle(ip: str, timeout: int = JACK_IDLE_TIMEOUT):
    """로봇이 idle(현재 이동 없음) 상태가 될 때까지 폴링"""
    deadline = time.time() + timeout
    time.sleep(3)  # 최소 대기
    while time.time() < deadline:
        try:
            r = requests.get(robot_url(ip, "/chassis/moves/current"), timeout=HTTP_TIMEOUT)
            if r.status_code == 404:
                # Not found = 현재 이동 없음 = idle
                return True
            data = r.json()
            state = data.get("state", "")
            if state in ("succeeded", "failed", "cancelled", ""):
                return True
        except Exception:
            pass
        time.sleep(1)
    logger.warning(f"[jack] 로봇 idle 대기 타임아웃 ({timeout}초)")
    return False


# ── 잭킹 작업 실행 ──

def run_jack_job(
    ip: str,
    pickup: dict,
    dropoff: dict,
    standby: Optional[dict] = None,
    on_status: Optional[Callable[[str, str], None]] = None,
) -> dict:
    """잭킹 작업 동기 실행
    pickup/dropoff/standby: {"name": str, "x": float, "y": float, "ori": float}
    on_status(status, message): 상태 변경 콜백
    반환: {"status": "done"|"error", "message": str}
    """
    def _notify(status: str, message: str):
        if on_status:
            on_status(status, message)
        logger.info(f"[jack-job] {status}: {message}")

    def _fail(msg: str) -> dict:
        """에러 복구 + 에러 리턴"""
        _notify("error", msg)
        try:
            cancel_current_move(ip)
        except Exception:
            pass
        try:
            jack_down(ip)
        except Exception:
            pass
        return {"status": "error", "message": msg}

    try:
        # 1) align_with_rack (재시도 포함)
        _notify("aligning", f"픽업 위치({pickup['name']})로 랙 정렬 이동 중...")
        result = align_with_retry(ip, pickup["x"], pickup["y"], pickup.get("ori", 0))
        if result["state"] != "succeeded":
            msg = f"랙 정렬 실패: {result.get('fail_message', result['state'])}"
            _notify("error", msg)
            return _fail(msg)

        # 2) 잭 업
        _notify("jacking_up", "잭 올리는 중...")
        jack_up(ip)
        time.sleep(JACK_WAIT_SEC)

        # 3) to_unload_point
        _notify("moving_to_dropoff", f"드롭오프 위치({dropoff['name']})로 이동 중...")
        result = safe_move(ip, "to_unload_point", dropoff["x"], dropoff["y"], dropoff.get("ori", 0), timeout=120)
        if result["state"] != "succeeded":
            msg = f"드롭오프 이동 실패: {result.get('fail_message', result['state'])}"
            _notify("error", msg)
            return _fail(msg)

        # 4) 잭 다운
        _notify("jacking_down", "잭 내리는 중...")
        jack_down(ip)
        time.sleep(JACK_WAIT_SEC)

        # 5) 대기장소 복귀
        if standby:
            _notify("returning", f"대기장소({standby['name']})로 복귀 중...")
            result = safe_move(ip, "standard", standby["x"], standby["y"], standby.get("ori", 0))
            if result["state"] != "succeeded":
                msg = f"복귀 실패: {result.get('fail_message', result['state'])}"
                _notify("error", msg)
                return _fail(msg)

        summary = f"완료: {pickup['name']} → {dropoff['name']} → {standby['name'] if standby else '정지'}"
        _notify("done", summary)
        return {"status": "done", "message": summary}

    except Exception as e:
        msg = f"오류: {str(e)}"
        _notify("error", msg)
        return _fail(msg)


def run_route_job(
    ip: str,
    waypoints: list[dict],
    on_status: Optional[Callable[[str, str], None]] = None,
    manual_confirm: bool = False,
    skip_standby_pickup: bool = False,
    skip_standby_return: bool = False,
    area_id: int | None = None,
    work_mode: str = "rack_pickup",
    robot_id: int | None = None,
    start_jacked: bool = False,
    end_jacked: bool = False,
) -> dict:
    """경로 기반 작업 실행
    waypoints: [{"name", "x", "y", "ori", "waypoint_type", "poi_type", "wait_sec"}, ...]
    waypoint_type: pickup / dropoff / standby / charging
    poi_type: jack / standby / charging / general 등
    robot_id 가 전달되면 양보 후 자동 재시도용 메타가 등록됨.
    """
    # 좀비 entry 정리 — 이전 작업이 비정상 종료되어 같은 ip 에 남아있을 수 있는 전역 상태 청소.
    # (정상 작업은 finally 에서 정리되지만, 강제 종료/크래시 시 남을 수 있음)
    _stop_flags.pop(ip, None)
    _paused_flags.pop(ip, None)
    _job_status.pop(ip, None)
    _next_poi.pop(ip, None)
    _confirm_events.pop(ip, None)
    _active_route_jobs.pop(ip, None)
    # 자동 재시도용 메타데이터 등록 + zone guard 라우팅
    if robot_id is not None:
        _active_route_jobs[ip] = {
            "robot_ip": ip,
            "robot_id": robot_id,
            "waypoints": waypoints,
            "manual_confirm": manual_confirm,
            "skip_standby_pickup": skip_standby_pickup,
            "skip_standby_return": skip_standby_return,
            "area_id": area_id,
            "work_mode": work_mode,
        }
        _running_robot_id_by_ip[ip] = robot_id
    total_steps = len(waypoints)
    route_names = " → ".join(w["name"] for w in waypoints)
    # 강제 종료 분기용 work_mode 노출 (프론트가 job-status 로 읽음)
    update_job_status(ip, work_mode=work_mode)

    def _notify(status: str, message: str, step: int = 0):
        if on_status:
            on_status(status, message)
        logger.info(f"[route-job] {status}: {message}")
        # route / total_steps / started_at 은 머지로 보존 — 추가 목적지/복귀 단계에서
        # 외부 update_job_status 로 갱신한 값이 _notify 다음 호출에 덮어쓰이는 버그 방지.
        update_job_status(ip,
            status=status,
            message=message,
            current_step=step,
        )

    def _fail(msg: str) -> dict:
        """에러 복구 + 에러 리턴"""
        _notify("error", msg)
        clear_job_status(ip)
        try:
            cancel_current_move(ip)
        except Exception:
            pass
        try:
            jack_down(ip)
        except Exception:
            pass
        from app.crud.activity_log import log_activity as _log
        _log("robot", "task_error", f"작업 실패: {msg}", source="jack_service")
        return {"status": "error", "message": msg}

    jacked_up = bool(start_jacked)  # 잭 올림 상태 추적 (반복 사이클 사이 유지용)
    # start_jacked=True 면 standby 픽업 자동 skip (이미 랙 들고 있는 상태)
    if start_jacked:
        skip_standby_pickup = True
    update_job_status(ip, status="started", route=route_names, current_step=0,
                      total_steps=total_steps, started_at=time.time(), message="작업 시작")

    # 활동 로그 기록
    from app.crud.activity_log import log_activity
    log_activity("robot", "task_start", f"작업 시작: {route_names}", source="jack_service")

    _move_with_rack = "to_unload_point"

    try:
        # ── 위치 보정 (start_global_positioning + /global_positioning_state 대기) ──
        _notify("aligning", "위치 보정 중...", 0)
        if recover_positioning(ip, max_wait_sec=15):
            logger.info(f"[route-job] 위치 보정 완료 ({ip})")
        else:
            logger.warning(f"[route-job] 위치 보정 미확인 (진행 계속)")

        # ── work_mode: simple_move / delivery_no_rack 분기 ──
        if work_mode in ("simple_move", "delivery_no_rack"):
            for i, wp in enumerate(waypoints):
                name = wp["name"]
                wtype = wp["waypoint_type"]
                wait_sec = wp.get("wait_sec", 0)

                # 이동
                _notify("moving", f"[{i+1}/{total_steps}] {name} 이동 중...", i+1)
                result = safe_move(ip, "standard", wp["x"], wp["y"], wp.get("ori", 0), timeout=120)
                if result["state"] != "succeeded":
                    msg = f"{name} 이동 실패: {result.get('fail_message', '')}"
                    log_activity("robot", "move_error", msg, source="jack_service")
                    return _fail(msg)

                # delivery_no_rack: 픽업에서 잭 업, 드롭오프에서 잭 다운
                if work_mode == "delivery_no_rack":
                    if wtype == "pickup":
                        _notify("jacking_up", f"{name} 잭 올리는 중...", i+1)
                        jack_up(ip)
                        _interruptible_sleep(ip, JACK_WAIT_SEC)
                    elif wtype == "dropoff":
                        _notify("jacking_down", f"{name} 잭 내리는 중...", i+1)
                        jack_down(ip)
                        _interruptible_sleep(ip, JACK_WAIT_SEC)

                # 대기 / 확인 버튼 (마지막 포인트는 스킵 — 다음/복귀 선택으로 바로 진입)
                is_last = (i == len(waypoints) - 1)
                if manual_confirm and not is_last:
                    _notify("waiting_confirm", f"{name} 도착. 출발 버튼을 눌러주세요", i+1)
                    if not wait_for_confirm(ip):
                        return _fail("출발 확인 타임아웃")
                    _check_stop(ip)
                elif not manual_confirm and wait_sec > 0:
                    _notify("waiting", f"{name} 대기 중 ({wait_sec}초)...", i+1)
                    _interruptible_sleep(ip, wait_sec)

            # ── 마지막 포인트 후: 다음 포인트 / 복귀 선택 (수동만) ──
            if manual_confirm:
                last_wp = waypoints[-1]
                current_wp = last_wp
                while True:
                    _check_stop(ip)
                    update_job_status(ip,
                        status="waiting_next_or_return",
                        message="다음 포인트를 선택하거나 복귀 버튼을 눌러주세요",
                        route=f"{current_wp['name']} → ?",
                        current_step=0, total_steps=1,
                        started_at=_job_status.get(ip, {}).get("started_at", time.time()),
                    )
                    if on_status:
                        on_status("waiting_next_or_return", "다음 포인트를 선택하거나 복귀 버튼을 눌러주세요")
                    if not wait_for_confirm(ip):
                        return _fail("선택 타임아웃")
                    _check_stop(ip)
                    next_poi = get_next_poi(ip)
                    if next_poi is None or next_poi == "return":
                        break
                    # delivery_no_rack: 잭업 → 이동 → 잭다운 사이클 (simple_move 는 그대로 이동만)
                    is_delivery = (work_mode == "delivery_no_rack")
                    total = 3 if is_delivery else 1
                    update_job_status(ip,
                        route=f"{current_wp['name']} → {next_poi['name']}",
                        current_step=0, total_steps=total,
                    )

                    if is_delivery:
                        # 잭업 (현재 위치에서)
                        _notify("jacking_up", f"{current_wp['name']} 잭 올리는 중...", 1)
                        jack_up(ip)
                        _interruptible_sleep(ip, JACK_WAIT_SEC)

                    # 이동
                    _notify("moving", f"{next_poi['name']} 이동 중...", 2 if is_delivery else 1)
                    result = safe_move(ip, "standard", next_poi["x"], next_poi["y"], next_poi.get("ori", 0), timeout=120)
                    if result["state"] != "succeeded":
                        msg = f"{next_poi['name']} 이동 실패: {result.get('fail_message', '')}"
                        log_activity("robot", "move_error", msg, source="jack_service")
                        return _fail(msg)

                    if is_delivery:
                        # 잭다운 (도착 후)
                        _notify("jacking_down", f"{next_poi['name']} 잭 내리는 중...", 3)
                        jack_down(ip)
                        _interruptible_sleep(ip, JACK_WAIT_SEC)

                    current_wp = next_poi

            _notify("done", f"완료: {route_names}", total_steps)
            clear_job_status(ip)
            log_activity("robot", "task_complete", f"작업 완료: {route_names}", source="jack_service")
            return {"status": "done", "message": f"완료: {route_names}"}

        # ── 시작: 랙 위치 (standby POI) 에서 랙 픽업 (첫 회차만) ──
        # 랙 위치(standby) 와 작업 위치(jack) 는 별개. 충전소 → 랙 위치 → 작업 위치 → 랙 위치 → 충전소 흐름.
        standby_poi = _get_standby_poi(area_id, robot_ip=ip)
        if standby_poi and not skip_standby_pickup:
            sname = standby_poi["name"]
            _check_stop(ip)
            _notify("aligning", f"랙 위치({sname})에서 랙 픽업 중...", 0)
            result = align_with_retry(ip, standby_poi["x"], standby_poi["y"], standby_poi.get("ori", 0))
            if result["state"] == "succeeded":
                _notify("jacking_up", f"랙 위치({sname}) 잭 올리는 중...", 0)
                jack_up(ip)
                _interruptible_sleep(ip, JACK_WAIT_SEC)
                jacked_up = True
            else:
                msg = f"랙 위치({sname}) 랙 픽업 실패: {result.get('fail_message', '')}"
                return _fail(msg)

        for i, wp in enumerate(waypoints):
            name = wp["name"]
            wtype = wp["waypoint_type"]
            ptype = wp.get("poi_type", "general")
            wait_sec = wp.get("wait_sec", 0)

            if wtype == "pickup":
                if jacked_up:
                    # 잭 올린 상태 → 픽업 위치로 이동 → 잭 다운 → 물건 올림 → 잭 업
                    _notify("moving_to_dropoff", f"[{i+1}/{total_steps}] {name} 랙 배달 중...", i+1)
                    result = safe_move(ip, _move_with_rack, wp["x"], wp["y"], wp.get("ori", 0), timeout=120)
                    if result["state"] != "succeeded":
                        msg = f"{name} 이동 실패: {result.get('fail_message', '')}"
                        log_activity("robot", "move_error", msg, source="jack_service")
                        return _fail(msg)

                    _notify("jacking_down", f"{name} 잭 내리는 중...", i+1)
                    jack_down(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)
                    jacked_up = False

                    # 수동: 출발 버튼 누르면 자동으로 잭 업 → 출발 / 자동: wait_sec 대기
                    if manual_confirm:
                        _notify("waiting_confirm", f"{name} 물건 적재 후 출발 버튼을 눌러주세요", i+1)
                        if not wait_for_confirm(ip):
                            return _fail("출발 확인 타임아웃 (5분)")
                        _check_stop(ip)
                    elif wait_sec > 0:
                        _notify("waiting", f"{name} 대기 중 ({wait_sec}초)...", i+1)
                        _interruptible_sleep(ip, wait_sec)

                    # 잭 업 → 바로 출발 (출발 대기 없음)
                    _notify("aligning", f"{name} 랙 재정렬 중...", i+1)
                    result = align_with_retry(ip, wp["x"], wp["y"], wp.get("ori", 0))
                    if result["state"] != "succeeded":
                        msg = f"{name} 랙 재정렬 실패: {result.get('fail_message', '')}"
                        log_activity("robot", "move_error", msg, source="jack_service")
                        return _fail(msg)

                    _notify("jacking_up", f"{name} 잭 올리는 중...", i+1)
                    jack_up(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)
                    jacked_up = True
                else:
                    # 잭이 내려간 상태 → align_with_rack로 랙 픽업
                    _notify("aligning", f"[{i+1}/{total_steps}] {name} 랙 정렬 이동 중...", i+1)
                    result = align_with_retry(ip, wp["x"], wp["y"], wp.get("ori", 0))
                    if result["state"] != "succeeded":
                        msg = f"{name} 랙 정렬 실패: {result.get('fail_message', '')}"
                        log_activity("robot", "move_error", msg, source="jack_service")
                        return _fail(msg)

                    _notify("jacking_up", f"{name} 잭 올리는 중...", i+1)
                    jack_up(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)
                    jacked_up = True

                if wait_sec > 0:
                    _notify("waiting", f"{name} 대기 중 ({wait_sec}초)...", i+1)
                    _interruptible_sleep(ip, wait_sec)

            elif wtype == "dropoff":
                # 드롭오프: 이동 → jack_down → 대기 → (마지막이고 end_jacked=False 가 아니면) align + jack_up
                _notify("moving_to_dropoff", f"[{i+1}/{total_steps}] {name} 드롭오프 이동 중...", i+1)
                result = safe_move(ip, _move_with_rack, wp["x"], wp["y"], wp.get("ori", 0), timeout=120)
                if result["state"] != "succeeded":
                    msg = f"{name} 드롭오프 이동 실패: {result.get('fail_message', '')}"
                    log_activity("robot", "move_error", msg, source="jack_service")
                    return _fail(msg)

                _notify("jacking_down", f"{name} 잭 내리는 중...", i+1)
                jack_down(ip)
                _interruptible_sleep(ip, JACK_WAIT_SEC)
                jacked_up = False

                if wait_sec > 0:
                    _notify("waiting", f"{name} 대기 중 ({wait_sec}초)...", i+1)
                    _interruptible_sleep(ip, wait_sec)

                # 다음 waypoint 가 있거나, 마지막이지만 end_jacked=True (다음 회차에서 잭업 상태 필요) → 다시 잭업
                is_last = (i == len(waypoints) - 1)
                need_jack_up_again = (not is_last) or end_jacked
                if need_jack_up_again:
                    _notify("aligning", f"{name} 다음 단계 위해 랙 재정렬 중...", i+1)
                    align_result = align_with_retry(ip, wp["x"], wp["y"], wp.get("ori", 0))
                    if align_result["state"] != "succeeded":
                        msg = f"{name} 재정렬 실패: {align_result.get('fail_message', '')}"
                        log_activity("robot", "move_error", msg, source="jack_service")
                        return _fail(msg)
                    _notify("jacking_up", f"{name} 잭 다시 올리는 중...", i+1)
                    jack_up(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)
                    jacked_up = True

            elif ptype == "charging" or wtype == "charging":
                # 충전소: 사전 접근 POI("<charger_name>-1") 가 있으면 그쪽으로 먼저 이동 후 charge.
                # 없으면 충전소 POI 좌표 그대로 standard → charge.
                _notify("charging", f"[{i+1}/{total_steps}] {name} 충전소 접근 중...", i+1)
                cx, cy = wp["x"], wp["y"]
                cyaw = wp.get("ori", 0)
                # 사전 접근 POI 검색 (같은 영역의 활성 맵에서 이름 매칭)
                _ap = None
                _db_ap = None
                try:
                    from app.database import SessionLocal as _SL
                    from app.models.map import MapPOI as _MP, RobotMap as _RM
                    from app.models.robot import Robot as _RB
                    _db_ap = _SL()
                    _r = _db_ap.query(_RB).filter(_RB.ip_address == ip).first()
                    _map_q = None
                    if _r and _r.area_id:
                        _map_q = _db_ap.query(_RM).filter(
                            _RM.area_id == int(_r.area_id), _RM.is_active == True
                        ).order_by(_RM.id.desc()).first()
                    if _map_q:
                        _apoi = _db_ap.query(_MP).filter(
                            _MP.map_id == _map_q.id,
                            _MP.name == f"{name}-1",
                            _MP.is_active == True,
                        ).first()
                        if _apoi and _apoi.world_x is not None:
                            _ap = {
                                "name": _apoi.name,
                                "x": _apoi.world_x,
                                "y": _apoi.world_y,
                                "ori": _apoi.angle if _apoi.angle is not None else cyaw,
                            }
                except Exception as e:
                    logger.warning(f"[charge-approach] {ip} 사전 접근 POI 조회 예외: {e}")
                finally:
                    if _db_ap is not None:
                        _db_ap.close()

                if _ap:
                    sx, sy, syaw = _ap["x"], _ap["y"], _ap["ori"]
                    _label = f"사전 접근({_ap['name']})"
                else:
                    sx, sy, syaw = cx, cy, cyaw
                    _label = "사전 접근"

                # 1단계: 사전 접근 — best-effort. 실패해도 charge 단계로 진행.
                try:
                    _std_id = create_move(ip, "standard", sx, sy, syaw)
                    _std_res = wait_move(ip, _std_id, timeout=60)
                    if _std_res.get("state") != "succeeded":
                        logger.warning(f"[charge-approach] {ip} {_label} 실패({_std_res.get('fail_message')}) — 직접 도킹")
                except RuntimeError:
                    raise
                except Exception as e:
                    logger.warning(f"[charge-approach] {ip} {_label} 예외: {e} — 직접 도킹")
                time.sleep(2)
                # 2단계: 도킹
                _notify("charging", f"[{i+1}/{total_steps}] {name} 충전소 도킹 중...", i+1)
                move_id = create_move(ip, "charge", cx, cy, cyaw, charge_retry_count=3)
                result = wait_move(ip, move_id, timeout=120)
                if result["state"] != "succeeded":
                    msg = f"{name} 충전 도킹 실패: {result.get('fail_message', '')}"
                    log_activity("robot", "dock_error", msg, source="jack_service")
                    return _fail(msg)

                if wait_sec > 0:
                    _notify("waiting", f"{name} 대기 중 ({wait_sec}초)...", i+1)
                    _interruptible_sleep(ip, wait_sec)

            else:
                # 대기/일반: standard 이동
                _notify("moving", f"[{i+1}/{total_steps}] {name} 이동 중...", i+1)
                result = safe_move(ip, "standard", wp["x"], wp["y"], wp.get("ori", 0), timeout=120)
                if result["state"] != "succeeded":
                    msg = f"{name} 이동 실패: {result.get('fail_message', '')}"
                    log_activity("robot", "move_error", msg, source="jack_service")
                    return _fail(msg)

                if wait_sec > 0:
                    _notify("waiting", f"{name} 대기 중 ({wait_sec}초)...", i+1)
                    _interruptible_sleep(ip, wait_sec)

        # 마지막 드롭오프 후: 다음 포인트 / 복귀 선택 루프 (수동) 또는 바로 복귀 (자동)
        # 복귀 대상은 랙 위치 (standby POI).
        if jacked_up is False and not skip_standby_return:
            _check_stop(ip)
            standby_poi = _get_standby_poi(area_id, robot_ip=ip)
            last_dropoff_wp = None
            for wp in reversed(waypoints):
                if wp["waypoint_type"] == "dropoff":
                    last_dropoff_wp = wp
                    break

            # ── 수동: 다음 포인트 / 복귀 루프 ──
            if manual_confirm and standby_poi and last_dropoff_wp:
                current_wp = last_dropoff_wp
                extra_step = 0
                while True:
                    _check_stop(ip)
                    update_job_status(ip,
                        status="waiting_next_or_return",
                        message="다음 포인트를 선택하거나 복귀 버튼을 눌러주세요",
                        route=f"{current_wp['name']} → ?",
                        current_step=0, total_steps=1,
                        started_at=_job_status.get(ip, {}).get("started_at", time.time()),
                    )
                    if on_status:
                        on_status("waiting_next_or_return", "다음 포인트를 선택하거나 복귀 버튼을 눌러주세요")
                    if not wait_for_confirm(ip):
                        return _fail("선택 타임아웃")
                    _check_stop(ip)

                    next_poi = get_next_poi(ip)
                    if next_poi is None or next_poi == "return":
                        break

                    # 경로 업데이트
                    extra_step += 1
                    new_route = f"{current_wp['name']} → {next_poi['name']}"
                    update_job_status(ip, route=new_route, current_step=0, total_steps=2)

                    # 현재 위치에서 잭 업 → 다음 포인트 → 잭 다운
                    update_job_status(ip, status="aligning", message=f"{current_wp['name']} 랙 재정렬 중...", current_step=0)
                    _notify("aligning", f"{current_wp['name']} 랙 재정렬 중...", 0)
                    result = align_with_retry(ip, current_wp["x"], current_wp["y"], current_wp.get("ori", 0))
                    if result["state"] != "succeeded":
                        msg = f"랙 재정렬 실패: {result.get('fail_message', '')}"
                        log_activity("robot", "move_error", msg, source="jack_service")
                        return _fail(msg)

                    update_job_status(ip, status="jacking_up", message="잭 올리는 중...", current_step=1)
                    _notify("jacking_up", "잭 올리는 중...", 1)
                    jack_up(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)

                    update_job_status(ip, status="moving_to_dropoff", message=f"{next_poi['name']} 이동 중...", current_step=1)
                    _notify("moving_to_dropoff", f"{next_poi['name']} 이동 중...", 1)
                    result = safe_move(ip, _move_with_rack, next_poi["x"], next_poi["y"], next_poi.get("ori", 0), timeout=120)
                    if result["state"] != "succeeded":
                        msg = f"{next_poi['name']} 이동 실패: {result.get('fail_message', '')}"
                        log_activity("robot", "move_error", msg, source="jack_service")
                        return _fail(msg)

                    update_job_status(ip, status="jacking_down", message=f"{next_poi['name']} 잭 내리는 중...", current_step=2)
                    _notify("jacking_down", f"{next_poi['name']} 잭 내리는 중...", 2)
                    jack_down(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)
                    current_wp = next_poi
                    log_activity("robot", "dropoff", f"드롭오프: {next_poi['name']}", source="jack_service")

                # 복귀
                sname = standby_poi["name"]
                update_job_status(ip, route=f"{current_wp['name']} → {sname}", current_step=0, total_steps=2)
                _notify("aligning", f"랙 위치로 복귀 위해 재정렬 중...", 0)
                result = align_with_retry(ip, current_wp["x"], current_wp["y"], current_wp.get("ori", 0))
                if result["state"] == "succeeded":
                    _notify("jacking_up", "랙 위치로 복귀 위해 잭 올리는 중...", total_steps)
                    jack_up(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)

                    _notify("moving", f"랙 위치({sname})로 복귀 중...", total_steps)
                    safe_move(ip, _move_with_rack, standby_poi["x"], standby_poi["y"], standby_poi.get("ori", 0), timeout=120)

                    _notify("jacking_down", f"랙 위치({sname}) 잭 내리는 중...", total_steps)
                    jack_down(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)

            # ── 자동: 바로 복귀 ──
            elif standby_poi and last_dropoff_wp:
                sname = standby_poi["name"]
                _notify("aligning", f"랙 위치로 복귀 위해 재정렬 중...", total_steps)
                result = align_with_retry(ip, last_dropoff_wp["x"], last_dropoff_wp["y"], last_dropoff_wp.get("ori", 0))
                if result["state"] == "succeeded":
                    _notify("jacking_up", "랙 위치로 복귀 위해 잭 올리는 중...", total_steps)
                    jack_up(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)

                    _notify("moving", f"랙 위치({sname})로 복귀 중...", total_steps)
                    safe_move(ip, _move_with_rack, standby_poi["x"], standby_poi["y"], standby_poi.get("ori", 0), timeout=120)

                    _notify("jacking_down", f"랙 위치({sname}) 잭 내리는 중...", total_steps)
                    jack_down(ip)
                    _interruptible_sleep(ip, JACK_WAIT_SEC)

        _notify("done", f"완료: {route_names}", total_steps)
        clear_job_status(ip)
        log_activity("robot", "task_complete", f"작업 완료: {route_names}", source="jack_service")
        return {"status": "done", "message": f"완료: {route_names}"}

    except Exception as e:
        return _fail(f"오류: {str(e)}")
    finally:
        _active_route_jobs.pop(ip, None)
        _running_robot_id_by_ip.pop(ip, None)
        if robot_id is not None:
            try:
                from app.services import zone_lock as _zl
                _zl.release_all_by_robot(robot_id)
            except Exception:
                pass


# ══════════════════════════════════════════════════════════════════
#  제자리 회전 (2026-09-23)
#
#  왜 만들었나 — 실측으로 원인을 잡았다.
#    종전에는 `safe_move("standard", 현재위치, 새각도)` 로 돌렸다.
#    "지금 이 자리로 가라, 단 방향만 바꿔서" 인데, 로봇은 **거리 0인 목표를
#    주행으로 풀어서** 앞뒤로 왔다갔다 하는 3점 선회를 한다.
#
#    2026-09-23 18:30:04 실측 — 77.6° 회전에 13초, 그동안
#      전진 0.36 → 후진 0.38 → 전진 0.15 → 후진 0.11 → 전진 0.29 → 후진 0.28
#    현장에서 "출발 보내면 앞으로 갔다 불필요한 후진하고 다시 출발" 이 이것이다.
#
#  `/twist` 는 속도만 주는 명령이라 경로 계획이 없다. 각속도만 주면 **제자리에서
#  돈다.** 각도 도달 판정은 우리가 한다.
#
#  ⚠️ 안전 — 도는 동안 로봇은 이동하지 않지만 랙 모서리가 돈다.
#     각속도를 낮게 잡고(ROTATE_MAX_AV), 중지 플래그를 매 주기 확인하고,
#     타임아웃을 둬서 영영 돌지 않게 한다.
# ══════════════════════════════════════════════════════════════════

ROTATE_MAX_AV = 0.6        # rad/s. 로봇 상한(1.2)의 절반
ROTATE_MIN_AV = 0.15       # 이보다 느리면 바퀴가 안 돈다
ROTATE_TOL_DEG = 4.0       # 이 안에 들어오면 성공
ROTATE_PERIOD = 0.15       # twist 재전송 주기(초). 끊기면 로봇이 곧 멈춘다

# 회전 시도 상한(초). 현장 LTE 에서는 어차피 성공하지 못하므로 **빨리 포기**하고
# 종전 방식으로 넘어가는 편이 낫다. 12초였을 때 11번 전부 그 시간을 버렸다.
# 첫 실패에서 `_twist_unfit` 에 기록되므로 이 시간은 로봇당 한 번만 든다.
ROTATE_TIMEOUT = 8.0

# ══════════════════════════════════════════════════════════════════
#  `/twist` 가 안 먹는 로봇을 기억한다 (2026-09-28 현장)
#
#  현장 LGIT 실측 — 제자리 회전 11번이 **전부 타임아웃**해서 종전 방식으로
#  떨어졌다. 매번 12초를 버리고 그 뒤에 3점 선회를 11초 했다(합 24초).
#    16:43:21  +97.5° 요청  →  13초에 73.3° (5.6 °/s)   타임아웃
#    16:50:40  +95.3° 요청  →  13초에 14.9° (1.1 °/s)   타임아웃
#    …  11건 전부
#  랙 이탈(drive_straight)도 같았다 — 20.3초에 0.16 m (목표 1.20 m).
#
#  원인은 둘이 겹쳐 있다.
#    ① 랙을 들면 로봇이 각속도를 스스로 낮춘다. 연구소에서도 적재 회전은
#       2.5 °/s 였다(공차 22.8 °/s). 이건 로봇 설정이라 우리가 못 줄인다.
#    ② `/twist` 는 계속 재전송해야 하는 실시간 명령인데, 현장은 LTE 라
#       RTT 446 ms 다. 재전송 주기(0.15초)보다 지연이 크다.
#
#  ①은 로봇 파라미터를 봐야 하고, ②는 망 문제라 코드로 못 고친다.
#  그래서 **한 번 실패하면 그 로봇에서는 더 시도하지 않는다.** 버리는 시간만
#  없애는 것이다. 서버를 재시작하면 잊는다 — 망이나 로봇이 바뀔 수 있으므로.
_twist_unfit: set[str] = set()


def twist_unfit(ip: str) -> bool:
    """이 로봇에서 `/twist` 제어가 안 먹는 것으로 판정됐나."""
    return ip in _twist_unfit


def mark_twist_unfit(ip: str, why: str) -> None:
    if ip in _twist_unfit:
        return
    _twist_unfit.add(ip)
    logger.warning("[twist] %s 이 로봇에서는 /twist 제어가 안 먹는다(%s) — "
                   "앞으로 제자리 회전·직선 이탈을 건너뛰고 종전 방식을 쓴다. "
                   "서버를 재시작하면 다시 시도한다", ip, why)


def clear_twist_unfit(ip: Optional[str] = None) -> None:
    """망이 바뀌었을 때 다시 시도하게 만든다(콘솔에서 쓸 수 있게 열어둔다)."""
    if ip:
        _twist_unfit.discard(ip)
    else:
        _twist_unfit.clear()

# 직선 이탈 (drive_straight) — 강제 종료 후 랙 아래에서 빠져나올 때 쓴다.
#   ⚠️ remote 모드로 직접 모는 동안에는 **서버 안전존이 속도를 걸지 못하고**,
#     후방은 애초에 서버가 보지 않는다(좌우·후방 미감시). 그래서 거리는 짧게,
#     속도는 안전존의 서행값(slow_speed 0.15)과 같은 값으로 묶었다.
STRAIGHT_SPEED = 0.15      # m/s. 서행 속도와 같은 값
STRAIGHT_TIMEOUT = 20.0    # 초. 1.2 m / 0.15 m/s = 8초 + 여유
STRAIGHT_OK_RATIO = 0.8    # 목표 거리의 이만큼을 갔으면 성공으로 본다


def _drive_straight_impl(robot_ip: str, distance: float, forward: bool = True,
                   speed: float = STRAIGHT_SPEED,
                   timeout: float = STRAIGHT_TIMEOUT) -> bool:
    """`/twist` 로 **직선으로만** `distance`(m) 움직인다. 회전은 하지 않는다.

    왜 `standard` 이동을 안 쓰는가 (2026-09-28)
      뒤쪽 좌표를 목표로 주면 로봇이 **회전해서 전진**해버린다. 랙 아래에 있는
      상태에서 그 회전이 바로 문제였다. 방향을 확실히 고정하려면 직접 몰아야 한다.

    반환: 목표의 STRAIGHT_OK_RATIO 이상 갔으면 True. 아니면 False
          (부르는 쪽은 종전 동작으로 폴백한다).
    """
    from app.routers.map import _read_tracked_pose

    def _xy():
        p = _read_tracked_pose(robot_ip, timeout=2.0)
        if not p or not p.get("position"):
            return None
        return float(p["position"][0]), float(p["position"][1])

    where = "전진" if forward else "후진"
    # ★ /twist 가 안 먹는 로봇이면 시도하지 않는다 (_twist_unfit 주석 참조).
    #   현장 실측 — 20.3초에 0.16 m 밖에 못 갔다(목표 1.20 m). 시간만 버린다.
    if twist_unfit(robot_ip):
        logger.info("[straight] %s /twist 가 안 먹는 로봇 — 직선 이탈을 건너뛴다", robot_ip)
        return False
    start = _xy()
    if start is None:
        logger.warning("[straight] %s 현재 위치를 못 읽어 직선 이동을 건너뛴다", robot_ip)
        return False
    # ★ /twist 는 remote 모드에서만 먹는다 (rotate_in_place 와 같은 제약).
    if not _set_control_mode(robot_ip, "remote"):
        logger.warning("[straight] %s 원격 모드 전환 실패 — 직선 이동을 건너뛴다", robot_ip)
        return False

    lv = abs(speed) * (1.0 if forward else -1.0)
    t0 = time.time()
    moved = 0.0
    try:
        while time.time() - t0 < timeout:
            _check_stop(robot_ip)
            cur = _xy()
            if cur is not None:
                moved = math.hypot(cur[0] - start[0], cur[1] - start[1])
                if moved >= distance:
                    break
            _twist(robot_ip, lv, 0.0)
            time.sleep(ROTATE_PERIOD)
    except RuntimeError:
        try:
            _twist(robot_ip, 0.0, 0.0)
        except Exception:
            pass
        _set_control_mode(robot_ip, "auto")
        raise                                        # 사용자 중지는 그대로 올린다
    except Exception as e:
        logger.warning("[straight] %s 직선 이동 실패: %s", robot_ip, e)
    try:
        _twist(robot_ip, 0.0, 0.0)                   # 확실히 세운다
    except Exception:
        pass
    _set_control_mode(robot_ip, "auto")              # ★ 안 되돌리면 다음 주행이 안 먹는다
    ok = moved >= distance * STRAIGHT_OK_RATIO
    logger.info("[straight] %s %s %.2f m 이동 (목표 %.2f m, %.1f초)%s",
                robot_ip, where, moved, distance, time.time() - t0,
                "" if ok else " — 목표 미달")
    # 크게 미달했으면 이 로봇에서는 /twist 가 안 먹는 것으로 본다.
    #   절반도 못 갔으면 지연이나 속도 제한 때문이고, 다시 시도해도 같다.
    if moved < distance * 0.5:
        mark_twist_unfit(robot_ip, f"직선 이탈 {moved:.2f}/{distance:.2f} m")
    return ok


def _set_control_mode(robot_ip: str, mode: str) -> bool:
    """로봇 바퀴 제어 모드. `/twist` 는 **remote 여야 먹는다.**

    2026-09-23 실측 — 이걸 빼먹고 twist 만 보냈더니 로봇이 통째로 무시해
    제자리 회전이 40초 타임아웃 났다. 그동안 로봇은 가만히 서 있었고,
    현장에서는 "취소했는데 아무 동작 없음" 으로 보였다.
    """
    try:
        r = requests.post(
            robot_url(robot_ip, "/services/wheel_control/set_control_mode"),
            json={"control_mode": mode}, timeout=5)
        return r.status_code < 400
    except Exception as e:
        logger.warning("[rotate] %s 제어 모드 %s 전환 실패: %s", robot_ip, mode, e)
        return False


def _twist(robot_ip: str, lv: float, av: float) -> None:
    """WS /twist 전송. 라우터가 쓰는 연결 캐시를 그대로 재사용한다."""
    from app.routers.robot import _get_twist_ws, _drop_twist_ws
    payload = _json.dumps({"topic": "/twist", "linear_velocity": lv,
                           "angular_velocity": av})
    for attempt in (1, 2):
        try:
            _get_twist_ws(robot_ip).send(payload)
            return
        except Exception:
            _drop_twist_ws(robot_ip)
            if attempt == 2:
                raise


def _rotate_in_place_impl(robot_ip: str, target_ori: float,
                    timeout: float = ROTATE_TIMEOUT,
                    tol_deg: float = ROTATE_TOL_DEG) -> bool:
    """`target_ori`(rad) 를 바라볼 때까지 **제자리에서** 돈다.

    반환: 도달했으면 True. 타임아웃·실패면 False (부르는 쪽이 종전 방식으로 폴백).
    """
    from app.routers.map import _read_tracked_pose

    # ★ 이 로봇에서 /twist 가 안 먹는 것으로 판정됐으면 시도하지 않는다.
    #   현장 실측 — 11번 전부 타임아웃해서 매번 12초를 버렸다(_twist_unfit 주석).
    if twist_unfit(robot_ip):
        logger.info("[rotate] %s /twist 가 안 먹는 로봇 — 제자리 회전을 건너뛴다", robot_ip)
        return False

    def cur_ori():
        p = _read_tracked_pose(robot_ip, timeout=2.0)
        return None if not p else float(p.get("ori", 0.0))

    # ★ /twist 는 remote 모드에서만 먹는다. 못 바꾸면 회전을 시도조차 하지 않는다
    #   — 시도하면 로봇이 무시한 채 타임아웃까지 서 있게 된다.
    if not _set_control_mode(robot_ip, "remote"):
        logger.warning("[rotate] %s 원격 모드 전환 실패 — 제자리 회전을 건너뛴다", robot_ip)
        mark_twist_unfit(robot_ip, "원격 모드 전환 실패")
        return False

    # 회전 속도 상한 — 콘솔 [회전 속도] 설정(2026-11-25). 기존 0.6 을 넘지 않게.
    #   느리게 돌면 180° 에 시간이 더 걸리므로 그만큼 타임아웃을 늘린다(반 바퀴 + 3초).
    try:
        from app.services import speed_settings as _sps
        max_av = max(ROTATE_MIN_AV, min(ROTATE_MAX_AV, _sps.angular_for(robot_ip)))
    except Exception:
        max_av = ROTATE_MAX_AV
    timeout = max(timeout, math.pi / max_av + 3.0)

    start = time.time()
    last = None
    try:
        while time.time() - start < timeout:
            _check_stop(robot_ip)
            o = cur_ori()
            if o is None:
                time.sleep(ROTATE_PERIOD)
                continue
            err = math.atan2(math.sin(target_ori - o), math.cos(target_ori - o))
            last = math.degrees(err)
            if abs(last) <= tol_deg:
                _twist(robot_ip, 0.0, 0.0)          # 확실히 세운다
                _set_control_mode(robot_ip, "auto")  # ★ 안 되돌리면 다음 주행이 안 먹는다
                logger.info("[rotate] %s 제자리 회전 완료 — 남은 오차 %.1f° (%.1f초)",
                            robot_ip, last, time.time() - start)
                return True
            # 목표에 가까울수록 천천히 — 지나쳐서 되돌아오는 것을 막는다
            av = max(ROTATE_MIN_AV, min(max_av, abs(err) * 1.2))
            _twist(robot_ip, 0.0, av if err > 0 else -av)
            time.sleep(ROTATE_PERIOD)
    except RuntimeError:
        try:
            _twist(robot_ip, 0.0, 0.0)
        except Exception:
            pass
        _set_control_mode(robot_ip, "auto")
        raise                                        # 사용자 중지는 그대로 올린다
    except Exception as e:
        logger.warning("[rotate] %s 제자리 회전 실패: %s", robot_ip, e)
    try:
        _twist(robot_ip, 0.0, 0.0)
    except Exception:
        pass
    _set_control_mode(robot_ip, "auto")              # 어떤 경로로 나가든 되돌린다
    logger.warning("[rotate] %s 제자리 회전 타임아웃 — 남은 오차 %s",
                   robot_ip, ("%.1f°" % last) if last is not None else "알 수 없음")
    # 타임아웃했다면 이 로봇/망에서는 /twist 로 못 돈다. 다음부터 시도하지 않는다.
    mark_twist_unfit(robot_ip,
                     "회전 타임아웃 %s" % (("남은 %.1f°" % last) if last is not None else ""))
    return False


def drive_straight(robot_ip: str, distance: float, forward: bool = True,
                   speed: float = STRAIGHT_SPEED,
                   timeout: float = STRAIGHT_TIMEOUT) -> bool:
    """`/twist` 직선 이동 — 잭 상호 배제 관문(_motion_guard)을 거친다 (2026-09-29).

    잭이 움직이는 중이면 끝날 때까지 기다리고, 끝내 멈춤을 확인 못 하면 움직이지 않는다
    (False — 호출부는 '이탈 실패' 로 처리한다).
    """
    try:
        with _motion_guard(robot_ip, "직선 이동"):
            return _drive_straight_impl(robot_ip, distance, forward, speed, timeout)
    except JackBusy as e:
        logger.error(f"[straight] {robot_ip} {e}")
        return False


def rotate_in_place(robot_ip: str, target_ori: float,
                    timeout: float = ROTATE_TIMEOUT,
                    tol_deg: float = ROTATE_TOL_DEG) -> bool:
    """제자리 회전 — 잭 상호 배제 관문(_motion_guard)을 거친다 (2026-09-29)."""
    try:
        with _motion_guard(robot_ip, "제자리 회전"):
            return _rotate_in_place_impl(robot_ip, target_ori, timeout, tol_deg)
    except JackBusy as e:
        logger.error(f"[rotate] {robot_ip} {e}")
        return False
