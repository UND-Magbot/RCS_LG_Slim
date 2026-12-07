"""경유지를 거쳐 가는 경로 생성 — **번호 순서에 의존하지 않는다.**

로봇에게 경로 탐색을 맡기면(`type="standard"`) 좁아진 통로에서 경로를 못 찾고
그 자리에 선다 — 2026-09-07 실측(alert 1007, 로봇→R1 직선상 최소 여유 0.212m <
로봇 외접원 반경 0.519m). 경유지를 찍어 좌표열을 직접 주면(`type="along_given_route"`)
탐색 실패라는 실패 모드 자체가 없어진다.

## 2026-09-08 개편 — 한 줄 체인 → 자동 연결 그래프

예전에는 `W1, W2 …` 를 **번호순 한 줄**로 보고 그 구간을 통째로 지나갔다.
그래서 이런 문제가 있었다.
  · 번호를 잘못 매기면 되돌아간다 (실측: W10→W11 로 11m 역주행)
  · 중간에 하나 넣으려면 **뒤 번호를 전부 다시** 매겨야 한다
  · 갈림길을 표현할 수 없다

지금은 **번호가 그냥 이름**이다. 경유지끼리 가깝고 그 사이에 벽이 없으면 자동으로
이어서 그래프를 만들고, 출발 → 목표 최단경로를 뽑는다.
  · 찍는 순서·번호와 무관하다
  · 코너·갈림길이 자동으로 처리된다 (벽을 관통하는 연결이 안 생기므로)
  · 출발점에서 목표가 그냥 보이면 경유지를 쓰지 않고 기존 동작으로 넘어간다

경유지가 하나도 없으면 `("standard", {})` — 도입 전과 동일하다.
"""
from __future__ import annotations

import heapq
import logging
import math
import re
from typing import Optional

from app.database import SessionLocal
from app.models.map import MapPOI, RobotMap
from app.services import map_image

logger = logging.getLogger(__name__)

# 경로 이탈 허용치(m).
# 0 = 준 경로를 그대로 따르고, 장애물을 만나면 **우회하지 않고 앞에서 멈춘다.**
# LG 요구("사람이 접근하면 회피하지 않고 정지")와 일치한다.
#
# ★ 2026-09-22 — 콘솔에서 바꿀 수 있게 뺐다. 여기 값은 **설정이 없을 때의 기본값**이다.
#   현장 안에서는 인터넷이 없어 코드를 못 고친다. 한 번 들어가면 안에서 끝내야 한다.
DETOUR_TOLERANCE = 0


def _detour_tolerance() -> float:
    """콘솔 설정값. 못 읽으면 기본값으로 떨어진다(주행을 막지 않는다)."""
    try:
        from app.routers.settings import get_drive_settings
        return float(get_drive_settings().get("detour_tolerance", DETOUR_TOLERANCE))
    except Exception:
        return float(DETOUR_TOLERANCE)


# 경유지 경로를 실어 보낼 **이동 종류**.
#   "along_given_route"  이것만 경로를 쓴다. 제조사 문서에는 deprecated 로 적혀 있다
#   "standard"           제조사 권장이지만 **route_coordinates 를 조용히 버린다**
#
# ★ 2026-09-23 연구소 실측 — 같은 구간(C1 → W2 → W1 → R1-1)을 방식만 바꿔 주행
#
#                        W2 최근접   W1 최근접   경로선까지 평균   직선까지 평균
#   standard               1.75 m      0.80 m       0.31 m          0.27 m
#   along_given_route      0.12 m      0.04 m       0.26 m          0.87 m
#
#   standard 는 직선에 붙고, along_given_route 는 경로선에 붙는다.
#   detour_tolerance = 0 인데 standard 는 W2 에서 1.5 m 벌어졌다 — 안 쓴 것이다.
#   (2026-09-07 에 align_with_rack 이 무시한다고 본 것과 같은 현상)
#
# 콘솔 설정이 우선이고, 여기 값은 설정을 못 읽을 때의 기본값이다.
ROUTE_MOVE_TYPE = "along_given_route"

# 경유지 경로를 못 만들었을 때 자율주행으로 나가지 않는다.
# 종전에는 경유지를 못 찾거나 위치를 못 읽으면 조용히 standard 로 떨어졌다.
STRICT_ROUTE = True


class RouteUnavailable(RuntimeError):
    """경유지 경로를 만들 수 없다 — `strict_route` 가 켜져 있어 이동을 거부한다.

    자율주행으로 대신 내보내지 않는다. 부르는 쪽은 이 예외를 잡아
    **작업을 실패시키고 로봇을 세운다.**
    """


def cruise_tolerance() -> float:
    """앞이 빈 평소 주행 허용치(m). 0 이면 기능 끔. **안전존이 꺼져 있으면 0.**

    앞에 장애물이 보이면 안전존이 허용치 0 명령으로 갈아태우는 것까지가 한 세트라,
    안전존 없이 이 값만 쓰면 막혔을 때 로봇이 스스로 회피한다(2026-11-30 실측).
    근거는 routers/settings.py `cruise_tolerance` 주석, docs/S600_조향_평소허용치.md.
    """
    try:
        from app.routers.settings import get_drive_settings, get_safety_settings
        if not get_safety_settings().get("enabled", False):
            return 0.0
        return max(0.0, float(get_drive_settings().get("cruise_tolerance", 0.0)))
    except Exception:
        return 0.0


def _route_move_type() -> str:
    try:
        from app.routers.settings import get_drive_settings
        v = str(get_drive_settings().get("route_move_type", ROUTE_MOVE_TYPE))
        return v if v in ("standard", "along_given_route") else ROUTE_MOVE_TYPE
    except Exception:
        return ROUTE_MOVE_TYPE


def _strict_route() -> bool:
    try:
        from app.routers.settings import get_drive_settings
        return bool(get_drive_settings().get("strict_route", STRICT_ROUTE))
    except Exception:
        return bool(STRICT_ROUTE)


def strict_route() -> bool:
    """경로강제(자율주행 금지)가 켜져 있나. 밖에서 쓰는 이름."""
    return _strict_route()


def is_routed(extra: Optional[dict]) -> bool:
    """`plan()` 이 준 인자가 **경유지 경로**인가.

    ★ 이동 종류 이름(`along_given_route`)으로 판정하면 안 된다.
      `route_move_type` 설정에 따라 **standard 로도** 경로가 나간다.
      좌표열이 실려 있느냐가 유일한 기준이다.
    """
    return bool(extra and extra.get("route_coordinates"))


