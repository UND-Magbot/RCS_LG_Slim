"""
APScheduler 기반 작업 스케줄러
- 날짜/시간/요일 기반 트리거
"""
import logging
from datetime import datetime, time, date

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from app.database import SessionLocal
from app.models.task import ScheduledTask, TaskHistory, TaskRoute, TaskRouteWaypoint
from app.models.map import MapPOI
from app.models.robot import Robot
from app.services.jack_service import run_jack_job, run_route_job
from app.services import poi_lock

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()
_running_robots: set[int] = set()
import threading as _threading_lock
_running_robots_lock = _threading_lock.Lock()


def _try_mark_running(robot_id: int) -> bool:
    """원자적으로 robot 작업 시작 표시. 이미 실행 중이면 False."""
    with _running_robots_lock:
        if robot_id in _running_robots:
            return False
        _running_robots.add(robot_id)
        return True


def _unmark_running(robot_id: int) -> None:
    with _running_robots_lock:
        _running_robots.discard(robot_id)

# 요일 매핑: 1=월 ~ 7=일
DOW_MAP = {"1": "mon", "2": "tue", "3": "wed", "4": "thu", "5": "fri", "6": "sat", "7": "sun"}


def _build_trigger(task: ScheduledTask):
    """날짜/시간/요일 → APScheduler 트리거 변환"""
    h, m = task.start_time.split(":")
    hour, minute = int(h), int(m)

    if task.repeat_type == "once":
        dt = datetime.combine(task.start_date, time(hour, minute))
        return DateTrigger(run_date=dt)

    elif task.repeat_type == "daily":
        return CronTrigger(
            hour=hour, minute=minute,
            start_date=task.start_date,
            end_date=task.end_date,
        )

    elif task.repeat_type == "weekly":
        days = task.repeat_days or "1,2,3,4,5"
        dow = ",".join(DOW_MAP.get(d.strip(), "mon") for d in days.split(","))
        return CronTrigger(
            day_of_week=dow,
            hour=hour, minute=minute,
            start_date=task.start_date,
            end_date=task.end_date,
        )

    return None


def init_scheduler():
    scheduler.start()
    logger.info("[scheduler] Started")

    db = SessionLocal()
    try:
        # 만료된 once 작업 자동 삭제 (cascade 방지를 위해 직접 DELETE)
        from datetime import date
        expired_ids = [t.id for t in db.query(ScheduledTask.id).filter(
            ScheduledTask.repeat_type == "once",
            ScheduledTask.start_date < date.today(),
        ).all()]
        if expired_ids:
            db.query(TaskHistory).filter(TaskHistory.task_id.in_(expired_ids)).delete(synchronize_session=False)
            db.query(ScheduledTask).filter(ScheduledTask.id.in_(expired_ids)).delete(synchronize_session=False)
            db.commit()
            for eid in expired_ids:
                logger.info(f"[scheduler] Deleted expired task {eid}")

        tasks = db.query(ScheduledTask).filter(
            ScheduledTask.is_active == True,
        ).all()
        for task in tasks:
            add_task_job(task)
            logger.info(f"[scheduler] Loaded task {task.id}: {task.name}")
    except Exception as e:
        logger.error(f"[scheduler] Failed to load tasks: {e}")
    finally:
        db.close()


def shutdown_scheduler():
    scheduler.shutdown(wait=False)
    logger.info("[scheduler] Shutdown")


def add_task_job(task: ScheduledTask):
    trigger = _build_trigger(task)
    if not trigger:
        return
    try:
        scheduler.add_job(
            execute_scheduled_task,
            trigger=trigger,
            id=f"task_{task.id}",
            args=[task.id],
            replace_existing=True,
            misfire_grace_time=60,
        )
    except Exception as e:
        logger.error(f"[scheduler] Failed to add job task_{task.id}: {e}")


def add_task_job_by_id(task_id: int):
    """DB에서 task를 읽어서 스케줄러에 등록"""
    db = SessionLocal()
    try:
        task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
        if task and task.is_active:
            add_task_job(task)
    finally:
        db.close()


def remove_task_job(task_id: int):
    try:
        scheduler.remove_job(f"task_{task_id}")
    except Exception:
        pass


