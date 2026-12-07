"""slim AMR 통신 드라이버 — 관제가 slim 로봇과 주고받는 **유일한 창구**

규격: docs/13_slim_관제통신.md (v0.2)
  - 관제 → 로봇 HTTP(8090) + 폴링 (기존 방식 유지, 2026-12-07 결정 5)
  - 명령마다 관제가 id 를 붙인다. 같은 id 재전송은 로봇이 다시 실행하지 않는다(LTE 응답 유실 대비)
  - 완료는 GET /rcs/cmd/{id} 로 묻는다(로봇 /nav/status 의 지난 'done' 을 이번 완료로 착각하지 않게)
  - 상태는 GET /rcs/state 한 번으로 전부

나중에 연결 방식을 WebSocket(로봇이 먼저 접속)으로 바꾸게 되면 **이 파일만** 고친다.
배차 코드는 send_cmd / wait_cmd / run_cmd / get_state / put_pois 만 쓴다.
지도(원본 = 관제, §4-3)는 mapping / list_maps / get_map_bundle / put_map_bundle / use_map.

이동과 리프트가 동시에 돌지 않는 것은 **로봇이 보장**한다(규격 §3). 관제 쪽 _motion_lock 은 필요 없다.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Callable, Optional

import requests

logger = logging.getLogger(__name__)

ROBOT_PORT = 8090
HTTP_TIMEOUT = 5.0          # 명령·조회 한 번의 제한. LTE 왕복 지연(수백 ms~1초대)을 감안
STATE_TIMEOUT = 3.0         # /rcs/state 응답 제한 (규격 §2 — 연속 3회 실패 = offline 판정의 단위)
SEND_RETRIES = 3            # 명령 전송 재시도 — 같은 id 라 중복 실행 없음
SEND_RETRY_GAP = 1.0
POLL_RUNNING = 0.5          # 명령 진행 중 폴링 주기 (규격 §2)
POLL_IDLE = 2.0             # 평소 폴링 주기 (상태 수집기용, 참고값)
OFFLINE_AFTER = 3           # 연속 실패 3회면 offline (규격 §2 — LTE 한두 번 유실은 끊김 아님)
CMD_LOST_GRACE = 30.0       # 명령 진행 중 로봇에 이만큼 못 닿으면 unreachable. 로봇은 계속 수행 중일 수 있으므로
                            # 짧게 잡으면 LTE 가 잠깐 끊긴 것만으로 진행 중인 배송을 실패 처리한다

# 이 명령들은 진행 중 명령이 있어도 로봇이 받는다 (규격 §3)
ALWAYS_ACCEPTED = {"cancel", "stop", "estop"}


class SlimError(Exception):
    """로봇이 명령을 거절했거나 실패로 끝남. code 로만 분기한다(규격 §5)."""

    def __init__(self, code: str, message: str = "", cmd_id: Optional[str] = None,
                 result: Optional[dict] = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.cmd_id = cmd_id
        self.result = result or {}


class SlimUnreachable(SlimError):
    """로봇에 닿지 않음(타임아웃·연결 실패). 명령이 들어갔는지 모를 수 있다."""

    def __init__(self, message: str = "", cmd_id: Optional[str] = None):
        super().__init__("unreachable", message, cmd_id)


# ── 내부 ──────────────────────────────────────────────────

_lock = threading.Lock()
_fail_count: dict[str, int] = {}     # ip → 연속 실패 수
_last_state: dict[str, dict] = {}    # ip → 마지막으로 받은 /rcs/state
_last_ok_at: dict[str, float] = {}


def _url(ip: str, path: str) -> str:
    # 가짜 로봇은 "127.0.0.1:18090" 처럼 포트를 붙여 등록할 수 있다
    host = ip if ":" in ip else f"{ip}:{ROBOT_PORT}"
    return f"http://{host}{path}"


def _mark(ip: str, ok: bool) -> None:
    with _lock:
        if ok:
            _fail_count[ip] = 0
            _last_ok_at[ip] = time.time()
        else:
            _fail_count[ip] = _fail_count.get(ip, 0) + 1


def _request(method: str, ip: str, path: str, body: Optional[dict] = None,
             timeout: float = HTTP_TIMEOUT) -> tuple[int, dict]:
    """HTTP 한 번. (status, json) 을 돌려준다. 닿지 않으면 SlimUnreachable.

    규격 §1: 오류여도 본문은 JSON 이다. JSON 이 아니면 규격 위반으로 보고 bad_response.
    """
    try:
        r = requests.request(method, _url(ip, path), json=body, timeout=timeout)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        _mark(ip, False)
        raise SlimUnreachable(f"{method} {path}: {type(e).__name__}") from e
    _mark(ip, True)
    try:
        data = r.json()
    except ValueError:
        raise SlimError("bad_response", f"{method} {path}: HTTP {r.status_code} JSON 아님")
    if not isinstance(data, dict):
        raise SlimError("bad_response", f"{method} {path}: 객체가 아님")
    return r.status_code, data


# ── 상태 ──────────────────────────────────────────────────

def get_state(ip: str) -> Optional[dict]:
    """GET /rcs/state. 닿지 않으면 None (연속 실패 수는 올라간다)."""
    try:
        status, data = _request("GET", ip, "/rcs/state", timeout=STATE_TIMEOUT)
    except SlimUnreachable:
        return None
    if status != 200 or not data.get("ok", False):
        logger.warning("[slim] %s /rcs/state HTTP %s %s", ip, status, data.get("code"))
        return None
    with _lock:
        _last_state[ip] = data
    return data


def last_state(ip: str) -> Optional[dict]:
    """마지막으로 받은 상태(요청 없이). 화면 표시용."""
    with _lock:
        return _last_state.get(ip)


def is_online(ip: str) -> bool:
    """한 번이라도 응답했고, 연속 실패가 OFFLINE_AFTER 미만."""
    with _lock:
        return ip in _last_ok_at and _fail_count.get(ip, 0) < OFFLINE_AFTER


def fail_count(ip: str) -> int:
    with _lock:
        return _fail_count.get(ip, 0)


# ── 명령 ──────────────────────────────────────────────────

def new_cmd_id() -> str:
    return "c-" + uuid.uuid4().hex[:12]


def send_cmd(ip: str, ctype: str, data: Optional[dict] = None,
             cmd_id: Optional[str] = None) -> str:
    """POST /rcs/cmd. 받아들여지면 id 를 돌려준다. 거절이면 SlimError(code).

    LTE 에서 요청은 들어갔는데 응답만 잃을 수 있다 → **같은 id 로** 재전송한다.
    로봇은 같은 id 를 다시 실행하지 않고 현재 상태를 돌려준다(규격 §3).
    """
    cmd_id = cmd_id or new_cmd_id()
    body = {"id": cmd_id, "type": ctype, "data": data or {}}
    last_err: Optional[SlimUnreachable] = None
    for attempt in range(SEND_RETRIES):
        try:
            status, resp = _request("POST", ip, "/rcs/cmd", body)
        except SlimUnreachable as e:
            last_err = e
            logger.warning("[slim] %s %s(%s) 전송 실패 %d/%d — 같은 id 로 재시도",
                           ip, ctype, cmd_id, attempt + 1, SEND_RETRIES)
            time.sleep(SEND_RETRY_GAP)
            continue
        if status == 200 and resp.get("ok"):
            logger.info("[slim] %s %s 접수 id=%s data=%s", ip, ctype, cmd_id, data)
            return cmd_id
        raise SlimError(resp.get("code") or f"http_{status}", resp.get("message", ""), cmd_id)
    raise SlimUnreachable(f"{ctype} 전송 {SEND_RETRIES}회 실패: {last_err}", cmd_id)


def get_cmd(ip: str, cmd_id: str) -> dict:
    """GET /rcs/cmd/{id}. 닿지 않으면 SlimUnreachable, 모르는 id 면 SlimError(unknown_cmd)."""
    status, resp = _request("GET", ip, f"/rcs/cmd/{cmd_id}")
    if status == 200 and resp.get("ok"):
        return resp
    raise SlimError(resp.get("code") or f"http_{status}", resp.get("message", ""), cmd_id)


def wait_cmd(ip: str, cmd_id: str, timeout: float,
             on_progress: Optional[Callable[[dict], None]] = None,
             should_stop: Optional[Callable[[], bool]] = None,
             poll: float = POLL_RUNNING,
             lost_grace: Optional[float] = None) -> dict:
    """명령이 done 이 될 때까지 기다린다. done 이면 결과 dict, failed 면 SlimError.

    - 로봇에 닿지 않아도 lost_grace 초(기본 CMD_LOST_GRACE)까지는 계속 기다린다(LTE 유실)
    - 그 이상이면 SlimUnreachable. **로봇은 명령을 계속 수행 중일 수 있다** — 호출자가 판단
    - should_stop() 이 True 면 로봇에 cancel 을 보내고 SlimError(canceled)
    - timeout 초과 시 cancel 을 보내고 SlimError(timeout)
    """
    deadline = time.time() + timeout
    grace = CMD_LOST_GRACE if lost_grace is None else lost_grace
    last_phase = None
    last_ok = time.time()
    while True:
        if should_stop and should_stop():
            _try_cancel(ip, cmd_id)
            raise SlimError("canceled", "관제가 중단", cmd_id)
        if time.time() > deadline:
            _try_cancel(ip, cmd_id)
            raise SlimError("timeout", f"{timeout:.0f}초 안에 끝나지 않음", cmd_id)
        try:
            st = get_cmd(ip, cmd_id)
            last_ok = time.time()
        except SlimUnreachable:
            lost = time.time() - last_ok
            if lost >= grace:
                raise SlimUnreachable(f"완료 확인 {lost:.0f}초 동안 로봇에 닿지 않음", cmd_id)
            time.sleep(poll)
            continue
        state = st.get("state")
        if st.get("phase") != last_phase:
            last_phase = st.get("phase")
            if on_progress:
                try:
                    on_progress(st)
                except Exception:
                    logger.exception("[slim] on_progress 오류")
        if state == "done":
            return st.get("result") or {}
        if state == "failed":
            raise SlimError(st.get("code") or "failed", st.get("message", ""), cmd_id,
                            st.get("result"))
        time.sleep(poll)


def run_cmd(ip: str, ctype: str, data: Optional[dict] = None, timeout: float = 300.0,
            on_progress: Optional[Callable[[dict], None]] = None,
            should_stop: Optional[Callable[[], bool]] = None) -> dict:
    """send_cmd + wait_cmd. 배차 코드가 단계마다 부르는 기본 형태."""
    cmd_id = send_cmd(ip, ctype, data)
    return wait_cmd(ip, cmd_id, timeout, on_progress, should_stop)


def _try_cancel(ip: str, target_id: str) -> None:
    try:
        send_cmd(ip, "cancel", {"target_id": target_id})
    except SlimError as e:
        logger.warning("[slim] %s cancel(%s) 실패: %s", ip, target_id, e)


# ── 명령 편의 함수 (규격 §3 표와 1:1) ─────────────────────

def goto(ip: str, to: str, via: Optional[list[str]] = None, **kw) -> dict:
    return run_cmd(ip, "goto", {"to": to, "via": via or []}, **kw)


def rack_enter(ip: str, poi: str, via: Optional[list[str]] = None, **kw) -> dict:
    return run_cmd(ip, "rack_enter", {"poi": poi, "via": via or []}, **kw)


def lift(ip: str, action: str, **kw) -> dict:
    if action not in ("up", "down"):
        raise ValueError(action)
    return run_cmd(ip, "lift", {"action": action}, **kw)


def rack_exit(ip: str, **kw) -> dict:
    return run_cmd(ip, "rack_exit", {}, **kw)


def charge(ip: str, to: str, via: Optional[list[str]] = None, **kw) -> dict:
    return run_cmd(ip, "charge", {"to": to, "via": via or []}, **kw)


def cancel(ip: str, target_id: str) -> None:
    send_cmd(ip, "cancel", {"target_id": target_id})


def stop(ip: str) -> None:
    send_cmd(ip, "stop", {})


def estop(ip: str, enable: bool) -> None:
    send_cmd(ip, "estop", {"enable": bool(enable)})


# ── 주행 음성 안내 (규격 §4-5) ────────────────────────────

SOUND_UPLOAD_TIMEOUT = 20.0       # 음원 수십~수백 KB — LTE 업로드 여유


def put_sound(ip: str, name: str, data: bytes) -> int:
    """PUT /rcs/sounds/{name} — 음원 파일을 로봇에 올린다. 반환 = 로봇이 받은 바이트 수."""
    try:
        r = requests.put(_url(ip, f"/rcs/sounds/{name}"), data=data,
                         headers={"Content-Type": "audio/mpeg"}, timeout=SOUND_UPLOAD_TIMEOUT)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        _mark(ip, False)
        raise SlimUnreachable(f"PUT /rcs/sounds/{name}: {type(e).__name__}") from e
    _mark(ip, True)
    try:
        resp = r.json()
    except ValueError:
        raise SlimError("bad_response", f"PUT /rcs/sounds/{name}: HTTP {r.status_code} JSON 아님")
    if r.status_code == 200 and resp.get("ok"):
        logger.info("[slim] %s 음원 %s 올림 (%s B)", ip, name, resp.get("bytes"))
        return int(resp.get("bytes") or len(data))
    raise SlimError(resp.get("code") or f"http_{r.status_code}", resp.get("message", ""))


def set_voice(ip: str, voice: dict) -> None:
    """config.voice — 로봇이 움직이는 동안 스스로 반복 재생한다. 진행 중 명령이 있어도 받는다(제어 명령)."""
    send_cmd(ip, "config", {"voice": voice})


# ── 주행 설정 (속도·안전거리, 규격 §2 config · §3 config, 2026-12-07) ──

ZONE_KEYS = ("enabled", "yellow_m", "red_m", "slow_v", "side_m", "hyst_m", "clear_s")


def drive_config(ip: str) -> Optional[dict]:
    """로봇에 지금 걸려 있는 {speed, zone} — 새로 읽는다. 닿지 않거나 로봇이 config 를 안 주면 None."""
    st = get_state(ip)
    cfg = (st or {}).get("config")
    return dict(cfg) if isinstance(cfg, dict) else None


def set_drive_config(ip: str, speed: Optional[float] = None, zone: Optional[dict] = None) -> None:
    """config 명령 — 바꿀 것만 보낸다. 범위 밖이면 로봇이 bad_request 로 거절(SlimError)."""
    data: dict = {}
    if speed is not None:
        data["speed"] = float(speed)
    if zone:
        data["zone"] = {k: v for k, v in zone.items() if k in ZONE_KEYS}
    if data:
        send_cmd(ip, "config", data)


def play_sound(ip: str, name: str, volume: int) -> None:
    """한 번 재생 — 콘솔 [미리듣기]."""
    send_cmd(ip, "play_sound", {"name": name, "volume": int(volume)})


def stop_sound(ip: str) -> None:
    send_cmd(ip, "play_sound", {"stop": True})


# ── POI (규격 §4) ─────────────────────────────────────────

def put_pois(ip: str, map_name: str, version: str, pois: list[dict]) -> str:
    """PUT /rcs/pois — 관제 DB 의 POI 전체를 로봇에 내려보낸다(통째로 교체)."""
    status, resp = _request("PUT", ip, "/rcs/pois",
                            {"map": map_name, "version": version, "pois": pois},
                            timeout=max(HTTP_TIMEOUT, 10.0))
    if status == 200 and resp.get("ok"):
        logger.info("[slim] %s POI %d개 반영 version=%s", ip, len(pois), version)
        return resp.get("version", version)
    raise SlimError(resp.get("code") or f"http_{status}", resp.get("message", ""))


def poi_capture(ip: str, kind: str, cart: Optional[str] = None, timeout: float = 60.0) -> dict:
    """지금 로봇이 선 자리에서 POI 를 실측한다(규격 §4-2). 반환 = result {x, y, yaw, note}.

    로봇은 저장하지 않는다 — 관제가 DB 에 넣고 `put_pois` 로 다시 내려보낸다.
    """
    if kind not in ("charger", "cart", "point"):
        raise ValueError(kind)
    data: dict = {"kind": kind}
    if cart:
        data["cart"] = cart
    res = run_cmd(ip, "poi_capture", data, timeout=timeout) or {}   # run_cmd 는 result 를 돌려준다
    if not all(k in res for k in ("x", "y", "yaw")):
        raise SlimError("bad_response", f"poi_capture 결과에 x·y·yaw 가 없음: {res}")
    return res


# ── 지도·맵핑 (docs/13 §4-3·§4-4) — 로봇에 이미 있는 API, 조회만 ─────────

MAP_PNG_TIMEOUT = 10.0


def mapping_status(ip: str) -> dict:
    """GET /mapping/status — slam_mode, active_map(지금 지도 이름), map{width,height,resolution,origin{x,y,yaw},seq}.

    `/map/info` 에는 지도 **이름**이 없다 — 이름은 여기 `active_map` 에만 있다(2026-12-07 측정).
    """
    status, data = _request("GET", ip, "/mapping/status", timeout=HTTP_TIMEOUT)
    if status != 200:
        raise SlimError(data.get("code") or f"http_{status}", data.get("message") or data.get("error", ""))
    return data


def map_png(ip: str) -> bytes:
    """GET /map.png — 지금 지도 그림(그레이: 0=벽, 254=빈 곳, 205=모름). 맵핑 중이면 진행 중 지도 [추정]."""
    try:
        r = requests.get(_url(ip, "/map.png"), timeout=MAP_PNG_TIMEOUT)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        _mark(ip, False)
        raise SlimUnreachable(f"GET /map.png: {type(e).__name__}") from e
    _mark(ip, True)
    if r.status_code != 200 or not r.content.startswith(b"\x89PNG"):
        raise SlimError("bad_response", f"GET /map.png: HTTP {r.status_code}")
    return r.content


# ── 지도 원본 = 관제 (docs/13 §4-3·§4-4, 결정 7 개정) ─────────────

MAP_BUNDLE_TIMEOUT = 300.0        # 묶음 약 20 MB(posegraph) — LTE 로 수십 초~수 분 [추정]
MAP_NAME_RE = r"^[A-Za-z0-9_-]{1,60}$"
BUNDLE_REQUIRED = (".pgm", ".yaml", ".posegraph", ".data")
BUNDLE_OPTIONAL = (".slam.yaml", ".info.json", ".edits.json")
MAPPING_ACTIONS = ("start", "pause", "resume", "save", "stop")


def bundle_sha256(files: dict[str, bytes]) -> str:
    """지도 묶음 *내용*의 지문(docs/13 §4-3). 파일 이름 바이트순으로 `이름\\n길이\\n내용` 을 이어 sha256.

    zip 바이트로 계산하지 않는다 — zip 은 만들 때마다 시각이 달라 같은 지도라도 값이 바뀐다.
    """
    import hashlib
    h = hashlib.sha256()
    for fn in sorted(files, key=lambda x: x.encode("utf-8")):
        data = files[fn]
        h.update(fn.encode("utf-8") + b"\n" + str(len(data)).encode() + b"\n")
        h.update(data)
    return h.hexdigest()


def bundle_files(zip_bytes: bytes, name: str) -> dict[str, bytes]:
    """zip → {파일 이름: 내용}. 규격 밖 파일은 버리고, 필수 파일이 없거나 이름이 이상하면 SlimError(bad_map)."""
    import io
    import zipfile
    allowed = {name + ext for ext in BUNDLE_REQUIRED + BUNDLE_OPTIONAL}
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
            files = {i.filename: z.read(i) for i in z.infolist()
                     if not i.is_dir() and i.filename in allowed}
    except zipfile.BadZipFile as e:
        raise SlimError("bad_map", f"지도 묶음이 zip 이 아님: {e}")
    missing = [name + ext for ext in BUNDLE_REQUIRED if name + ext not in files]
    if missing:
        raise SlimError("bad_map", f"지도 묶음에 필수 파일 없음: {', '.join(missing)}")
    return files


def bundle_zip(files: dict[str, bytes]) -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for fn in sorted(files):
            z.writestr(fn, files[fn])
    return buf.getvalue()


def _raw(method: str, ip: str, path: str, timeout: float, **kw) -> requests.Response:
    try:
        r = requests.request(method, _url(ip, path), timeout=timeout, **kw)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        _mark(ip, False)
        raise SlimUnreachable(f"{method} {path}: {type(e).__name__}") from e
    _mark(ip, True)
    return r


def _raise_json(r: requests.Response, what: str) -> None:
    try:
        resp = r.json()
    except ValueError:
        raise SlimError("bad_response", f"{what}: HTTP {r.status_code} JSON 아님")
    raise SlimError(resp.get("code") or f"http_{r.status_code}", resp.get("message", ""))


def list_maps(ip: str) -> dict:
    """GET /rcs/maps → {"maps":[{name, sha256, bytes, t}], "active": 이름}."""
    status, data = _request("GET", ip, "/rcs/maps")
    if status == 200 and data.get("ok"):
        return data
    raise SlimError(data.get("code") or f"http_{status}", data.get("message", ""))


def get_map_bundle(ip: str, name: str) -> tuple[dict[str, bytes], str]:
    """GET /rcs/maps/{name} → ({파일: 내용}, sha256). 로봇이 준 sha256 과 내용이 다르면 bad_map."""
    r = _raw("GET", ip, f"/rcs/maps/{name}", MAP_BUNDLE_TIMEOUT)
    if r.status_code != 200 or not r.content.startswith(b"PK"):
        _raise_json(r, f"GET /rcs/maps/{name}")
    files = bundle_files(r.content, name)
    sha = bundle_sha256(files)
    told = r.headers.get("X-Map-Sha256")
    if told and told != sha:
        raise SlimError("bad_map", f"지도 묶음 지문이 다름(로봇 {told[:12]} ≠ 받은 것 {sha[:12]})")
    logger.info("[slim] %s 지도 묶음 %s 받음 (%d B, %s)", ip, name, sum(map(len, files.values())), sha[:12])
    return files, sha


def put_map_bundle(ip: str, name: str, files: dict[str, bytes]) -> dict:
    """PUT /rcs/maps/{name} — 로봇은 파일만 저장한다(지도를 바꾸지 않는다 — use_map)."""
    sha = bundle_sha256(files)
    r = _raw("PUT", ip, f"/rcs/maps/{name}", MAP_BUNDLE_TIMEOUT, data=bundle_zip(files),
             headers={"Content-Type": "application/zip", "X-Map-Sha256": sha})
    if r.status_code == 200:
        try:
            resp = r.json()
        except ValueError:
            resp = {}
        if resp.get("ok"):
            logger.info("[slim] %s 지도 묶음 %s 보냄 (%s)", ip, name, sha[:12])
            return resp
    _raise_json(r, f"PUT /rcs/maps/{name}")
    return {}


def mapping(ip: str, action: str, name: Optional[str] = None, timeout: float = 120.0) -> dict:
    """맵핑 조작(cmd mapping). 로봇은 스스로 움직이지 않는다 — 사람이 몰거나 민다."""
    if action not in MAPPING_ACTIONS:
        raise ValueError(action)
    data: dict = {"action": action}
    if name:
        data["name"] = name
    return run_cmd(ip, "mapping", data, timeout=timeout)


def use_map(ip: str, name: str, timeout: float = 180.0) -> dict:
    """받아 둔 지도로 바꾼다(cmd use_map) — 위치추정이 다시 시작된다. 정지·리프트 bottom 일 때만(로봇이 검사)."""
    return run_cmd(ip, "use_map", {"name": name}, timeout=timeout)


# ── 등록 (docs/13 §1-1) — 로봇에 이미 있는 API, 조회만 ─────────

SLIM_MODEL_HINTS = ("und_amr", "slim")


def cart_specs(ip: str, timeout: float = 4.0) -> list[dict]:
    """GET /carts/specs — 로봇이 아는 렉 규격(carts.yaml) [{name, width, depth, note}]. 조회만.

    맵 편집기 랙 위치의 [렉 이름] 선택지(2026-12-07). POI 의 cart 는 이 이름이어야 로봇이 받는다(unknown_cart).
    """
    status, data = _request("GET", ip, "/carts/specs", timeout=timeout)
    if status != 200 or not isinstance(data.get("carts"), list):
        raise SlimError(data.get("code") or f"http_{status}", data.get("message") or "렉 규격을 받지 못했습니다")
    out = []
    for c in data["carts"]:
        if isinstance(c, dict) and c.get("name"):
            out.append({"name": str(c["name"]), "width": c.get("width"), "depth": c.get("depth"),
                        "note": str(c.get("note") or "")})
    return out


def device_info(ip: str, timeout: float = 4.0) -> Optional[dict]:
    """GET /device/info — slim 로봇이면 {"name", "model", "api_version"}, 아니면 None.

    [로봇 등록](IP)에서 slim 인지 가린다. slim 로봇에는 SN 이 없다(2026-12-07 측정: model `und_amr_v1`, name `und-amr1`).
    닿지 않으면 SlimUnreachable. AutoXing 로봇도 같은 경로가 있어 응답 모양·모델명으로 가린다.
    """
    status, data = _request("GET", ip, "/device/info", timeout=timeout)
    if status != 200:
        return None
    dev = data.get("device") if isinstance(data.get("device"), dict) else {}
    model = str(dev.get("model") or "")
    if not any(k in model.lower() for k in SLIM_MODEL_HINTS):
        return None
    return {"name": str(dev.get("name") or ""), "model": model,
            "api_version": str(data.get("api_version") or "")}
