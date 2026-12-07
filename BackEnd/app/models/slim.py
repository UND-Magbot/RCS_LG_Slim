"""slim AMR 전용 표 — 관제 맵 ↔ 로봇 지도 연결, POI 버전 (docs/13 §4)

왜 기존 표(robot_maps)에 칸을 더하지 않고 새 표인가
  운영 서버는 기동 때 `Base.metadata.create_all` 만 돈다. create_all 은 **없는 표는 만들지만
  있는 표에 칸을 더하지 않는다.** 새 표로 두면 서버 PC 에서 SQL 을 손으로 돌릴 일이 없다.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.sql import func

from app.database import Base


class SlimMapLink(Base):
    """관제 맵(robot_maps.id) 하나 = 로봇 SLAM 지도 이름 하나.

    robot_map_name  로봇 `/rcs/state` 의 `map`. POI 좌표는 이 지도 기준이다.
                    처음 [POI 동기화] 때 로봇의 현재 지도로 정해지고, 다르면 동기화를 거절한다
                    (다시 맵핑하면 좌표계가 바뀌므로 POI 를 다시 찍어야 한다 — docs/13 §4-3).
    poi_version     POI 를 저장할 때마다 1씩 올린다. 로봇에 보내는 version 문자열은
                    `m<map_id>-v<poi_version>` — 로봇 `/rcs/state.poi_version` 과 비교해 다르면 다시 보낸다.
    """
    __tablename__ = "slim_map_links"

    map_id = Column(Integer, ForeignKey("robot_maps.id", ondelete="CASCADE"), primary_key=True)
    robot_map_name = Column(String(200), nullable=True, index=True)
    poi_version = Column(Integer, nullable=False, default=1)
    last_sync_at = Column(DateTime, nullable=True)
    last_sync_ip = Column(String(64), nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)


class SlimMapBundle(Base):
    """관제가 원본으로 가진 로봇 지도 묶음 (docs/13 §4-3, 결정 7 개정 — 지도 원본 = 관제).

    name     로봇 지도 이름(= slim_map_links.robot_map_name). 한 번 쓴 이름은 다시 쓰지 않는다
    sha256   묶음 *내용*의 지문(slim_driver.bundle_sha256). 로봇 `GET /rcs/maps` 의 값과 같으면 보내지 않는다
    path     묶음 zip 경로(BackEnd/data/slim_maps/ 아래, 웹으로 내보내지 않는 곳)
    """
    __tablename__ = "slim_map_bundles"

    name = Column(String(100), primary_key=True)
    sha256 = Column(String(64), nullable=False)
    path = Column(String(500), nullable=False)
    bytes = Column(Integer, nullable=False, default=0)
    source_ip = Column(String(64), nullable=True)      # 어느 로봇이 맵핑했나
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
