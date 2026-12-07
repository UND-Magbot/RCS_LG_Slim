"use client";

import { useEffect, useRef, useState, useCallback } from "react";
import { TopBar } from "../components/shell/TopBar";
import { SideNav, defaultNavItems } from "../components/shell/SideNav";
import { MapTopBar } from "../components/ui/map/MapTopBar";
import { MapCanvas } from "../components/ui/map/MapCanvas";
import { MapToolbarTop } from "../components/ui/map/MapToolbarTop";
import { MapFloatingPanel } from "../components/ui/map/MapFloatingPanel";
import { RobotConnectModal } from "../components/ui/map/RobotConnectModal";
import { MappingSetupModal } from "../components/ui/map/MappingSetupModal";
import { MapSyncModal } from "../components/ui/map/MapSyncModal";
import { MapRelocalizeModal } from "../components/ui/map/MapRelocalizeModal";
import { POIEditPopup } from "../components/ui/map/POIEditPopup";
import { SlimMapModal } from "../components/ui/map/SlimMapModal";
import { LineDirectionPopup } from "../components/ui/map/LineDirectionPopup";
import { LineEditPopup } from "../components/ui/map/LineEditPopup";
import type {
  MapTool,
  POI,
  POIType,
  PathLine,
  PolygonShape,
  LineDirection,
  ConnectedRobot,
  RobotPose,
  MapMeta,
} from "@/lib/types/map";
import { apiFetch } from "@/lib/api";
import {
  offsetPolyline, ribbon, corridorWalls, snapAngle,
  openWallsAtTargets, WORK_POINT_MAX_DIST_M,
} from "@/lib/geometry";
import {
  getStoredBusiness, getStoredArea, setStoredBusiness, setStoredArea,
} from "@/lib/util/selectedScope";
import { ConfirmModal } from "../components/ui/robots/ConfirmModal";
import { makeGrid, polygonsToCells, strokeToCells, cellsToRects, rectToPoints } from "@/lib/freespaceGrid";
import { useAlert } from "@/lib/context/AlertContext";
import "./map.css";

type BusinessItem = {
  business_id: number;
  name: string;
};

type AreaItem = {
  area_id: number;
  name: string;
  is_main_floor?: boolean;
};

type MapItem = {
  id: number;
  name: string | null;
  image_url: string | null;
  mapping_id: number | null;
  state: string | null;
  grid_origin_x: number;
  grid_origin_y: number;
  grid_resolution: number;
  /** slim 로봇 지도에 연결된 맵이면 그 지도 이름 (slim_map_links) */
  slim_map?: string | null;
};