def _no_route(why: str, sx: float, sy: float, tx: float, ty: float):
    """경로를 못 만들었다. strict 면 거부, 아니면 종전대로 자율주행."""
    if _strict_route():
        logger.error(
            "[route] 경로를 만들 수 없다 — %s. 출발(%.2f, %.2f) → 목표(%.2f, %.2f). "
            "경로강제(strict_route)가 켜져 있어 자율주행으로 내보내지 않는다. "
            "경유지를 보강하거나 콘솔에서 경로강제를 끌 것", why, sx, sy, tx, ty)
        raise RouteUnavailable("경유지 경로를 만들 수 없어 이동하지 않았다 — " + why)
    logger.warning("[route] %s → standard(자율주행)로 떨어진다", why)
    return "standard", {}


# 이 거리 안이면 이미 그 경유지에 있다고 본다 (m)
ARRIVED_EPS = 0.30

# 출발점이 목표에서 이 거리 안이고 사이에 벽도 없으면 경유지를 거치지 않는다.
# 바로 코앞인데 경유지를 찍으러 되돌아가는 낭비를 막는 것뿐이다.
# 그 외에는 **무조건 경유지 체인을 따라간다.**
#
# ★ 2026-09-28 현장 — 2.0 → 3.0 으로 올렸다.
#   J 에 랙을 두고 짝 R 로 갈 때 W1(또는 W7)까지 나갔다가 되돌아왔다.
#   J↔R 사이가 2.12~2.20 m 인데 상한이 2.0 m 라 **20 cm 차이로** 경유지 경로가
#   잡힌 것이다. 경유지는 수 m 떨어져 있어 왕복 10 m 이상을 버렸다.
#     16:53:38  같은 구간이지만 2.20 m — 경유지를 거친다
#     16:58:25  같은 구간이지만 2.12 m — 경유지를 거친다
#     17:02:58  같은 구간이지만 2.20 m — 경유지를 거친다
#   이 판정 자체는 2026-09-08 에 같은 증상(J1→W1→R2 로 되돌아옴)을 막으려고
#   넣은 것인데, 현장 배치에서 간발의 차로 임계값을 넘겨 되살아났다.
#
#   ⚠️ 이 거리는 **자율주행(standard)으로 가는 구간**이다. 더 늘리지 말 것.
#     같은 구간(최근접 경유지가 같음)이고 사이에 벽이 없을 때만 적용되지만,
#     길어질수록 경로강제 원칙에서 벗어난다.
DIRECT_MAX_M = 3.0

# 위 '코앞 직행' 을 판단할 때만 쓰는 벽 여유(m). 랙 적재 외접원 0.672 기준.
LOS_CLEAR_M = 0.70

# 출발·목표가 체인에 붙을 수 있는 후보 수 — **가장 가까운 것 몇 개**만.
#
# ★ 거리로 자르면 안 된다. 경유지 간격이 좁으면 후보가 여러 개 들어와서
#   코너 경유지를 건너뛰고 그다음 것에 바로 붙는다(직선이 더 짧으므로).
#   그러면 **코너를 가로질러 벽을 통과**하는 경로가 나온다.
#   실측: 2m 간격 15개 배치에서 C1→R2 가 W10(코너)을 빼고 W9 로 붙었다.
#
# 2개인 이유 — 로봇은 보통 두 경유지 **사이**에 있다. 그 둘만 후보로 두면
#   · 목표 쪽으로 가는 쪽을 최단경로가 고르고
#   · 코너에 있으면 양쪽 갈래의 입구가 하나씩 후보가 된다(C1 → W10/W11)
# 3개 이상으로 늘리면 다시 건너뛰기 시작한다.
#
# ★ 2026-11-25 RC1 서버(field/deploy-20261125) 에서 **1 로 낮췄다.**
#   경유지가 W1·W2 두 개뿐이면 후보 2개 = 경유지 전부라, 목표(T1)가 W2 옆이어도
#   W1 에서 T1 으로 대각선으로 질러갔다(W2 건너뜀, 1.6 m 안쪽으로 가로지름).
#   현장 요구 "경유지는 무조건 지난다"(2026-09-23 확정)와 어긋난다 — 사용자 지시로 변경.
#   · 1 이면 목표·출발은 **가장 가까운 경유지 하나**에만 붙고, 그 사이는 체인을 다 탄다
#   · 통로 한가운데 선 경우(강제 종료 등)는 아래 on_segment 처리가 구간 양 끝을 따로 붙여 준다
#   · 충전소 쪽(C<n>-2) 은 CHARGER_ENTRY_CANDIDATES(2) 를 그대로 쓴다
ENTRY_CANDIDATES = 1

# 충전소 쪽 끝에만 쓰는 진입 후보 수 (2026-09-21)
#
#  왜 — 충전소는 통로 **옆**에 있다. 그런데 `C1-1`(진입점)에 제일 가까운 경유지가
#    통로를 지나친 **W3(2.06 m)** 이라, 후보 2개면 W3·W4 만 잡히고 **W2 에는
#    아예 연결이 안 된다.** 그래서 W2 에 와 있어도 W3 까지 갔다가 되돌아왔다.
#
#      현재(후보2)   W2 → W3 → C1-2 → C1-1    9.00 m
#      후보3         W2 →      C1-2 → C1-1    5.18 m   ← 42% 단축
#      (J2 에서 17.06→13.24 m, R1 에서 15.02→11.20 m — 전부 W3 가 빠진다)
#
#  ★ `ENTRY_CANDIDATES` 를 전역으로 올리면 안 된다. 위 주석의 실측대로 코너를
#    가로질러 벽을 통과하는 경로가 나온다. **충전소 전용 경유지(`C<n>-2`)가
#    있는 쪽 끝에만** 적용한다 — 그쪽은 사람이 일부러 찍어둔 진입선이라
#    건너뛸 코너가 없다.
# ★ 2026-09-23 — 3 에서 **2로 되돌렸다.**
#
#   3 으로 올린 이유는 복귀 때 W3 를 우회하던 것을 줄이려는 것이었다.
#   그런데 후보가 3개면 **멀리 있는 경유지에 바로 붙어 중간을 건너뛴다.**
#
#   연구소 실측 (2026-09-23)
#     출발 C1 → R1-1    후보2  W2→W1  12.84 m
#                       후보3  W1     11.60 m   ← W2 를 건너뛴다
#     복귀 J2-1 → C1-1  후보2  W1→W2  13.61 m
#                       후보3  W1     12.34 m   ← 건너뛴다
#
#   1.2 m 아끼자고 경유지를 버린다. 현장 요구는 **"경유지는 무조건 지난다"** 다
#   (2026-09-23 확정). 찍어둔 점을 건너뛸 거면 찍을 이유가 없다.
#   게다가 `_shortest` 의 붙는 변은 벽 검사를 안 해서, 현장에서는 코너를
#   가로질러 **벽을 통과하는 경로**가 나올 수 있다 — 전역 상수 주석의 경고 그대로다.
#
#   복귀 우회는 후보 수가 아니라 **`C<n>-2` 를 통로 쪽에 제대로 찍어서** 푼다.
CHARGER_ENTRY_CANDIDATES = 2