def get_next_run_time(task_id: int) -> datetime | None:
    job = scheduler.get_job(f"task_{task_id}")
    if job and job.next_run_time:
        return job.next_run_time
    return None


def _return_rack_to_standby(robot_ip: str):
    """마지막 드롭오프 위치에서 빈 랙을 다시 들어서 랙 위치 (standby POI) 에 보관."""
    from app.services.jack_service import (
        create_move, wait_move, safe_move, jack_up, jack_down,
        _get_standby_poi, update_job_status, JACK_WAIT_SEC,
        _interruptible_sleep,
    )

    standby = _get_standby_poi()
    if not standby:
        logger.info("[scheduler] 랙 위치 POI 없음, 랙 복귀 생략")
        return

    try:
        update_job_status(robot_ip, status="aligning", message="랙 위치로 복귀 위해 잭 올리는 중...")

        # 현재 위치(마지막 드롭오프) 에서 바로 잭 업 (랙 다시 들기)
        jack_up(robot_ip)
        _interruptible_sleep(robot_ip, JACK_WAIT_SEC)

        # 랙 위치로 이동
        update_job_status(robot_ip, status="moving", message=f"랙 위치({standby['name']})로 복귀 중...")
        safe_move(robot_ip, "to_unload_point", standby["x"], standby["y"], standby.get("ori", 0), timeout=120)

        # 잭 다운 (랙 보관)
        update_job_status(robot_ip, status="jacking_down", message=f"랙 위치({standby['name']}) 잭 내리는 중...")
        jack_down(robot_ip)
        _interruptible_sleep(robot_ip, JACK_WAIT_SEC)

        logger.info(f"[scheduler] 랙 위치 복귀 완료: {standby['name']}")
    except Exception as e:
        logger.error(f"[scheduler] 랙 위치 복귀 실패: {e}")
        from app.crud.activity_log import log_activity
        log_activity("robot", "move_error", f"랙 위치 복귀 실패: {str(e)}", source="scheduler")


