"""S600 직선 주행 S자 비교 시험 — along_given_route vs standard (2026-11-30)

같은 직선을 이동 종류만 바꿔 주행하고, 주행 중 /tracked_pose 를 받아
**직선에서 좌우로 얼마나 벗어났는지**를 숫자로 남긴다.
두 방식 모두 route_coordinates(현재위치 → 목표) + detour_tolerance=0 이다
(= 회피 없이 장애물 앞 정지).

사용법
  python tools/s600_straight_test.py pose
      현재 위치 출력 (시작점·목표 좌표 메모용)
  python tools/s600_straight_test.py run --type standard --to X,Y,ORI
  python tools/s600_straight_test.py run --type along_given_route --to X,Y,ORI
      옵션: --ip 192.168.30.105  --tol 0  --label 메모

  Ctrl+C → 이동 취소 후 종료.
  결과는 tools/straight_test_logs/ 에 CSV 와 요약(.txt)으로 남는다.

판정 지표
  최대 편차   직선에서 가장 멀리 벗어난 거리(cm)
  RMS 편차    전체 평균적인 벗어남(cm)
  좌우 교차   편차 부호가 바뀐 횟수(±1cm 히스테리시스) — S자 횟수에 해당
  heading 표준편차  진행 방향이 얼마나 흔들렸나(°)
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import threading
import time
from pathlib import Path

import requests
import websocket  # websocket-client

LOG_DIR = Path(__file__).resolve().parent / "straight_test_logs"


def ws_url(ip: str) -> str:
    return f"ws://{ip}:8090/ws/v2/topics"


def get_pose(ip: str, timeout: float = 5.0):
    ws = websocket.create_connection(ws_url(ip), timeout=timeout)
    try:
        ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
        end = time.time() + timeout
        while time.time() < end:
            m = json.loads(ws.recv())
            if m.get("topic") == "/tracked_pose":
                return m["pos"][0], m["pos"][1], m["ori"]
    finally:
        ws.close()
    raise RuntimeError("/tracked_pose 를 못 받았다")


def lateral(x, y, ax, ay, bx, by):
    """직선 A→B 기준 부호 있는 좌우 편차(m, 왼쪽 +)와 진행 거리(m)."""
    dx, dy = bx - ax, by - ay
    L = math.hypot(dx, dy) or 1e-9
    ux, uy = dx / L, dy / L
    rx, ry = x - ax, y - ay
    return ux * ry - uy * rx, ux * rx + uy * ry


def run(args):
    ip = args.ip
    tx, ty, tori = (float(v) for v in args.to.split(","))
    sx, sy, sori = get_pose(ip)
    dist = math.hypot(tx - sx, ty - sy)
    line_deg = math.degrees(math.atan2(ty - sy, tx - sx))
    print(f"시작 ({sx:.3f}, {sy:.3f}) {math.degrees(sori):.1f}° → 목표 ({tx:.3f}, {ty:.3f})"
          f"  거리 {dist:.2f} m  직선방향 {line_deg:.1f}°")
    if dist < 1.0:
        sys.exit("거리가 1 m 미만이다 — 비교가 안 된다")

    cur = requests.get(f"http://{ip}:8090/chassis/moves/current", timeout=5)
    if cur.status_code == 200 and cur.json().get("state") in ("moving", "idle"):
        sys.exit(f"이미 진행 중인 이동이 있다: {cur.text[:200]}")

    body = {
        "type": args.type,
        "target_x": tx, "target_y": ty, "target_ori": tori,
        "route_coordinates": f"{sx:.4f}, {sy:.4f}, {tx:.4f}, {ty:.4f}",
        "detour_tolerance": args.tol,
        "creator": "s600_straight_test",
    }
    print("이동 명령:", json.dumps(body, ensure_ascii=False))

    rows = []          # t, x, y, ori, lat, along
    stop = threading.Event()

    def recorder():
        ws = websocket.create_connection(ws_url(ip), timeout=5)
        ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
        t0 = time.time()
        try:
            while not stop.is_set():
                try:
                    m = json.loads(ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                if m.get("topic") != "/tracked_pose":
                    continue
                x, y, o = m["pos"][0], m["pos"][1], m["ori"]
                lat, along = lateral(x, y, sx, sy, tx, ty)
                rows.append((round(time.time() - t0, 3), x, y, o, lat, along))
        finally:
            ws.close()

    th = threading.Thread(target=recorder, daemon=True)
    th.start()
    time.sleep(0.5)

    r = requests.post(f"http://{ip}:8090/chassis/moves", json=body, timeout=10)
    if r.status_code >= 400:
        stop.set()
        sys.exit(f"이동 거부 HTTP {r.status_code}: {r.text[:300]}")
    move_id = r.json().get("id")
    print(f"move_id={move_id} — 주행 중 (Ctrl+C 로 취소)")

    state = ""
    try:
        while True:
            time.sleep(1.0)
            st = requests.get(f"http://{ip}:8090/chassis/moves/{move_id}", timeout=5).json()
            state = st.get("state", "")
            if rows:
                lat_cm = rows[-1][4] * 100
                print(f"  {state:10s} 진행 {rows[-1][5]:6.2f}/{dist:.2f} m  좌우 {lat_cm:+6.1f} cm", end="\r")
            if state in ("succeeded", "failed", "cancelled"):
                print()
                if state == "failed":
                    print("실패:", st.get("fail_reason_str"), st.get("fail_message"))
                break
    except KeyboardInterrupt:
        print("\n취소 요청")
        requests.patch(f"http://{ip}:8090/chassis/moves/current",
                       json={"state": "cancelled"}, timeout=5)
        state = "cancelled(사용자)"
    finally:
        time.sleep(0.5)
        stop.set()
        th.join(timeout=3)

    report(args, rows, state, dist, body, move_id)


def report(args, rows, state, dist, body, move_id):
    LOG_DIR.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    name = f"{stamp}_{args.type}" + (f"_{args.label}" if args.label else "")
    with open(LOG_DIR / f"{name}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "x", "y", "ori_rad", "lateral_m", "along_m"])
        w.writerows(rows)

    # 시작·끝 0.5 m 는 출발 정렬·도착 감속이라 뺀다
    mid = [r for r in rows if 0.5 <= r[5] <= dist - 0.5]
    lines = [f"시험 {name}", f"상태 {state}  move_id={move_id}",
             f"명령 {json.dumps(body, ensure_ascii=False)}",
             f"샘플 {len(rows)}개 (중간 구간 {len(mid)}개)"]
    if len(mid) >= 5:
        lats = [r[4] for r in mid]
        mx = max(abs(v) for v in lats)
        rms = math.sqrt(sum(v * v for v in lats) / len(lats))
        cross, sign = 0, 0
        for v in lats:
            s = 1 if v > 0.01 else (-1 if v < -0.01 else 0)
            if s and sign and s != sign:
                cross += 1
            if s:
                sign = s
        sx, sy = (float(v) for v in body["route_coordinates"].split(",")[:2])
        line_ori = math.atan2(float(body["target_y"]) - sy, float(body["target_x"]) - sx)
        hd = [math.degrees(math.atan2(math.sin(r[3] - line_ori), math.cos(r[3] - line_ori)))
              for r in mid]
        hm = sum(hd) / len(hd)
        hsd = math.sqrt(sum((h - hm) ** 2 for h in hd) / len(hd))
        dur = mid[-1][0] - mid[0][0]
        lines += [f"최대 편차   {mx * 100:6.1f} cm",
                  f"RMS 편차    {rms * 100:6.1f} cm",
                  f"좌우 교차   {cross} 회",
                  f"heading σ   {hsd:6.2f} °",
                  f"중간구간    {dur:.1f} s"]
    else:
        lines.append("샘플이 부족해 지표를 못 냈다")
    txt = "\n".join(lines)
    (LOG_DIR / f"{name}.txt").write_text(txt, encoding="utf-8")
    print("\n" + txt)
    print(f"\n저장: {LOG_DIR / name}.csv / .txt")


# ── 반복 왕복 + 장애물 정지 감지 (2026-11-30) ─────────────────────────
#   python tools/s600_straight_test.py loop --a=X,Y,ORI --b=X,Y,ORI --count 20
#   중지: tools/straight_test_logs/STOP 파일을 만들면 진행 중 이동을 취소하고 끝낸다.
#
#   한 줄 = 한 사건 (Monitor 로 실시간 확인용)
#     정지 감지   구간 중간(양 끝 0.6 m 제외)에서 속도 < 3 cm/s 가 1초 이상
#     재출발      정지 뒤 다시 8 cm/s 이상
#     ⚠회피 의심  직선에서 10 cm 넘게 벗어남 (허용치 0 이면 일어나면 안 된다)
#     완료        구간 요약 (최대 편차·정지 횟수·시간)
STOP_FILE = LOG_DIR / "STOP"
STOP_V, GO_V, STOP_HOLD_S, END_MARGIN_M, AVOID_M = 0.03, 0.08, 1.0, 0.6, 0.10
BLOCKED_GIVEUP_S = 180      # 한 자리에서 이만큼 막혀 있으면 취소하고 반복을 끝낸다


def _say(msg: str) -> None:
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


FACE_MIN_DEG = 5.0   # 출발 전 정렬 — 운영(dispatch_service._face_route_start)은 15° 지만
                     # 시험에서는 출발 조건을 고르게 하려고 더 촘촘히 맞춘다


def _face_line(ip: str, tx: float, ty: float, leg_no: int) -> None:
    """경로 방향으로 먼저 제자리 정렬 (운영의 _face_route_start 폴백 방식: 같은 자리 standard)."""
    sx, sy, so = get_pose(ip)
    want = math.atan2(ty - sy, tx - sx)
    diff = math.degrees(math.atan2(math.sin(want - so), math.cos(want - so)))
    if abs(diff) < FACE_MIN_DEG:
        return
    r = requests.post(f"http://{ip}:8090/chassis/moves", timeout=10, json={
        "type": "standard", "target_x": sx, "target_y": sy, "target_ori": want,
        "creator": "s600_straight_test"})
    mid = r.json().get("id")
    t0 = time.time()
    while time.time() - t0 < 40:
        st = requests.get(f"http://{ip}:8090/chassis/moves/{mid}", timeout=3).json().get("state")
        if st in ("succeeded", "failed", "cancelled"):
            break
        time.sleep(0.5)
    _, _, so2 = get_pose(ip)
    left = math.degrees(math.atan2(math.sin(want - so2), math.cos(want - so2)))
    _say(f"[{leg_no}] 출발 전 정렬 {diff:+.0f}° → 남은 오차 {left:+.1f}° ({st})")


# ── 정지 → 취소 → 재발행 (2026-11-30, S600 이 속도 0 을 거부해 안전존 RED 가 안 먹는 대안 시험) ──
#   로봇이 장애물 앞에서 서면(자체 정지) 이동을 취소하고, 로컬 서버 안전존이 'clear' 를
#   CLEAR_HOLD_S 동안 유지하면 **현재 위치에서** 경로를 새로 만들어 정렬 후 재발행한다.
#   (예전 pause/resume 은 처음 좌표열을 그대로 다시 써서 출발점으로 되돌아가는 우회가 생겼다)
REISSUE = False
SAFETY_STATUS_URL = "http://127.0.0.1:8002/api/settings/safety/status"
CLEAR_HOLD_S = 2.0
REISSUE_AFTER_STOP_S = 1.0


def _wait_clear(ip: str, leg_no: int) -> bool:
    """로컬 서버 안전존이 앞이 비었다고 CLEAR_HOLD_S 동안 판정할 때까지 대기."""
    t0 = time.time(); clear_since = None; last = None
    while time.time() - t0 < BLOCKED_GIVEUP_S:
        if STOP_FILE.exists():
            return False
        try:
            st = requests.get(SAFETY_STATUS_URL, timeout=3).json().get(ip) or {}
        except Exception:
            st = {}
        zone = st.get("zone")
        if zone != last:
            _say(f"[{leg_no}]   안전존 {zone} (앞 {st.get('dist')})")
            last = zone
        if zone in ("clear", "skip"):
            clear_since = clear_since or time.time()
            if time.time() - clear_since >= CLEAR_HOLD_S:
                return True
        else:
            clear_since = None
        time.sleep(0.3)
    return False


def _post_move(ip, mtype, tol, tx, ty, tori):
    sx, sy, _ = get_pose(ip)
    body = {"type": mtype, "target_x": tx, "target_y": ty, "target_ori": tori,
            "route_coordinates": f"{sx:.4f}, {sy:.4f}, {tx:.4f}, {ty:.4f}",
            "detour_tolerance": tol, "creator": "s600_straight_test"}
    r = requests.post(f"http://{ip}:8090/chassis/moves", json=body, timeout=10)
    return r, (sx, sy)


def _leg(ip: str, mtype: str, tol: float, tgt, leg_no: int) -> bool:
    tx, ty, tori = tgt
    _face_line(ip, tx, ty, leg_no)
    sx, sy, _ = get_pose(ip)
    dist = math.hypot(tx - sx, ty - sy)
    ws = websocket.create_connection(ws_url(ip), timeout=0.3)
    ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
    r, _ = _post_move(ip, mtype, tol, tx, ty, tori)
    if r.status_code >= 400:
        _say(f"[{leg_no}] 이동 거부 HTTP {r.status_code}: {r.text[:200]}")
        ws.close()
        return False
    mid = r.json().get("id")
    t0 = time.time(); rows = []; hist = []          # hist: (t, along)
    stopped_at = None; stop_cnt = 0; avoid_warned = False; max_lat = 0.0
    state = "moving"; last_poll = 0.0; user_stop = False
    vmax_prev = None; last_vpoll = 0.0
    restarts = []                                    # 재출발 시각(t)
    while True:
        now = time.time()
        # ── 재발행 방식: 정지가 REISSUE_AFTER_STOP_S 이상 이어지면 취소 → 비면 재발행 ──
        if REISSUE and stopped_at is not None and (now - t0) - stopped_at >= REISSUE_AFTER_STOP_S:
            requests.patch(f"http://{ip}:8090/chassis/moves/current",
                           json={"state": "cancelled"}, timeout=5)
            _say(f"[{leg_no}] ✕ 이동 취소 (정지 {(now - t0) - stopped_at:.1f}초) — 앞이 빌 때까지 대기")
            ws.close()
            if not _wait_clear(ip, leg_no):
                _say(f"[{leg_no}] 대기 중단(STOP 또는 {BLOCKED_GIVEUP_S}초 초과)")
                user_stop = True
                state = "cancelled"
                ws = None
                break
            _face_line(ip, tx, ty, leg_no)
            ws = websocket.create_connection(ws_url(ip), timeout=0.3)
            ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
            r, (cx, cy) = _post_move(ip, mtype, tol, tx, ty, tori)
            if r.status_code >= 400:
                _say(f"[{leg_no}] 재발행 거부 HTTP {r.status_code}: {r.text[:200]}")
                user_stop = True
                break
            mid = r.json().get("id")
            restarts.append(time.time() - t0)
            _say(f"[{leg_no}] ↻ 재발행 move#{mid} — 현재 위치({cx:.2f}, {cy:.2f})에서 경로 새로 생성")
            stopped_at = None; hist = []; state = "moving"; last_poll = time.time()
            continue
        # 속도 상한 변화 — 원격 서버 안전존은 상한을 깎아 감속시킨다(이동 취소 주체 구분용)
        if now - last_vpoll > 0.5:
            last_vpoll = now
            try:
                vmax = requests.get(f"http://{ip}:8090/robot-params", timeout=2).json() \
                    .get("/wheel_control/max_forward_velocity")
                if vmax != vmax_prev:
                    if vmax_prev is not None:
                        _say(f"[{leg_no}] 속도 상한 {vmax_prev} → {vmax} m/s (외부에서 변경)")
                    vmax_prev = vmax
            except Exception:
                pass
        if STOP_FILE.exists():
            requests.patch(f"http://{ip}:8090/chassis/moves/current",
                           json={"state": "cancelled"}, timeout=5)
            _say(f"[{leg_no}] STOP 파일 — 이동 취소")
            user_stop = True
            break
        if now - last_poll > 1.0:
            last_poll = now
            try:
                state = requests.get(f"http://{ip}:8090/chassis/moves/{mid}", timeout=3).json().get("state", "")
            except Exception:
                pass
            if state in ("succeeded", "failed", "cancelled"):
                if state != "succeeded":
                    _say(f"[{leg_no}] 이동 상태 {state} — 우리 스크립트가 보낸 취소 아님"
                         + (f" (정지 {now - t0 - stopped_at:.1f}초 뒤)" if stopped_at else ""))
                break
        try:
            m = json.loads(ws.recv())
        except Exception:
            m = {}
        if m.get("topic") != "/tracked_pose":
            continue
        x, y = m["pos"]
        lat, along = lateral(x, y, sx, sy, tx, ty)
        t = now - t0
        rows.append((round(t, 3), x, y, m["ori"], lat, along))
        if END_MARGIN_M <= along <= dist - END_MARGIN_M:
            max_lat = max(max_lat, abs(lat))
        if abs(lat) > AVOID_M and not avoid_warned:
            avoid_warned = True
            _say(f"[{leg_no}] ⚠회피 의심 — 직선에서 {lat * 100:+.1f} cm (진행 {along:.2f} m)")
        hist.append((t, along))
        hist = [h for h in hist if t - h[0] <= 1.0]
        if len(hist) >= 3 and t - hist[0][0] >= 0.8:
            v = abs(hist[-1][1] - hist[0][1]) / (hist[-1][0] - hist[0][0])
            mid_zone = END_MARGIN_M <= along <= dist - END_MARGIN_M
            if stopped_at is None and v < STOP_V and mid_zone and t > 2.0:
                stopped_at = t; stop_cnt += 1
                _say(f"[{leg_no}] ■ 정지 감지 — 진행 {along:.2f}/{dist:.2f} m, 좌우 {lat * 100:+.1f} cm")
            elif stopped_at is not None and v > GO_V:
                _say(f"[{leg_no}] ▶ 재출발 — {t - stopped_at:.1f}초 정지 후 (진행 {along:.2f} m, 좌우 {lat * 100:+.1f} cm)")
                restarts.append(t)
                stopped_at = None
            elif stopped_at is not None and t - stopped_at > BLOCKED_GIVEUP_S:
                requests.patch(f"http://{ip}:8090/chassis/moves/current",
                               json={"state": "cancelled"}, timeout=5)
                _say(f"[{leg_no}] {BLOCKED_GIVEUP_S}초 넘게 막힘 — 이동 취소, 반복 종료")
                user_stop = True
                break
    if ws is not None:
        ws.close()
    # 재출발 직후 3초 지표 — 직선 방향 기준 방향 오차·최대 회전속도·좌우
    line_h = math.atan2(ty - sy, tx - sx)
    for rt in restarts:
        seg = [r for r in rows if rt <= r[0] <= rt + 3.0]
        if len(seg) < 5:
            continue
        herr = [math.degrees(math.atan2(math.sin(r[3] - line_h), math.cos(r[3] - line_h))) for r in seg]
        yr = 0.0
        for a, b in zip(seg, seg[2:]):
            if b[0] > a[0]:
                d = math.degrees(math.atan2(math.sin(b[3] - a[3]), math.cos(b[3] - a[3])))
                yr = max(yr, abs(d) / (b[0] - a[0]))
        lats = [r[4] * 100 for r in seg]
        _say(f"[{leg_no}] 재출발 직후 3초 — 방향 오차 {min(herr):+.1f}~{max(herr):+.1f}° · "
             f"최대 회전속도 {yr:.1f}°/s · 좌우 {min(lats):+.1f}~{max(lats):+.1f} cm")
    LOG_DIR.mkdir(exist_ok=True)
    name = time.strftime("%Y%m%d_%H%M%S") + f"_loop{leg_no:02d}_{mtype}_tol{tol}" + ("_reissue" if REISSUE else "")
    with open(LOG_DIR / f"{name}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "x", "y", "ori_rad", "lateral_m", "along_m"])
        w.writerows(rows)
    # S자 지표 — 진행 방향의 좌우 흔들림 (구간 중간, 정지 구간 제외)
    hmsg = ""
    mid = [r for r in rows if END_MARGIN_M <= r[5] <= dist - END_MARGIN_M]
    if len(mid) >= 10:
        h = [math.degrees(math.atan2(math.sin(r[3] - mid[0][3]), math.cos(r[3] - mid[0][3]))) for r in mid]
        hm = sum(h) / len(h); h = [v - hm for v in h]
        cross, s0 = 0, 0
        for v in h:
            s = 1 if v > 0.3 else (-1 if v < -0.3 else 0)
            if s and s0 and s != s0:
                cross += 1
            if s:
                s0 = s
        hsd = math.sqrt(sum(v * v for v in h) / len(h))
        hmsg = f" · 방향 흔들림 ±{max(abs(v) for v in h):.1f}° (σ {hsd:.2f}°) · 좌우 전환 {cross}회"
    _say(f"[{leg_no}] 완료 {state} — 최대 편차 {max_lat * 100:.1f} cm · 정지 {stop_cnt}회{hmsg} · "
         f"{time.time() - t0:.0f}초 ({name}.csv)")
    return state == "succeeded" and not user_stop


def loop(args):
    a = tuple(float(v) for v in args.a.split(","))
    b = tuple(float(v) for v in args.b.split(","))
    if STOP_FILE.exists():
        STOP_FILE.unlink()
    cur = requests.get(f"http://{args.ip}:8090/chassis/moves/current", timeout=5)
    if cur.status_code == 200 and cur.json().get("state") == "moving":
        sys.exit(f"이미 진행 중인 이동이 있다: {cur.text[:200]}")
    x, y, _ = get_pose(args.ip)
    # 먼 쪽부터 간다
    tgt = b if math.hypot(b[0] - x, b[1] - y) >= math.hypot(a[0] - x, a[1] - y) else a
    _say(f"반복 시작 — {args.type} · 허용치 {args.tol} · {args.count}회 · 중지: {STOP_FILE}")
    for i in range(1, args.count + 1):
        if not _leg(args.ip, args.type, args.tol, tgt, i):
            _say("반복 중단")
            return
        tgt = a if tgt == b else b
        time.sleep(args.wait)
    _say("반복 끝")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["pose", "run", "loop"])
    ap.add_argument("--a", help="loop: 지점 A X,Y,ORI")
    ap.add_argument("--b", help="loop: 지점 B X,Y,ORI")
    ap.add_argument("--count", type=int, default=20, help="loop: 구간 수")
    ap.add_argument("--wait", type=float, default=2.0, help="loop: 구간 사이 대기(초)")
    ap.add_argument("--reissue", action="store_true",
                    help="loop: 정지 시 취소 → 앞이 비면 현재 위치에서 경로 재생성·정렬 후 재발행 "
                         "(로컬 서버 8002 안전존 상태를 본다)")
    ap.add_argument("--ip", default="192.168.30.105")
    ap.add_argument("--type", default="standard", choices=["standard", "along_given_route"])
    ap.add_argument("--to", help="목표 X,Y,ORI(rad)")
    ap.add_argument("--tol", type=float, default=0.0, help="detour_tolerance (기본 0)")
    ap.add_argument("--label", default="")
    args = ap.parse_args()
    if args.cmd == "pose":
        x, y, o = get_pose(args.ip)
        print(f"현재 위치  X={x:.3f}  Y={y:.3f}  ORI={o:.3f} rad ({math.degrees(o):.1f}°)")
        print(f"  → 목표로 쓰려면: --to {x:.3f},{y:.3f},{o:.3f}")
        return
    if args.cmd == "loop":
        if not (args.a and args.b):
            sys.exit("--a=X,Y,ORI --b=X,Y,ORI 가 필요하다")
        global REISSUE
        REISSUE = args.reissue
        loop(args)
        return
    if not args.to:
        sys.exit("--to X,Y,ORI 가 필요하다")
    run(args)


if __name__ == "__main__":
    main()