# 통로 위 판정 폭(m) — 경유지 두 점을 잇는 선에서 좌우로 이만큼 안이면 '그 통로 위' 로 본다.
#   현장 통로 폭 2~3 m 의 절반 수준. 강제 종료로 통로 한가운데 선 로봇이 여기에 든다.
ON_SEGMENT_M = 1.5

# 진입·이탈 구간에 붙이는 가중치. 1보다 크면 **체인을 따라가는 쪽을 선호**한다.
# 같은 거리일 때 통로를 타도록 하는 것 — 통로가 곧 사용자가 지정한 길이기 때문이다.
ENTRY_PENALTY = 1.2

# 경로가 이보다 길어지면 뭔가 잘못된 것 — 안전장치
MAX_HOPS = 30

# ══════════════════════════════════════════════════════════════════
#  이동 타임아웃을 **경로 길이에 맞춰** 잡는다 (2026-09-15)
#
#  왜 — 호출부가 `timeout=90` 을 경로 길이와 무관하게 고정으로 걸고 있었다.
#    실측(2026-09-15 12:46:44) — 경유지 6개 26.0 m 체인이 90초를 넘겨 죽고
#    재시도했다. 재시도 1회에 최소 95초(타임아웃 90 + retry_delay 5)를 태운다.
#
#      속도       26 m 주파      90초 안에?
#      0.90 m/s    28.8초         통과
#      0.40 m/s    64.9초         빠듯
#      0.25 m/s   103.8초         ★ 초과
#      0.10 m/s   259.5초         ★ 대폭 초과
#
#    즉 안전존이 **RED(정지)까지 안 가고 서행만 걸어도** 타임아웃이 터진다.
#    서버가 스스로 속도를 눌러놓고 스스로 타임아웃을 내는 구조였다.
#
#  ★ 이 값은 **올리기만 한다.** 호출부가 준 timeout 보다 짧게 잡는 일은 없다
#    (`max(기존, 계산값)`). 막힌 것을 늦게 감지할 뿐 안전에는 영향이 없다 —
#    이동 명령은 살아 있고, 안전존과 로봇 자체 회피는 그대로 동작한다.
TIMEOUT_SPEED = 0.25      # 산정 기준 속도. YELLOW 2단까지는 '정상 주행'으로 보고 기다린다
TIMEOUT_MARGIN = 1.3      # 가감속·코너 감속 여유
TIMEOUT_MIN = 90          # 하한 — 종전 고정값. 짧은 경로는 동작이 바뀌지 않는다


def route_timeout(coords, sx: float, sy: float,
                  base: int = 0) -> int:
    """좌표열을 실제로 따라간 길이로 이동 타임아웃(초)을 잡는다.

    `coords` 는 `"x1,y1,x2,y2,…"` 문자열이거나 그것을 쪼갠 리스트.
    `base` 는 호출부가 이미 정한 타임아웃 — 결과는 **그보다 작아지지 않는다.**
    좌표를 못 읽으면 `max(base, TIMEOUT_MIN)` 으로 물러선다(종전 동작).
    """
    try:
        v = coords.split(",") if isinstance(coords, str) else list(coords)
        pts = [(float(sx), float(sy))]
        for i in range(0, len(v) - 1, 2):
            pts.append((float(v[i]), float(v[i + 1])))
        if len(pts) < 2:
            return max(base, TIMEOUT_MIN)
        dist = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                   for a, b in zip(pts, pts[1:]))
        need = int(dist / TIMEOUT_SPEED * TIMEOUT_MARGIN)
        return max(base, TIMEOUT_MIN, need)
    except Exception as e:
        logger.warning(f"[route] 타임아웃 산정 실패(기존값 사용): {e}")
        return max(base, TIMEOUT_MIN)

_NAME_RE = re.compile(r"^W(\d+)$", re.IGNORECASE)

# ══════════════════════════════════════════════════════════════════
#  충전소 전용 경유지  `C<n>-2`  (2026-09-16)
#
#  왜 — 경유지 그래프는 **번호순 일렬 체인**이다(아래 `_shortest` ① 참조).
#    그래서 충전소 앞 지점을 `W4` 로 찍으면 좌↔우 작업지점 이동에도 그게 끼어
#    아래로 내려갔다 올라오는 V 자가 된다. 현장에서 `W5 → W4 → W3` 로 가며
#    어설프게 도는 것이 관찰됐다(2026-09-16).
#
#  `C1-2` 는 `^W\d+$` 에 안 걸리므로 **체인에 처음부터 안 들어간다.**
#  충전소에서 출발할 때만 좌표열 맨 앞에, 복귀할 때만 맨 뒤에 끼운다.
#  이동 명령 개수는 그대로라 이음매 정지가 늘지 않는다.
#
#  ★ 위치만 의미가 있다. POI 의 각도(angle)는 쓰지 않는다 —
#    출발 직전 제자리 회전(`_face_route_start`)은 **로봇에서 첫 좌표를 바라보는
#    방향**으로 돌기 때문이다. 충전소에서 나가는 쪽에 찍으면 회전이 없어진다.
CHARGER_EXIT_RE = re.compile(r"^(C\d+)-2$", re.IGNORECASE)

