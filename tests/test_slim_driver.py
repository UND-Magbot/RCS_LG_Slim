"""slim 드라이버 ↔ 가짜 slim 로봇 시험 (docs/13_slim_관제통신.md v0.2)

DB·실제 로봇 없이 돈다. 가짜 로봇을 200배속으로 띄워 규격의 약속을 하나씩 확인한다.
특히 LTE 대비 두 가지 — **응답을 잃어도 두 번 실행하지 않는다**, **지난 완료를 이번 완료로 착각하지 않는다**.

실행: BackEnd\\venv\\Scripts\\python.exe tests\\test_slim_driver.py
"""
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "BackEnd"))
sys.path.insert(0, HERE)

import requests  # noqa: E402

import fake_slim_robot as fake  # noqa: E402
from app.robot_api import slim_driver as sd  # noqa: E402

SPEEDUP = 200.0
MAP = "map_1204_1433"
POIS = [
    {"name": "충전소1", "kind": "charger", "x": 0.0, "y": 0.0, "yaw": 0.0, "standoff": 0.8},
    {"name": "R1", "kind": "cart", "x": 6.0, "y": 0.0, "yaw": 3.14, "cart": "대차1"},
    {"name": "J1", "kind": "point", "x": 6.0, "y": 8.0, "yaw": 1.57},
    {"name": "W1", "kind": "waypoint", "x": 3.0, "y": 0.0},
    {"name": "W2", "kind": "waypoint", "x": 6.0, "y": 4.0},
]

# 시험 중에는 재시도 간격·폴링을 줄인다 (규격 값 자체는 slim_driver 상수)
sd.SEND_RETRY_GAP = 0.05
sd.POLL_RUNNING = 0.02


def boot():
    srv, robot = fake.start(0, SPEEDUP, map_name=MAP)
    ip = f"127.0.0.1:{srv.server_address[1]}"
    sd.put_pois(ip, MAP, "v1", POIS)
    return srv, robot, ip


def fake_post(ip, path, body):
    requests.post(f"http://{ip}{path}", json=body, timeout=2)


def executed(robot, cid):
    with robot.lock:
        return sum(1 for e in robot.log if e["id"] == cid)