def _return_to_charger(robot_ip: str, wp_list: list[dict]):
    """작업 종료 후 충전소 복귀.

    사전 접근 POI 규약: 충전소 이름이 "C1" 이면 같은 맵의 "C1-1" POI 가
    있을 경우 그 위치로 먼저 standard 이동 후 charge 도킹.
    """
    # slim 로봇은 건너뜀 — 아래는 AutoXing create_move(standard/charge) 경로다.
    # slim 의 충전 복귀는 로봇이 스스로 후진 도킹하는 `charge` 명령(slim_driver)으로 해야 한다(docs/13).
    # 이 함수는 강제 종료 후속·강제 복귀·스케줄 종료의 공통 경로라 여기서 한 번 더 막는다.
    from app.services import slim_robots
    if slim_robots.is_slim_ip(robot_ip):
        logger.warning(f"[scheduler] {robot_ip} slim 로봇 — AutoXing 충전소 복귀 생략")
        return
    # 1) 로봇에 지정된 charging_id 우선 사용
    charger = None
    area_id = None      # 경유지(W1, W2…) 조회에 필요한 맵 번호
    db = SessionLocal()
    try:
        from app.models.robot import Robot
        robot = db.query(Robot).filter(Robot.ip_address == robot_ip).first()
        if robot:
            # ※ Robot.area_id 는 문자열 컬럼이고 RobotMap.area_id 는 정수다.
            #   배차 워커를 만들 때와 **똑같이** int 로 바꿔야 경유지 조회가 맞는다.
            try:
                area_id = int(robot.area_id) if robot.area_id else None
            except (TypeError, ValueError):
                area_id = None
        if robot and robot.charging_id:
            charging_poi = db.query(MapPOI).filter(
                MapPOI.id == robot.charging_id, MapPOI.is_active == True
            ).first()
            if charging_poi and charging_poi.world_x is not None:
                charger = {
                    "name": charging_poi.name,
                    "x": charging_poi.world_x,
                    "y": charging_poi.world_y,
                    "ori": charging_poi.angle or 0,
                    "map_id": charging_poi.map_id,
                }
    finally:
        db.close()

    # 2) 경로에서 충전소 찾기
    if not charger:
        for wp in wp_list:
            if wp.get("poi_type") == "charging" or wp.get("waypoint_type") == "charging":
                charger = wp
                break

    # 3) 경로에도 없으면 **로봇이 속한 구역의 최신 맵**에서 첫 번째 충전소 POI (폴백)
    #    ★ 2026-11-25 — 예전에는 구역을 보지 않고 DB 전체의 첫 충전소를 골랐다.
    #      RC1 서버(옛 맵이 많은 DB)에서 강제 종료 후 자동 복귀가 다른 구역(0806) 맵의
    #      C1 (-0.19,-26.86) 로 출발 — 36 m 떨어진 좌표라 비상정지로 막았다.
    #      /remote/dock · 현장 검증 버튼 1 과 같은 규칙(구역 맵)으로 맞춘다.
    #      구역을 모르거나 그 맵에 충전소가 없으면 **복귀하지 않는다**(엉뚱한 곳보다 안전).
    if not charger:
        db = SessionLocal()
        try:
            from app.models.map import RobotMap
            charging_poi = None
            area_map = None
            if area_id is not None:
                area_map = db.query(RobotMap).filter(
                    RobotMap.area_id == area_id, RobotMap.is_active == True
                ).order_by(RobotMap.id.desc()).first()
            if area_map:
                charging_poi = db.query(MapPOI).filter(
                    MapPOI.map_id == area_map.id,
                    MapPOI.poi_type == "charging",
                    MapPOI.is_active == True,
                ).first()
            else:
                logger.warning(f"[scheduler] {robot_ip} 구역(area={area_id}) 맵을 못 찾아 충전소 폴백 생략")
            if charging_poi and charging_poi.world_x is not None:
                charger = {
                    "name": charging_poi.name,
                    "x": charging_poi.world_x,
                    "y": charging_poi.world_y,
                    "ori": charging_poi.angle or 0,
                    "map_id": charging_poi.map_id,
                }
        finally:
            db.close()

    if not charger:
        logger.info("[scheduler] 충전소 POI 없음, 복귀 생략")
        return

    # 4) 사전 접근 POI ("<charger_name>-1") 검색 — 같은 맵에 존재하면 그쪽으로 먼저 이동
    approach = None
    approach_name = f"{charger['name']}-1"
    if charger.get("map_id"):
        _db = SessionLocal()
        try:
            ap = _db.query(MapPOI).filter(
                MapPOI.map_id == charger["map_id"],
                MapPOI.name == approach_name,
                MapPOI.is_active == True,
            ).first()
            if ap and ap.world_x is not None:
                approach = {
                    "name": ap.name,
                    "x": ap.world_x,
                    "y": ap.world_y,
                    "ori": ap.angle if ap.angle is not None else charger.get("ori", 0),
                }
        finally:
            _db.close()

    logger.info(
        f"[scheduler] 충전소 복귀: {charger['name']}"
        + (f" (사전 접근 {approach['name']} 경유)" if approach else "")
    )
    try:
        from app.services.jack_service import create_move, wait_move, safe_move, update_job_status
        import time as _time
        import math as _math
        update_job_status(robot_ip, status="returning", detail="작업 완료 후 충전소로 복귀 중...")
        # DB 충전소 좌표 = 도킹 지점. yaw 는 로봇이 충전기를 바라볼 방향.
        cx, cy = charger["x"], charger["y"]
        cyaw = charger.get("ori", 0)

        # 1단계: standard 로 사전 접근 POI(있으면) 또는 충전소 POI 자체로 이동 — best-effort.
        # 운영자가 같은 맵에 "<charger_name>-1" 이름의 사전 접근 POI 를 등록해 두면 그쪽으로 먼저.
        if approach:
            std_x, std_y, std_yaw = approach["x"], approach["y"], approach["ori"]
            std_label = f"사전 접근({approach['name']})"
            update_job_status(robot_ip, message=f"사전 접근({approach['name']})로 이동 중")
        else:
            std_x, std_y, std_yaw = cx, cy, cyaw
            std_label = "사전 접근"
        # ★ 2026-09-28 — 경유지(W1, W2…)를 거쳐 간다.
        #
        #   09-23 경유지 개편에서 **이 복귀 경로만 빠져 있었다.** 종전에는 여기서
        #   곧장 `standard` 로 사전 접근점까지 직행해서, 찍어둔 경유지를 하나도
        #   지나지 않고 통로를 가로질렀다(09-28 실기 — JOB 강제 종료 후 복귀가
        #   경유지를 건너뛰고 충전소로 직행).
        #
        #   ※ 저번주(fd5416c)에 고친 "경유지 건너뜀" 과는 별개다. 그것은
        #     `waypoint_route.plan()` 이 중간 경유지를 빼먹던 문제였고,
        #     여기는 그 `plan()` 을 **아예 부르지 않던** 문제다.
        #
        #   이 함수는 모든 충전소 복귀의 공통 경로다 — 강제 종료 후속 동작 ·
        #   강제 복귀(force_return_and_dock) · 스케줄 작업 종료가 전부 여기로 온다.
        #
        #   경유지가 없으면 `_move_via_waypoints` 가 알아서 standard 로 떨어진다.
        from app.services.dispatch_service import _MiniWorker, _move_via_waypoints
        from app.services import waypoint_route as _wr
        mini = _MiniWorker(robot_ip, area_id)

        def _std_direct(why: str):
            """경유지 경로를 못 만들었을 때의 폴백 — 종전 동작(standard 직행)."""
            logger.warning(f"[scheduler] {std_label} 경유지 경로 없음({why}) "
                           f"— 종전 standard 직행으로 복귀한다")
            std_move = create_move(robot_ip, "standard", std_x, std_y, std_yaw)
            return wait_move(robot_ip, std_move, timeout=60)

        try:
            std_result = _move_via_waypoints(mini, std_x, std_y, std_yaw, timeout=60)
        except _wr.RouteUnavailable as e:
            # ★ RouteUnavailable 은 RuntimeError 하위다 — 중지 명령보다 **먼저** 잡아야 한다.
            #   복귀는 작업이 아니라 회수 동작이고, 여기서 세워두면 로봇이 통로를
            #   막아 다음 작업도 못 한다. 그래서 복귀만은 종전 동작으로 폴백한다.
            try:
                std_result = _std_direct(str(e))
            except RuntimeError:
                raise
            except Exception as e2:
                logger.warning(f"[scheduler] {std_label} 폴백도 실패: {e2} — charge 단계로 직접 진행")
                std_result = {}
        except RuntimeError:
            raise                      # 중지 명령 — 그대로 올린다
        except Exception as e:
            logger.warning(f"[scheduler] {std_label} 예외: {e} — charge 단계로 직접 진행")
            std_result = {}
        if isinstance(std_result, dict) and std_result.get("state") not in (None, "succeeded"):
            logger.warning(
                f"[scheduler] {std_label} 실패({std_result.get('fail_message') or std_result.get('state')}) "
                f"— charge 단계로 직접 진행"
            )
        _time.sleep(2)

        # 2단계: charge로 도킹 (target_ori 명시, 재시도)
        for attempt in range(5):
            try:
                move_id = create_move(robot_ip, "charge", cx, cy, cyaw, charge_retry_count=3)
                wait_move(robot_ip, move_id, timeout=120)
                logger.info(f"[scheduler] 충전소 도킹 완료: {charger['name']}")
                from app.services.jack_service import clear_job_status
                clear_job_status(robot_ip)
                break
            except RuntimeError:
                # 중지 명령 — 도킹 재시도 중단
                raise
            except Exception as e:
                if attempt < 4:
                    logger.warning(f"[scheduler] 충전소 도킹 재시도 ({attempt+1}/5): {e}")
                    _time.sleep(5)
                else:
                    raise
    except Exception as e:
        logger.error(f"[scheduler] 충전소 복귀 실패: {e}")
        from app.crud.activity_log import log_activity
        log_activity("robot", "dock_error", f"충전소 복귀 실패: {str(e)}", source="scheduler")


