"""slim 주행 음성 안내 — AutoXing 때와 같은 동작 (docs/13 §4-5, 2026-12-07 사용자 결정)

AutoXing 때(`services/robot_voice.py`)는 관제가 9000 채널로 로봇 속도를 보다가 N초마다 재생 명령을 쏘았다.
slim 은 **재생 시점을 로봇이 정한다**(LTE 지연으로 소리가 밀리지 않게). 관제는
  1) 콘솔에서 고른 음원 파일을 로봇에 한 번 올리고   (`PUT /rcs/sounds/{name}`)
  2) 켜기·음원·음량·주기·멈춤 지연을 보낸다          (`config {"voice": {...}}`)
설정은 콘솔 [직접 제어 → 설정 → 주행 음성 안내] 그대로다(`routers/settings.py` 의 voice — 로봇 전체 공통).

언제 보내나: 상태 폴러(`slim_state_poller`)가 `/rcs/state` 를 받을 때마다 `maybe_sync` 를 부른다.
  - `sound.files` 에 고른 음원이 없으면 올린다(로봇 재부팅·새 로봇)
  - `sound.voice` 가 콘솔 설정과 다르면 config 를 보낸다
  - 콘솔에서 설정을 바꾸면 `mark_dirty()` → 다음 폴링 때 바로. 그 밖에는 로봇마다 CHECK_SEC 에 한 번만 비교
  - `/rcs/state` 에 `sound` 가 없는 로봇(아직 구현 전)에는 아무것도 보내지 않는다

slim 에 없는 것: 로봇 내장 음성(`builtin:`)·서버 주소(`server_url`) — AutoXing 전용이다.
내장 음성을 골라 두었으면 slim 에는 LG 01번 "이동중입니다"(DEFAULT_URL)를 보낸다.
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from pathlib import Path
from typing import Optional

from app.robot_api import slim_driver as sd

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "static"
DEFAULT_URL = "/static/audio/lg/01_moving.mp3"
CHECK_SEC = 10.0                # 설정이 그대로일 때 로봇마다 비교하는 주기
BAD_RETRY_SEC = 600.0           # bad_sound 로 거절된 음원은 이만큼 다시 올리지 않는다
_NAME_OK = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

_lock = threading.Lock()
_gen = 0                                    # 콘솔 설정이 바뀔 때마다 +1
_seen: dict[str, tuple[int, float]] = {}    # ip → (마지막으로 맞춘 _gen, 시각)
_bad: dict[tuple[str, str], float] = {}     # (ip, 음원 이름) → bad_sound 받은 시각


class VoiceUnsupported(sd.SlimError):
    def __init__(self, message: str = "로봇에 음성 안내 기능(/rcs/state 의 sound)이 아직 없습니다"):
        super().__init__("unsupported", message)


def mark_dirty() -> None:
    """콘솔에서 음성 설정을 바꿨다 — 다음 폴링 때 모든 slim 로봇에 다시 맞춘다."""
    global _gen
    with _lock:
        _gen += 1


def sound_name(path: Path) -> str:
    """음원 이름 = 파일 이름(확장자 뺌). 규격 글자(영문·숫자·_·-)가 아니면 해시로."""
    stem = path.stem
    if _NAME_OK.match(stem):
        return stem
    return "s_" + hashlib.md5(stem.encode("utf-8")).hexdigest()[:12]


def _resolve(url: str) -> Optional[Path]:
    """콘솔 설정의 url(`/static/...` 상대경로) → 서버 파일. 밖으로 나가는 경로·없는 파일은 None."""
    if not url or not url.startswith("/static/"):
        return None
    p = (STATIC_DIR / url[len("/static/"):]).resolve()
    try:
        p.relative_to(STATIC_DIR.resolve())
    except ValueError:
        return None
    return p if p.is_file() else None


def desired() -> Optional[tuple[dict, Path]]:
    """콘솔 설정 → (로봇에 보낼 voice, 올릴 음원 파일). 음원 파일을 못 찾으면 None."""
    from app.routers.settings import get_voice_settings
    cfg = get_voice_settings()
    path = _resolve(str(cfg.get("url") or "")) or _resolve(DEFAULT_URL)
    if path is None:
        return None
    voice = {
        "enabled": bool(cfg.get("enabled", False)),
        "sound": sound_name(path),
        "interval_s": float(cfg.get("interval_sec", 5.0)),
        "stop_delay_s": float(cfg.get("stop_delay_sec", 3.0)),
        "volume": int(cfg.get("volume", 80)),
    }
    return voice, path


def _same(robot_voice: Optional[dict], want: dict) -> bool:
    if not isinstance(robot_voice, dict):
        return False
    try:
        return (bool(robot_voice.get("enabled")) == want["enabled"]
                and robot_voice.get("sound") == want["sound"]
                and abs(float(robot_voice.get("interval_s", -1)) - want["interval_s"]) < 1e-6
                and abs(float(robot_voice.get("stop_delay_s", -1)) - want["stop_delay_s"]) < 1e-6
                and int(robot_voice.get("volume", -1)) == want["volume"])
    except (TypeError, ValueError):
        return False


def _ensure_file(ip: str, files: list, name: str, path: Path) -> None:
    if name in files:
        return
    bad_at = _bad.get((ip, name))
    if bad_at and time.time() - bad_at < BAD_RETRY_SEC:
        raise sd.SlimError("bad_sound", f"음원 {name} 은 로봇이 거절했습니다(잠시 뒤 다시 시도)")
    try:
        sd.put_sound(ip, name, path.read_bytes())
    except sd.SlimError as e:
        if e.code == "bad_sound":
            _bad[(ip, name)] = time.time()
            logger.warning("[slim-voice] %s 음원 %s 거절: %s", ip, name, e.message)
        raise


def sync(ip: str, state: dict) -> str:
    """이 로봇의 음원·안내 설정을 콘솔 설정에 맞춘다. 한 일을 짧게 돌려준다("" = 이미 맞음)."""
    snd = state.get("sound")
    if not isinstance(snd, dict):
        raise VoiceUnsupported()
    d = desired()
    if d is None:
        raise sd.SlimError("no_sound_file", "콘솔에서 고른 음원 파일을 서버에서 찾지 못했습니다")
    voice, path = d
    done = []
    files = list(snd.get("files") or [])
    if voice["sound"] not in files:
        _ensure_file(ip, files, voice["sound"], path)
        done.append(f"음원 {voice['sound']} 올림")
    if not _same(snd.get("voice"), voice):
        sd.set_voice(ip, voice)
        done.append(f"안내 {'켬' if voice['enabled'] else '끔'}·음량 {voice['volume']}·{voice['interval_s']:g}초")
    if done:
        logger.info("[slim-voice] %s %s", ip, ", ".join(done))
    return ", ".join(done)


def maybe_sync(ip: str, state: Optional[dict]) -> None:
    """상태 폴러가 /rcs/state 를 받을 때마다 부른다. 필요할 때만 로봇에 보낸다. 예외를 밖으로 내지 않는다."""
    if not state or not isinstance(state.get("sound"), dict):
        return
    now = time.time()
    with _lock:
        gen = _gen
        seen = _seen.get(ip)
    if seen and seen[0] == gen and now - seen[1] < CHECK_SEC:
        return
    try:
        sync(ip, state)
        with _lock:
            _seen[ip] = (gen, now)
    except sd.SlimError as e:
        # 다음 CHECK_SEC 에 다시 — 매 폴링(0.5초)마다 올리려 들지 않게 시각은 남긴다
        with _lock:
            _seen[ip] = (gen - 1, now)
        logger.warning("[slim-voice] %s 맞추기 실패 [%s] %s", ip, e.code, e.message)


def preview(ip: str, volume: Optional[int] = None) -> str:
    """콘솔 [미리듣기] — 고른 음원을 한 번 재생. 음원이 없으면 먼저 올린다."""
    state = sd.get_state(ip)
    if state is None:
        raise sd.SlimUnreachable("로봇 상태를 받지 못했습니다")
    snd = state.get("sound")
    if not isinstance(snd, dict):
        raise VoiceUnsupported()
    d = desired()
    if d is None:
        raise sd.SlimError("no_sound_file", "콘솔에서 고른 음원 파일을 서버에서 찾지 못했습니다")
    voice, path = d
    _ensure_file(ip, list(snd.get("files") or []), voice["sound"], path)
    sd.play_sound(ip, voice["sound"], int(volume if volume is not None else voice["volume"]))
    return voice["sound"]


def stop(ip: str) -> None:
    sd.stop_sound(ip)
