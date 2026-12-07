"""서버 단일 이동(/api/dispatch/goto)으로 W1↔W2 반복 — 안전존 RED 취소·재발행 실측 (2026-11-30)

tools/s600_straight_test.py 는 로봇에 직접 이동을 보내 safe_move(재발행 주체)가 없다.
이 스크립트는 **로컬 서버의 단일 이동**을 써서 실제 배차와 같은 경로
(waypoint_route.plan → jack_service.safe_move)로 주행시키고, 그동안
  · 로봇 이동 id 가 바뀌는 순간(= safe_move 재발행)
  · 안전존 존 변화 · 속도 상한 변화
  · 정지 / 재출발
  · 재출발 직후 3초의 방향 오차·최대 회전속도·좌우 편차
를 한 줄씩 출력한다.

  python tools/s600_server_goto_test.py --robot-id 21 --a 2179 --b 2177 --count 10
  중지: tools/straight_test_logs/STOP 파일 → 서버 단일 이동 중지(/goto/stop)
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from pathlib import Path

import requests
import websocket

SERVER = "http://127.0.0.1:8002"
LOG_DIR = Path(__file__).resolve().parent / "straight_test_logs"
STOP_FILE = LOG_DIR / "STOP"


def say(msg: str) -> None:
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def lateral(x, y, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    L = math.hypot(dx, dy) or 1e-9
    ux, uy = dx / L, dy / L
    rx, ry = x - ax, y - ay
    return ux * ry - uy * rx, ux * rx + uy * ry


def leg(ip: str, robot_id: int, poi: dict, leg_no: int) -> bool:
    ws = websocket.create_connection(f"ws://{ip}:8090/ws/v2/topics", timeout=0.3)
    ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
    # 시작 포즈
    sx = sy = None
    t_end = time.time() + 5
    while sx is None and time.time() < t_end:
        try:
            m = json.loads(ws.recv())
            if m.get("topic") == "/tracked_pose":
                sx, sy = m["pos"]
        except Exception:
            pass
    tx, ty = poi["x"], poi["y"]
    dist = math.hypot(tx - sx, ty - sy)
    r = requests.post(f"{SERVER}/api/dispatch/goto",
                      json={"robot_id": robot_id, "poi_id": poi["poi_id"], "mode": "route"}, timeout=10)
    if r.status_code >= 400:
        say(f"[{leg_no}] 단일 이동 거부 HTTP {r.status_code}: {r.text[:200]}")
        ws.close()
        return False
    say(f"[{leg_no}] → {poi['name']} 출발 (거리 {dist:.2f} m)")
    t0 = time.time(); rows = []; hist = []
    last_poll = 0.0; move_id = None; zone_prev = None; vmax_prev = None
    stopped_at = None; restarts = []; reissues = 0; stop_cnt = 0
    done = False
    while not done:
        now = time.time()
        if STOP_FILE.exists():
            requests.post(f"{SERVER}/api/dispatch/goto/stop", json={"robot_id": robot_id}, timeout=5)
            say(f"[{leg_no}] STOP 파일 — 단일 이동 중지")
            ws.close()
            return False
        if now - last_poll > 0.5:
            last_poll = now
            try:
                cur = requests.get(f"http://{ip}:8090/chassis/moves/current", timeout=2)
                mid = cur.json().get("id") if cur.status_code == 200 else None
                if mid and mid != move_id:
                    if move_id is not None:
                        reissues += 1
                        say(f"[{leg_no}] ↻ 재발행 move#{mid} (이전 #{move_id}) — "
                            f"route={cur.json().get('route_coordinates')}")
                    move_id = mid
                st = requests.get(f"{SERVER}/api/settings/safety/status", timeout=2).json().get(ip) or {}
                z = st.get("zone")
                if z != zone_prev:
                    d = st.get("dist")
                    say(f"[{leg_no}]   안전존 {zone_prev} → {z}" + (f" (앞 {d:.2f} m)" if d else ""))
                    zone_prev = z
                vmax = requests.get(f"http://{ip}:8090/robot-params", timeout=2).json() \
                    .get("/wheel_control/max_forward_velocity")
                if vmax != vmax_prev:
                    if vmax_prev is not None:
                        say(f"[{leg_no}]   속도 상한 {vmax_prev} → {vmax}")
                    vmax_prev = vmax
                gs = requests.get(f"{SERVER}/api/dispatch/goto/status",
                                  params={"robot_id": robot_id}, timeout=2).json()
                if not gs.get("running"):
                    done = True          # 단일 이동 끝 (워커가 상태를 지운다)
            except Exception:
                pass
        try:
            m = json.loads(ws.recv())
        except Exception:
            continue
        if m.get("topic") != "/tracked_pose":
            continue
        x, y = m["pos"]
        lat, along = lateral(x, y, sx, sy, tx, ty)
        t = now - t0
        rows.append((round(t, 3), x, y, m["ori"], lat, along))
        hist.append((t, along))
        hist = [h for h in hist if t - h[0] <= 1.0]
        if len(hist) >= 3 and t - hist[0][0] >= 0.8:
            v = abs(hist[-1][1] - hist[0][1]) / (hist[-1][0] - hist[0][0])
            if stopped_at is None and v < 0.03 and 0.6 <= along <= dist - 0.6 and t > 3:
                stopped_at = t; stop_cnt += 1
                say(f"[{leg_no}] ■ 정지 — 진행 {along:.2f}/{dist:.2f} m, 좌우 {lat * 100:+.1f} cm")
            elif stopped_at is not None and v > 0.08:
                say(f"[{leg_no}] ▶ 재출발 — {t - stopped_at:.1f}초 정지 후 (좌우 {lat * 100:+.1f} cm)")
                restarts.append(t); stopped_at = None
    ws.close()
    line_h = math.atan2(ty - sy, tx - sx)
    for rt in restarts:
        seg = [r for r in rows if rt <= r[0] <= rt + 3.0]
        if len(seg) < 5:
            continue
        herr = [math.degrees(math.atan2(math.sin(r[3] - line_h), math.cos(r[3] - line_h))) for r in seg]
        yr = 0.0
        for a, b in zip(seg, seg[2:]):
            if b[0] > a[0]:
                yr = max(yr, abs(math.degrees(math.atan2(math.sin(b[3] - a[3]),
                                                         math.cos(b[3] - a[3])))) / (b[0] - a[0]))
        lats = [r[4] * 100 for r in seg]
        say(f"[{leg_no}] 재출발 직후 3초 — 방향 오차 {min(herr):+.1f}~{max(herr):+.1f}° · "
            f"최대 회전속도 {yr:.1f}°/s · 좌우 {min(lats):+.1f}~{max(lats):+.1f} cm")
    # 저속(<0.13 m/s) 주행 비율과 그때 회전속도
    slow_yr = []
    for i in range(5, len(rows) - 5):
        a, b, c, d = rows[i - 5], rows[i + 5], rows[i - 1], rows[i + 1]
        if b[0] > a[0] and d[0] > c[0]:
            v = (b[5] - a[5]) / (b[0] - a[0])
            if 0.03 <= v < 0.13:
                slow_yr.append(abs(math.degrees(math.atan2(math.sin(d[3] - c[3]),
                                                           math.cos(d[3] - c[3])))) / (d[0] - c[0]))
    mid = [r for r in rows if 0.6 <= r[5] <= dist - 0.6]
    max_lat = max((abs(r[4]) for r in mid), default=0) * 100
    LOG_DIR.mkdir(exist_ok=True)
    name = time.strftime("%Y%m%d_%H%M%S") + f"_goto{leg_no:02d}_{poi['name']}"
    with open(LOG_DIR / f"{name}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "x", "y", "ori_rad", "lateral_m", "along_m"])
        w.writerows(rows)
    sl = (f" · 저속(<0.13) 샘플 {len(slow_yr)}개 평균 회전 {sum(slow_yr) / len(slow_yr):.1f}°/s"
          if slow_yr else " · 저속 주행 없음")
    say(f"[{leg_no}] 완료 — 최대 편차 {max_lat:.1f} cm · 정지 {stop_cnt}회 · 재발행 {reissues}회{sl} · "
        f"{time.time() - t0:.0f}초 ({name}.csv)")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", default="192.168.30.105")
    ap.add_argument("--robot-id", type=int, default=21)
    ap.add_argument("--a", type=int, required=True, help="POI id A (예: W1)")
    ap.add_argument("--b", type=int, required=True, help="POI id B (예: W2)")
    ap.add_argument("--count", type=int, default=10)
    args = ap.parse_args()
    if STOP_FILE.exists():
        STOP_FILE.unlink()
    pois = {p["poi_id"]: p for p in requests.get(f"{SERVER}/api/dispatch/goto/pois",
                                             params={"robot_id": args.robot_id}, timeout=5).json()["items"]}
    a, b = pois[args.a], pois[args.b]
    ws = websocket.create_connection(f"ws://{args.ip}:8090/ws/v2/topics", timeout=3)
    ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
    x = y = None
    while x is None:
        m = json.loads(ws.recv())
        if m.get("topic") == "/tracked_pose":
            x, y = m["pos"]
    ws.close()
    tgt = b if math.hypot(b["x"] - x, b["y"] - y) >= math.hypot(a["x"] - x, a["y"] - y) else a
    say(f"반복 시작 — 서버 단일 이동 {a['name']}↔{b['name']} · {args.count}회")
    for i in range(1, args.count + 1):
        if not leg(args.ip, args.robot_id, tgt, i):
            say("반복 중단")
            return
        tgt = a if tgt is b else b
        time.sleep(2)
    say("반복 끝")


if __name__ == "__main__":
    main()
