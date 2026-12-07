"""관제 DB 의 POI → slim 로봇 (`PUT /rcs/pois`) — docs/13 §4, 결정 1·3·6

원본은 관제 DB 다. 로봇은 받은 목록으로 **통째로 교체**하고, 이후 명령은 이름으로만 주고받는다.

보내는 때
  1) 맵 편집기 [POI 동기화] — `sync(map_id, ip)`
  2) 맵 편집기 [저장] 직후 — `bump()` 로 버전을 올리고 `sync_area_robots()` (백그라운드, 실패는 기록만)
  3) 배송 명령을 보내기 전 — `ensure(ip)`: 로봇 `/rcs/state.poi_version` 이 DB 와 다르면 다시 보냄
     (로봇 재부팅, 저장할 때 로봇이 바빠 `busy` 로 거절된 경우)

종류(kind) 매핑 — 맵 편집기의 POI 유형 기준
  charging(충전소)  → charger
  standby(랙 위치 R) → cart   (`rack_size` 칸 = slim 렉 이름, 로봇 carts.yaml 의 이름)
  jack(작업 위치 J)  → point
  waypoint(W, C1-2) → waypoint
  firewall          → 보내지 않음(가상벽은 POI 가 아니다)

지도 연결
  관제 맵 하나 = 로봇 지도 이름 하나(`slim_map_links`). 처음 동기화할 때 로봇의 현재 지도로 정하고,
  그 뒤 로봇 지도가 바뀌어 있으면 **거절한다** — 다시 맵핑하면 좌표계가 바뀌어 POI 를 다시 찍어야 한다.
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime
from typing import Optional

from app.database import SessionLocal
from app.models.map import MapPOI, RobotMap
from app.models.robot import Robot
from app.models.slim import SlimMapLink
from app.robot_api import slim_driver as sd
from app.services import slim_robots

logger = logging.getLogger(__name__)

KIND_BY_TYPE = {
    "charging": "charger",
    "standby": "cart",
    "jack": "point",
    "waypoint": "waypoint",
}
SKIP_TYPES = {"firewall"}
# AutoXing 시절 렉 크기 이름 — slim 로봇 carts.yaml 에는 없다
AUTOXING_RACK_SIZES = {"S600", "S300", "LG", "LG2"}

_VERSION_RE = re.compile(r"^m(\d+)-v(\d+)$")
_lock = threading.Lock()          # 같은 로봇에 PUT 이 겹치지 않게


class SyncRefused(Exception):
    """보내지 않았다 — code 로 화면 분기, message 는 사람이 읽는 이유."""

    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


def version_str(map_id: int, n: int) -> str:
    return f"m{map_id}-v{n}"


def parse_version(v: Optional[str]) -> Optional[tuple[int, int]]:
    m = _VERSION_RE.match(v or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _link(db, map_id: int, create: bool = True) -> Optional[SlimMapLink]:
    link = db.query(SlimMapLink).filter(SlimMapLink.map_id == map_id).first()
    if link is None and create:
        link = SlimMapLink(map_id=map_id, poi_version=1)
        db.add(link)
        db.flush()
    return link


def build_pois(db, map_id: int) -> tuple[list[dict], list[str]]:
    """DB POI → 규격 목록. (목록, 문제 목록). 문제가 하나라도 있으면 보내지 않는다."""
    rows = (db.query(MapPOI)
            .filter(MapPOI.map_id == map_id, MapPOI.is_active == True)   # noqa: E712
            .order_by(MapPOI.id).all())
    out: list[dict] = []
    problems: list[str] = []
    seen: set[str] = set()
    for p in rows:
        ptype = (p.poi_type or "waypoint").lower()
        if ptype in SKIP_TYPES:
            continue
        name = (p.name or "").strip()
        if not name:
            problems.append(f"이름 없는 POI(id={p.id})")
            continue
        if name in seen:
            problems.append(f"{name}: 이름이 겹침 — 로봇은 이름으로 찾는다")
            continue
        seen.add(name)
        if p.world_x is None or p.world_y is None:
            problems.append(f"{name}: 좌표 없음 — 맵 편집기에서 다시 저장")
            continue
        kind = KIND_BY_TYPE.get(ptype, "point")
        item = {"name": name, "kind": kind, "x": round(float(p.world_x), 4),
                "y": round(float(p.world_y), 4), "yaw": round(float(p.angle or 0.0), 4)}
        if kind == "cart":
            cart = (p.rack_size or "").strip()
            if not cart:
                problems.append(f"{name}: 렉 이름이 비어 있음 — POI 편집에서 slim 렉 이름 입력")
                continue
            if cart in AUTOXING_RACK_SIZES:
                problems.append(f"{name}: 렉 이름 '{cart}' 는 AutoXing 규격 — slim 렉 이름(로봇 carts.yaml)으로 바꿔 주세요")
                continue
            item["cart"] = cart
        out.append(item)
    return out, problems


def bump(map_id: int) -> Optional[int]:
    """POI 를 저장했다 — 버전을 올린다. 새 버전 번호(로봇에 연결된 적 없는 맵이면 None).

    연결 행은 처음 [POI 동기화] 때 만든다 — AutoXing 맵에 쓸데없는 행을 만들지 않게.
    """
    db = SessionLocal()
    try:
        link = _link(db, map_id, create=False)
        if link is None:
            return None
        link.poi_version = int(link.poi_version or 0) + 1
        db.commit()
        return link.poi_version
    finally:
        db.close()


def sync(map_id: int, ip: str, bind: bool = False) -> dict:
    """그 맵의 POI 전체를 로봇에 보낸다.

    연결(robot_map_name)이 없는 맵은 not_slim_map 으로 거절한다. bind=True 면 로봇의 지금 지도에 처음 연결한다 —
    맵 가져오기·시험용. 화면 [맵 동기화](slim_map.push_map)는 bind 를 쓰지 않는다(2026-12-07 AutoXing 맵 사고).
    실패: SyncRefused(not_slim_map · map_mismatch · bad_poi · busy · unreachable …).
    """
    st = sd.get_state(ip)
    if st is None:
        raise SyncRefused("unreachable", "로봇에 닿지 않음")
    robot_map = st.get("map")
    if not robot_map:
        raise SyncRefused("no_map", "로봇이 지도를 쓰고 있지 않음(맵핑 중이거나 지도 미선택)")

    with _lock:
        db = SessionLocal()
        try:
            if not db.query(RobotMap).filter(RobotMap.id == map_id).first():
                raise SyncRefused("not_found", f"맵 {map_id} 없음")
            link = _link(db, map_id, create=bind)
            bound_now = False
            if link is None or not link.robot_map_name:
                if not bind:
                    raise SyncRefused("not_slim_map", "이 맵은 slim 지도에 연결돼 있지 않습니다 — "
                                                      "[맵핑 시작]에서 맵핑·저장한 맵만 로봇에 보낼 수 있습니다")
                link.robot_map_name = robot_map
                bound_now = True
            elif link.robot_map_name != robot_map:
                raise SyncRefused(
                    "map_mismatch",
                    f"이 맵은 로봇 지도 '{link.robot_map_name}' 기준인데 로봇은 지금 '{robot_map}' 을 쓴다. "
                    f"[맵 동기화]로 지도부터 바꿔야 한다")
            pois, problems = build_pois(db, map_id)
            if problems:
                raise SyncRefused("bad_poi", " / ".join(problems))
            version = version_str(map_id, int(link.poi_version or 1))
            try:
                sd.put_pois(ip, robot_map, version, pois)
            except sd.SlimError as e:
                link.last_error = f"[{e.code}] {e.message}"
                db.commit()
                raise SyncRefused(e.code, e.message or "로봇이 거절")
            link.last_sync_at = datetime.now()
            link.last_sync_ip = ip
            link.last_error = None
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    msg = f"POI {len(pois)}개 → 로봇 지도 '{robot_map}' (버전 {version})"
    if bound_now:
        msg += " — 이 맵을 로봇 지도에 처음 연결함"
    logger.info("[slim-poi] %s %s", ip, msg)
    return {"ok": True, "message": msg, "map": robot_map, "version": version,
            "count": len(pois), "bound_now": bound_now}


def ensure(ip: str) -> bool:
    """명령을 보내기 전에 — 로봇 POI 가 DB 최신과 다르면 다시 보낸다. 실패해도 예외를 올리지 않는다.

    어느 맵인지는 로봇이 들고 있는 version(`m<map_id>-v<n>`)으로 안다. version 이 없으면
    (로봇 재부팅 직후 등) 로봇 지도 이름에 연결된 맵이 **하나뿐일 때만** 보낸다.
    반환: 지금 로봇 POI 가 최신이면 True.
    """
    st = sd.last_state(ip) or sd.get_state(ip)
    if not st:
        return False
    db = SessionLocal()
    try:
        parsed = parse_version(st.get("poi_version"))
        link = None
        if parsed:
            link = _link(db, parsed[0], create=False)
        if link is None:
            links = (db.query(SlimMapLink)
                     .filter(SlimMapLink.robot_map_name == st.get("map")).all())
            if len(links) != 1:
                if links:
                    logger.warning("[slim-poi] %s 로봇 지도 '%s' 에 연결된 맵이 %d개 — 어느 것을 보낼지 몰라 "
                                   "보내지 않음. 맵 편집기에서 [맵 동기화]", ip, st.get("map"), len(links))
                return False
            link = links[0]
        want = version_str(link.map_id, int(link.poi_version or 1))
        map_id = link.map_id
    finally:
        db.close()
    if st.get("poi_version") == want:
        return True
    try:
        sync(map_id, ip)
        return True
    except SyncRefused as e:
        logger.warning("[slim-poi] %s POI 재전송 실패 — %s", ip, e)
        return False
    except Exception as e:
        logger.warning("[slim-poi] %s POI 재전송 예외 — %s", ip, e)
        return False


def sync_area_robots(map_id: int) -> list[dict]:
    """[저장] 직후 — 같은 area 의 slim 로봇 중 이 맵의 로봇 지도를 쓰는 로봇에 보낸다.

    아직 연결(robot_map_name)이 없는 맵은 보내지 않는다.
    """
    db = SessionLocal()
    try:
        rm = db.query(RobotMap).filter(RobotMap.id == map_id).first()
        link = _link(db, map_id, create=False)
        if not rm or not link or not link.robot_map_name:
            return []
        q = db.query(Robot).filter(Robot.is_active == True, Robot.ip_address != None)  # noqa: E711,E712
        if rm.area_id is not None:
            q = q.filter(Robot.area_id == str(rm.area_id))
        targets = [r.ip_address for r in q.all() if slim_robots.is_slim_model(r.model)]
        map_name = link.robot_map_name
    finally:
        db.close()

    results = []
    for ip in targets:
        st = sd.get_state(ip)
        if not st or st.get("map") != map_name:
            results.append({"ip": ip, "ok": False, "message": "로봇이 다른 지도이거나 닿지 않음"})
            continue
        try:
            results.append({"ip": ip, **sync(map_id, ip)})
        except SyncRefused as e:
            # busy 면 다음 명령 전에 ensure() 가 다시 보낸다
            logger.warning("[slim-poi] 저장 후 자동 전송 실패 %s — %s", ip, e)
            results.append({"ip": ip, "ok": False, "code": e.code, "message": e.message})
    return results


def sync_area_robots_bg(map_id: int) -> None:
    def run():
        try:
            sync_area_robots(map_id)
        except Exception:
            logger.exception("[slim-poi] 저장 후 자동 전송 예외 map=%s", map_id)
    threading.Thread(target=run, name=f"slim-poi-sync-{map_id}", daemon=True).start()
