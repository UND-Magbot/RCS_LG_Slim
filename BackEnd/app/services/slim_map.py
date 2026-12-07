"""slim 지도 — 원본은 관제 (docs/13 §4-3·§4-4, 결정 7 개정 2026-12-07)

  맵핑      관제 [맵핑 시작]에서 시작·일시정지·이어서·저장·끝 (`mapping_control`). 로봇은 사람이 몰거나 민다
  가져오기  저장한 지도의 그림·원점 + **지도 묶음**(pgm·yaml·posegraph·data …)을 받아 관제가 보관 (`import_map`)
  내려보내기 [맵 동기화] — 지도 묶음(로봇에 같은 것이 없을 때만) → use_map(로봇 지도가 다를 때만) → POI (`push_map`)

위치추정은 포즈그래프로 한다 — 그림만으로는 로봇 지도를 바꿀 수 없다. 묶음은 BUNDLE_DIR(웹으로 내보내지 않는 곳)에 둔다.

가져오기 = robot_maps 행 하나(+ 그림 파일) + slim_map_links(로봇 지도 이름) 연결 + slim_map_bundles(묶음).
  - 같은 구역에 **같은 로봇 지도 이름으로 연결된 맵이 이미 있으면** 그 맵의 그림·원점만 새로 고친다(POI 유지).
    로봇 웹에서 지도를 손봤을 때(같은 이름으로 다시 저장) 쓰는 경로다.
  - 없으면 새 맵을 만든다. POI 는 비어 있다 — 충전소·렉은 [로봇으로 찍기]로 다시 찍는다(좌표계가 다르다).
  - deactivate_others=True 면 그 구역의 다른 활성 맵을 비활성으로 돌린다(삭제 아님).
    한 구역에 좌표계가 다른 맵이 둘 살아 있으면 경유지·POI 를 이름으로 찾을 때 섞일 수 있어서다
    (waypoint_route.waypoints / dispatch_service._load_poi_by_name 은 구역의 활성 맵을 뒤진다).

이미지 방향 [추정]: 로봇 PNG 는 ROS map_server 관례(첫 줄 = 위쪽 = y 최대)로 본다. 맵 편집기·모니터링의
좌표 변환(worldY = (h - 행)·해상도 + 원점y)과 같은 관례다. 실로봇에서 충전소에 선 로봇 표시가
지도 위 충전소 자리에 오는지로 확인할 것.
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Optional
from app.database import SessionLocal
from app.models.map import Area, RobotMap
from app.models.robot import Robot
from app.models.slim import SlimMapBundle, SlimMapLink
from app.robot_api import slim_driver as sd

logger = logging.getLogger(__name__)

STATIC_MAPS_DIR = Path(__file__).resolve().parent.parent.parent / "static" / "maps"
# 지도 묶음(포즈그래프 포함) — /static 밖. git 밖이라 서버 PC 이관 때 같이 옮긴다
BUNDLE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "slim_maps"


class ImportRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


def robot_map_view(ip: str) -> dict:
    """맵핑 화면용 — 로봇의 지금 지도·맵핑 상태 + (있으면) 위치. 로봇에 닿지 않으면 SlimUnreachable."""
    ms = sd.mapping_status(ip)
    m = ms.get("map") or {}
    st = sd.last_state(ip) or {}
    pose = st.get("pose") if sd.is_online(ip) else None
    return {
        "slam_mode": ms.get("slam_mode"),
        "slam_running": bool(ms.get("slam_running")),
        "paused": bool(ms.get("paused")),
        "active_map": ms.get("active_map"),
        "map": {
            "available": bool(m.get("available")),
            "width": m.get("width"), "height": m.get("height"),
            "resolution": m.get("resolution"),
            "origin": m.get("origin") or {},
            "seq": m.get("seq"),
        },
        "pose": pose,                 # /rcs/state 가 아직 없는 로봇이면 None
        "saved_maps": [x.get("name") for x in (ms.get("saved_maps") or [])],
    }


def mapping_control(ip: str, action: str, name: Optional[str] = None) -> dict:
    """맵핑 조작(cmd mapping). save 는 이름 필수 — 관제 원본 묶음과 이름이 겹치면 먼저 거절한다."""
    if action not in sd.MAPPING_ACTIONS:
        raise ImportRefused("bad_request", f"모르는 맵핑 동작 '{action}'")
    if action == "save":
        if not name or not re.match(sd.MAP_NAME_RE, name):
            raise ImportRefused("bad_request", "지도 이름은 영문·숫자·_·- 로 60자까지")
        db = SessionLocal()
        try:
            if db.query(SlimMapBundle).filter(SlimMapBundle.name == name).first():
                raise ImportRefused("map_exists", f"관제에 '{name}' 지도가 이미 있습니다 — 다른 이름으로 저장하세요")
        finally:
            db.close()
    sd.mapping(ip, action, name if action == "save" else None)
    return {"ok": True, "action": action, "name": name}


def default_map_name() -> str:
    return time.strftime("map_%m%d_%H%M")


def _store_bundle(name: str, files: dict, sha: str, ip: str) -> bool:
    """묶음을 관제 원본으로 저장. 새로 저장했으면 True, 같은 것이 이미 있으면 False.
    같은 이름인데 내용이 다르면 ImportRefused(map_exists) — 지도 이름은 다시 쓰지 않는다(§4-3)."""
    db = SessionLocal()
    try:
        row = db.query(SlimMapBundle).filter(SlimMapBundle.name == name).first()
        if row and row.sha256 == sha and Path(row.path).is_file():
            return False
        if row and row.sha256 != sha:
            raise ImportRefused("map_exists", f"관제에 이름이 같은 다른 지도 '{name}' 이 있습니다 — 로봇에서 다른 이름으로 저장하세요")
        BUNDLE_DIR.mkdir(parents=True, exist_ok=True)
        path = BUNDLE_DIR / f"{name}.zip"
        tmp = path.with_suffix(".zip.tmp")
        tmp.write_bytes(sd.bundle_zip(files))
        tmp.replace(path)
        total = sum(len(v) for v in files.values())
        if row:
            row.path, row.bytes, row.source_ip = str(path), total, ip
        else:
            db.add(SlimMapBundle(name=name, sha256=sha, path=str(path), bytes=total, source_ip=ip))
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def load_bundle(name: str) -> Optional[tuple[dict, str]]:
    """관제가 가진 묶음 → ({파일: 내용}, sha256). 없으면 None."""
    db = SessionLocal()
    try:
        row = db.query(SlimMapBundle).filter(SlimMapBundle.name == name).first()
        if not row:
            return None
        path, sha = Path(row.path), row.sha256
    finally:
        db.close()
    if not path.is_file():
        logger.warning("[slim-map] 묶음 파일 없음: %s", path)
        return None
    files = sd.bundle_files(path.read_bytes(), name)
    if sd.bundle_sha256(files) != sha:
        raise ImportRefused("bad_map", f"관제에 보관한 지도 묶음 '{name}' 이 깨졌습니다")
    return files, sha


def import_map(ip: str, area_id: int, deactivate_others: bool = False, name: Optional[str] = None) -> dict:
    """로봇 지도를 그 구역의 관제 맵으로 가져온다 — 그림·원점 + 지도 묶음.

    name 을 주면(방금 [저장]한 지도) 맵핑이 아직 돌고 있어도 가져온다. 안 주면 로봇의 지금 지도.
    """
    ms = sd.mapping_status(ip)
    mapping_on = ms.get("slam_running") and (ms.get("slam_mode") or "") != "localization"
    if mapping_on and not name:
        raise ImportRefused("mapping", "로봇이 맵핑 중입니다 — [저장]으로 이름을 붙여 저장하세요")
    name = name or ms.get("active_map")
    m = ms.get("map") or {}
    if not name or not m.get("available"):
        raise ImportRefused("no_map", "로봇에 쓰고 있는 지도가 없습니다")
    res = float(m.get("resolution") or 0)
    origin = m.get("origin") or {}
    if res <= 0 or "x" not in origin or "y" not in origin:
        raise ImportRefused("bad_map", f"지도 정보가 이상합니다: {m}")
    if abs(float(origin.get("yaw") or 0.0)) > 1e-6:
        # 맵 편집기·모니터링 좌표 변환은 원점 회전을 모른다
        raise ImportRefused("rotated_origin", f"원점 회전(yaw={origin.get('yaw')})이 있는 지도는 아직 못 씁니다")
    png = sd.map_png(ip)

    # 지도 묶음 — 관제가 원본으로 보관한다. 로봇에 /rcs/maps 가 아직 없으면 그림만 가져오고 알린다
    bundle_note = ""
    try:
        files, sha = sd.get_map_bundle(ip, name)
        _store_bundle(name, files, sha, ip)
    except sd.SlimUnreachable:
        raise
    except sd.SlimError as e:
        bundle_note = (f" ⚠ 지도 묶음을 받지 못했습니다([{e.code}] {e.message}) — "
                       f"[맵 동기화] 때 지도는 보내지 못하고 POI 만 보냅니다")
        logger.warning("[slim-map] %s 묶음 %s 못 받음: %s", ip, name, e)

    STATIC_MAPS_DIR.mkdir(parents=True, exist_ok=True)
    fname = f"slim_{name}_{int(time.time())}.png"
    (STATIC_MAPS_DIR / fname).write_bytes(png)
    image_url = f"/static/maps/{fname}"

    db = SessionLocal()
    try:
        area = db.query(Area).filter(Area.area_id == area_id).first()
        if not area:
            raise ImportRefused("not_found", f"구역 {area_id} 없음")
        existing = (db.query(RobotMap)
                    .join(SlimMapLink, SlimMapLink.map_id == RobotMap.id)
                    .filter(RobotMap.area_id == area_id, RobotMap.is_active == True,   # noqa: E712
                            SlimMapLink.robot_map_name == name)
                    .order_by(RobotMap.id.desc()).first())
        refreshed = existing is not None
        if existing:
            rm = existing
            old_origin = (rm.grid_origin_x, rm.grid_origin_y, rm.grid_resolution)
        else:
            rm = RobotMap(business_id=area.business_id, area_id=area_id, name=name, state="finished",
                          is_active=True)
            db.add(rm)
            old_origin = None
        rm.image_url = image_url
        rm.thumbnail_url = image_url
        rm.grid_origin_x = float(origin["x"])
        rm.grid_origin_y = float(origin["y"])
        rm.grid_resolution = res
        rm.robot_sn = None            # AutoXing 원점 자동 보정(_correct_map_grid_origin)을 타지 않게
        rm.end_time = int(time.time())
        db.flush()
        if not existing:
            db.add(SlimMapLink(map_id=rm.id, robot_map_name=name, poi_version=1))

        # 지도를 준 로봇의 구역 = 이 구역 (2026-12-07). 로봇에 /rcs/pois 가 생기기 전에도 구역을 정할 수 있게
        #   — [POI 동기화] 성공 때도 같은 일을 한다(routers/map._slim_bind_area)
        area_set = False
        robot = db.query(Robot).filter(Robot.ip_address == ip, Robot.is_active == True).first()  # noqa: E712
        if robot and robot.area_id != str(area_id):
            robot.area_id = str(area_id)
            area_set = True

        deactivated = []
        if deactivate_others:
            for other in (db.query(RobotMap)
                          .filter(RobotMap.area_id == area_id, RobotMap.is_active == True,   # noqa: E712
                                  RobotMap.id != rm.id).all()):
                other.is_active = False
                deactivated.append({"id": other.id, "name": other.name})
        area_name = area.name
        db.commit()
        map_id = rm.id
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    moved = bool(old_origin) and (abs(old_origin[0] - float(origin["x"])) > 1e-6
                                  or abs(old_origin[1] - float(origin["y"])) > 1e-6
                                  or abs((old_origin[2] or 0) - res) > 1e-9)
    msg = (f"로봇 지도 '{name}' 그림을 새로 받았습니다(맵 #{map_id}, POI 유지)" if refreshed
           else f"로봇 지도 '{name}' 을 맵 #{map_id} 로 가져왔습니다 — 충전소·렉은 [로봇으로 찍기]로 찍으세요")
    if moved:
        msg += " ⚠ 원점·해상도가 바뀌었습니다 — 기존 POI 가 화면에서 어긋나 보이면 다시 찍어야 합니다"
    if deactivated:
        msg += f" / 같은 구역 다른 맵 {len(deactivated)}개 비활성"
    if area_set:
        msg += f" / 로봇 구역을 '{area_name}' 로 지정"
    msg += bundle_note
    logger.info("[slim-map] %s %s", ip, msg)
    return {"ok": True, "map_id": map_id, "robot_map": name, "refreshed": refreshed,
            "origin_changed": moved, "deactivated": deactivated, "area_set": area_set, "message": msg,
            "bundle": not bundle_note,
            "width": m.get("width"), "height": m.get("height")}


def push_map(map_id: int, ip: str) -> dict:
    """[맵 동기화] — 이 맵의 지도·POI 를 로봇에 맞춘다(docs/13 §4-3 ④). 구역 지정은 라우터가 한다.

    관제에 지도 묶음(원본)이 있는 slim 맵만 보낸다 — [맵핑 시작]에서 맵핑·저장한 맵.
    AutoXing 맵·묶음 없는 맵은 not_slim_map 으로 거절한다(2026-12-07 — AutoXing 맵 #42 의 POI 가
    로봇 지도에 잘못 연결돼 보내졌던 사고. 로봇 현재 지도에 '처음 연결'하던 옛 방식은 없앴다).
      1) 로봇 지도가 이 맵의 지도와 다르면
           로봇에 같은 묶음(sha256)이 없으면 PUT /rcs/maps/{name}
           cmd use_map — 로봇이 정지·리프트 bottom 일 때만(아니면 로봇이 bad_state)
      2) POI 전체 PUT /rcs/pois (slim_poi_sync.sync)
    실패는 slim_poi_sync.SyncRefused(code, message).
    """
    from app.services import slim_poi_sync as sps
    db = SessionLocal()
    try:
        if not db.query(RobotMap).filter(RobotMap.id == map_id).first():
            raise sps.SyncRefused("not_found", f"맵 {map_id} 없음")
        link = db.query(SlimMapLink).filter(SlimMapLink.map_id == map_id).first()
        name = link.robot_map_name if link else None
    finally:
        db.close()
    if not name:
        raise sps.SyncRefused("not_slim_map", "이 맵은 slim 지도가 아닙니다 — [맵핑 시작]에서 맵핑·저장한 맵만 "
                                              "로봇에 보낼 수 있습니다")
    try:
        bundle = load_bundle(name)
    except ImportRefused as e:
        raise sps.SyncRefused(e.code, e.message)
    if bundle is None:
        raise sps.SyncRefused("not_slim_map", f"관제에 지도 '{name}' 의 원본(묶음)이 없습니다 — "
                                              f"[맵핑 시작]에서 맵핑·저장한 맵만 로봇에 보낼 수 있습니다")

    st = sd.get_state(ip)
    if st is None:
        raise sps.SyncRefused("unreachable", "로봇에 닿지 않음")
    steps = []
    if st.get("map") != name:
        cmd = st.get("cmd") or {}
        if cmd.get("state") == "running":
            raise sps.SyncRefused("busy", f"로봇이 {cmd.get('type')} 중입니다 — 끝난 뒤 다시 하세요")
        if st.get("carrying") or (st.get("lift") not in ("bottom", None)):
            raise sps.SyncRefused("bad_state", "렉을 든 채로는 지도를 바꾸지 않습니다 — 렉을 내린 뒤 다시 하세요")
        files, sha = bundle
        try:
            have = {m.get("name"): m.get("sha256") for m in (sd.list_maps(ip).get("maps") or [])}
            if have.get(name) != sha:
                if name in have:
                    raise sps.SyncRefused("map_exists",
                                          f"로봇에 이름이 같은 다른 지도 '{name}' 이 있습니다 — 로봇 담당자 확인 필요")
                sd.put_map_bundle(ip, name, files)
                steps.append(f"지도 '{name}' 보냄({sum(map(len, files.values())) // 1024} KB)")
            sd.use_map(ip, name)
            steps.append(f"로봇 지도를 '{name}' 로 바꿈 — 로봇 위치가 맞는지 화면에서 확인하세요")
        except sd.SlimError as e:
            raise sps.SyncRefused(e.code, f"{e.message or '로봇이 거절'}" + (f" (진행: {', '.join(steps)})" if steps else ""))
    res = sps.sync(map_id, ip)
    steps.append(res["message"])
    res["message"] = " / ".join(steps)
    res["map_changed"] = any("바꿈" in x for x in steps)
    return res