function formatDateTime() {
  const now = new Date();
  const yyyy = now.getFullYear();
  const mm = String(now.getMonth() + 1).padStart(2, "0");
  const dd = String(now.getDate()).padStart(2, "0");
  const hh = String(now.getHours()).padStart(2, "0");
  const min = String(now.getMinutes()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd} ${hh}:${min}`;
}

let nextId = 1;
function generateId(prefix: string) {
  return `${prefix}-${nextId++}`;
}

/** DB에서 불러온 ID들("poi-123" 등)과 충돌하지 않도록 nextId를 갱신 */
function syncNextId(ids: string[]) {
  for (const id of ids) {
    const num = parseInt(id.split("-")[1] ?? "0", 10);
    if (num >= nextId) nextId = num + 1;
  }
}

// POI 타입별 자동 이름 prefix
const POI_NAME_PREFIX: Record<string, string> = {
  charging: "C",
  jack: "J",
  standby: "R",   // Rack 위치
  waypoint: "W",  // Waypoint
};

/** 같은 타입의 기존 POI 이름에서 'PrefixN' 패턴을 찾아 max+1 번호의 이름을 생성. */
function nextPoiName(pois: POI[], type: POIType): string {
  const prefix = POI_NAME_PREFIX[type] || "P";
  const re = new RegExp(`^${prefix}(\\d+)$`);
  let maxN = 0;
  for (const p of pois) {
    if (p.type !== type) continue;
    const m = p.name?.match(re);
    if (m) {
      const n = parseInt(m[1], 10);
      if (n > maxN) maxN = n;
    }
  }
  return `${prefix}${maxN + 1}`;
}

export default function MapPage() {
  const [navCollapsed, setNavCollapsed] = useState(true);
  const [currentDateTime, setCurrentDateTime] = useState(formatDateTime);
  // Map state
  const [pois, setPois] = useState<POI[]>([]);
  const [lines, setLines] = useState<PathLine[]>([]);
  const [polygons, setPolygons] = useState<PolygonShape[]>([]);
  const [activeTool, setActiveTool] = useState<MapTool>("select");
  const [selectedPOI, setSelectedPOI] = useState<string | null>(null);
  const [lineStartPOI, setLineStartPOI] = useState<string | null>(null);
  const [polygonPoints, setPolygonPoints] = useState<{ x: number; y: number }[]>([]);
  // 조명 노이즈 구역 — 첫 번째로 찍은 모서리 (두 번째 클릭에서 사각형 완성)
  const [spotCorner, setSpotCorner] = useState<{ x: number; y: number } | null>(null);

  // Zoom/Pan/Rotation
  const [zoom, setZoom] = useState(1);
  const [offset, setOffset] = useState({ x: 0, y: 0 });
  const [rotation, setRotation] = useState(0);
  const canvasWrapRef = useRef<HTMLDivElement>(null);
  const offsetInitialized = useRef(false);
  const initialLoadRef = useRef(true);

  // Center the map on first render
  useEffect(() => {
    if (offsetInitialized.current) return;
    const el = canvasWrapRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      setOffset({ x: rect.width / 2, y: rect.height / 2 });
      offsetInitialized.current = true;
    }
  });

  // UI state
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [floatingPanelOpen, setFloatingPanelOpen] = useState(true);
  const [connectModalOpen, setConnectModalOpen] = useState(false);
  const [syncModalOpen, setSyncModalOpen] = useState(false);
  const [relocalizeModalOpen, setRelocalizeModalOpen] = useState(false);
  const [deleteConfirmOpen, setDeleteConfirmOpen] = useState(false);
  const [connectedRobot, setConnectedRobot] = useState<ConnectedRobot>(null);

  // Mapping flow
  const [mappingSetupOpen, setMappingSetupOpen] = useState(false);
  const [mappingBusinessId, setMappingBusinessId] = useState<number | null>(null);
  const [mappingAreaId, setMappingAreaId] = useState("");
  const [mappingAreaName, setMappingAreaName] = useState("");

  // Popups
  const [editingPOI, setEditingPOI] = useState<POI | null>(null);
  const [pendingPOIId, setPendingPOIId] = useState<string | null>(null);
  const [deletePOITarget, setDeletePOITarget] = useState<POI | null>(null);
  const [editingLine, setEditingLine] = useState<PathLine | null>(null);
  const [lineDirectionPopup, setLineDirectionPopup] = useState<{
    fromId: string;
    toId: string;
    position: { x: number; y: number };
  } | null>(null);

  // Selectors
  const [businesses, setBusinesses] = useState<BusinessItem[]>([]);
  const [selectedBusiness, setSelectedBusiness] = useState("");
  const [areas, setAreas] = useState<AreaItem[]>([]);
  const [selectedArea, setSelectedArea] = useState("");
  const [areaMaps, setAreaMaps] = useState<MapItem[]>([]);
  const [mapsReloadKey, setMapsReloadKey] = useState(0);   // slim 지도 가져오기 뒤 맵 목록 다시 읽기
  const [slimMapOpen, setSlimMapOpen] = useState(false);
  const [selectedMapId, setSelectedMapId] = useState<number | null>(null);
  // 지금 맵이 slim 로봇 지도에 연결된 맵인가 — [POI 동기화] 를 AutoXing 매핑 없이도 켠다
  const selectedSlimMap = areaMaps.find((m) => m.id === selectedMapId)?.slim_map ?? null;
  const [selectedMappingId, setSelectedMappingId] = useState<number | null>(null);
  const [mapImageUrl, setMapImageUrl] = useState<string | null>(null);
  const [mapMeta, setMapMeta] = useState<MapMeta>(null);

  // Robot pose (real-time)
  const [robotPose, setRobotPose] = useState<RobotPose>(null);
  const poseWsRef = useRef<WebSocket | null>(null);
  const vwPointsRef = useRef<{ x: number; y: number }[]>([]);
  // 가상벽 그리기 옵션 — 실제 벽에서 몇 m 띄울지, 어느 쪽으로, 벽에 스냅할지
  const [vwOffsetM, setVwOffsetM] = useState(0.2);
  const [vwSide, setVwSide] = useState<"left" | "right">("left");
  const [vwSnap, setVwSnap] = useState(true);
  // 통로 모드 — 한 줄만 그리면 평행한 벽 2줄이 자동 생성된다 (폭이 수학적으로 정확)
  const [vwMode, setVwMode] = useState<"line" | "corridor">("corridor");
  const [vwWidthM, setVwWidthM] = useState(1.2);
  const [vwBase, setVwBase] = useState<"wall" | "center">("wall");
  const [vwAngleSnap, setVwAngleSnap] = useState(true);
  // 작업지점(R/J) 앞은 벽을 끊어 출입구를 낸다 — 안 뚫으면 로봇이 랙에 들어갈 수 없다
  const [vwAutoGap, setVwAutoGap] = useState(true);
  const [vwGapM, setVwGapM] = useState(1.4);
  const [vwTempPoints, setVwTempPoints] = useState<{ x: number; y: number }[]>([]);
  const [mapImageSize, setMapImageSize] = useState<{ w: number; h: number } | null>(null);

  const { showAlert, showInfo } = useAlert();

  // Undo history
  const [history, setHistory] = useState<{
    pois: POI[];
    lines: PathLine[];
    polygons: PolygonShape[];
  }[]>([]);

  useEffect(() => {
    const timer = setInterval(() => setCurrentDateTime(formatDateTime()), 1000);
    return () => clearInterval(timer);
  }, []);

  // Esc 키 → select 모드로 복귀
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setActiveTool("select");
        setSelectedPOI(null);
        setEditingPOI(null);
        setEditingLine(null);
        setLineStartPOI(null);
        setLineDirectionPopup(null);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, []);

  // 마지막 선택 사업장·영역을 다른 페이지와 공유
  useEffect(() => { setStoredBusiness(selectedBusiness); }, [selectedBusiness]);
  useEffect(() => { setStoredArea(selectedArea); }, [selectedArea]);

  // 사업장 목록 로드 — 백엔드 적용 default 영역 우선, 없으면 stored, 없으면 첫 번째
  useEffect(() => {
    Promise.all([
      apiFetch<{ total: number; items: BusinessItem[] }>("/api/map/businesses"),
      fetch(`${process.env.NEXT_PUBLIC_API_URL}/api/map/default-area`)
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null) as Promise<{ area_id: number | null; business_id: number | null } | null>,
    ])
      .then(([data, defaultArea]) => {
        setBusinesses(data.items);
        if (!selectedBusiness && data.items.length > 0) {
          // 1) 백엔드의 default 영역에 매칭되는 사업장 우선
          let target: BusinessItem | undefined;
          if (defaultArea?.business_id != null) {
            target = data.items.find((b) => b.business_id === defaultArea.business_id);
          }
          // 2) localStorage 사업장
          if (!target) {
            const stored = getStoredBusiness();
            if (stored) target = data.items.find((b) => String(b.business_id) === stored);
          }
          // 3) 첫 번째
          if (!target) target = data.items[0];
          setSelectedBusiness(String(target.business_id));
          // default 영역도 stored 에 미리 반영 → 영역 useEffect 가 그 값을 우선 선택
          if (defaultArea?.area_id != null) {
            setStoredArea(String(defaultArea.area_id));
          }
        }
      })
      .catch((err) => {
        console.error("[사업장 목록 로드 실패]", err);
        showAlert({ title: "알림", message: "사업장 목록을 불러오는 데 실패했습니다.", errorCode: "MAP-001", errorType: "map", source: "맵 관리 > 초기 로드", description: "MapPage — 사업장 목록 로드" });
      });
  }, []);

  // Business 변경 시 영역 목록 로드
  useEffect(() => {
    if (!selectedBusiness) {
      setAreas([]);
      setSelectedArea("");
      setAreaMaps([]);
      setMapImageUrl(null);
      return;
    }
    setAreaMaps([]);
    setMapImageUrl(null);
    apiFetch<{ total: number; items: AreaItem[] }>(
      `/api/map/businesses/${selectedBusiness}/areas`
    )
      .then((data) => {
        setAreas(data.items);
        if (data.items.length > 0) {
          // 마지막 사용 영역 우선, 없으면 가장 최근 추가된 영역(맨 마지막 row)
          const stored = getStoredArea();
          const found = stored
            ? data.items.find((a) => String(a.area_id) === stored)
            : null;
          setSelectedArea(String((found ?? data.items[data.items.length - 1]).area_id));
        } else {
          setSelectedArea("");
        }
      })
      .catch((err) => {
        console.error("[영역 목록 로드 실패]", err);
        showAlert({ title: "알림", message: "영역 목록을 불러오는 데 실패했습니다.", errorCode: "MAP-002", errorType: "map", source: "맵 관리 > 초기 로드", description: "MapPage — 영역 목록 로드" });
        setAreas([]);
      });
  }, [selectedBusiness]);

  // Area 변경 시 맵 목록 로드 및 첫 번째 맵 이미지 표시
  useEffect(() => {
    if (!selectedArea) {
      setAreaMaps([]);
      setSelectedMapId(null);
      setSelectedMappingId(null);
      setMapImageUrl(null);
      setMapMeta(null);
      setPois([]);
      setLines([]);
      return;
    }
    apiFetch<{ total: number; items: MapItem[] }>(
      `/api/map/areas/${selectedArea}/maps`
    )
      .then((data) => {
        setAreaMaps(data.items);
        // 백엔드가 id.desc() 정렬 — 첫 번째가 최신 맵
        if (data.items.length > 0 && data.items[0].image_url) {
          const map = data.items[0];
          setSelectedMapId(map.id);
          setSelectedMappingId(map.mapping_id);
          const imgUrl = map.image_url!;
          if (imgUrl.startsWith("/static/")) {
            setMapImageUrl(`${process.env.NEXT_PUBLIC_API_URL}${imgUrl}`);
          } else {
            setMapImageUrl(`${process.env.NEXT_PUBLIC_API_URL}/api/map/proxy-image?url=${encodeURIComponent(imgUrl)}`);
          }
          setMapMeta({
            grid_origin_x: map.grid_origin_x,
            grid_origin_y: map.grid_origin_y,
            grid_resolution: map.grid_resolution,
          });
          // 저장된 POI·라인 로드
          apiFetch<{ pois: any[]; lines: any[]; polygons?: any[] }>(
            `/api/map/maps/${map.id}/elements`
          )
            .then((elems) => {
              const loadedPois = elems.pois.map((p: any) => ({
                id: p.id,
                x: p.x,
                y: p.y,
                name: p.name,
                type: p.type,
                phoneNumber: p.phoneNumber ?? undefined,
                angle: p.angle ?? undefined,
                loadType: p.loadType ?? undefined,
                robotSns: p.robotSns ?? undefined,
                address: p.address ?? undefined,
                dockingRadius: p.dockingRadius ?? undefined,
                rackSize: p.rackSize ?? undefined,
              }));
              const loadedLines = elems.lines.map((l: any) => ({
                id: l.id,
                fromId: l.fromId,
                toId: l.toId,
                direction: l.direction,
                lineType: l.lineType,
                controlPoints: l.controlPoints ?? undefined,
              }));
              const loadedPolygons = (elems.polygons || []).map((pg: any) => ({
                id: pg.id,
                name: pg.name,
                shapeType: pg.shapeType ?? "polygon",
                points: pg.points ?? [],
              }));
              setPois(loadedPois);
              setLines(loadedLines);
              setPolygons(loadedPolygons);
              syncNextId([
                ...loadedPois.map((p: any) => p.id),
                ...loadedLines.map((l: any) => l.id),
                ...loadedPolygons.map((pg: any) => pg.id),
              ]);
            })
            .catch((err) => {
              console.error("[맵 요소 로드 실패]", err);
              showAlert({ title: "알림", message: "맵 요소(POI·라인)를 불러오는 데 실패했습니다.", errorCode: "MAP-004", errorType: "map", source: "맵 관리 > 초기 로드", description: "MapPage — 맵 요소 로드" });
              setPois([]);
              setLines([]);
            });
        } else {
          setSelectedMapId(null);
          setSelectedMappingId(null);
          setMapImageUrl(null);
          setMapMeta(null);
          setPois([]);
          setLines([]);
        }
      })
      .catch((err) => {
        console.error("[맵 목록 로드 실패]", err);
        showAlert({ title: "알림", message: "맵 목록을 불러오는 데 실패했습니다.", errorCode: "MAP-003", errorType: "map", source: "맵 관리 > 초기 로드", description: "MapPage — 맵 목록 로드" });
        setAreaMaps([]);
        setSelectedMapId(null);
        setSelectedMappingId(null);
        setMapImageUrl(null);
        setMapMeta(null);
        setPois([]);
        setLines([]);
      });
  }, [selectedArea, mapsReloadKey]);

  // ── 로봇 실시간 위치 WS 연결 ──
  useEffect(() => {
    // 기존 WS 정리
    if (poseWsRef.current) {
      poseWsRef.current.close();
      poseWsRef.current = null;
    }
    setRobotPose(null);

    if (!connectedRobot) return;

    // NEXT_PUBLIC_API_URL 이 비어 있으면(= 백엔드가 이 화면을 직접 서빙하는 정적 빌드)
    // 지금 접속 중인 주소를 그대로 쓴다. 서버 IP 를 빌드에 박지 않아야
    // 사내망·포트포워딩 어느 경로로 열어도 WebSocket 이 같은 곳으로 붙는다.
    const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "";
    const wsBase = API_URL
      ? API_URL.replace(/^http/, "ws")
      : `${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}`;
    const wsUrl = `${wsBase}/api/map/ws/${connectedRobot.ip}?topics=/tracked_pose`;
    const ws = new WebSocket(wsUrl);
    poseWsRef.current = ws;

    ws.onmessage = (e) => {
      try {
        const msg = JSON.parse(e.data);
        if (msg.topic === "/tracked_pose" && msg.pos) {
          setRobotPose({ pos: msg.pos, ori: msg.ori ?? 0 });
        }
      } catch {
        // ignore
      }
    };
    ws.onerror = () => {
      console.error("[PoseWS] 로봇 위치 WebSocket 연결 오류");
    };
    ws.onclose = (ev) => {
      console.log("[PoseWS] 연결 종료", ev.code, ev.reason);
      if (ev.code !== 1000 && ev.code !== 1005) {
        console.warn("[PoseWS] 비정상 종료 — 로봇 위치 수신이 중단되었습니다.");
      }
    };

    return () => {
      ws.close();
      poseWsRef.current = null;
    };
  }, [connectedRobot]);

  const pushHistory = useCallback(() => {
    setHistory((prev) => [
      ...prev.slice(-19),
      {
        pois: pois.map((p) => ({ ...p })),
        lines: lines.map((l) => ({ ...l })),
        polygons: polygons.map((p) => ({ ...p, points: [...p.points] })),
      },
    ]);
  }, [pois, lines, polygons]);

  // ── 장애물 지우개 (2026-11-25) ──
  //   문지른 자리를 10 cm 칸으로 기록 → 붙은 칸을 직사각형 몇 개로 합쳐 장애물 지우기 구역(freespace)으로 둔다.
  //   [POI 동기화] 때 로봇에 regionType 12 로 가고, 로봇은 그 안의 맵 장애물을 없는 것으로 본다.
  //   맵 PNG 는 고치지 않으므로 원본 영역으로 다시 동기화하면 원래대로 돌아간다.
  const [eraserSizeM, setEraserSizeM] = useState(0.4);      // 붓 지름 (m)
  const handleEraseStroke = useCallback(
    (points: { x: number; y: number }[], mode: "erase" | "restore") => {
      if (!mapMeta || !mapImageSize || mapMeta.grid_resolution <= 0 || points.length === 0) return;
      const g = makeGrid(mapMeta.grid_resolution, mapImageSize.w, mapImageSize.h);
      const free = polygons.filter((p) => p.shapeType === "freespace");
      const cells = polygonsToCells(free, g);
      const stroke = strokeToCells(points, eraserSizeM / 2 / mapMeta.grid_resolution, g);
      const before = cells.size;
      stroke.forEach((k) => (mode === "erase" ? cells.add(k) : cells.delete(k)));
      if (cells.size === before && mode === "erase") return;     // 이미 지운 곳만 문질렀으면 그대로
      if (mode === "restore" && free.length === 0) return;
      pushHistory();                                              // 되돌리기 = 문지르기 한 번 단위
      const rects = cellsToRects(cells);
      const others = polygons.filter((p) => p.shapeType !== "freespace");
      setPolygons([
        ...others,
        ...rects.map((r, i) => ({
          id: generateId("polygon"),
          points: rectToPoints(r, g),
          name: `FREE${i + 1}`,
          shapeType: "freespace",
        } as PolygonShape)),
      ]);
    },
    [mapMeta, mapImageSize, polygons, eraserSizeM, pushHistory]
  );

  const handleUndo = useCallback(() => {
    setHistory((prev) => {
      if (prev.length === 0) return prev;
      const last = prev[prev.length - 1];
      setPois(last.pois);
      setLines(last.lines);
      setPolygons(last.polygons);
      return prev.slice(0, -1);
    });
  }, []);

  const handleFullscreen = useCallback(() => {
    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen().catch(() => {});
      setIsFullscreen(true);
    } else {
      document.exitFullscreen().catch(() => {});
      setIsFullscreen(false);
    }
  }, []);

  // ── Canvas Click Handler ──
  const handleCanvasClick = useCallback(
    (x: number, y: number) => {
      if (activeTool === "point") {
        // 기존 POI 위 클릭 시 새 POI 생성 방지
        const hitPOI = pois.find(
          (p) => Math.abs(p.x - x) < 15 / zoom && Math.abs(p.y - y) < 15 / zoom
        );
        if (hitPOI) {
          setSelectedPOI(hitPOI.id);
          setEditingPOI(hitPOI);
          return;
        }
        pushHistory();
        const newPOI: POI = {
          id: generateId("poi"),
          x,
          y,
          name: nextPoiName(pois, "waypoint"),
          type: "waypoint",
        };
        setPois((prev) => [...prev, newPOI]);
        setEditingPOI(newPOI);
        setSelectedPOI(newPOI.id);
        setPendingPOIId(newPOI.id);
      } else if (activeTool === "jackPoint") {
        const hitPOI = pois.find(
          (p) => Math.abs(p.x - x) < 15 / zoom && Math.abs(p.y - y) < 15 / zoom
        );
        if (hitPOI) {
          setSelectedPOI(hitPOI.id);
          setEditingPOI(hitPOI);
          return;
        }
        pushHistory();
        const newPOI: POI = {
          id: generateId("poi"),
          x,
          y,
          name: nextPoiName(pois, "jack"),
          type: "jack",
          rackSize: "S600",
        };
        setPois((prev) => [...prev, newPOI]);
        setEditingPOI(newPOI);
        setSelectedPOI(newPOI.id);
        setPendingPOIId(newPOI.id);
      } else if ((activeTool === "line" || activeTool === "curveLine") && lineStartPOI) {
        // 기존 POI 클릭 시 그대로 연결, 빈 캔버스 클릭 시 새 POI 생성 후 연결
        const hitPOI = pois.find(
          (p) => Math.abs(p.x - x) < 15 / zoom && Math.abs(p.y - y) < 15 / zoom
        );

        let toId: string;
        let toX: number;
        let toY: number;
        if (hitPOI) {
          toId = hitPOI.id;
          toX = hitPOI.x;
          toY = hitPOI.y;
        } else {
          pushHistory();
          const newPOI: POI = {
            id: generateId("poi"),
            x,
            y,
            name: nextPoiName(pois, "waypoint"),
            type: "waypoint",
          };
          setPois((prev) => [...prev, newPOI]);
          toId = newPOI.id;
          toX = x;
          toY = y;
        }

        const from = pois.find((p) => p.id === lineStartPOI);
        if (from) {
          setLineDirectionPopup({
            fromId: lineStartPOI,
            toId,
            position: {
              x: ((from.x + toX) / 2) * zoom + offset.x,
              y: ((from.y + toY) / 2) * zoom + offset.y,
            },
          });
        }
      } else if (activeTool === "firewall") {
        // 방화벽: 기존 두 점 클릭 → 라인 방식
        if (!lineStartPOI) {
          pushHistory();
          const fwCount = pois.filter((p) => p.type === "firewall").length;
          const newPOI: POI = {
            id: generateId("poi"),
            x, y,
            name: `FW${fwCount + 1}`,
            type: "firewall",
          };
          setPois((prev) => [...prev, newPOI]);
          setLineStartPOI(newPOI.id);
        } else {
          pushHistory();
          const fwCount = pois.filter((p) => p.type === "firewall").length;
          const newPOI: POI = {
            id: generateId("poi"),
            x, y,
            name: `FW${fwCount + 1}`,
            type: "firewall",
          };
          const newLine: PathLine = {
            id: generateId("line"),
            fromId: lineStartPOI,
            toId: newPOI.id,
            direction: "bidirectional",
            lineType: "firewall",
          };
          setPois((prev) => [...prev, newPOI]);
          setLines((prev) => [...prev, newLine]);
          setLineStartPOI(null);
        }
      } else if (activeTool === "virtualwall") {
        // 가상벽: 클릭할 때마다 점 추가 → 더블클릭으로 종료 (handleCanvasDoubleClick)
        // 같은 자리를 두 번 찍는 것(더블클릭의 두 번째 클릭)은 무시한다.
        const last = vwPointsRef.current[vwPointsRef.current.length - 1];
        if (last && Math.abs(last.x - x) < 3 / zoom && Math.abs(last.y - y) < 3 / zoom) return;
        const snapped = vwAngleSnap ? snapAngle(vwPointsRef.current, { x, y }) : { x, y };
        x = snapped.x; y = snapped.y;
        vwPointsRef.current.push({ x, y });
        setVwTempPoints([...vwPointsRef.current]);
        // 벽 스냅 — 클릭 지점 근처의 실제 벽을 백엔드에서 찾아 그 자리로 당긴다
        if (vwSnap && selectedMapId && mapMeta) {
          const w = svgToWorld(x, y);
          if (w) {
            apiFetch(
              `/api/map/maps/${selectedMapId}/snap-wall?x=${w.worldX}&y=${w.worldY}&radius=0.5`
            ).then((r: any) => {
              if (!r?.found) return;
              const sp = worldToSvg(r.x, r.y);
              if (!sp) return;
              const idx = vwPointsRef.current.findIndex(
                (q) => Math.abs(q.x - x) < 1e-6 && Math.abs(q.y - y) < 1e-6
              );
              if (idx < 0) return;
              // 벽 스냅 결과를 그대로 쓰면 각도 스냅이 무효가 되고, 그 틀어진 방향이
              // 다음 구간의 기준이 되어 오차가 누적된다.
              // → 각도 스냅이 켜져 있으면 '직전 점에서 각도 방향으로 낸 직선'에 정사영한다.
              //   벽까지의 거리는 살리면서 각도는 정확히 유지된다.
              let fixed = sp;
              if (vwAngleSnap && idx > 0) {
                const prev = vwPointsRef.current[idx - 1];
                const dx = x - prev.x;
                const dy = y - prev.y;
                const n = Math.hypot(dx, dy);
                if (n > 1e-6) {
                  const ux = dx / n;
                  const uy = dy / n;
                  const t = (sp.x - prev.x) * ux + (sp.y - prev.y) * uy;
                  fixed = { x: prev.x + ux * t, y: prev.y + uy * t };
                }
              }
              vwPointsRef.current[idx] = fixed;
              setVwTempPoints([...vwPointsRef.current]);
            }).catch(() => {});
          }
        }
      } else if (activeTool === "polygon") {
        setPolygonPoints((prev) => [...prev, { x, y }]);
      } else if (activeTool === "spotlight") {
        // 조명 노이즈 구역 — 두 번 클릭(대각선 두 모서리)으로 사각형.
        //   로봇이 이 안에서 뎁스 카메라를 끄므로(라이다만 동작) 노이즈 점만 덮게 작게 그릴 것.
        if (!spotCorner) {
          setSpotCorner({ x, y });
        } else {
          const a = spotCorner;
          if (Math.abs(x - a.x) > 1 && Math.abs(y - a.y) > 1) {
            pushHistory();
            const n = polygons.filter((p) => p.shapeType === "spotlight").length;
            setPolygons((prev) => [...prev, {
              id: generateId("polygon"),
              points: [{ x: a.x, y: a.y }, { x, y: a.y }, { x, y }, { x: a.x, y }],
              name: `SPOT${n + 1}`,
              shapeType: "spotlight",
            } as PolygonShape]);
          }
          setSpotCorner(null);
        }
      }
    },
    // 스냅 토글이 즉시 반영되도록 관련 state 를 의존성에 넣는다.
    // svgToWorld/worldToSvg 는 이 아래에서 선언되므로 여기 넣으면 TDZ 로 터진다 — 넣지 말 것.
    [activeTool, pois.length, pushHistory, lineStartPOI, pois, zoom, offset,
     vwAngleSnap, vwSnap, selectedMapId, mapMeta, spotCorner, polygons]
  );

  // ── POI Click Handler ──
  const handlePOIClick = useCallback(
    (id: string) => {
      if (activeTool === "del") {
        const target = pois.find((p) => p.id === id);
        if (!target) return;
        setDeletePOITarget(target);
        return;
      }

      if (activeTool === "firewall") {
        if (!lineStartPOI) {
          setLineStartPOI(id);
        } else if (lineStartPOI !== id) {
          pushHistory();
          const newLine: PathLine = {
            id: generateId("line"),
            fromId: lineStartPOI,
            toId: id,
            direction: "bidirectional",
            lineType: "firewall",
          };
          setLines((prev) => [...prev, newLine]);
          setLineStartPOI(null);
        } else {
          setLineStartPOI(null);
        }
        return;
      }

      if (activeTool === "line" || activeTool === "curveLine") {
        if (!lineStartPOI) {
          setLineStartPOI(id);
        } else if (lineStartPOI !== id) {
          // Show direction popup
          const from = pois.find((p) => p.id === lineStartPOI);
          const to = pois.find((p) => p.id === id);
          if (from && to) {
            setLineDirectionPopup({
              fromId: lineStartPOI,
              toId: id,
              position: {
                x: ((from.x + to.x) / 2) * zoom + offset.x,
                y: ((from.y + to.y) / 2) * zoom + offset.y,
              },
            });
          }
        } else {
          setLineStartPOI(null);
        }
        return;
      }

      // Select mode — open edit popup
      if (activeTool === "select") {
        const poi = pois.find((p) => p.id === id);
        if (poi) {
          setSelectedPOI(id);
          setEditingPOI(poi);
        }
      }
    },
    [activeTool, lineStartPOI, pois, zoom, offset, pushHistory]
  );

  // ── Line Click Handler ──
  const handleLineClick = useCallback(
    (id: string) => {
      if (activeTool === "del") {
        pushHistory();
        setLines((prev) => prev.filter((l) => l.id !== id));
        return;
      }
      if (activeTool === "select") {
        const line = lines.find((l) => l.id === id);
        if (line) setEditingLine(line);
      }
    },
    [activeTool, lines, pushHistory]
  );

  // ── Line Edit Handlers ──
  const handleLineUpdate = useCallback(
    (id: string, data: Partial<PathLine>) => {
      pushHistory();
      setLines((prev) =>
        prev.map((l) => (l.id === id ? { ...l, ...data } : l))
      );
    },
    [pushHistory]
  );

  const handleLineDelete = useCallback(
    (id: string) => {
      pushHistory();
      setLines((prev) => prev.filter((l) => l.id !== id));
      setEditingLine(null);
    },
    [pushHistory]
  );

  // ── Polygon Click Handler ──
  const handlePolygonClick = useCallback(
    (id: string) => {
      if (activeTool === "del") {
        pushHistory();
        setPolygons((prev) => prev.filter((p) => p.id !== id));
      }
    },
    [activeTool, pushHistory]
  );

  // ── Line Direction Selection ──
  const handleLineDirectionSelect = useCallback(
    (direction: LineDirection) => {
      if (!lineDirectionPopup) return;
      pushHistory();
      const newLine: PathLine = {
        id: generateId("line"),
        fromId: lineDirectionPopup.fromId,
        toId: lineDirectionPopup.toId,
        direction,
        lineType: activeTool === "curveLine" ? "curve" : "straight",
      };
      setLines((prev) => [...prev, newLine]);
      setLineStartPOI(null);
      setLineDirectionPopup(null);
    },
    [lineDirectionPopup, activeTool, pushHistory]
  );

  // ── POI Edit Handlers ──
  const handlePOIUpdate = useCallback(
    (id: string, data: Partial<POI>) => {
      pushHistory();
      setPois((prev) =>
        prev.map((p) => (p.id === id ? { ...p, ...data } : p))
      );
      setPendingPOIId(null);
      setEditingPOI(null);
      setSelectedPOI(null);
    },
    [pushHistory]
  );

  const handlePOIDelete = useCallback(
    (id: string) => {
      pushHistory();
      setPois((prev) => prev.filter((p) => p.id !== id));
      setLines((prev) =>
        prev.filter((l) => l.fromId !== id && l.toId !== id)
      );
      setEditingPOI(null);
      setSelectedPOI(null);
    },
    [pushHistory]
  );

  // ── Tool Change ──
  const handleToolChange = useCallback((tool: MapTool) => {
    setActiveTool(tool);
    setSelectedPOI(null);
    setEditingPOI(null);
    setLineStartPOI(null);
    setLineDirectionPopup(null);

    setSpotCorner(null);   // 조명 구역 그리던 모서리 취소

    // 가상벽 도구에서 벗어나면 임시 점 초기화
    if (tool !== "virtualwall") {
      vwPointsRef.current = [];
      setVwTempPoints([]);
    }

    // If switching away from polygon, finalize current polygon
    if (tool !== "polygon") {
      setPolygonPoints((prev) => {
        if (prev.length >= 3) {
          const newPolygon: PolygonShape = {
            id: generateId("poly"),
            points: [...prev],
            name: `Wall${polygons.length + 1}`,
          };
          setPolygons((prevPolygons) => [...prevPolygons, newPolygon]);
        }
        return [];
      });
    }

    // currentPos / currentPosJack / chargingPile: immediately create POI at robot position
    if ((tool === "currentPos" || tool === "currentPosJack" || tool === "chargingPile") && robotPose && mapMeta && mapMeta.grid_resolution > 0 && mapImageSize) {
      const isCharging = tool === "chargingPile";
      const isJack = tool === "currentPosJack";

      // 충전소: 로봇 도킹 위치에서 yaw 방향(앞쪽=충전기 반대) 0.2m 앞에 POI 생성
      //         → 도킹 시 로봇이 충전기에 너무 가까이 붙어서 긁는 것 방지
      // 일반/잭킹 POI: 로봇 현재 위치 그대로 사용
      const DOCKING_OFFSET = -0.1;
      const angle = robotPose.ori;
      const worldX = isCharging
        ? robotPose.pos[0] - DOCKING_OFFSET * Math.cos(angle)
        : robotPose.pos[0];
      const worldY = isCharging
        ? robotPose.pos[1] - DOCKING_OFFSET * Math.sin(angle)
        : robotPose.pos[1];

      // 월드 좌표 → SVG 좌표 변환
      const ipx = (worldX - mapMeta.grid_origin_x) / mapMeta.grid_resolution;
      const ipy = mapImageSize.h - (worldY - mapMeta.grid_origin_y) / mapMeta.grid_resolution;
      const svgX = ipx - mapImageSize.w / 2;
      const svgY = ipy - mapImageSize.h / 2;

      let poiType: POI["type"];
      if (isCharging) poiType = "charging";
      else if (isJack) poiType = "jack";
      else poiType = "waypoint";
      const poiName: string = nextPoiName(pois, poiType);

      const newPOI: POI = {
        id: generateId("poi"),
        x: svgX,
        y: svgY,
        name: poiName,
        type: poiType,
        angle,
        ...(poiType === "jack" ? { rackSize: "S600" as const } : {}),
      };
      setPois((prev) => [...prev, newPOI]);
      setEditingPOI(newPOI);
      setSelectedPOI(newPOI.id);
      setActiveTool("select");
    }
  }, [polygons.length, robotPose, mapMeta, mapImageSize, pois.length]);

  // ── Robot Connection ──
  const handleRobotConnect = useCallback((sn: string, name: string, ip: string) => {
    setConnectedRobot({ sn, name, ip });
    setConnectModalOpen(false);
  }, []);

  // ── Zoom Controls ──
  const handleZoomIn = useCallback(() => {
    setZoom((prev) => Math.min(prev * 1.2, 6));
  }, []);

  const handleZoomOut = useCallback(() => {
    setZoom((prev) => Math.max(prev / 1.2, 0.2));
  }, []);

  const handleResetBearing = useCallback(() => {
    setZoom(1);
    setRotation(0);
    const el = canvasWrapRef.current;
    if (el) {
      const rect = el.getBoundingClientRect();
      setOffset({ x: rect.width / 2, y: rect.height / 2 });
    }
  }, []);

  const handleRotateLeft = useCallback(() => {
    setRotation((prev) => prev - 15);
  }, []);

  const handleRotateRight = useCallback(() => {
    setRotation((prev) => prev + 15);
  }, []);

  // ── Clear Map ──
  const [clearMapConfirmOpen, setClearMapConfirmOpen] = useState(false);
  const handleClearMap = useCallback(() => {
    setClearMapConfirmOpen(true);
  }, []);
  const handleClearMapConfirm = useCallback(() => {
    setClearMapConfirmOpen(false);
    pushHistory();
    setPois([]);
    setLines([]);
    setPolygons([]);
    setSelectedPOI(null);
    setEditingPOI(null);
    setLineStartPOI(null);
    setPolygonPoints([]);
  }, [pushHistory]);

  // ── SVG 좌표 → 로봇 물리계(월드) 좌표 변환 ──
  const svgToWorld = useCallback(
    (svgX: number, svgY: number): { worldX: number; worldY: number } | null => {
      if (!mapMeta || !mapImageSize || mapMeta.grid_resolution <= 0) return null;
      const ipx = svgX + mapImageSize.w / 2;
      const ipy = svgY + mapImageSize.h / 2;
      return {
        worldX: ipx * mapMeta.grid_resolution + mapMeta.grid_origin_x,
        worldY: (mapImageSize.h - ipy) * mapMeta.grid_resolution + mapMeta.grid_origin_y,
      };
    },
    [mapMeta, mapImageSize]
  );

  // ── 월드 좌표 → SVG 좌표 (svgToWorld 의 역) ──
  const worldToSvg = useCallback(
    (worldX: number, worldY: number): { x: number; y: number } | null => {
      if (!mapMeta || !mapImageSize || mapMeta.grid_resolution <= 0) return null;
      const ipx = (worldX - mapMeta.grid_origin_x) / mapMeta.grid_resolution;
      const ipy = mapImageSize.h - (worldY - mapMeta.grid_origin_y) / mapMeta.grid_resolution;
      return { x: ipx - mapImageSize.w / 2, y: ipy - mapImageSize.h / 2 };
    },
    [mapMeta, mapImageSize]
  );

  // ── slim [로봇으로 찍기] (docs/13 §4-2, 결정 6) ──
  //   로봇이 선 자리를 재서 그 POI 를 옮긴다. DB 에는 [저장] 때 들어가고, 저장하면 백엔드가 로봇에 POI 를 다시 보낸다.
  const [slimRobots, setSlimRobots] = useState<{ id: number; name: string }[]>([]);
  useEffect(() => {
    apiFetch<{ items: { id: number; name: string; is_slim?: boolean }[] }>("/api/map/robots")
      .then((d) => setSlimRobots(d.items.filter((r) => r.is_slim).map((r) => ({ id: r.id, name: r.name }))))
      .catch(() => setSlimRobots([]));
  }, []);

  const handlePOICapture = useCallback(
    async (poiId: string, robotId: number, kind: "charger" | "cart" | "point", cart?: string) => {
      if (!selectedMapId) throw new Error("맵을 먼저 선택해 주세요.");
      const r = await apiFetch<{ worldX: number; worldY: number; angle: number }>(
        `/api/map/maps/${selectedMapId}/slim/capture`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ robot_id: robotId, kind, ...(cart ? { cart } : {}) }),
        }
      );
      const svg = worldToSvg(r.worldX, r.worldY);
      if (!svg) throw new Error("지도 원점·해상도 정보가 없어 화면 위치로 바꿀 수 없습니다.");
      pushHistory();
      setPois((prev) => prev.map((p) => (p.id === poiId ? { ...p, x: svg.x, y: svg.y, angle: r.angle } : p)));
      setEditingPOI((prev) => (prev && prev.id === poiId ? { ...prev, x: svg.x, y: svg.y, angle: r.angle } : prev));
      return r.angle;
    },
    [selectedMapId, worldToSvg, pushHistory]
  );

  // ── 작업지점 앞 벽 끊기 (출입구) ──
  // 벽으로 통로를 다 막으면 로봇이 랙 지점(R/J)으로 들어갈 수 없다.
  // 작업지점마다 '가장 가까운 벽 한 줄'에만 구멍을 내므로 통로 반대쪽 벽은 온전히 남는다.
  const cutWallsAtWorkPoints = useCallback(
    (walls: { x: number; y: number }[][], res: number) => {
      if (!vwAutoGap) return walls;
      const targets = pois
        .filter((p) => p.type === "jack" || p.type === "standby")
        .map((p) => ({ x: p.x, y: p.y }));
      if (targets.length === 0) return walls;

      return openWallsAtTargets(walls, targets, vwGapM / res, WORK_POINT_MAX_DIST_M / res);
    },
    [vwAutoGap, vwGapM, pois]
  );

  // ── 가상벽 그리기 종료 (더블클릭) ──
  // 찍은 폴리라인을 오프셋한 뒤 얇은 띠 폴리곤으로 저장한다.
  // 저장 형식은 기존 '가상벽'과 동일해서 백엔드는 손댈 필요가 없다.
  const finishVirtualWall = useCallback(() => {
    const pts = vwPointsRef.current;
    if (pts.length < 2) {
      vwPointsRef.current = [];
      setVwTempPoints([]);
      return;
    }
    // 화면 픽셀 ↔ 미터 환산 (오프셋은 반드시 미터 기준이어야 줌 배율에 안 흔들린다)
    const res = mapMeta?.grid_resolution && mapMeta.grid_resolution > 0 ? mapMeta.grid_resolution : 0.05;
    const offPx = vwOffsetM / res;
    const thickPx = 0.02 / res;

    const widthPx = vwWidthM / res;
    const walls =
      vwMode === "corridor"
        ? corridorWalls(pts, offPx, widthPx, vwSide, vwBase)
        : [offsetPolyline(pts, vwSide === "left" ? offPx : -offPx)];

    const pieces = cutWallsAtWorkPoints(walls, res);

    pushHistory();
    const vwCount = polygons.filter((p) => p.shapeType === "firewall").length;
    setPolygons((prev) => [
      ...prev,
      ...pieces.map((wl, i) => ({
        id: generateId("polygon"),
        points: ribbon(wl, thickPx),
        name: `VW${vwCount + 1 + i}`,
        shapeType: "firewall",
      } as PolygonShape)),
    ]);
    vwPointsRef.current = [];
    setVwTempPoints([]);
  }, [mapMeta, vwOffsetM, vwSide, vwMode, vwWidthM, vwBase, polygons, pushHistory,
      cutWallsAtWorkPoints]);

  // Esc — 그리던 가상벽 취소
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && vwPointsRef.current.length > 0) {
        vwPointsRef.current = [];
        setVwTempPoints([]);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // ── Action buttons (placeholder handlers) ──
  const handleSave = useCallback(() => {
    if (!selectedMapId) {
      showInfo("안내", "저장할 맵을 먼저 선택해 주세요.");
      return;
    }

    // POI에 월드 좌표 추가
    const poisWithWorld = pois.map((p) => {
      const w = svgToWorld(p.x, p.y);
      return { ...p, worldX: w?.worldX ?? null, worldY: w?.worldY ?? null };
    });

    // 라인에 양 끝 월드 좌표 + ori 추가
    const linesWithWorld = lines.map((l) => {
      const fromPoi = pois.find((p) => p.id === l.fromId);
      const toPoi = pois.find((p) => p.id === l.toId);
      const fw = fromPoi ? svgToWorld(fromPoi.x, fromPoi.y) : null;
      const tw = toPoi ? svgToWorld(toPoi.x, toPoi.y) : null;
      return {
        ...l,
        fromWorldX: fw?.worldX ?? null,
        fromWorldY: fw?.worldY ?? null,
        toWorldX: tw?.worldX ?? null,
        toWorldY: tw?.worldY ?? null,
        fromOri: fromPoi?.angle ?? null,
        toOri: toPoi?.angle ?? null,
      };
    });

    apiFetch(`/api/map/maps/${selectedMapId}/elements`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        pois: poisWithWorld,
        lines: linesWithWorld,
        polygons: polygons.map((pg) => {
          const pointsWithWorld = pg.points.map((pt) => {
            const w = svgToWorld(pt.x, pt.y);
            return { x: pt.x, y: pt.y, worldX: w?.worldX ?? null, worldY: w?.worldY ?? null };
          });
          return { ...pg, points: pointsWithWorld };
        }),
      }),
    })
      .then(() => {
        showAlert({ title: "저장 완료", message: "저장되었습니다." });
        // 저장 후 맵 목록 갱신하여 최신 이미지 반영
        if (selectedArea) {
          apiFetch<{ total: number; items: MapItem[] }>(`/api/map/areas/${selectedArea}/maps`)
            .then((data) => {
              setAreaMaps(data.items);
              if (data.items.length > 0) {
                const latest = data.items[data.items.length - 1];
                setSelectedMapId(latest.id);
                setSelectedMappingId(latest.mapping_id);
                if (latest.image_url) {
                  setMapImageUrl(
                    latest.image_url.startsWith("/static/")
                      ? `${process.env.NEXT_PUBLIC_API_URL}${latest.image_url}`
                      : `${process.env.NEXT_PUBLIC_API_URL}/api/map/proxy-image?url=${encodeURIComponent(latest.image_url)}`
                  );
                }
              }
            })
            .catch(() => {});
        }
      })
      .catch(() => showAlert({ title: "알림", message: "맵 데이터 저장에 실패했습니다.", errorCode: "MAP-006", errorType: "map", source: "맵 관리 > 맵 저장", description: "MapPage — 맵 저장 실패" }));
  }, [selectedMapId, pois, lines, polygons, svgToWorld]);
  const [syncMode, setSyncMode] = useState<"map" | "poi">("poi");
  const handleSync = (mode: "map" | "poi" = "poi") => {
    if (!selectedMappingId && !selectedSlimMap) {
      showInfo("안내", "동기화할 맵을 먼저 선택해 주세요.");
      return;
    }
    setSyncMode(mode);
    setSyncModalOpen(true);
  };
  const handleRelocalize = () => setRelocalizeModalOpen(true);

  // 현재 선택된 영역을 모니터링 메인의 default 로 적용
  const handleApply = async () => {
    if (!selectedArea) {
      showInfo("안내", "적용할 영역을 먼저 선택해 주세요.");
      return;
    }
    try {
      const res = await fetch(
        `${process.env.NEXT_PUBLIC_API_URL}/api/map/default-area/${selectedArea}`,
        { method: "POST" }
      );
      if (!res.ok) {
        const data = await res.json().catch(() => ({} as any));
        showAlert({
          title: "적용 실패",
          message: data?.detail || `HTTP ${res.status}`,
        });
        return;
      }
      const data = await res.json();
      // 다른 페이지(모니터링)와도 동일하게 동기화되도록 localStorage 도 갱신
      setStoredBusiness(selectedBusiness);
      setStoredArea(selectedArea);
      const areaName = areas.find((a) => String(a.area_id) === selectedArea)?.name ?? "";
      showAlert({
        title: "적용 완료",
        message: `'${areaName}' 영역의 맵('${data.map_name ?? ""}')이 모니터링 메인 기본 맵으로 적용되었습니다.`,
      });
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : "적용 실패";
      showAlert({ title: "오류", message: msg });
    }
  };

  const handleCreate = () => console.log("Create");
  // 영역 복사 (2026-11-25) — 장애물 지우기 전 맵(원본)과 지운 뒤 맵(사본)을 둘 다 두기 위해.
  //   서버에 **저장된** 내용 기준으로 복사한다 → 저장 안 한 편집은 사본에 안 들어간다(확인 창에서 안내).
  const [copyConfirmOpen, setCopyConfirmOpen] = useState(false);
  const handleCopy = () => {
    if (!selectedArea || !selectedMapId) {
      showInfo("안내", "복사할 영역을 먼저 선택해 주세요.");
      return;
    }
    setCopyConfirmOpen(true);
  };
  const handleCopyConfirm = async () => {
    setCopyConfirmOpen(false);
    try {
      const res = await apiFetch<{ area_id: number; name: string; pois: number; lines: number; polygons: number }>(
        `/api/map/areas/${selectedArea}/copy`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}) }
      );
      if (selectedBusiness) {
        const data = await apiFetch<{ items: AreaItem[] }>(`/api/map/businesses/${selectedBusiness}/areas`);
        setAreas(data.items);
      }
      setSelectedArea(String(res.area_id));      // 사본으로 바로 이동 — 여기서 장애물 지우기
      showAlert({
        title: "복사 완료",
        message: `'${res.name}' 영역을 만들었습니다 (POI ${res.pois} · 경로선 ${res.lines} · 구역 ${res.polygons}).
`
          + `지금 화면은 사본입니다. 로봇에는 아직 보내지 않았습니다 — 바꾼 뒤 [저장] → [POI 동기화].`,
      });
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : "복사 실패";
      showAlert({ title: "복사 실패", message: msg });
    }
  };

  const handleDelete = () => {
    if (!selectedArea) {
      showInfo("안내", "삭제할 영역을 선택해주세요.");
      return;
    }
    setDeleteConfirmOpen(true);
  };
  const handleDeleteConfirm = async () => {
    setDeleteConfirmOpen(false);
    try {
      const deletedIdx = areas.findIndex((a) => String(a.area_id) === selectedArea);
      await apiFetch(`/api/map/areas/${selectedArea}`, { method: "DELETE" });
      if (selectedBusiness) {
        const res = await apiFetch<{ items: AreaItem[] }>(`/api/map/businesses/${selectedBusiness}/areas`);
        setAreas(res.items);
        const nextArea = res.items[deletedIdx] ?? res.items[deletedIdx - 1];
        setSelectedArea(nextArea ? String(nextArea.area_id) : "");
      } else {
        setAreas([]);
        setSelectedArea("");
      }
      setAreaMaps([]);
      setSelectedMapId(null);
    } catch {
      showAlert({ title: "알림", message: "영역 삭제에 실패했습니다.", errorCode: "MAP-015", errorType: "map", source: "맵 관리 > 영역 삭제" });
    }
  };

  // [맵핑 시작] = slim 맵핑(2026-12-07 — AutoXing 맵핑 창 MappingModal 대신 SlimMapModal).
  //   로봇은 맵핑 창 안에서 고른다(로봇 연결 불필요). 새 영역은 [저장] 때 만들어진다.
  const handleStartMapping = () => {
    if (!slimRobots.length) {
      showInfo("안내", "등록된 slim 로봇이 없습니다. 로봇 관리에서 먼저 등록해 주세요.");
      return;
    }
    setMappingSetupOpen(true);
  };
  const handleMappingSetupConfirm = (businessId: number, areaId: string, areaName: string) => {
    setMappingBusinessId(businessId);
    setMappingAreaId(areaId);
    setMappingAreaName(areaName);
    setMappingSetupOpen(false);
    setSlimMapOpen(true);
  };
  const handleMappingComplete = useCallback(async (areaIdOverride?: string) => {
    try {
      // 사업장 목록 갱신
      const bizData = await apiFetch<{ total: number; items: BusinessItem[] }>("/api/map/businesses");
      setBusinesses(bizData.items);

      // 영역 목록 갱신
      if (selectedBusiness) {
        const areaData = await apiFetch<{ total: number; items: AreaItem[] }>(
          `/api/map/businesses/${selectedBusiness}/areas`
        );
        setAreas(areaData.items);

        // 방금 매핑한 영역이 있으면 우선 선택, 없으면 첫 번째 영역
        const wantArea = areaIdOverride ?? mappingAreaId;
        const targetAreaId = wantArea && areaData.items.some((a) => String(a.area_id) === wantArea)
          ? wantArea
          : (!selectedArea && areaData.items.length > 0 ? String(areaData.items[0].area_id) : "");
        if (targetAreaId && targetAreaId !== selectedArea) {
          setSelectedArea(targetAreaId);
          return; // selectedArea 변경 시 useEffect가 맵 로드 처리
        }
      }

      // 현재 영역의 최신 맵 로드
      if (selectedArea) {
        const mapData = await apiFetch<{ total: number; items: MapItem[] }>(
          `/api/map/areas/${selectedArea}/maps`
        );
        setAreaMaps(mapData.items);

        if (mapData.items.length > 0) {
          const map = mapData.items[0];
          setSelectedMapId(map.id);
          setSelectedMappingId(map.mapping_id);
          const imgUrl = map.image_url;
          if (imgUrl) {
            setMapImageUrl(
              imgUrl.startsWith("/static/")
                ? `${process.env.NEXT_PUBLIC_API_URL}${imgUrl}`
                : `${process.env.NEXT_PUBLIC_API_URL}/api/map/proxy-image?url=${encodeURIComponent(imgUrl)}`
            );
          }
          setMapMeta({
            grid_origin_x: map.grid_origin_x,
            grid_origin_y: map.grid_origin_y,
            grid_resolution: map.grid_resolution,
          });

          // POI·라인 로드
          const elems = await apiFetch<{ pois: any[]; lines: any[]; polygons?: any[] }>(
            `/api/map/maps/${map.id}/elements`
          );
          setPois(elems.pois.map((p: any) => ({
            id: p.id, name: p.name, x: p.x, y: p.y, type: p.poi_type || p.type || "waypoint",
            phoneNumber: p.phone_number || "", angle: p.angle ?? null,
            loadType: p.load_type || "normal", robotSns: p.robot_sns ? JSON.parse(p.robot_sns) : [],
            dockingRadius: p.docking_radius ?? null,
            rackSize: p.rackSize ?? p.rack_size ?? undefined,
          })));
          setLines(elems.lines?.map((l: any) => ({
            id: l.id, fromId: l.from_poi_id, toId: l.to_poi_id,
            direction: l.direction || "forward", lineType: l.line_type || "straight",
            controlPoints: l.control_points ? JSON.parse(l.control_points) : [],
            areaName: l.area_name || "",
          })) || []);
          setPolygons(elems.polygons?.map((pg: any) => ({
            id: pg.id, name: pg.name || "", shapeType: pg.shape_type || "polygon",
            points: pg.points_json ? JSON.parse(pg.points_json) : [],
          })) || []);
        }
      }
    } catch (err) {
      console.error("[맵핑 완료 후 갱신 실패]", err);
    }
  }, [selectedBusiness, selectedArea, mappingAreaId]);
  // slim 맵핑 [저장]·[가져오기] 뒤 — 그 영역(사업장이 다르면 사업장도)으로 옮겨 새 맵을 보인다
  const handleSlimImported = useCallback((_mapId: number, areaId: number) => {
    const aid = String(areaId);
    setMappingAreaId(aid);
    setMapsReloadKey((k) => k + 1);
    if (mappingBusinessId != null && String(mappingBusinessId) !== selectedBusiness) {
      setStoredArea(aid);                       // 사업장을 바꾸면 영역 목록 로드가 이 영역을 고른다
      setSelectedBusiness(String(mappingBusinessId));
      return;
    }
    void handleMappingComplete(aid);
  }, [mappingBusinessId, selectedBusiness, handleMappingComplete]);
  const handleRemoteImage = () => console.log("Remote Image");
  const handleRemoteControl = () => console.log("Remote Control");

  return (
    <>
      <div className="app-shell">
      <TopBar
        dateTime={currentDateTime}
        onToggleNav={() => setNavCollapsed((v) => !v)}
        navExpanded={!navCollapsed}
      />
      <div className="shell-body">
        <SideNav
          items={defaultNavItems}
          collapsed={navCollapsed}
          onClose={() => setNavCollapsed(true)}
          onItemSelect={() => setNavCollapsed(true)}
        />
        <main className="main-content">
          <div className="map-workspace">
            {/* Map-specific top bar */}
            <MapTopBar
              connectedRobot={connectedRobot}
              onConnectClick={() => setConnectModalOpen(true)}
              businesses={businesses}
              selectedBusiness={selectedBusiness}
              onBusinessChange={setSelectedBusiness}
              areas={areas}
              selectedArea={selectedArea}
              onAreaChange={setSelectedArea}
              onSave={handleSave}
              onSync={handleSync}
              onApply={handleApply}
              onRelocalize={handleRelocalize}
              onDelete={handleDelete}
              onCopy={handleCopy}
              syncDisabled={!selectedMapId || (!selectedMappingId && !selectedSlimMap)}
              slimMapSelected={!!selectedSlimMap}
              applyDisabled={!selectedArea || !selectedMapId}
              onBusinessCreated={(id, name) => {
                setBusinesses((prev) => [...prev, { business_id: id, name }]);
                setSelectedBusiness(String(id));
              }}
              onAreaUpdated={() => {
                if (selectedBusiness) {
                  apiFetch<{ total: number; items: AreaItem[] }>(
                    `/api/map/businesses/${selectedBusiness}/areas`
                  ).then((data) => setAreas(data.items)).catch(() => {});
                }
              }}
            />

            {/* Map Canvas Area */}
            <div ref={canvasWrapRef} style={{ position: "relative", flex: 1, overflow: "hidden", display: "flex", flexDirection: "column" }}>
              <MapCanvas
                pois={pois}
                lines={lines}
                polygons={polygons}
                vwTempPoints={vwTempPoints}
                vwOffsetPx={vwOffsetM / (mapMeta?.grid_resolution || 0.05)}
                vwSide={vwSide}
                onCanvasDoubleClick={finishVirtualWall}
                vwMode={vwMode}
                vwBase={vwBase}
                vwAngleSnap={vwAngleSnap}
                vwWidthPx={vwWidthM / (mapMeta?.grid_resolution || 0.05)}
                vwAutoGap={vwAutoGap}
                vwGapPx={vwGapM / (mapMeta?.grid_resolution || 0.05)}
                spotCorner={spotCorner}
                eraserRadiusPx={eraserSizeM / 2 / (mapMeta?.grid_resolution || 0.05)}
                onEraseStroke={handleEraseStroke}
                activeTool={activeTool}
                selectedPOI={selectedPOI}
                lineStartPOI={lineStartPOI}
                zoom={zoom}
                offset={offset}
                rotation={rotation}
                mapImageUrl={mapImageUrl}
                robotPose={robotPose}
                mapMeta={mapMeta}
                onCanvasClick={handleCanvasClick}
                onPOIClick={handlePOIClick}
                onLineClick={handleLineClick}
                onPolygonClick={handlePolygonClick}
                onZoomChange={setZoom}
                onOffsetChange={setOffset}
                onImageLoad={(w, h) => setMapImageSize({ w, h })}
              />

              {/* 가상벽 그리기 옵션 — 도구 선택 중에만 표시 */}
              {/* 장애물 지우개 옵션 — 도구 선택 중에만 표시 */}
              {activeTool === "freespace" && (
                <div style={{
                  position: "absolute", top: 74, left: 16, zIndex: 20,
                  display: "flex", alignItems: "center", flexWrap: "wrap", gap: 10,
                  maxWidth: "calc(100% - 32px)",
                  background: "rgba(20,24,32,0.94)", color: "#e6eaf0",
                  border: "1px solid #333d4d", borderRadius: 8,
                  padding: "8px 12px", fontSize: 13,
                }}>
                  <span style={{ opacity: 0.75 }}>지우개 굵기</span>
                  {[0.2, 0.4, 0.6, 1.0].map((m) => (
                    <button key={m}
                      style={{
                        background: eraserSizeM === m ? "#1e5f8b" : "#2a3140", color: "#fff", border: "none",
                        borderRadius: 4, padding: "4px 10px", cursor: "pointer",
                      }}
                      onClick={() => setEraserSizeM(m)}>
                      {Math.round(m * 100)} cm
                    </button>
                  ))}
                  <span style={{ opacity: 0.75 }}>
                    왼쪽 끌기 = 지우기 · 오른쪽 끌기 = 되살리기 · 가운데 끌기 = 화면 이동 · 끝나면 [저장] → [POI 동기화]
                  </span>
                  <span style={{ opacity: 0.75 }}>
                    구역 {polygons.filter((p) => p.shapeType === "freespace").length}개
                  </span>
                </div>
              )}

              {activeTool === "virtualwall" && (() => {
                const ip: React.CSSProperties = {
                  width: 58, background: "#0f131a", color: "#e6eaf0",
                  border: "1px solid #333d4d", borderRadius: 4, padding: "3px 6px",
                };
                const btn = (on: boolean): React.CSSProperties => ({
                  background: on ? "#1e5f8b" : "#2a3140", color: "#fff", border: "none",
                  borderRadius: 4, padding: "4px 10px", cursor: "pointer",
                });
                return (
                  <div style={{
                    position: "absolute", top: 74, left: 16, zIndex: 20,
                    display: "flex", alignItems: "center", flexWrap: "wrap", gap: 10,
                    maxWidth: "calc(100% - 32px)",
                    background: "rgba(20,24,32,0.94)", color: "#e6eaf0",
                    border: "1px solid #333d4d", borderRadius: 8,
                    padding: "8px 12px", fontSize: 13,
                  }}>
                    <button style={btn(vwMode === "corridor")}
                      onClick={() => setVwMode(vwMode === "corridor" ? "line" : "corridor")}
                      title="통로: 한 줄만 그려도 평행한 벽 2줄이 자동 생성됩니다">
                      {vwMode === "corridor" ? "통로(2줄)" : "선(1줄)"}
                    </button>

                    {vwMode === "corridor" && (
                      <>
                        <span style={{ opacity: 0.75 }}>폭</span>
                        <input type="number" step={0.1} min={0.3} max={5} value={vwWidthM} style={ip}
                          onChange={(e) => setVwWidthM(Math.max(0.3, Number(e.target.value) || 1.2))} />
                        <span style={{ opacity: 0.75 }}>m</span>
                        <button style={btn(false)}
                          onClick={() => setVwBase(vwBase === "wall" ? "center" : "wall")}
                          title="기준선을 '실제 벽'으로 볼지 '통로 한가운데'로 볼지">
                          기준 {vwBase === "wall" ? "벽" : "중심"}
                        </button>
                      </>
                    )}

                    {(vwMode === "line" || vwBase === "wall") && (
                      <>
                        <span style={{ opacity: 0.75 }}>벽에서</span>
                        <input type="number" step={0.05} min={0} max={2} value={vwOffsetM} style={ip}
                          onChange={(e) => setVwOffsetM(Math.max(0, Number(e.target.value) || 0))} />
                        <span style={{ opacity: 0.75 }}>m</span>
                      </>
                    )}

                    <button style={btn(false)}
                      onClick={() => setVwSide((v) => (v === "left" ? "right" : "left"))}
                      title="선이 반대쪽에 생기면 눌러서 뒤집으세요">
                      방향 {vwSide === "left" ? "◀" : "▶"}
                    </button>

                    <label style={{ display: "flex", alignItems: "center", gap: 5, cursor: "pointer" }}>
                      <input type="checkbox" checked={vwAngleSnap}
                        onChange={(e) => setVwAngleSnap(e.target.checked)} />
                      각도 스냅
                    </label>
                    <label style={{ display: "flex", alignItems: "center", gap: 5, cursor: "pointer" }}>
                      <input type="checkbox" checked={vwSnap}
                        onChange={(e) => setVwSnap(e.target.checked)} />
                      벽 스냅
                    </label>

                    <label style={{ display: "flex", alignItems: "center", gap: 5, cursor: "pointer" }}
                      title="작업지점(R/J) 앞 벽을 자동으로 끊어 로봇이 드나들 출입구를 만듭니다">
                      <input type="checkbox" checked={vwAutoGap}
                        onChange={(e) => setVwAutoGap(e.target.checked)} />
                      작업지점 열기
                    </label>
                    {vwAutoGap && (
                      <>
                        <input type="number" step={0.1} min={0.6} max={4} value={vwGapM} style={ip}
                          onChange={(e) => setVwGapM(Math.max(0.6, Number(e.target.value) || 1.4))} />
                        <span style={{ opacity: 0.75 }}>m</span>
                      </>
                    )}

                    <span style={{ opacity: 0.55 }}>클릭=점 · 더블클릭=종료 · Esc=취소</span>
                  </div>
                );
              })()}

              {/* Toolbar: 단일 가로 줄 — 되돌리기 + 모드 도구 + 충전소 + 현위치 */}
              <MapToolbarTop
                onUndo={handleUndo}
                onFullscreen={handleFullscreen}
                isFullscreen={isFullscreen}
                activeTool={activeTool}
                onToolChange={handleToolChange}
                onChargingPile={() => handleToolChange("chargingPile")}
                onCurrentPos={() => handleToolChange("currentPos")}
              />

              {/* Floating Panel: Right */}
              <MapFloatingPanel
                open={floatingPanelOpen}
                onToggle={() => setFloatingPanelOpen((v) => !v)}
                onStartMapping={handleStartMapping}
                onClearMap={handleClearMap}
              />

              {/* Bottom Left: Zoom, Rotate, Reset */}
              <div className="map-bottom-left">
                <button className="map-bottom-left__btn" onClick={handleZoomIn} title="확대">
                  <span className="map-bottom-left__icon">+</span>
                  <span className="map-bottom-left__label">확대</span>
                </button>
                <button className="map-bottom-left__btn" onClick={handleZoomOut} title="축소">
                  <span className="map-bottom-left__icon">−</span>
                  <span className="map-bottom-left__label">축소</span>
                </button>
                <div className="map-bottom-left__divider" />
                <button className="map-bottom-left__btn" onClick={handleRotateLeft} title="좌회전">
                  <span className="map-bottom-left__icon">↺</span>
                  <span className="map-bottom-left__label">좌회전</span>
                </button>
                <button className="map-bottom-left__btn" onClick={handleRotateRight} title="우회전">
                  <span className="map-bottom-left__icon">↻</span>
                  <span className="map-bottom-left__label">우회전</span>
                </button>
                <div className="map-bottom-left__divider" />
                <button className="map-bottom-left__btn" onClick={handleResetBearing} title="초기화">
                  <span className="map-bottom-left__icon">⊙</span>
                  <span className="map-bottom-left__label">초기화</span>
                </button>
              </div>

              {/* POI Edit Popup */}
              {editingPOI && (
                <POIEditPopup
                  poi={editingPOI}
                  onUpdate={handlePOIUpdate}
                  onDelete={handlePOIDelete}
                  getNextNameForType={(t) => nextPoiName(pois, t)}
                  slimRobots={slimRobots}
                  onCapture={handlePOICapture}
                  onClose={() => {
                    if (pendingPOIId) {
                      setPois((prev) => prev.filter((p) => p.id !== pendingPOIId));
                      setLines((prev) => prev.filter((l) => l.fromId !== pendingPOIId && l.toId !== pendingPOIId));
                      setPendingPOIId(null);
                    }
                    setEditingPOI(null);
                    setSelectedPOI(null);
                  }}
                />
              )}

              {/* Line Edit Popup */}
              {editingLine && (
                <LineEditPopup
                  line={editingLine}
                  fromPoiName={pois.find((p) => p.id === editingLine.fromId)?.name ?? "알 수 없음"}
                  toPoiName={pois.find((p) => p.id === editingLine.toId)?.name ?? "알 수 없음"}
                  onUpdate={handleLineUpdate}
                  onDelete={handleLineDelete}
                  onClose={() => setEditingLine(null)}
                />
              )}

              {/* Line Direction Popup */}
              {lineDirectionPopup && (
                <LineDirectionPopup
                  position={lineDirectionPopup.position}
                  onSelect={handleLineDirectionSelect}
                  onCancel={() => {
                    setLineDirectionPopup(null);
                    setLineStartPOI(null);
                  }}
                />
              )}
            </div>
          </div>

          {/* Robot Connect Modal */}
          <RobotConnectModal
            open={connectModalOpen}
            onClose={() => setConnectModalOpen(false)}
            onConnect={handleRobotConnect}
          />

          {/* Mapping Setup Modal (Business/Area selection) */}
          <MappingSetupModal
            open={mappingSetupOpen}
            businesses={businesses}
            onClose={() => setMappingSetupOpen(false)}
            onConfirm={handleMappingSetupConfirm}
          />

          {/* [맵핑 시작] — slim 맵핑 진행 화면 + 저장·가져오기 (docs/13 결정 7) */}
          <SlimMapModal
            open={slimMapOpen}
            onClose={() => setSlimMapOpen(false)}
            robots={slimRobots}
            areaId={/^\d+$/.test(mappingAreaId) ? mappingAreaId : ""}
            areaName={mappingAreaName}
            businessId={mappingBusinessId}
            onImported={handleSlimImported}
          />

          {/* Map Sync Modal (맵을 복수 로봇에 로드) */}
          {(selectedMappingId || selectedSlimMap) && selectedMapId && (
            <MapSyncModal
              open={syncModalOpen}
              onClose={() => setSyncModalOpen(false)}
              mappingId={selectedMappingId ?? 0}
              mapId={selectedMapId}
              areaName={areas.find((a) => String(a.area_id) === selectedArea)?.name ?? ""}
              mode={syncMode}
              slimMap={!!selectedSlimMap}
            />
          )}

          {/* 위치 재조정 Modal */}
          <MapRelocalizeModal
            open={relocalizeModalOpen}
            onClose={() => setRelocalizeModalOpen(false)}
          />

          {/* 영역 삭제 확인 Modal */}
          <ConfirmModal
            open={deleteConfirmOpen}
            title="영역 삭제"
            message={`영역 "${areas.find((a) => String(a.area_id) === selectedArea)?.name ?? ""}"을(를) 삭제하시겠습니까?`}
            onConfirm={handleDeleteConfirm}
            onCancel={() => setDeleteConfirmOpen(false)}
          />

          {/* 영역 복사 확인 Modal */}
          <ConfirmModal
            open={copyConfirmOpen}
            title="영역 복사"
            message={`영역 "${areas.find((a) => String(a.area_id) === selectedArea)?.name ?? ""}"을(를) 복사하시겠습니까?
`
              + `저장된 맵 · POI · 경로선 · 구역이 '_사본' 영역으로 복사됩니다. 저장하지 않은 편집은 빠집니다.
`
              + `R/J 짝 · 현장 검증 목적지는 원본 POI 를 가리키므로 사본에서 쓰려면 다시 지정해야 합니다.`}
            onConfirm={handleCopyConfirm}
            onCancel={() => setCopyConfirmOpen(false)}
          />

          {/* POI 삭제 확인 Modal */}
          <ConfirmModal
            open={!!deletePOITarget}
            title="POI 삭제"
            message={`POI "${deletePOITarget?.name ?? ""}"을(를) 삭제하시겠습니까?\n연결된 라인이 있으면 함께 삭제될 수 있습니다.`}
            onConfirm={() => {
              if (deletePOITarget) {
                pushHistory();
                setPois((prev) => prev.filter((p) => p.id !== deletePOITarget.id));
                setLines((prev) => prev.filter((l) => l.fromId !== deletePOITarget.id && l.toId !== deletePOITarget.id));
                setSelectedPOI(null);
                setEditingPOI(null);
              }
              setDeletePOITarget(null);
            }}
            onCancel={() => setDeletePOITarget(null)}
          />

          {/* 맵 초기화 확인 Modal */}
          <ConfirmModal
            open={clearMapConfirmOpen}
            title="맵 초기화"
            message="화면에 표시된 모든 POI와 라인을 초기화하시겠습니까?"
            onConfirm={handleClearMapConfirm}
            onCancel={() => setClearMapConfirmOpen(false)}
          />
        </main>
      </div>
    </div>
    </>
  );
}