# 이 거리 안이면 '그 충전소에서 출발한다/그 충전소로 간다' 로 본다(m).
# C1-1(접근점)이 충전소에서 1.2 m 쯤이라 그보다 넉넉해야 복귀에서도 잡힌다.
CHARGER_NEAR_M = 2.5


def charger_exit_for(area_id: Optional[int], x: float, y: float) -> Optional[dict]:
    """(x, y) 가 어느 충전소 근처면 그 충전소의 전용 경유지(`C<n>-2`)를 돌려준다.

    없으면 None — 호출부는 **종전과 똑같이** 동작한다(하위 호환).
    """
    db = SessionLocal()
    try:
        q = db.query(RobotMap).filter(RobotMap.is_active == True)   # noqa: E712
        if area_id is not None:
            q = q.filter(RobotMap.area_id == area_id)
        maps = q.order_by(RobotMap.id.desc()).all()
        if not maps:
            return None
        # 2026-09-21 — `waypoints()` 와 같은 이유로 **활성 맵 전체**를 본다.
        #   충전소(`C1`)와 그 전용 경유지(`C1-2`)가 서로 다른 맵에 있으면
        #   한 맵만 보고 None 을 돌려주게 되고, 그러면 충전소 진입선을 통째로
        #   안 쓴다. 여기는 이름이 `C<n>` / `C<n>-2` 로 유일해서 섞어도 안전하다.
        rows = (
            db.query(MapPOI)
            .filter(MapPOI.map_id.in_([m.id for m in maps]),
                    MapPOI.is_active == True)                       # noqa: E712
            .all()
        )
        exits, chargers = {}, {}
        for r in rows:
            nm = (r.name or "").strip()
            if r.world_x is None or r.world_y is None:
                continue
            m = CHARGER_EXIT_RE.match(nm)
            if m:
                exits[m.group(1).upper()] = {
                    "name": nm, "x": float(r.world_x), "y": float(r.world_y)}
            elif (r.poi_type or "").lower() == "charging":
                chargers[nm.upper()] = (float(r.world_x), float(r.world_y))
        if not exits:
            return None
        best, bestd = None, CHARGER_NEAR_M
        for cname, (cx, cy) in chargers.items():
            e = exits.get(cname)
            if not e:
                continue
            d = math.hypot(cx - x, cy - y)
            if d <= bestd:
                best, bestd = e, d
        return best
    except Exception as e:
        logger.warning("[route] 충전소 전용 경유지 조회 실패(무시): %s", e)
        return None
    finally:
        db.close()



def waypoints(area_id: Optional[int]) -> list[dict]:
    """해당 area 활성 맵의 경유지. 이름이 `W<숫자>` 인 활성 POI.

    ★ 번호는 **이름일 뿐** 순서가 아니다. 정렬은 로그를 읽기 좋게 하려는 것뿐이다.

    2026-09-21 — **활성 맵을 하나만 보고 포기하던 것**을 고쳤다.
      종전에는 `id` 가 가장 큰 활성 맵 **하나**만 뒤지고, 거기 `W` POI 가 없으면
      빈 목록을 돌려줬다. 호출부는 그걸 "경유지 없음" 으로 보고 `standard` 로
      떨어진다 — 즉 **경유지를 통째로 안 쓰고 로봇 자체 회피주행**이 된다.
      현장은 맵이 27·30 둘로 쪼개져 있고(진입점 `C1-1` 은 27, 경유지와 `C1-2`
      는 30) 재동기화 때마다 POI 가 새로 발급되므로, 한 맵만 보면 조용히 깨진다.

      이제 **활성 맵을 id 큰 것부터 차례로** 보고, 경유지가 나오는 첫 맵을 쓴다.
      area 로 하나도 못 찾으면 area 조건을 풀고 한 번 더 본다.

    ★ 여러 맵의 경유지를 **섞지 않는다.** 같은 이름(`W5`)이 맵마다 전혀 다른
      좌표로 존재해서(실측: map27 W5 (0.80,-24.77) / map30 W5 (-5.33,-9.86))
      섞으면 통로가 엉킨다. 한 맵을 통째로 고르는 것만 한다.
    """
    db = SessionLocal()
    try:
        q = db.query(RobotMap).filter(RobotMap.is_active == True)   # noqa: E712
        if area_id is not None:
            q = q.filter(RobotMap.area_id == area_id)
        maps = q.order_by(RobotMap.id.desc()).all()
        if not maps and area_id is not None:
            maps = (db.query(RobotMap)
                    .filter(RobotMap.is_active == True)             # noqa: E712
                    .order_by(RobotMap.id.desc()).all())
            if maps:
                logger.warning("[route] area=%s 에 활성 맵이 없다 — area 조건을 풀고 "
                               "활성 맵 %d개에서 찾는다", area_id, len(maps))

        for active_map in maps:
            out: list[dict] = []
            rows = (
                db.query(MapPOI)
                .filter(MapPOI.map_id == active_map.id,
                        MapPOI.is_active == True)                   # noqa: E712
                .all()
            )
            for p in rows:
                m = _NAME_RE.match((p.name or "").strip())
                if not m or p.world_x is None or p.world_y is None:
                    continue
                out.append({
                    "seq": int(m.group(1)),
                    "name": p.name,
                    "x": float(p.world_x),
                    "y": float(p.world_y),
                })
            if out:
                if active_map is not maps[0]:
                    logger.warning("[route] 맵 %s 에 경유지가 없어 맵 %s 를 쓴다",
                                   maps[0].id, active_map.id)
                out.sort(key=lambda w: w["seq"])
                return out

        logger.warning("[route] 활성 맵 %d개 어디에도 경유지(W1,W2…)가 없다 "
                       "— POI 이름이 W+숫자 인지 확인", len(maps))
        return []
    finally:
        db.close()


# 예전 이름 — 밖에서 쓰던 곳이 있을 수 있어 남겨둔다
chain = waypoints


def nearest_index(wps: list[dict], x: float, y: float) -> int:
    """(x, y) 에 가장 가까운 경유지의 인덱스."""
    best = float("inf")
    bi = 0
    for i, w in enumerate(wps):
        d = math.hypot(w["x"] - x, w["y"] - y)
        if d < best:
            best, bi = d, i
    return bi