def execute_scheduled_task(task_id: int):
    """스케줄러에서 호출 — 경로 기반 잭킹 실행"""
    db = SessionLocal()
    try:
        task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
        if not task or not task.is_active:
            return

        route = db.query(TaskRoute).filter(TaskRoute.id == task.route_id).first()
        if not route:
            logger.error(f"[scheduler] Route {task.route_id} not found for task {task_id}")
            from app.crud.activity_log import log_activity
            log_activity("robot", "task_error", f"스케줄 '{task.name}' 실행 실패: 경로를 찾을 수 없습니다", source="scheduler")
            return

        robot = db.query(Robot).filter(Robot.id == task.robot_id).first()
        if not robot or not robot.ip_address:
            logger.error(f"[scheduler] Robot not found for route {route.id}")
            from app.crud.activity_log import log_activity
            log_activity("robot", "task_error", f"스케줄 '{task.name}' 실행 실패: 로봇을 찾을 수 없습니다", source="scheduler")
            return

        # slim 로봇은 건너뜀 — 스케줄 작업(run_route_job)은 AutoXing 이동·잭 경로다.
        # slim 은 배송(R→J) 호출만 지원한다(docs/13)
        from app.services import slim_robots
        if slim_robots.is_slim_model(robot.model):
            logger.warning(f"[scheduler] task {task_id}: slim 로봇({robot.name}) — 스케줄 작업 미지원, 건너뜀")
            from app.crud.activity_log import log_activity
            log_activity("robot", "task_error", f"스케줄 '{task.name}' 실행 건너뜀: slim 로봇은 스케줄 작업 미지원", source="scheduler")
            db.close()
            return

        if not _try_mark_running(robot.id):
            logger.warning(f"[scheduler] Robot {robot.id} busy, skipping task {task_id}")
            from app.crud.activity_log import log_activity
            log_activity("robot", "task_error", f"스케줄 '{task.name}' 실행 건너뜀: 로봇이 작업 중입니다", source="scheduler")
            return

        # 경로 웨이포인트에서 POI 추출
        waypoints = db.query(TaskRouteWaypoint).filter(
            TaskRouteWaypoint.route_id == route.id
        ).order_by(TaskRouteWaypoint.order).all()

        wp_list = []
        first_pickup = None
        first_dropoff = None
        for wp in waypoints:
            poi = db.query(MapPOI).filter(MapPOI.id == wp.poi_id).first()
            if not poi:
                continue
            wp_data = {
                "poi_id": poi.id,
                "name": poi.name,
                "x": poi.world_x,
                "y": poi.world_y,
                "ori": poi.angle or 0,
                "waypoint_type": wp.waypoint_type,
                "poi_type": poi.poi_type or "general",
                "wait_sec": wp.wait_sec or 0,
            }
            wp_list.append(wp_data)
            if wp.waypoint_type == "pickup" and not first_pickup:
                first_pickup = poi.name
            if wp.waypoint_type == "dropoff" and not first_dropoff:
                first_dropoff = poi.name

        if len(wp_list) < 2:
            logger.error(f"[scheduler] Not enough waypoints for route {route.id}")
            from app.crud.activity_log import log_activity
            log_activity("robot", "task_error", f"스케줄 '{task.name}' 실행 실패: 경로에 웨이포인트가 부족합니다", source="scheduler")
            _unmark_running(robot.id)
            return

        # POI 락 — 같은 POI를 다른 로봇이 잡고 있으면 작업 skip
        lock_pids = [w.get("poi_id") for w in wp_list]
        if getattr(robot, "charging_id", None):
            lock_pids.append(robot.charging_id)
        if getattr(robot, "standby_id", None):
            lock_pids.append(robot.standby_id)
        ok, conflict_pid = poi_lock.try_acquire(lock_pids, robot.id)
        if not ok:
            owner = poi_lock.get_owner(conflict_pid)
            logger.warning(f"[scheduler] POI {conflict_pid} busy (robot={owner}), skipping task {task_id}")
            from app.crud.activity_log import log_activity
            log_activity("robot", "task_error", f"스케줄 '{task.name}' 실행 건너뜀: POI를 다른 로봇이 사용 중", source="scheduler")
            _unmark_running(robot.id)
            return

        # 이력 생성
        history = TaskHistory(
            task_id=task.id,
            task_name=task.name,
            route_name=route.name,
            robot_id=robot.id,
            robot_name=robot.name,
            pickup_poi_name=first_pickup,
            dropoff_poi_name=first_dropoff,
            status="running",
        )
        db.add(history)
        task.last_run_at = datetime.now()
        db.commit()
        db.refresh(history)
        history_id = history.id
        robot_ip = robot.ip_address
        robot_id = robot.id

        # 세션 닫기 전에 값 저장
        task_name = task.name
        route_name = route.name
        robot_name = robot.name
        end_time_str = task.end_time

    except Exception as e:
        logger.exception(f"[scheduler] Error preparing task {task_id}: {e}")
        _rid = getattr(robot, 'id', -1) if 'robot' in dir() else -1
        _unmark_running(_rid)
        poi_lock.release_all_by_robot(_rid)
        db.close()
        return
    db.close()

    def _is_within_end_time():
        """현재 시간이 end_time 이전인지 확인"""
        if not end_time_str:
            return False  # end_time 없으면 반복 안 함
        try:
            h, m = end_time_str.split(":")
            now = datetime.now()
            end_dt = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
            return now < end_dt
        except Exception:
            return False

    def _run_once(skip_standby_pickup=False, skip_standby_return=False) -> dict:
        """1회 실행 + 이력 기록"""
        nonlocal history_id
        # 이력 생성 (반복 시 새 이력)
        db_h = SessionLocal()
        try:
            hist = TaskHistory(
                task_id=task_id,
                task_name=task_name,
                route_name=route_name,
                robot_id=robot_id,
                robot_name=robot_name,
                pickup_poi_name=first_pickup,
                dropoff_poi_name=first_dropoff,
                status="running",
            )
            db_h.add(hist)
            db_h.commit()
            db_h.refresh(hist)
            history_id = hist.id
        finally:
            db_h.close()

        result = run_route_job(robot_ip, wp_list,
                               skip_standby_pickup=skip_standby_pickup,
                               skip_standby_return=skip_standby_return,
                               work_mode=getattr(route, "work_mode", "rack_pickup"),
                               robot_id=robot_id)

        db_h2 = SessionLocal()
        try:
            h = db_h2.query(TaskHistory).filter(TaskHistory.id == history_id).first()
            if h:
                h.status = "succeeded" if result["status"] == "done" else "failed"
                h.finished_at = datetime.now()
                h.error_message = result.get("message") if result["status"] != "done" else None
                db_h2.commit()
        finally:
            db_h2.close()
        return result

    # 경로 실행 (end_time까지 반복)
    has_repeat = bool(end_time_str) and _is_within_end_time()

    try:
        # 첫 실행: W1 픽업 O, W1 복귀는 반복이면 스킵
        result = run_route_job(robot_ip, wp_list,
                               skip_standby_pickup=False,
                               skip_standby_return=has_repeat,
                               work_mode=getattr(route, "work_mode", "rack_pickup"),
                               robot_id=robot_id)
        db2 = SessionLocal()
        try:
            h = db2.query(TaskHistory).filter(TaskHistory.id == history_id).first()
            if h:
                h.status = "succeeded" if result["status"] == "done" else "failed"
                h.finished_at = datetime.now()
                h.error_message = result.get("message") if result["status"] != "done" else None
                db2.commit()
        finally:
            db2.close()

        # end_time 전이면 반복 실행 (W1 픽업/복귀 둘 다 스킵)
        while result["status"] == "done" and _is_within_end_time():
            logger.info(f"[scheduler] Task {task_id}: 완료 후 재실행 (end_time={end_time_str}까지)")
            # 마지막인지 미리 알 수 없으므로 W1 복귀 스킵
            result = _run_once(skip_standby_pickup=True, skip_standby_return=True)
            if result["status"] != "done":
                break

        # 반복 종료 후 마지막 드롭오프에서 랙 위치(standby POI) 로 복귀
        if has_repeat and result["status"] == "done":
            _return_rack_to_standby(robot_ip)

        # 충전소 복귀 (성공 시에만)
        if result["status"] == "done":
            _return_to_charger(robot_ip, wp_list)

    except Exception as e:
        logger.exception(f"[scheduler] Task {task_id} error: {e}")
        db2 = SessionLocal()
        try:
            h = db2.query(TaskHistory).filter(TaskHistory.id == history_id).first()
            if h:
                h.status = "failed"
                h.finished_at = datetime.now()
                h.error_message = str(e)
                db2.commit()
        finally:
            db2.close()
    finally:
        _unmark_running(robot_id)
        poi_lock.release_all_by_robot(robot_id)
