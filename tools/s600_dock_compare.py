"""C1-1 접근 방향 비교 — 충전기를 '등지고' vs '바라보고' 세운 뒤 충전 도킹 (2026-11-30)

한 사이클:
  C1(도킹) → 출구점 E → W1 (나감)
  W1 → E → C1-1 (방식에 따라 도착 방향만 다름)
  C1-1 → charge 이동 (C1)
  W1 을 떠날 때부터 충전이 시작될 때까지 /tracked_pose 를 기록해
  총 회전량 · 제자리 회전 횟수 · 최대 회전속도 · 소요 시간 · 성공 여부를 낸다.

  python tools/s600_dock_compare.py --cycles 3
  중지: tools/straight_test_logs/STOP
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
import websocket

sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

IP = "192.168.30.160"
R = f"http://{IP}:8090"
LOG_DIR = Path(__file__).resolve().parent / "straight_test_logs"
STOP_FILE = LOG_DIR / "STOP"

# .160 맵(19) C1 충전기 — 로봇 오버레이 값, 라이다 감지(1.213, 7.612)와 0.5 cm 일치
CHARGER = (1.211, 7.616)
YAW = math.radians(128.0)                       # 충전기 → 도킹점 방향 = 도킹 시 로봇 방향
U = (math.cos(YAW), math.sin(YAW))
DOCK = (0.789, 8.162, 2.234)                    # charge 이동 목표(C1, 다른 세션과 같음)
APPROACH_D = 0.91                               # C1-1 거리(충전기 축) — 다른 세션 11회 성공 위치
C11 = (CHARGER[0] + APPROACH_D * U[0], CHARGER[1] + APPROACH_D * U[1])
EXIT = (CHARGER[0] + 1.9 * U[0], CHARGER[1] + 1.9 * U[1])   # 충전기 축 위 출구점
W1 = (-1.91, 11.96)
W1_ORI = math.atan2(C11[1] - W1[1], C11[0] - W1[0])         # W1 에서 C1-1 쪽을 보고 선다

# 방식 이름 → (C1-1 거리 m, 도착 방향 rad)
METHODS = {
    "등짐(기존)": (APPROACH_D, YAW),                    # 충전기를 등지고 (후진 도킹 방향)
    "바라봄(제안)": (APPROACH_D, YAW - math.pi),        # 충전기를 바라보고
}
# --mode dist — 바라봄 방식에서 C1-1 거리만 비교 (펌웨어 도킹 시작점이 약 1.05 m, 2026-11-30 실측)
DIST_METHODS = {
    "바라봄 1.05m": (1.05, YAW - math.pi),
    "바라봄 1.10m": (1.10, YAW - math.pi),
}
# --mode d105 — 바라봄 1.05 m 만 반복 (2026-11-30 사용자 결정: 1.10 은 제외)
D105_METHODS = {"바라봄 1.05m": (1.05, YAW - math.pi)}
# --mode b105 — C1-1 1.05 m 에서 충전기를 등지게 회전한 뒤 charge (펌웨어 도킹 시작점에서 미리 정렬)
B105_METHODS = {"등짐 1.05m": (1.05, YAW)}
ACTIVE = METHODS


def say(m: str) -> None:
    print(time.strftime("%H:%M:%S ") + m, flush=True)


def norm(a: float) -> float:
    return math.atan2(math.sin(a), math.cos(a))


class Rec:
    def __init__(self):
        self.rows = []          # (t, x, y, ori)
        self.det = []           # (t, x, y, ori) — /detected_features/chargers 중 C1 에 가장 가까운 것
        self.batt = {}
        self.stop = threading.Event()
        self.on = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self.stop.is_set():
            try:
                ws = websocket.create_connection(f"ws://{IP}:8090/ws/v2/topics", timeout=1)
                for t in ("/tracked_pose", "/battery_state", "/detected_features/chargers"):
                    ws.send(json.dumps({"enable_topic": t}))
                while not self.stop.is_set():
                    try:
                        m = json.loads(ws.recv())
                    except websocket.WebSocketTimeoutException:
                        continue
                    if m.get("topic") == "/tracked_pose" and self.on:
                        self.rows.append((time.time(), m["pos"][0], m["pos"][1], m["ori"]))
                    elif m.get("topic") == "/battery_state":
                        self.batt = m
                    elif m.get("topic") == "/detected_features/chargers" and self.on:
                        ps = m.get("poses") or []
                        if ps:
                            q = min(ps, key=lambda p: math.hypot(p["pos"][0] - CHARGER[0], p["pos"][1] - CHARGER[1]))
                            self.det.append((time.time(), q["pos"][0], q["pos"][1], q.get("ori", 0.0)))
            except Exception:
                time.sleep(1)


def post(body: dict) -> int:
    body = {"creator": "s600_dock_compare", **body}
    r = requests.post(f"{R}/chassis/moves", json=body, timeout=10)
    r.raise_for_status()
    return r.json()["id"]


def wait(mid: int, limit: float = 180.0) -> dict:
    """이동이 끝날 때까지 기다린다.

    ★ RCS 서버의 안전존(허용치 갈아타기, 98059e4)이 같은 목표로 새 명령을 보내면
      원래 id 는 cancelled 로 끝난다. 그때 진행 중인 이동이 같은 목표면 그걸 이어서 기다린다.
    """
    t0 = time.time()
    first = requests.get(f"{R}/chassis/moves/{mid}", timeout=5).json()
    tgt = (first.get("target_x"), first.get("target_y"), first.get("type"))
    while time.time() - t0 < limit:
        if STOP_FILE.exists():
            requests.patch(f"{R}/chassis/moves/current", json={"state": "cancelled"}, timeout=5)
            raise SystemExit("STOP 파일 — 중단")
        d = requests.get(f"{R}/chassis/moves/{mid}", timeout=5).json()
        if d.get("state") == "cancelled":
            time.sleep(0.6)
            cur = requests.get(f"{R}/chassis/moves/current", timeout=5)
            if cur.status_code == 200:
                c = cur.json()
                if (c.get("id") != mid and c.get("state") == "moving"
                        and (c.get("target_x"), c.get("target_y"), c.get("type")) == tgt):
                    say(f"      (서버가 move#{mid} → #{c['id']} 로 갈아탐 — 이어서 대기)")
                    mid = c["id"]
                    continue
            # 진행 중이 없으면 같은 목표의 가장 최근 이동 결과를 본다(갈아탄 뒤 이미 끝났을 수 있음)
            try:
                ms = sorted(requests.get(f"{R}/chassis/moves", timeout=10).json(), key=lambda x: x["id"])
                later = []
                for x in ms:                     # 목록에는 목표 좌표가 없어 하나씩 조회
                    if x["id"] > mid:
                        dx = requests.get(f"{R}/chassis/moves/{x['id']}", timeout=5).json()
                        if (dx.get("target_x"), dx.get("target_y"), dx.get("type")) == tgt:
                            later.append(dx)
                if later:
                    mid = later[-1]["id"]
                    say(f"      (갈아탄 이동 #{mid} 결과 확인)")
                    continue
            except Exception:
                pass
            return d
        if d.get("state") in ("succeeded", "failed"):
            return d
        time.sleep(0.5)
    requests.patch(f"{R}/chassis/moves/current", json={"state": "cancelled"}, timeout=5)
    return {"state": "timeout"}


def pose():
    ws = websocket.create_connection(f"ws://{IP}:8090/ws/v2/topics", timeout=3)
    ws.send(json.dumps({"enable_topic": "/tracked_pose"}))
    while True:
        m = json.loads(ws.recv())
        if m.get("topic") == "/tracked_pose":
            ws.close()
            return m["pos"][0], m["pos"][1], m["ori"]


def route(pts) -> str:
    return ", ".join(f"{v:.4f}" for p in pts for v in p)


def analyze(rows, t_c11, t_charge, t_end):
    """W1 출발~충전 시작 구간 분석. 회전은 0.3 s 창의 방향 변화로 센다."""
    def seg(a, b):
        return [r for r in rows if a <= r[0] <= b]
    out = {}
    for name, a, b in (("전체(W1→충전)", rows[0][0] if rows else 0, t_end),
                       ("C1-1 도착 전", rows[0][0] if rows else 0, t_charge),
                       ("charge 중", t_charge, t_end)):
        s = seg(a, b)
        if len(s) < 3:
            out[name] = None
            continue
        tot = sum(abs(norm(q[3] - p[3])) for p, q in zip(s, s[1:]))
        rate = 0.0
        for i in range(len(s)):
            j = next((k for k in range(i, len(s)) if s[k][0] - s[i][0] >= 0.3), None)
            if j:
                rate = max(rate, abs(norm(s[j][3] - s[i][3])) / (s[j][0] - s[i][0]))
        # 제자리 회전: 1초 동안 이동 < 5 cm 이면서 방향 변화 > 30°
        spins, i, spin_deg = 0, 0, 0.0
        while i < len(s):
            j = next((k for k in range(i, len(s)) if s[k][0] - s[i][0] >= 1.0), None)
            if j is None:
                break
            mv = math.hypot(s[j][1] - s[i][1], s[j][2] - s[i][2])
            dth = sum(abs(norm(q[3] - p[3])) for p, q in zip(s[i:j], s[i + 1:j + 1]))
            if mv < 0.05 and dth > math.radians(30):
                # 이어지는 회전을 한 번으로 묶는다
                k = j
                while True:
                    k2 = next((m for m in range(k, len(s)) if s[m][0] - s[k][0] >= 0.5), None)
                    if k2 is None:
                        break
                    if abs(norm(s[k2][3] - s[k][3])) < math.radians(3):
                        break
                    k = k2
                spins += 1
                spin_deg += sum(abs(norm(q[3] - p[3])) for p, q in zip(s[i:k], s[i + 1:k + 1]))
                i = k
            else:
                i += 1
        out[name] = dict(sec=s[-1][0] - s[0][0], turn=math.degrees(tot),
                         rate=math.degrees(rate), spins=spins, spin_deg=math.degrees(spin_deg))
    return out


def cycle(rec: Rec, n: int, method: str):
    dist_m, ori = ACTIVE[method]
    C11 = (CHARGER[0] + dist_m * U[0], CHARGER[1] + dist_m * U[1])
    # 1) 나가기: C1 → E → W1
    x, y, o = pose()
    if math.hypot(x - W1[0], y - W1[1]) < 0.5:
        say(f"[{n}] {method} — 이미 W1 근처, 나가기 생략")
        if abs(math.degrees(norm(W1_ORI - o))) > 5:     # 출발 방향만 맞춘다(두 방식 같은 조건)
            wait(post({"type": "standard", "target_x": x, "target_y": y, "target_ori": W1_ORI}), 60)
    else:
        say(f"[{n}] {method} — 나가는 중 (C1 → W1)")
        d = wait(post({"type": "along_given_route", "target_x": W1[0], "target_y": W1[1], "target_ori": W1_ORI,
                       "route_coordinates": route([(x, y), EXIT, W1]), "detour_tolerance": 0}))
        if d.get("state") != "succeeded":
            say(f"[{n}] 나가기 실패 {d.get('state')} {d.get('fail_reason_str')}"); return None
    time.sleep(2)
    # 2) 돌아오기: W1 → E → C1-1 (방식별 방향)
    rec.rows = []; rec.det = []; rec.on = True
    x, y, _ = pose()
    d = wait(post({"type": "along_given_route", "target_x": C11[0], "target_y": C11[1], "target_ori": ori,
                   "route_coordinates": route([(x, y), EXIT, C11]), "detour_tolerance": 0}))
    t_charge = time.time()
    if d.get("state") != "succeeded":
        rec.on = False
        say(f"[{n}] C1-1 접근 실패 {d.get('state')} {d.get('fail_reason_str')}"); return None
    # 3) 충전 도킹
    mid = post({"type": "charge", "target_x": DOCK[0], "target_y": DOCK[1], "target_ori": DOCK[2], "charge_retry_count": 3})
    d = wait(mid, 240)
    t_move_end = time.time()
    # 충전 전류 확인(최대 15초)
    charging = False
    while time.time() - t_move_end < 15:
        b = rec.batt
        if b.get("power_supply_status") in ("charging", "full") and (b.get("current") or 0) < 0:
            charging = True; break
        time.sleep(0.5)
    rec.on = False
    rows = list(rec.rows)
    LOG_DIR.mkdir(exist_ok=True)
    name = time.strftime("%Y%m%d_%H%M%S") + f"_dock{n:02d}_{'back' if '등짐' in method else 'face'}_{dist_m:.2f}m"
    with open(LOG_DIR / f"{name}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f); w.writerow(["t", "x", "y", "ori_rad"]); w.writerows(rows)
    det = list(rec.det)
    with open(LOG_DIR / f"{name}_det.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f); w.writerow(["t", "x", "y", "ori_rad"]); w.writerows(det)
    res = analyze(rows, None, t_charge, t_move_end)
    # 후진 구간(충전기 1.0 m → 0.6 m): 로봇 방향 틀어짐 · 같은 시간 충전기 인식 흔들림
    D = [(r[0], math.hypot(r[1] - CHARGER[0], r[2] - CHARGER[1]), math.degrees(norm(r[3] - YAW))) for r in rows]
    idx = [i for i in range(1, len(D)) if D[i - 1][1] >= 1.0 > D[i][1]]
    if idx:
        seg = [d for d in D[idx[-1]:] if d[1] >= 0.58]
        if len(seg) >= 3:
            ta, tb = seg[0][0], seg[-1][0]
            h = [d[2] for d in seg]
            dd = [q for q in det if ta <= q[0] <= tb]
            dmsg = "충전기 인식 없음"
            if len(dd) >= 2:
                dx = max(q[1] for q in dd) - min(q[1] for q in dd); dy = max(q[2] for q in dd) - min(q[2] for q in dd)
                do = [math.degrees(norm(q[3] - dd[0][3])) for q in dd]
                dmsg = f"충전기 인식 {len(dd)}회 · 위치 흔들림 {math.hypot(dx, dy) * 100:.1f} cm · 방향 흔들림 {max(do) - min(do):.1f}°"
            say(f"[{n}]    후진(1.0→0.6 m): {tb - ta:.1f}s · 방향 {min(h):+.1f}~{max(h):+.1f}° (폭 {max(h) - min(h):.1f}°) "
                f"· 1.0 m 통과 {len(idx)}번 · {dmsg}")
    fx, fy, fo = pose()
    say(f"[{n}] {method} — charge {d.get('state')} {d.get('fail_reason_str') or ''} · 충전 {'시작' if charging else '확인 안 됨'} "
        f"· 최종 ({fx:.3f},{fy:.3f}) {math.degrees(fo):.1f}°")
    for k, v in res.items():
        if v:
            say(f"[{n}]    {k}: {v['sec']:.1f}s · 총 회전 {v['turn']:.0f}° · 제자리 회전 {v['spins']}번({v['spin_deg']:.0f}°) "
                f"· 최대 회전속도 {v['rate']:.0f}°/s")
    return dict(method=method, ok=(d.get("state") == "succeeded" and charging), res=res, csv=name)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cycles", type=int, default=3)
    ap.add_argument("--mode", choices=["dir", "dist", "d105", "b105"], default="dir",
                    help="dir = 등짐 vs 바라봄(0.91 m), dist = 바라봄 1.05 m vs 1.10 m")
    a = ap.parse_args()
    global ACTIVE
    ACTIVE = {"dist": DIST_METHODS, "d105": D105_METHODS, "b105": B105_METHODS}.get(a.mode, METHODS)
    if STOP_FILE.exists():
        STOP_FILE.unlink()
    cur = requests.get(f"{R}/chassis/moves/current", timeout=5)
    if cur.status_code == 200 and cur.json().get("state") == "moving":
        sys.exit("이미 이동 중 — 시작 안 함")
    say(f"C1-1 비교 시작 — {', '.join(f'{k}: {v[0]} m' for k, v in ACTIVE.items())} · 출구 ({EXIT[0]:.2f},{EXIT[1]:.2f}) · W1")
    rec = Rec()
    results = []
    n = 0
    for c in range(a.cycles):
        for m in ACTIVE:
            n += 1
            r = cycle(rec, n, m)
            if r is None:
                say("사이클 실패 — 중단"); rec.stop.set(); return
            results.append(r)
    rec.stop.set()
    say("=== 요약 ===")
    for m in ACTIVE:
        rs = [r for r in results if r["method"] == m]
        ok = sum(r["ok"] for r in rs)
        def avg(key, part):
            v = [r["res"][part][key] for r in rs if r["res"].get(part)]
            return sum(v) / len(v) if v else float("nan")
        say(f"{m}: 성공 {ok}/{len(rs)} · 전체 {avg('sec','전체(W1→충전)'):.1f}s · 총 회전 {avg('turn','전체(W1→충전)'):.0f}° "
            f"· 제자리 회전 {avg('spins','전체(W1→충전)'):.1f}번 · charge 중 회전 {avg('turn','charge 중'):.0f}° "
            f"· charge 중 제자리 {avg('spins','charge 중'):.1f}번 · charge 시간 {avg('sec','charge 중'):.1f}s")


if __name__ == "__main__":
    main()