def _shortest(meta, wps: list[dict], sx: float, sy: float,
              tx: float, ty: float,
              ec_start: Optional[int] = None,
              ec_goal: Optional[int] = None) -> Optional[list[int]]:
    """출발 → 목표 최단경로에서 거치는 **경유지 인덱스** 목록.

    ★ 경유지는 '로봇이 다닐 통로' 그 자체다. 그래서 **번호 순서로 인접한 것끼리만**
      잇는다. 벽이 없다고 멀리 건너뛰면 안 된다 — 사용자가 그 길로만 다니라고
      찍어둔 것이기 때문이다. (2026-09-08 현장 요구)

      W1—W2—W3—W4—W5   ← 이 체인이 통로다. 중간을 건너뛰지 않는다

    출발·목표는 **어느 경유지로든** 붙을 수 있다. 어디로 들어가고 나올지는
    최단경로가 정한다. 그래서
      · 충전소에서 출발하면 코너 쪽 경유지로 들어가고
      · 복귀 중 W2 를 지난 지점에서 호출이 오면 W2 로 되짚어 들어간다

    '인접' 은 번호 자체가 아니라 **번호로 정렬한 목록에서의 이웃**이다.
    그래서 중간 번호(예: W3)를 지워도 체인이 끊기지 않는다.

    `ec_start` · `ec_goal` — 그쪽 끝이 체인에 붙을 수 있는 **후보 수**.
    안 주면 `ENTRY_CANDIDATES`(2). 충전소 전용 경유지(`C<n>-2`)가 있는 쪽만
    호출부가 넓혀준다 — 아래 `CHARGER_ENTRY_CANDIDATES` 주석 참조.
    """
    n = len(wps)
    START, GOAL = n, n + 1
    adj: dict[int, list[tuple[int, float]]] = {i: [] for i in range(n + 2)}

    def add(a: int, b: int, w: float) -> None:
        adj[a].append((b, w))
        adj[b].append((a, w))

    def d(ax, ay, bx, by):
        return math.hypot(bx - ax, by - ay)

    # ① 통로 = 인접한 경유지끼리의 체인. 벽 검사를 하지 않는다.
    #    사용자가 "이 길로 다녀라" 고 찍은 것이므로 우리가 판단할 게 아니다.
    #    (벽 검사를 넣었더니 코너에서 체인이 끊겨 경유지가 통째로 안 쓰였다)
    for i in range(n - 1):
        add(i, i + 1, d(wps[i]["x"], wps[i]["y"], wps[i + 1]["x"], wps[i + 1]["y"]))

    # ② 출발·목표는 **가까운 경유지(입구)로만** 붙는다.
    #    모든 경유지에 붙이면 직선이 항상 더 짧아 체인을 통째로 건너뛴다.
    #    후보가 여럿이면 어디로 들어갈지는 최단경로가 정한다 —
    #    그래서 충전소에서는 코너 쪽으로, 복귀 중이면 방금 지난 경유지로 들어간다.
    def attach(node: int, px: float, py: float, k: int, on_segment: bool = False) -> None:
        cand = sorted((d(px, py, w["x"], w["y"]), i) for i, w in enumerate(wps))
        done = set()
        for dd, i in cand[:k]:
            add(node, i, dd * ENTRY_PENALTY)
            done.add(i)
        # ★ 2026-09-29 — **통로 위에 있으면 그 구간의 양 끝을 모두 후보로** 넣는다.
        #
        #   현장 사고(상황 2): 맵 30 은 W5—W6 가 42 m 짜리 한 구간이다. 강제 종료로
        #   그 한가운데(W5 에서 6.4 m)에 섰는데, 가장 가까운 2개가 **뒤쪽 W5·W4** 였다.
        #   앞쪽 W6(36 m)은 후보에 없어서 R2 로 가는 경로가
        #     현재 → W5(뒤로 6.4 m) → W6 → R2   (U턴)
        #   가 됐다. 로봇이 이미 올라탄 통로의 앞쪽 끝을 모르는 것이다.
        #
        #   구간 위(투영점이 구간 안쪽, 좌우 ON_SEGMENT_M 이내)면 그 구간의 두 끝을
        #   붙인다. 그 선이 곧 사용자가 찍은 통로라 벽을 건너뛸 위험이 없고,
        #   어느 쪽으로 갈지는 최단경로가 정한다. 통로 밖(충전소·작업지점 옆)에서
        #   출발하면 종전과 같다.
        #
        #   **출발 쪽에만** 쓴다. 목표 쪽에 쓰면 목표 옆 통로 끝의 경유지를 건너뛰는
        #   경로가 생긴다(구 맵 27 에서 C1-1 로 갈 때 W5 를 건너뜀 — 현장 요구
        #   '경유지는 무조건 지난다' 와 어긋난다). 문제는 멈춘 로봇의 위치에서만 났다.
        if not on_segment:
            return
        for i in range(n - 1):
            ax, ay = wps[i]["x"], wps[i]["y"]
            bx, by = wps[i + 1]["x"], wps[i + 1]["y"]
            L2 = (bx - ax) ** 2 + (by - ay) ** 2
            if L2 < 1e-6:
                continue
            t = ((px - ax) * (bx - ax) + (py - ay) * (by - ay)) / L2
            if not (0.0 < t < 1.0):
                continue
            qx, qy = ax + t * (bx - ax), ay + t * (by - ay)
            if d(px, py, qx, qy) > ON_SEGMENT_M:
                continue
            for j in (i, i + 1):
                if j not in done:
                    add(node, j, d(px, py, wps[j]["x"], wps[j]["y"]) * ENTRY_PENALTY)
                    done.add(j)

    attach(START, sx, sy, ec_start or ENTRY_CANDIDATES, on_segment=True)
    attach(GOAL, tx, ty, ec_goal or ENTRY_CANDIDATES)

    # ③ 사이가 통로면 **직행 변**을 그래프에 넣는다. 경유지를 찍으러 되돌아가는
    #    낭비를 막는다. 최단경로가 이 변을 고르면 좌표열은 START→GOAL 직선 하나가
    #    되므로, 자율주행이 아니라 **경로강제를 유지한 채** 곧장 간다.
    #
    #    상한은 DIRECT_MAX_M — 2026-09-28 에 2.0 → 3.0 으로 올렸다(그 주석 참조).
    d_st = d(sx, sy, tx, ty)
    if d_st <= DIRECT_MAX_M and not map_image.segment_blocked(
            meta, sx, sy, tx, ty, LOS_CLEAR_M):
        add(START, GOAL, d_st)

    dist = {START: 0.0}
    prev: dict[int, int] = {}
    pq = [(0.0, START)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, float("inf")):
            continue
        if u == GOAL:
            break
        for v, w in adj[u]:
            nd = d + w
            if nd < dist.get(v, float("inf")):
                dist[v] = nd
                prev[v] = u
                heapq.heappush(pq, (nd, v))

    if GOAL not in dist:
        return None

    path = []
    cur = GOAL
    while cur != START:
        path.append(cur)
        cur = prev[cur]
        if len(path) > MAX_HOPS:
            return None
    path.reverse()
    return [i for i in path if i < n]      # 목표 노드는 빼고 경유지만


