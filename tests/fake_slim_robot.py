"""가짜 slim 로봇 — docs/13_slim_관제통신.md (v0.2) 규격대로 응답하는 HTTP 서버

실제 로봇 없이 관제 배차 흐름을 끝까지 시험하려고 만든다. 표준 라이브러리만 쓴다.

실행(단독):
    python tests/fake_slim_robot.py --port 18090 --speedup 10
    → 관제 DB 의 로봇 IP 를 "127.0.0.1:18090" 으로 두면 slim_driver 가 여기로 붙는다

시험용 조작(규격 밖, /fake/ 아래):
    POST /fake/inject   {"type":"rack_enter","code":"rack_not_found","at":0.5,"count":1}
                        다음 그 type 명령을 진행률 at 지점에서 실패시킨다
    POST /fake/drop     {"count":1}   다음 POST /rcs/cmd 를 실행은 하되 응답을 끊는다(LTE 응답 유실)
    POST /fake/offline  {"secs":5}    그동안 모든 요청을 응답 없이 끊는다(LTE 단절)
    POST /fake/obstacle {"secs":3}    그동안 장애물 정지(zone=red, blocked_s 증가, 진행 멈춤)
    POST /fake/hw_estop {"pressed":true}  하드웨어 ESTOP 누름/풂
    GET  /fake/log      받은 명령 기록(실행 횟수 확인용)
    GET  /fake/sound    받은 음원·음성 설정·미리듣기 기록 (규격 §4-5 시험용)
    GET  /fake/maps     가진 지도 묶음 이름·지문 (규격 §4-3 시험용)

로봇 동작 흉내의 기준값은 12/04 실측(docs/관제연동_로봇API.md §1-3):
    렉 진입 65~68초, 리프트 10초, 주행 0.5 m/s. --speedup 으로 줄인다.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

KNOWN_CARTS = {"대차1", "lg_custom", "und_1"}
NAV_SPEED = 0.5         # m/s
RACK_ENTER_S = 66.0     # 대기 자리 도착 뒤 렉 진입까지
LIFT_S = 10.0
RACK_EXIT_S = 8.0
DOCK_S = 20.0
CMD_KEEP = 50           # 끝난 명령 보관 수 (규격 §1)
# /rcs/state 의 cmd 가 가리키는 '작업 명령' (규격 §2). 제어 명령(cancel·stop·estop·set_pose·config)은 제외
WORK_TYPES = {"goto", "rack_enter", "lift", "rack_exit", "charge", "poi_capture", "mapping", "use_map"}
# 맵핑 중에는 받지 않는 명령 (규격 §4-4)
NOT_WHILE_MAPPING = {"goto", "rack_enter", "charge", "use_map", "poi_capture"}
MAP_NAME = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
BUNDLE_REQUIRED = (".pgm", ".yaml", ".posegraph", ".data")
BUNDLE_OPTIONAL = (".slam.yaml", ".info.json", ".edits.json")
MAPPING_S = 1.0         # mapping 명령 한 번(save 는 파일 쓰기)
USE_MAP_S = 3.0         # 위치추정 다시 시작
TICK = 0.05
SOUND_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
SOUND_MAX_BYTES = 2 * 1024 * 1024
MOVING_V, MOVING_W = 0.02, 0.05      # 규격 §4-5 — 실제 바퀴 속도로 움직임 판정


class FakeRobot:
    def __init__(self, name: str = "fake-slim-1", map_name: str = "map_1204_1433",
                 speedup: float = 1.0):
        self.lock = threading.RLock()
        self.name = name
        self.map = map_name
        self.speedup = max(speedup, 0.01)
        self.pose = {"x": 0.0, "y": 0.0, "yaw": 0.0}
        self.v = 0.0
        self.lift = "bottom"
        self.carrying = False
        self.cart: Optional[str] = None
        self.charging = True
        self.soc = 96
        self.soft_estop = False
        self.hw_estop = False
        self.speed = NAV_SPEED
        self.pois: dict[str, dict] = {}
        self.poi_version: Optional[str] = None
        self.cmds: "OrderedDict[str, dict]" = OrderedDict()
        self.active: Optional[str] = None
        self.last_work: Optional[str] = None
        self.inject: dict[str, dict] = {}
        self.drop_next = 0
        self.offline_until = 0.0
        self.obstacle_until = 0.0
        self.blocked_since: Optional[float] = None
        self.log: list[dict] = []          # 실제로 '실행'된 명령 (중복 실행 검사용)
        self.map_w, self.map_h, self.map_res = 60, 40, 0.5      # 가짜 지도 (30 m × 20 m)
        self.map_origin = {"x": -5.0, "y": -5.0, "yaw": 0.0}
        self.map_seq = 1
        self.slam_running = False
        self.sounds: dict[str, int] = {}          # 이름 → 바이트 수 (PUT /rcs/sounds)
        self.voice: Optional[dict] = None         # config.voice
        self.zone_cfg: dict = {"enabled": True, "yellow_m": 3.0, "red_m": 1.0, "slow_v": 0.25,
                              "side_m": 0.05, "hyst_m": 0.3, "clear_s": 1.0}   # config.zone (실로봇 rcs_zone.DEFAULTS)
        self.last_moving_t = 0.0                  # 마지막으로 움직인 시각 (안내 재생 흉내)
        self.sound_log: list[dict] = []           # play_sound 기록
        self.mapping_paused = False
        self.maps: dict[str, dict[str, bytes]] = {map_name: _fake_bundle(map_name, 0)}   # 지도 묶음 (규격 §4-3)
        self.map_before_mapping: Optional[str] = None
        self.map_saves = 0
        self._run = True
        threading.Thread(target=self._loop, daemon=True).start()

    def map_info(self) -> dict:
        return {"available": True, "frame": "map", "width": self.map_w, "height": self.map_h,
                "resolution": self.map_res, "origin": dict(self.map_origin), "seq": self.map_seq}

    # ── 상태 ──
    def _mode(self) -> str:
        if self.hw_estop or self.soft_estop:
            return "estop"
        if self.active:
            return self.cmds[self.active]["phase"]
        if self.charging:
            return "charging"
        return "idle"

    def state(self) -> dict:
        with self.lock:
            now = time.time()
            blocked = self.blocked_since is not None
            cmd = None
            last = self.active or self.last_work
            if last and last in self.cmds:
                cmd = self._cmd_view(self.cmds[last])
            alarms = []
            if self.hw_estop:
                alarms.append({"code": "estop", "level": "warn", "message": "비상정지 눌림",
                               "since": now})
            if self.soc < 20:
                alarms.append({"code": "battery_low", "level": "warn",
                               "message": f"배터리 {self.soc}%", "since": now})
            return {
                "ok": True, "t": now, "robot_name": self.name, "api_version": "rcs-1",
                "map": self.map, "poi_version": self.poi_version,
                "mode": self._mode(), "title": "",
                "pose": dict(self.pose), "v": self.v, "w": 0.0, "loc_score": 0.95,
                "battery": {"soc": self.soc, "charging": self.charging, "voltage": 28.5},
                "lift": self.lift, "carrying": self.carrying, "cart": self.cart,
                "estop": self.hw_estop or self.soft_estop, "control_mode": "auto",
                "motors_ok": True,
                "zone": "red" if blocked else "clear", "zone_m": 0.5 if blocked else None, "blocked": blocked,
                "config": {"speed": self.speed, "zone": dict(self.zone_cfg)},
                "blocked_s": round(now - self.blocked_since, 1) if blocked else None,
                "cmd": cmd, "alarms": alarms,
                "sound": {"files": sorted(self.sounds), "playing": self._voice_playing(now),
                          "voice": dict(self.voice) if self.voice else None},
            }

    def _voice_playing(self, now: float) -> bool:
        v = self.voice
        if not v or not v.get("enabled") or not self.last_moving_t:
            return False
        return now - self.last_moving_t < float(v.get("stop_delay_s", 3.0))

    @staticmethod
    def _cmd_view(c: dict) -> dict:
        return {"ok": True, "id": c["id"], "type": c["type"], "state": c["state"],
                "phase": c["phase"], "code": c["code"], "message": c["message"],
                "result": c["result"]}

    # ── 명령 접수 ──
    def submit(self, body: dict) -> tuple[int, dict]:
        cid, ctype, data = body.get("id"), body.get("type"), body.get("data") or {}
        if not cid or not ctype:
            return 400, {"ok": False, "code": "bad_request", "message": "id·type 필요"}
        with self.lock:
            if cid in self.cmds:                       # 같은 id 재전송 → 다시 실행하지 않음
                return 200, self._cmd_view(self.cmds[cid])
            if ctype in ("cancel", "stop"):
                target = data.get("target_id") if ctype == "cancel" else self.active
                if target and target == self.active:
                    self._finish(self.cmds[target], "failed", "canceled", "취소됨")
                return self._instant(cid, ctype, data)
            if ctype in ("config", "play_sound"):       # 제어 명령 — 진행 중이어도 받는다(busy 없음)
                err = self._control(ctype, data)
                if err:
                    return 409, {"ok": False, "id": cid, "code": err[0], "message": err[1]}
                return self._instant(cid, ctype, data)
            if ctype == "estop":
                self.soft_estop = bool(data.get("enable"))
                if self.soft_estop:
                    self._estop_hit()
                return self._instant(cid, ctype, data)
            if self.active:
                return 409, {"ok": False, "id": cid, "code": "busy",
                             "message": f"{self.cmds[self.active]['type']} 진행 중"}
            if self.hw_estop or self.soft_estop:
                return 409, {"ok": False, "id": cid, "code": "estop", "message": "비상정지 중"}
            if self.slam_running and ctype in NOT_WHILE_MAPPING:
                return 409, {"ok": False, "id": cid, "code": "bad_state", "message": "맵핑 중"}
            try:
                steps = self._plan(ctype, data)
            except _Reject as r:
                return 409, {"ok": False, "id": cid, "code": r.code, "message": r.msg}
            c = {"id": cid, "type": ctype, "data": data, "state": "running",
                 "phase": steps[0]["phase"] if steps else "idle", "code": None,
                 "message": "", "result": {}, "steps": steps, "si": 0, "elapsed": 0.0,
                 "total": sum(s["secs"] for s in steps) or 1e-9, "done_secs": 0.0}
            self._store(c)
            self.log.append({"id": cid, "type": ctype, "data": data, "t": time.time()})
            self.active = cid
            if ctype in WORK_TYPES:
                self.last_work = cid
                self.charging = False
            if not steps:
                self._finish(c, "done")
            return 200, {"ok": True, "id": cid, "state": c["state"]}

    def _control(self, ctype: str, data: dict) -> Optional[tuple[str, str]]:
        """config·play_sound 적용. 거절이면 (code, message)."""
        if ctype == "config":
            voice = data.get("voice")
            if voice is not None:
                if voice.get("sound") not in self.sounds:
                    return "unknown_sound", f"음원 '{voice.get('sound')}' 없음"
                self.voice = dict(voice)
            zone = data.get("zone")
            if zone is not None:                       # 안전거리 설정(docs/13 §3) — 실로봇 rcs_zone.zone_norm 의 큰 규칙만
                cfg = dict(self.zone_cfg, **zone)
                if float(cfg["red_m"]) >= float(cfg["yellow_m"]):
                    return "bad_request", "red_m 은 yellow_m 보다 작아야 합니다"
                self.zone_cfg = cfg
            if "speed" in data:
                self.speed = float(data["speed"])
            return None
        if data.get("stop"):
            self.sound_log.append({"stop": True, "t": time.time()})
            return None
        if data.get("name") not in self.sounds:
            return "unknown_sound", f"음원 '{data.get('name')}' 없음"
        self.sound_log.append({"name": data.get("name"), "volume": data.get("volume"), "t": time.time()})
        return None

    def put_sound(self, name: str, raw: bytes) -> tuple[int, dict]:
        if not SOUND_NAME.match(name or ""):
            return 400, {"ok": False, "code": "bad_sound", "message": f"이름 '{name}' 은 쓸 수 없음"}
        if not raw or len(raw) > SOUND_MAX_BYTES:
            return 400, {"ok": False, "code": "bad_sound", "message": f"크기 {len(raw)} B"}
        if not (raw[:3] == b"ID3" or (raw[0] == 0xFF and raw[1] & 0xE0 == 0xE0) or raw[:4] == b"RIFF"):
            return 400, {"ok": False, "code": "bad_sound", "message": "mp3·wav 가 아님"}
        with self.lock:
            self.sounds[name] = len(raw)
        return 200, {"ok": True, "name": name, "bytes": len(raw)}

    def _instant(self, cid: str, ctype: str, data: dict) -> tuple[int, dict]:
        c = {"id": cid, "type": ctype, "data": data, "state": "done", "phase": self._mode(),
             "code": None, "message": "", "result": {}}
        self._store(c)
        self.log.append({"id": cid, "type": ctype, "data": data, "t": time.time()})
        return 200, {"ok": True, "id": cid, "state": "done"}

    def _store(self, c: dict) -> None:
        self.cmds[c["id"]] = c
        while len(self.cmds) > CMD_KEEP:
            k = next(iter(self.cmds))
            if k == self.active:
                break
            self.cmds.pop(k)

    def _poi(self, name: str, kinds: tuple[str, ...]) -> dict:
        p = self.pois.get(name)
        if not p:
            raise _Reject("unknown_poi", f"POI '{name}' 없음")
        if p["kind"] not in kinds:
            raise _Reject("bad_poi_kind", f"'{name}' 은 {p['kind']}")
        return p

    def _route(self, via: list, dest: dict, phase: str) -> list[dict]:
        steps, (x, y) = [], (self.pose["x"], self.pose["y"])
        for name in via:
            w = self._poi(name, ("waypoint",))
            steps.append(self._leg(x, y, w, phase))
            x, y = w["x"], w["y"]
        steps.append(self._leg(x, y, dest, phase))
        return steps

    def _leg(self, x, y, p, phase) -> dict:
        d = math.hypot(p["x"] - x, p["y"] - y)
        return {"phase": phase, "secs": max(d / self.speed, 0.5), "from": (x, y),
                "to": (p["x"], p["y"], p.get("yaw", 0.0))}

    def _plan(self, ctype: str, data: dict) -> list[dict]:
        via = data.get("via") or []
        if ctype == "goto":
            dest = self._poi(data.get("to", ""), ("point", "cart", "charger", "waypoint"))
            return self._route(via, dest, "moving")
        if ctype == "rack_enter":
            if self.carrying or self.lift != "bottom":
                raise _Reject("bad_state", "리프트가 내려가 있지 않음")
            dest = self._poi(data.get("poi", ""), ("cart",))
            if dest.get("cart") not in KNOWN_CARTS:
                raise _Reject("unknown_cart", f"렉 규격 '{dest.get('cart')}' 모름")
            steps = self._route(via, dest, "to_rack")
            steps.append({"phase": "rack_enter", "secs": RACK_ENTER_S,
                          "end": lambda: setattr(self, "cart", dest["cart"])})
            return steps
        if ctype == "lift":
            act = data.get("action")
            if act not in ("up", "down"):
                raise _Reject("bad_request", "action 은 up/down")
            if act == "up" and not self.cart:
                raise _Reject("bad_state", "렉 진입 없이 리프트 올림")
            up = act == "up"

            def end(up=up):
                self.lift = "top" if up else "bottom"
                self.carrying = up
            return [{"phase": "lift_up" if up else "lift_down", "secs": LIFT_S,
                     "begin": lambda: setattr(self, "lift", "up" if up else "down"), "end": end}]
        if ctype == "rack_exit":
            if self.lift != "bottom":
                raise _Reject("bad_state", "리프트를 먼저 내려야 함")
            return [{"phase": "rack_exit", "secs": RACK_EXIT_S,
                     "end": lambda: setattr(self, "cart", None)}]
        if ctype == "charge":
            if self.carrying:
                raise _Reject("bad_state", "렉을 싣고 충전소에 가지 않음")
            dest = self._poi(data.get("to", ""), ("charger",))
            steps = self._route(via, dest, "to_charger")
            steps.append({"phase": "docking", "secs": DOCK_S,
                          "end": lambda: setattr(self, "charging", True)})
            return steps
        if ctype == "set_pose":
            self.pose.update({k: float(data[k]) for k in ("x", "y", "yaw") if k in data})
            return []
        if ctype == "poi_capture":
            return [{"phase": "waiting", "secs": 2.0,
                     "result": lambda: {**self.pose, "note": "가짜 로봇 측정"}}]
        if ctype == "mapping":
            return self._plan_mapping(data)
        if ctype == "use_map":
            name = data.get("name") or ""
            if name not in self.maps:
                raise _Reject("unknown_map", f"지도 '{name}' 없음")
            if self.carrying or self.lift != "bottom" or self.cart:
                raise _Reject("bad_state", "렉을 내리고 빠져나온 뒤에 지도를 바꿀 수 있음")

            def switch(name=name):
                # 지도가 바뀌면 그 지도의 POI 는 아직 없다 — 관제가 PUT /rcs/pois 로 다시 보낸다
                self.map, self.pois, self.poi_version = name, {}, None
                self.map_seq += 1
            return [{"phase": "waiting", "secs": USE_MAP_S, "end": switch, "result": lambda: {"map": self.map}}]
        raise _Reject("bad_request", f"모르는 type '{ctype}'")

    def _plan_mapping(self, data: dict) -> list[dict]:
        act, name = data.get("action"), data.get("name") or ""
        if act == "start":
            if self.slam_running:
                raise _Reject("bad_state", "이미 맵핑 중")
            if self.carrying or self.lift != "bottom":
                raise _Reject("bad_state", "렉을 든 채 맵핑하지 않음")

            def begin():
                self.map_before_mapping, self.map = self.map, None
                self.slam_running, self.mapping_paused = True, False
                self.map_seq += 1
            return [{"phase": "waiting", "secs": MAPPING_S, "end": begin}]
        if act in ("pause", "resume"):
            if not self.slam_running:
                raise _Reject("bad_state", "맵핑 중이 아님")
            return [{"phase": "waiting", "secs": MAPPING_S,
                     "end": lambda: setattr(self, "mapping_paused", act == "pause")}]
        if act == "save":
            if not self.slam_running:
                raise _Reject("bad_state", "맵핑 중이 아님")
            if not MAP_NAME.match(name):
                raise _Reject("bad_request", f"지도 이름 '{name}' 은 쓸 수 없음")
            if name in self.maps:
                raise _Reject("map_exists", f"지도 '{name}' 이 이미 있음")

            def save():
                self.map_saves += 1
                self.maps[name] = _fake_bundle(name, self.map_saves)
                self.map = name            # 실로봇: 저장하면 그 이름이 지금 지도가 된다
            return [{"phase": "waiting", "secs": MAPPING_S, "end": save, "result": lambda: {"name": name}}]
        if act == "stop":
            if not self.slam_running:
                raise _Reject("bad_state", "맵핑 중이 아님")

            def stop():
                self.slam_running, self.mapping_paused = False, False
                self.map = self.map or self.map_before_mapping
            return [{"phase": "waiting", "secs": MAPPING_S, "end": stop}]
        raise _Reject("bad_request", f"모르는 맵핑 action '{act}'")

    # ── 지도 묶음 (규격 §4-3) ──
    def maps_list(self) -> dict:
        with self.lock:
            return {"ok": True, "active": self.map,
                    "maps": [{"name": n, "sha256": bundle_sha256(f), "bytes": sum(map(len, f.values())),
                              "t": 0.0} for n, f in sorted(self.maps.items())]}

    def put_map(self, name: str, raw: bytes, told: Optional[str]) -> tuple[int, dict]:
        import io
        import zipfile
        if not MAP_NAME.match(name or ""):
            return 400, {"ok": False, "code": "bad_map", "message": f"이름 '{name}' 은 쓸 수 없음"}
        allowed = {name + e for e in BUNDLE_REQUIRED + BUNDLE_OPTIONAL}
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                files = {i.filename: z.read(i) for i in z.infolist() if i.filename in allowed}
        except zipfile.BadZipFile:
            return 400, {"ok": False, "code": "bad_map", "message": "zip 이 아님"}
        if any(name + e not in files for e in BUNDLE_REQUIRED):
            return 400, {"ok": False, "code": "bad_map", "message": "필수 파일 없음"}
        sha = bundle_sha256(files)
        if told and told != sha:
            return 400, {"ok": False, "code": "bad_map", "message": "지문(sha256) 불일치"}
        with self.lock:
            have = self.maps.get(name)
            if have is not None and bundle_sha256(have) != sha:
                return 409, {"ok": False, "code": "map_exists", "message": f"'{name}' 이 다른 내용으로 이미 있음"}
            self.maps[name] = files
        return 200, {"ok": True, "name": name, "sha256": sha, "bytes": sum(map(len, files.values()))}

    def _finish(self, c: dict, state: str, code: Optional[str] = None, msg: str = "") -> None:
        c.update(state=state, code=code, message=msg)
        self.v = 0.0
        if self.active == c["id"]:
            self.active = None

    def _estop_hit(self) -> None:
        """규격 §3: 이동·도킹은 풀리면 이어 가고, 렉 작업·리프트는 실패로 끝낸다."""
        if self.active:
            c = self.cmds[self.active]
            if c["type"] in ("rack_enter", "lift", "rack_exit") and c["phase"] != "to_rack":
                self._finish(c, "failed", "estop", "비상정지로 중단")

    # ── 시뮬레이션 ──
    def _loop(self) -> None:
        last = time.time()
        while self._run:
            time.sleep(TICK)
            now = time.time()
            dt = (now - last) * self.speedup
            last = now
            with self.lock:
                self._tick(now, dt)

    def _tick(self, now: float, dt: float) -> None:
        if now < self.obstacle_until:
            self.blocked_since = self.blocked_since or now
        else:
            self.blocked_since = None
        if abs(self.v) > MOVING_V:
            self.last_moving_t = now
        if not self.active:
            return
        c = self.cmds[self.active]
        if self.hw_estop or self.soft_estop or self.blocked_since:
            self.v = 0.0
            return
        step = c["steps"][c["si"]]
        if c["elapsed"] == 0.0 and "begin" in step:
            step["begin"]()
        c["phase"] = step["phase"]
        c["elapsed"] += dt
        frac = min(c["elapsed"] / step["secs"], 1.0)
        if "to" in step:
            (x0, y0), (x1, y1, yaw) = step["from"], step["to"]
            self.pose.update(x=x0 + (x1 - x0) * frac, y=y0 + (y1 - y0) * frac,
                             yaw=yaw if frac >= 1 else math.atan2(y1 - y0, x1 - x0))
            self.v = self.speed
        else:
            self.v = 0.0
        inj = self.inject.get(c["type"])
        progress = (c["done_secs"] + min(c["elapsed"], step["secs"])) / c["total"]
        if inj and progress >= inj.get("at", 0.5):
            inj["count"] = int(inj.get("count", 1)) - 1      # count: 같은 실패를 몇 번 낼지(기본 1)
            if inj["count"] <= 0:
                self.inject.pop(c["type"])
            self._finish(c, "failed", inj.get("code", "failed"), inj.get("message", "주입된 실패"))
            return
        if frac < 1.0:
            return
        if "end" in step:
            step["end"]()
        if "result" in step:
            c["result"] = step["result"]()
        c["done_secs"] += step["secs"]
        c["si"] += 1
        c["elapsed"] = 0.0
        if c["si"] >= len(c["steps"]):
            self._finish(c, "done")

    # ── POI ──
    def put_pois(self, body: dict) -> tuple[int, dict]:
        with self.lock:
            if self.active:
                return 409, {"ok": False, "code": "busy", "message": "명령 진행 중"}
            if body.get("map") != self.map:
                return 409, {"ok": False, "code": "map_mismatch",
                             "message": f"로봇 지도 {self.map} ≠ {body.get('map')}"}
            pois = body.get("pois") or []
            for p in pois:
                if p.get("kind") == "cart" and p.get("cart") not in KNOWN_CARTS:
                    return 400, {"ok": False, "code": "unknown_cart",
                                 "message": f"{p.get('name')}: 렉 규격 '{p.get('cart')}' 모름"}
            self.pois = {p["name"]: p for p in pois}
            self.poi_version = body.get("version")
            return 200, {"ok": True, "version": self.poi_version}


def bundle_sha256(files: dict) -> str:
    """규격 §4-3 — 관제 slim_driver.bundle_sha256 과 같은 계산."""
    import hashlib
    h = hashlib.sha256()
    for fn in sorted(files, key=lambda x: x.encode("utf-8")):
        h.update(fn.encode("utf-8") + b"\n" + str(len(files[fn])).encode() + b"\n")
        h.update(files[fn])
    return h.hexdigest()


def _fake_bundle(name: str, n: int) -> dict:
    """가짜 지도 묶음 — 내용은 의미 없고 이름·저장 번호마다 지문만 다르다."""
    return {name + ".pgm": b"P5\n60 40\n255\n" + bytes(60 * 40),
            name + ".yaml": f"image: {name}.pgm\nresolution: 0.5\norigin: [-5.0, -5.0, 0]\n".encode(),
            name + ".posegraph": f"posegraph {name} #{n}".encode() * 200,
            name + ".data": f"data {name} #{n}".encode() * 50,
            name + ".info.json": b"{}"}


def _fake_png(w: int, h: int) -> bytes:
    """테두리만 벽(0)이고 안은 빈 곳(254)인 그레이 PNG — 표준 라이브러리만으로."""
    import struct
    import zlib
    rows = b""
    for y in range(h):
        row = bytes(0 if (y in (0, h - 1) or x in (0, w - 1)) else 254 for x in range(w))
        rows += b"\x00" + row
    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class _Reject(Exception):
    def __init__(self, code: str, msg: str):
        self.code, self.msg = code, msg


def make_handler(robot: FakeRobot):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except ValueError:
                return {}

        def _send(self, status: int, data: dict) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _cut(self) -> None:
            """응답 없이 연결을 끊는다(LTE 유실 흉내)."""
            self.close_connection = True
            try:
                self.connection.shutdown(2)
            except OSError:
                pass

        def _offline(self) -> bool:
            if time.time() < robot.offline_until and not self.path.startswith("/fake/"):
                self._cut()
                return True
            return False

        def do_GET(self):
            if self._offline():
                return
            p = self.path
            if p == "/rcs/state":
                return self._send(200, robot.state())
            if p.startswith("/rcs/cmd/"):
                cid = p[len("/rcs/cmd/"):]
                with robot.lock:
                    c = robot.cmds.get(cid)
                    if not c:
                        return self._send(404, {"ok": False, "code": "unknown_cmd",
                                                "message": cid})
                    return self._send(200, robot._cmd_view(c))
            if p == "/map/info":
                return self._send(200, robot.map_info())
            if p == "/carts/specs":
                # 실로봇 응답 모양(2026-12-07 측정) — carts.yaml 의 렉 규격
                return self._send(200, {"available": True, "carts": [
                    {"name": n, "width": 0.65, "depth": 0.574, "tol": 0.04, "note": "가짜"}
                    for n in sorted(KNOWN_CARTS)]})
            if p == "/device/info":
                # 실로봇 응답 모양(2026-12-07 측정) — SN 은 없다. 관제 [로봇 등록]이 이것으로 slim 을 가린다
                return self._send(200, {"api_version": "0.1.0", "rosdistro": "humble",
                                        "device": {"model": "und_amr_v1", "name": robot.name,
                                                   "kinematics": "differential drive, 2 wheels"}})
            if p == "/mapping/status":
                # 실로봇 응답 모양(2026-12-07 측정)을 따른다. 지도 이름은 active_map 에만 있다
                with robot.lock:
                    return self._send(200, {"slam_running": robot.slam_running,
                                            "localizing": not robot.slam_running,
                                            "slam_mode": "mapping" if robot.slam_running else "localization",
                                            "paused": robot.mapping_paused, "map": robot.map_info(),
                                            "active_map": robot.map,
                                            "saved_maps": [{"name": n} for n in sorted(robot.maps)]})
            if p.split("?")[0] == "/map.png":
                body = _fake_png(robot.map_w, robot.map_h)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if p == "/rcs/maps":
                return self._send(200, robot.maps_list())
            if p.startswith("/rcs/maps/"):
                name = p[len("/rcs/maps/"):]
                with robot.lock:
                    files = robot.maps.get(name)
                if files is None:
                    return self._send(404, {"ok": False, "code": "unknown_map", "message": name})
                import io
                import zipfile
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    for fn, data in files.items():
                        z.writestr(fn, data)
                body = buf.getvalue()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Map-Sha256", bundle_sha256(files))
                self.end_headers()
                self.wfile.write(body)
                return
            if p == "/fake/maps":
                with robot.lock:
                    return self._send(200, {"ok": True, "active": robot.map,
                                            "maps": {n: bundle_sha256(f) for n, f in robot.maps.items()}})
            if p == "/fake/log":
                with robot.lock:
                    return self._send(200, {"ok": True, "log": list(robot.log)})
            if p == "/fake/sound":
                with robot.lock:
                    return self._send(200, {"ok": True, "files": dict(robot.sounds), "voice": robot.voice,
                                            "log": list(robot.sound_log)})
            self._send(404, {"ok": False, "code": "not_found", "message": p})

        def do_POST(self):
            if self._offline():
                return
            body = self._body()
            p = self.path
            if p == "/rcs/cmd":
                status, resp = robot.submit(body)
                with robot.lock:
                    drop = robot.drop_next > 0
                    if drop:
                        robot.drop_next -= 1
                if drop:
                    return self._cut()
                return self._send(status, resp)
            with robot.lock:
                if p == "/fake/inject":
                    robot.inject[body["type"]] = body
                elif p == "/fake/drop":
                    robot.drop_next = int(body.get("count", 1))
                elif p == "/fake/offline":
                    robot.offline_until = time.time() + float(body.get("secs", 5))
                elif p == "/fake/obstacle":
                    robot.obstacle_until = time.time() + float(body.get("secs", 3))
                elif p == "/fake/hw_estop":
                    robot.hw_estop = bool(body.get("pressed"))
                    if robot.hw_estop:
                        robot._estop_hit()
                else:
                    return self._send(404, {"ok": False, "code": "not_found", "message": p})
            self._send(200, {"ok": True})

        def do_PUT(self):
            if self._offline():
                return
            if self.path == "/rcs/pois":
                return self._send(*robot.put_pois(self._body()))
            if self.path.startswith("/rcs/maps/"):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                return self._send(*robot.put_map(self.path[len("/rcs/maps/"):], raw,
                                                 self.headers.get("X-Map-Sha256")))
            if self.path.startswith("/rcs/sounds/"):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                return self._send(*robot.put_sound(self.path[len("/rcs/sounds/"):], raw))
            self._send(404, {"ok": False, "code": "not_found", "message": self.path})

    return H


def start(port: int = 0, speedup: float = 1.0, **kw) -> tuple[ThreadingHTTPServer, FakeRobot]:
    """테스트용: 백그라운드로 띄우고 (서버, 로봇) 을 돌려준다. port=0 이면 빈 포트."""
    robot = FakeRobot(speedup=speedup, **kw)
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(robot))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, robot


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="가짜 slim 로봇 (docs/13 규격)")
    ap.add_argument("--port", type=int, default=18090)
    ap.add_argument("--speedup", type=float, default=1.0, help="시간 배속 (10 = 10배 빠르게)")
    ap.add_argument("--map", default="map_1204_1433")
    a = ap.parse_args()
    srv, _ = start(a.port, a.speedup, map_name=a.map)
    print(f"가짜 slim 로봇: http://127.0.0.1:{a.port}  (배속 {a.speedup}, 지도 {a.map})")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.shutdown()
