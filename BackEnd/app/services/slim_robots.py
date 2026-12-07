"""이 로봇이 slim AMR 인가 — 관제가 slim 경로와 AutoXing 경로를 가르는 단일 기준

판별: DB `robots.model` 에 'slim' 또는 'und_amr' 가 들어 있으면 slim.
  - slim 로봇의 `/device/info` 모델명은 `und_amr_v1` 이다(2026-12-07 측정)
  - 로봇 등록 화면에서 모델을 'slim' 으로 적어도 된다

전환 기간(docs/13 · CLAUDE.md §3)에는 AutoXing 코드가 남아 있다. 이 함수가 False 인 로봇은
종전 AutoXing 경로를 그대로 탄다 — 전환이 끝나면(4단계) 분기를 걷어낸다.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

SLIM_MODEL_KEYS = ("slim", "und_amr")
_CACHE_TTL = 30.0

_lock = threading.Lock()
_cache: dict[str, tuple[float, bool]] = {}   # ip → (조회 시각, slim 여부)


def is_slim_model(model: Optional[str]) -> bool:
    m = (model or "").lower()
    return any(k in m for k in SLIM_MODEL_KEYS)


def _lookup(ips: list[str]) -> dict[str, bool]:
    from app.database import SessionLocal
    from app.models.robot import Robot
    db = SessionLocal()
    try:
        rows = db.query(Robot.ip_address, Robot.model) \
                 .filter(Robot.ip_address.in_(ips), Robot.is_active == True).all()  # noqa: E712
    finally:
        db.close()
    found = {ip: is_slim_model(model) for ip, model in rows}
    return {ip: found.get(ip, False) for ip in ips}


def slim_ip_set(ips: Iterable[str]) -> set[str]:
    """주어진 IP 중 slim 로봇인 것. DB 조회는 30초 캐시."""
    ips = [ip for ip in ips if ip]
    now = time.time()
    out: set[str] = set()
    todo: list[str] = []
    with _lock:
        for ip in ips:
            e = _cache.get(ip)
            if e and now - e[0] < _CACHE_TTL:
                if e[1]:
                    out.add(ip)
            else:
                todo.append(ip)
    if todo:
        try:
            res = _lookup(todo)
        except Exception as e:
            # 판별 실패로 AutoXing 명령이 slim 에 나가는 쪽이 더 위험하다 — 그러나 DB 가 죽었으면
            # 배차 자체가 안 되므로 여기서는 기록만 하고 AutoXing 으로 둔다(종전 동작)
            logger.warning(f"[slim] 로봇 모델 조회 실패 — AutoXing 으로 간주: {e}")
            return out
        with _lock:
            for ip, slim in res.items():
                _cache[ip] = (now, slim)
                if slim:
                    out.add(ip)
    return out


def is_slim_ip(ip: Optional[str]) -> bool:
    return bool(ip) and ip in slim_ip_set([ip])


def forget(ip: Optional[str] = None) -> None:
    """로봇 등록·수정 뒤 캐시를 비운다."""
    with _lock:
        if ip is None:
            _cache.clear()
        else:
            _cache.pop(ip, None)