def _plan_by_number(wps: list[dict], sx: float, sy: float,
                    tx: float, ty: float) -> tuple[str, dict]:
    """맵 이미지가 없을 때만 쓰는 **예전 방식** — 번호순 한 줄 체인.

    번호를 잘못 매기면 되돌아가는 그 방식이 맞다. 벽을 못 보는 상태에서
    그래프를 돌리면 무조건 직선이 최단이라 경유지가 통째로 무시되기 때문에,
    차라리 예전 동작을 유지한다. **맵 이미지를 넣는 게 정답이다.**
    """
    i = nearest_index(wps, sx, sy)
    j = nearest_index(wps, tx, ty)
    seg = wps[i:j + 1] if i <= j else list(reversed(wps[j:i + 1]))
    return _finish(seg, sx, sy, tx, ty)


def _finish(seg: list[dict], sx: float, sy: float,
            tx: float, ty: float,
            lead: Optional[dict] = None,
            tail: Optional[dict] = None) -> tuple[str, dict]:
    """경유지 목록을 실제 이동 인자로 만든다. 두 방식이 공유한다.

    `lead` 는 출발 직후, `tail` 은 목표 직전에 끼우는 **충전소 전용 경유지**다.
    둘 다 없으면 종전과 완전히 같다.
    """
    # 이미 그 자리에 서 있는 첫 경유지는 버린다 (제자리 이동 방지)
    while seg and math.hypot(seg[0]["x"] - sx, seg[0]["y"] - sy) < ARRIVED_EPS:
        seg.pop(0)
    # 목표와 같은 자리인 마지막 경유지도 버린다 (좌표 중복 방지)
    while seg and math.hypot(tx - seg[-1]["x"], ty - seg[-1]["y"]) < ARRIVED_EPS:
        seg.pop()
    # 2026-09-21 — 경유지가 다 걸러져도 **충전소 전용 경유지는 살린다.**
    #   로봇이 마지막 경유지 바로 위에 서 있으면 `seg` 가 비는데, 종전에는
    #   그대로 standard 로 나가서 `C1-2`(충전소 진입선)까지 같이 버렸다.
    if not seg and not (lead or tail):
        # 경유지가 하나도 안 남았다. 코앞이면 그냥 가고, 멀면 거부한다.
        d_st = math.hypot(tx - sx, ty - sy)
        if _strict_route() and d_st > DIRECT_MAX_M:
            return _no_route("경유지가 전부 걸러져 좌표열이 비었다(%.2f m)" % d_st,
                             sx, sy, tx, ty)
        return "standard", {}

    # 충전소 전용 경유지를 앞/뒤에 끼운다. 이미 그 자리면 넣지 않는다.
    names = [w["name"] for w in seg]
    # ★ 2026-09-28 — 좌표열은 **로봇의 현재 위치부터** 시작한다.
    #
    #   종전에는 빈 배열로 시작해서 출발점이 좌표열에 없었다. 그러면 로봇은
    #   좌표열의 **첫 세그먼트**(예: C1-2→W2)를 '가야 할 방향' 으로 읽고
    #   **그쪽으로 먼저 제자리 정렬**한다. 그런데 로봇은 아직 출발점에 있으므로
    #   경로에 올라타려면 첫 점(C1-2)으로 가야 한다 → 되돌린다 → 또 꺾는다.
    #
    #   2026-09-28 11:29 충전소 출발 실측 (/tracked_pose 기록)
    #     11:29:00~03  제자리  33.2° → -49.3°   -82.5°   ← C1-2→W2 방향으로 정렬
    #     11:29:03~08  5초 정지
    #     11:29:08~10  제자리 -49.3° →  30.9°   +80.2°   ← 되돌림(C1-2 로 가려고)
    #     11:29:13     C1-2 에서 다시 -80°               ← 실제로 필요한 회전
    #   같은 회전을 세 번 했고 그중 두 번이 상쇄되는 낭비였다. 11초.
    #
    #   서버 쪽 `_face_route_start` 는 '현재위치→첫 점' 방향(30.9°)을 보고
    #   "이미 정렬됨" 으로 맞게 판단했다. **서버와 로봇이 서로 다른 첫 방향을
    #   보고 있던 것**이 원인이다. 출발점을 넣으면 두 기준이 같아진다.
    #
    #   ※ `route_timeout` 은 `[(sx,sy)] + 좌표열` 로 거리를 재므로 길이 0 구간이
    #     하나 늘 뿐 결과는 같다. `_approach_before_align` 은 좌표열 **끝**을 보므로
    #     영향이 없다.
    coords: list[str] = [f"{sx:.4f}", f"{sy:.4f}"]
    if lead and math.hypot(lead["x"] - sx, lead["y"] - sy) >= ARRIVED_EPS:
        coords += [f"{lead['x']:.4f}", f"{lead['y']:.4f}"]
        names.insert(0, lead["name"])
    for w in seg:
        coords += [f"{w['x']:.4f}", f"{w['y']:.4f}"]
    if tail and math.hypot(tail["x"] - tx, tail["y"] - ty) >= ARRIVED_EPS:
        coords += [f"{tail['x']:.4f}", f"{tail['y']:.4f}"]
        names.append(tail["name"])
    coords += [f"{tx:.4f}", f"{ty:.4f}"]

    _tol = _detour_tolerance()
    # 평소 주행 허용치가 켜져 있으면 그걸로 출발한다 — 앞에 뭔가 잡히면 안전존이 0 으로
    # 갈아태운다(safety_zone._tol_guard). 안전존이 꺼져 있으면 cruise_tolerance() 가 0 이다.
    _cruise = cruise_tolerance()
    if _cruise > 0:
        _tol = _cruise
    _mv = _route_move_type()
    logger.info("[route] 경유지 경로 %s → 목표(%.2f, %.2f) · %s · 이탈허용 %.2f m",
                "→".join(names), tx, ty, _mv, _tol)
    return _mv, {
        "route_coordinates": ",".join(coords),
        "detour_tolerance": _tol,
    }