def expect_err(code, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except sd.SlimError as e:
        assert e.code == code, f"code {e.code!r} ≠ {code!r} ({e})"
        return e
    raise AssertionError(f"{code} 예외가 나야 함")


# ── 시험 ─────────────────────────────────────────────────

def t_state_and_online():
    srv, robot, ip = boot()
    st = sd.get_state(ip)
    assert st and st["map"] == MAP and st["poi_version"] == "v1"
    assert st["lift"] == "bottom" and st["mode"] == "charging"
    assert sd.is_online(ip)
    srv.shutdown()


def t_pois_rejects():
    srv, robot, ip = boot()
    expect_err("map_mismatch", sd.put_pois, ip, "map_old", "v2", POIS)
    bad = POIS + [{"name": "R9", "kind": "cart", "x": 0, "y": 0, "yaw": 0, "cart": "없는렉"}]
    expect_err("unknown_cart", sd.put_pois, ip, MAP, "v2", bad)
    assert sd.get_state(ip)["poi_version"] == "v1", "거절된 목록이 반영되면 안 됨"
    srv.shutdown()


def t_delivery_flow():
    """규격 §6 배송 한 건: rack_enter → lift up → goto → lift down → rack_exit → charge"""
    srv, robot, ip = boot()
    phases = []
    on = lambda st: phases.append(st["phase"])  # noqa: E731
    sd.rack_enter(ip, "R1", via=["W1"], timeout=10, on_progress=on)
    sd.lift(ip, "up", timeout=10, on_progress=on)
    st = sd.get_state(ip)
    assert st["lift"] == "top" and st["carrying"] and st["cart"] == "대차1"
    sd.goto(ip, "J1", via=["W2"], timeout=10, on_progress=on)
    st = sd.get_state(ip)
    assert abs(st["pose"]["x"] - 6.0) < 1e-6 and abs(st["pose"]["y"] - 8.0) < 1e-6
    sd.lift(ip, "down", timeout=10, on_progress=on)
    sd.rack_exit(ip, timeout=10, on_progress=on)
    sd.charge(ip, "충전소1", via=["W2", "W1"], timeout=10, on_progress=on)
    st = sd.get_state(ip)
    assert st["mode"] == "charging" and not st["carrying"] and st["cart"] is None
    for p in ("to_rack", "rack_enter", "lift_up", "moving", "lift_down", "rack_exit",
              "to_charger", "docking"):
        assert p in phases, f"단계 {p} 가 progress 로 안 옴: {phases}"
    srv.shutdown()


def t_busy():
    srv, robot, ip = boot()
    sd.send_cmd(ip, "goto", {"to": "J1"})
    expect_err("busy", sd.send_cmd, ip, "lift", {"action": "up"})
    srv.shutdown()


def t_duplicate_id_not_rerun():
    srv, robot, ip = boot()
    cid = sd.send_cmd(ip, "goto", {"to": "J1"})
    assert sd.send_cmd(ip, "goto", {"to": "J1"}, cmd_id=cid) == cid
    sd.wait_cmd(ip, cid, timeout=10)
    assert sd.send_cmd(ip, "goto", {"to": "J1"}, cmd_id=cid) == cid   # 끝난 뒤 재전송도
    assert executed(robot, cid) == 1, "같은 id 가 두 번 실행됨"
    srv.shutdown()


def t_lost_response_retried_once():
    """LTE: 명령은 들어갔는데 응답만 잃음 → 드라이버가 같은 id 로 재전송, 실행은 1회"""
    srv, robot, ip = boot()
    fake_post(ip, "/fake/drop", {"count": 1})
    cid = sd.send_cmd(ip, "lift", {"action": "down"})
    sd.wait_cmd(ip, cid, timeout=10)
    assert executed(robot, cid) == 1, f"실행 {executed(robot, cid)}회"
    srv.shutdown()


def t_no_stale_done():
    """지난 명령의 done 을 이번 완료로 착각하지 않는다 — 완료는 id 로 묻는다"""
    srv, robot, ip = boot()
    sd.goto(ip, "W1", timeout=10)                      # 끝난 명령 하나를 남겨 둔다
    assert sd.get_state(ip)["cmd"]["state"] == "done"
    robot.speedup = 5.0                                  # 이번 명령은 느리게
    cid = sd.send_cmd(ip, "goto", {"to": "J1"})
    st = sd.get_cmd(ip, cid)
    assert st["state"] == "running", "보낸 직후 이번 명령은 아직 진행 중이어야 함"
    sd.cancel(ip, cid)
    srv.shutdown()


def t_short_outage_survived():
    """LTE 짧은 단절(연속 실패 < 3회)은 끊김으로 보지 않고 계속 기다린다"""
    srv, robot, ip = boot()
    robot.speedup = 20.0
    cid = sd.send_cmd(ip, "lift", {"action": "down"})    # 10초/20배 = 0.5초
    fake_post(ip, "/fake/offline", {"secs": 0.15})
    old = sd.POLL_RUNNING
    sd.POLL_RUNNING = 0.1
    try:
        sd.wait_cmd(ip, cid, timeout=10, poll=0.1, lost_grace=1.0)
    finally:
        sd.POLL_RUNNING = old
    assert sd.is_online(ip)
    srv.shutdown()


def t_long_outage_offline():
    srv, robot, ip = boot()
    robot.speedup = 1.0
    cid = sd.send_cmd(ip, "lift", {"action": "down"})
    fake_post(ip, "/fake/offline", {"secs": 5})
    expect_err("unreachable", sd.wait_cmd, ip, cid, 10, poll=0.05, lost_grace=0.5)
    assert sd.get_state(ip) is None and not sd.is_online(ip)
    srv.shutdown()


def t_injected_failure():
    srv, robot, ip = boot()
    fake_post(ip, "/fake/inject", {"type": "rack_enter", "code": "rack_not_found", "at": 0.9})
    e = expect_err("rack_not_found", sd.rack_enter, ip, "R1", timeout=10)
    assert e.cmd_id
    assert sd.get_state(ip)["cmd"]["state"] == "failed"
    sd.goto(ip, "W1", timeout=10)                       # 실패 뒤 다음 명령은 받는다
    srv.shutdown()


def t_should_stop_cancels():
    srv, robot, ip = boot()
    robot.speedup = 1.0
    t0 = time.time()
    expect_err("canceled", sd.goto, ip, "J1", timeout=30,
               should_stop=lambda: time.time() - t0 > 0.2)
    st = sd.get_state(ip)
    assert st["cmd"]["state"] == "failed" and st["cmd"]["code"] == "canceled"
    assert st["mode"] != "moving"
    srv.shutdown()


def t_timeout_cancels():
    srv, robot, ip = boot()
    robot.speedup = 1.0
    e = expect_err("timeout", sd.goto, ip, "J1", timeout=0.3)
    assert sd.get_cmd(ip, e.cmd_id)["code"] == "canceled", "타임아웃이면 로봇도 멈춰야 함"
    srv.shutdown()


def t_obstacle_reported_then_continues():
    """결정 3: 안전거리는 로봇 판정 — 관제는 zone·blocked_s 를 받기만 한다"""
    srv, robot, ip = boot()
    robot.speedup = 20.0
    cid = sd.send_cmd(ip, "goto", {"to": "J1"})
    fake_post(ip, "/fake/obstacle", {"secs": 0.4})
    time.sleep(0.25)
    st = sd.get_state(ip)
    assert st["zone"] == "red" and st["blocked"] and st["blocked_s"] >= 0.1, st
    sd.wait_cmd(ip, cid, timeout=10)
    assert sd.get_state(ip)["zone"] == "clear"
    srv.shutdown()


def t_estop_rules():
    """규격 §3: ESTOP — 이동은 풀리면 이어 가고, 리프트는 실패로 끝난다"""
    srv, robot, ip = boot()
    robot.speedup = 20.0
    cid = sd.send_cmd(ip, "goto", {"to": "J1"})
    fake_post(ip, "/fake/hw_estop", {"pressed": True})
    time.sleep(0.1)
    assert sd.get_state(ip)["estop"]
    expect_err("busy", sd.send_cmd, ip, "lift", {"action": "down"})   # 이동이 아직 진행 중
    fake_post(ip, "/fake/hw_estop", {"pressed": False})
    sd.wait_cmd(ip, cid, timeout=10)                     # 이동은 이어서 끝난다
    fake_post(ip, "/fake/hw_estop", {"pressed": True})
    expect_err("estop", sd.send_cmd, ip, "goto", {"to": "W1"})       # 대기 중 ESTOP → 새 명령 거절
    fake_post(ip, "/fake/hw_estop", {"pressed": False})
    sd.rack_enter(ip, "R1", timeout=10)
    cid = sd.send_cmd(ip, "lift", {"action": "up"})
    time.sleep(0.05)
    fake_post(ip, "/fake/hw_estop", {"pressed": True})
    expect_err("estop", sd.wait_cmd, ip, cid, 10)
    srv.shutdown()


def t_bad_state_guard():
    """로봇이 순서를 지킨다 — 리프트 올린 채 렉 이탈·충전 금지"""
    srv, robot, ip = boot()
    expect_err("unknown_poi", sd.goto, ip, "J9", timeout=10)
    expect_err("bad_poi_kind", sd.rack_enter, ip, "J1", timeout=10)
    expect_err("bad_state", sd.lift, ip, "up", timeout=10)            # 렉 진입 없이 들기
    sd.rack_enter(ip, "R1", timeout=10)
    sd.lift(ip, "up", timeout=10)
    expect_err("bad_state", sd.rack_exit, ip, timeout=10)
    expect_err("bad_state", sd.charge, ip, "충전소1", timeout=10)
    srv.shutdown()


def t_mapping_and_bundle():
    """지도 원본 = 관제(§4-3·§4-4) — 맵핑 저장 → 묶음 받기 → 다른 로봇에 보내기 → use_map"""
    srv, robot, ip = boot()
    sd.mapping(ip, "start", timeout=10)
    st = sd.get_state(ip)
    assert st["map"] is None, st["map"]                                # 맵핑 중엔 지도 없음 → 관제 명령 막힘
    expect_err("bad_state", sd.goto, ip, "J1", timeout=10)            # 맵핑 중 작업 명령 거절
    expect_err("map_exists", sd.mapping, ip, "save", MAP, timeout=10)   # 이름 재사용 금지
    sd.mapping(ip, "save", "map_new", timeout=10)
    sd.mapping(ip, "stop", timeout=10)
    assert sd.get_state(ip)["map"] == "map_new"
    files, sha = sd.get_map_bundle(ip, "map_new")
    assert set(files) >= {"map_new" + e for e in sd.BUNDLE_REQUIRED}
    assert sha == {m["name"]: m["sha256"] for m in sd.list_maps(ip)["maps"]}["map_new"]
    assert sd.bundle_sha256(sd.bundle_files(sd.bundle_zip(files), "map_new")) == sha   # zip 을 다시 만들어도 지문 같음

    srv2, robot2, ip2 = boot()                                         # 다른 로봇
    expect_err("unknown_map", sd.use_map, ip2, "map_new", timeout=10)
    sd.put_map_bundle(ip2, "map_new", files)
    sd.put_map_bundle(ip2, "map_new", files)                           # 같은 것 다시 → 그대로 200
    other = dict(files)
    other["map_new.data"] = b"different"
    expect_err("map_exists", sd.put_map_bundle, ip2, "map_new", other)
    broken = {k: v for k, v in files.items() if not k.endswith(".posegraph")}
    expect_err("bad_map", sd.put_map_bundle, ip2, "map_x", {k.replace("map_new", "map_x"): v for k, v in broken.items()})
    sd.use_map(ip2, "map_new", timeout=10)
    st2 = sd.get_state(ip2)
    assert st2["map"] == "map_new" and st2["poi_version"] is None     # 지도 바뀌면 POI 는 다시 보내야 함
    srv.shutdown()
    srv2.shutdown()


def t_use_map_guard():
    """렉을 든 채 지도를 바꾸지 않는다"""
    srv, robot, ip = boot()
    sd.rack_enter(ip, "R1", timeout=10)
    expect_err("bad_state", sd.use_map, ip, MAP, timeout=10)
    srv.shutdown()


def t_cart_specs():
    srv, robot, ip = boot()
    try:
        carts = sd.cart_specs(ip)
        names = [c["name"] for c in carts]
        assert "lg_custom" in names and all(c["width"] and c["depth"] for c in carts), carts
    finally:
        srv.shutdown()


def t_drive_config():
    """주행 설정 — 상태 config 읽기, config 명령으로 바꾸기, 범위 위반은 SlimError (2026-12-07)."""
    srv, robot, ip = boot()
    try:
        cfg = sd.drive_config(ip)
        assert cfg and cfg["zone"]["red_m"] == 1.0 and cfg["speed"] > 0, cfg
        sd.set_drive_config(ip, speed=0.5, zone={"yellow_m": 2.5, "nope": 1})
        cfg = sd.drive_config(ip)
        assert cfg["speed"] == 0.5 and cfg["zone"]["yellow_m"] == 2.5 and "nope" not in cfg["zone"], cfg
        try:
            sd.set_drive_config(ip, zone={"red_m": 3.0})
            raise AssertionError("거절돼야 함")
        except sd.SlimError as e:
            assert e.code == "bad_request", e.code
    finally:
        srv.shutdown()


TESTS = [v for k, v in list(globals().items()) if k.startswith("t_")]

if __name__ == "__main__":
    ok = 0
    for t in TESTS:
        t0 = time.time()
        try:
            t()
            ok += 1
            print(f"  통과  {t.__name__}  ({time.time() - t0:.2f}s)")
        except Exception:
            print(f"  실패  {t.__name__}")
            traceback.print_exc()
    print(f"\n{ok}/{len(TESTS)} 통과")
    sys.exit(0 if ok == len(TESTS) else 1)