def trim_route(coords: str, x: float, y: float) -> str:
    """경유지 좌표열에서 **이미 지나온 부분을 잘라** 현재 위치부터 다시 시작하게 한다 (2026-11-30).

    왜 — 장애물 정지(이동 취소) 뒤 같은 이동을 다시 보낼 때, 처음 좌표열을 그대로 주면
    로봇이 경로 **첫 점(출발점)** 으로 되돌아가려 하거나 `401 트랙 시작점에서 너무 멀리 있음`
    으로 실패한다. 현재 위치에서 가장 가까운 구간을 찾아 그 구간의 끝점부터 이어 붙인다.
      예) 출발 → C2-2 → W1 → W2 → T1 에서 W1~W2 사이에 멈췄으면  현재 → W2 → T1
    좌표열이 이상하면 원래 값을 그대로 돌려준다(주행을 막지 않는다).
    """
    try:
        v = [float(s) for s in str(coords).split(",")]
        pts = list(zip(v[0::2], v[1::2]))
        if len(pts) < 2:
            return coords
        best_i, best_d = 0, float("inf")
        for i in range(len(pts) - 1):
            (ax, ay), (bx, by) = pts[i], pts[i + 1]
            dx, dy = bx - ax, by - ay
            L2 = dx * dx + dy * dy
            t = 0.0 if L2 < 1e-9 else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / L2))
            d = math.hypot(ax + t * dx - x, ay + t * dy - y)
            if d < best_d:
                best_i, best_d = i, d
        rest = pts[best_i + 1:]
        out = [(x, y)] + rest
        return ",".join(f"{px:.4f},{py:.4f}" for px, py in out)
    except Exception:
        return coords


class _NoRoute(Exception):
    """`_select` 가 경로를 못 만들었다 — 부르는 쪽이 `_no_route` 로 넘긴다(strict 면 거부)."""


def _select(area_id: Optional[int], sx: float, sy: float, tx: float, ty: float):
    """어느 경유지를 거칠지 고른다 — `plan()`(AutoXing 좌표열)과 `plan_via()`(slim 이름 목록)가 공유.

    반환: None = 직행 / (경유지 목록, lead, tail). 못 만들면 `_NoRoute`.
    """
    wps = waypoints(area_id)
    if not wps:
        # 여기가 무로그였다 — 경유지를 찍었는데 안 쓰이면 이유를 알 수가 없었다.
        # 흔한 원인: 이름이 W1 형식이 아니거나(^W\d+$), 로봇 area 와 맵 area 가 다르거나,
        #            그 맵이 활성(is_active) 이 아니다.
        logger.warning("[route] area=%s 에서 경유지(W1,W2…)를 하나도 못 찾음. "
                       "POI 이름이 W+숫자 인지, 로봇 area 와 맵 area 가 같은지 확인", area_id)
        raise _NoRoute("area=%s 에 경유지가 없다" % area_id)

    # ★ 출발과 목표의 '가장 가까운 경유지' 가 같으면 경유지를 거치지 않는다.
    #   둘 다 같은 구간 안에 있다는 뜻이라, 경유지를 들르면 지나쳤다 되돌아온다.
    #   2026-09-08 현장 — J1 반납 후 R2 로 갈 때 그 사이엔 경유지가 없는데
    #   J1·R2 둘 다 W1 이 최근접이라 J1 → W1 → R2 로 R2 를 지나쳤다 돌아왔다.
    _same = nearest_index(wps, sx, sy) == nearest_index(wps, tx, ty)
    _d_st = math.hypot(tx - sx, ty - sy)
    # 맵 이미지는 직행 판정에 쓴다. 없어도 경로 생성에는 지장이 없다.
    meta = map_image.map_meta_for_area(area_id)
    # ★ 2026-09-28 — 직행에도 **벽 검사**를 붙였다. 종전에는 거리만 봤다.
    #   `_shortest` 의 직행 변(아래 ③)은 처음부터 벽을 봤는데 여기만 빠져 있었다.
    #   맵을 못 읽으면(meta 없음) 판정하지 않고 종전대로 거리만 본다.
    _blocked = bool(meta) and map_image.segment_blocked(
        meta, sx, sy, tx, ty, LOS_CLEAR_M)
    if _same and _blocked:
        logger.info("[route] 출발·목표가 같은 구간(%.2f m)이지만 사이에 벽이 있다 "
                    "— 경유지를 거친다", _d_st)
    elif _same and (not _strict_route() or _d_st <= DIRECT_MAX_M):
        # 코앞이면 그냥 간다. 랙 밑 이탈처럼 1~2m 짜리가 여기 해당한다.
        logger.info("[route] 출발·목표가 같은 구간(최근접 경유지 %s, %.2f m) — 직행",
                    wps[nearest_index(wps, sx, sy)]["name"], _d_st)
        return None
    elif _same:
        # ★ 경로강제 — 같은 구간이어도 멀면 자율주행으로 내보내지 않는다.
        #   그 경유지를 거쳐서라도 좌표열 위로 다니게 한다.
        logger.info("[route] 출발·목표가 같은 구간이지만 %.2f m — 경유지를 거친다(경로강제)",
                    _d_st)

    # 충전소에서 출발하면 그 충전소의 전용 경유지를 **맨 앞**에,
    # 충전소(또는 그 접근점)로 가면 **맨 뒤**에 끼운다.
    # 둘 다 `C<n>-2` POI 가 있을 때만 동작한다 — 없으면 종전과 동일.
    #
    # 2026-09-21 — **경로를 짜기 전에** 먼저 구한다. 그쪽 끝의 진입 후보를
    #   넓혀야 하기 때문이다(`CHARGER_ENTRY_CANDIDATES`). 종전에는 경로를 다
    #   짜고 나서 앞뒤에 붙이기만 해서, 체인이 이미 W3 까지 가버린 뒤였다.
    lead = charger_exit_for(area_id, sx, sy)
    tail = charger_exit_for(area_id, tx, ty)
    if lead and tail and lead["name"] == tail["name"]:
        tail = None                 # 충전소 안에서만 움직이는 경우 — 한 번만

    # ★ 2026-09-28 — 체인에 붙는 **기준점**을 충전소 전용 경유지로 바꾼다.
    #
    #   종전에는 `C1-1`(충전소 진입점) 좌표로 후보를 뽑았다. 그런데 C1-1 은
    #   충전소 쪽으로 들어간 자리라 통로에서 벗어나 있어서, 가까운 경유지가
    #   **통로를 지나친 W3·W4** 로 잡히고 W2 에는 연결이 안 됐다
    #   (`CHARGER_ENTRY_CANDIDATES` 주석의 "W3(2.06 m)" 가 그것이다).
    #
    #   `C<n>-2` 는 **통로 쪽에 찍어둔** 전용 경유지다. 그 좌표를 기준으로 뽑으면
    #   통로상의 이웃(W2·W3)이 후보가 되고, 멀리 있는 W4 가 직접 붙는 길이
    #   원천 차단된다.
    #
    #   현장 실측 (2026-09-28) — 같은 구간인데 결과가 뒤집혔다
    #     16:45:10  상단 → 충전소   W4→C1-2        W3 를 건너뜀
    #     16:38:36  충전소 → 하단   C1-2→W3→W2→W1  W3 를 거침
    #     16:41:30  충전소 → 하단   C1-2→W2→W1     0.02 m 차이로 W3 가 빠짐
    #   현장 요구는 "하단은 W3 안 들름 / 상단은 W3 들름" 이다. 기준점을 C1-2 로
    #   바꾸면 체인 순서가 그대로 살아 둘 다 만족한다.
    #
    #   ※ 좌표열 조립(`_build`)과 도착 판정은 **실제 sx,sy,tx,ty** 를 그대로 쓴다.
    #     여기서 바꾸는 것은 '어느 경유지에 붙을지' 를 고르는 기준뿐이다.
    _ex, _ey = (lead["x"], lead["y"]) if lead else (sx, sy)
    _gx, _gy = (tail["x"], tail["y"]) if tail else (tx, ty)
    seq = _shortest(meta, wps, _ex, _ey, _gx, _gy,
                    ec_start=CHARGER_ENTRY_CANDIDATES if lead else None,
                    ec_goal=CHARGER_ENTRY_CANDIDATES if tail else None)
    if seq is None:
        raise _NoRoute("경유지 그래프에서 경로를 못 찾음")

    logger.info("[route] 경유지 %d개 중 %d개 사용 (출발 %.2f,%.2f → 목표 %.2f,%.2f)%s",
                len(wps), len(seq), sx, sy, tx, ty,
                ("  충전소 경유지 " + "/".join(
                    x["name"] for x in (lead, tail) if x)) if (lead or tail) else "")
    return [wps[i] for i in seq], lead, tail


def plan(area_id: Optional[int], sx: float, sy: float,
         tx: float, ty: float) -> tuple[str, dict]:
    """`(move_type, create_move 추가 인자)` 를 만든다. (AutoXing)

    경유지가 없거나 도움이 안 되면 `("standard", {})` — 기존 동작 그대로.
    """
    try:
        sel = _select(area_id, sx, sy, tx, ty)
    except _NoRoute as e:
        return _no_route(str(e), sx, sy, tx, ty)
    if sel is None:
        return "standard", {}
    seg, lead, tail = sel
    return _finish(seg, sx, sy, tx, ty, lead=lead, tail=tail)


def plan_via(area_id: Optional[int], sx: float, sy: float,
             tx: float, ty: float) -> list[str]:
    """slim 로봇용 — 거쳐 갈 경유지 **이름 목록**(`via`). 직행이면 빈 목록 (docs/13 결정 4, docs/11).

    경유지 고르는 규칙은 `plan()` 과 같다(같은 `_select`). 좌표열 대신 이름만 돌려주고,
    로봇이 그 순서대로 노드바이노드로 지나간다.
    경로강제(strict_route)가 켜져 있는데 경로를 못 만들면 `RouteUnavailable`.
    """
    try:
        sel = _select(area_id, sx, sy, tx, ty)
    except _NoRoute as e:
        _no_route(str(e), sx, sy, tx, ty)      # strict 면 여기서 RouteUnavailable
        return []
    if sel is None:
        return []
    seg, lead, tail = sel
    seg = list(seg)
    # _finish 와 같은 거르기 — 이미 서 있는 첫 경유지, 목표와 같은 자리의 마지막 경유지는 뺀다
    while seg and math.hypot(seg[0]["x"] - sx, seg[0]["y"] - sy) < ARRIVED_EPS:
        seg.pop(0)
    while seg and math.hypot(tx - seg[-1]["x"], ty - seg[-1]["y"]) < ARRIVED_EPS:
        seg.pop()
    # ★ 여기서 목록이 비는 것은 '로봇이 이미 그 경유지 위에 서 있다'(또는 목표와 같은 자리)는 뜻이다.
    #   경로는 그래프가 고른 그대로다 — 남은 구간은 '그 경유지 → 목표' 한 변뿐이다.
    #   `_finish` 는 이때도 멀면(> DIRECT_MAX_M) 거부하는데(AutoXing), slim 에서는 그러지 않는다.
    #   2026-12-07 가짜 로봇 시험 [측정]: W1 위에서 강제 종료된 로봇이 4 m 떨어진 R1 으로 못 가고
    #   배차가 바로 실패했다(tests/test_slim_dispatch.py [5], 약 1/10 확률 — 멈춘 자리에 따라).
    names = [w["name"] for w in seg]
    if lead and math.hypot(lead["x"] - sx, lead["y"] - sy) >= ARRIVED_EPS:
        names.insert(0, lead["name"])
    if tail and math.hypot(tail["x"] - tx, tail["y"] - ty) >= ARRIVED_EPS:
        names.append(tail["name"])
    logger.info("[route] slim via %s → 목표(%.2f, %.2f)", "→".join(names) or "(직행)", tx, ty)
    return names


def approach_point(area_id: Optional[int], tx: float, ty: float) -> Optional[dict]:
    """목표 POI 에 가장 가까운 경유지 — 랙 정렬 전 접근점으로 쓴다."""
    wps = waypoints(area_id)
    if not wps:
        return None
    return wps[nearest_index(wps, tx, ty)]
