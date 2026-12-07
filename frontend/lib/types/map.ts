export type MapTool = "select" | "point" | "jackPoint" | "line" | "curveLine" | "polygon" | "del" | "chargingPile" | "currentPos" | "currentPosJack" | "firewall" | "virtualwall" | "spotlight" | "freespace";

export type POIType = "waypoint" | "standby" | "charging" | "firewall" | "jack";

// AutoXing 렉 크기 4종 + slim 렉 이름(로봇 carts.yaml 의 이름, 예: "대차1"). DB rack_size 칸(최대 10자)
export type RackSize = "S600" | "S300" | "LG" | "LG2" | (string & {});

export type LoadType = "normal" | "heavy";

export type LineDirection = "forward" | "backward" | "bidirectional";

export type POI = {
  id: string;
  x: number;
  y: number;
  name: string;
  type: POIType;
  phoneNumber?: string;
  angle?: number;
  loadType?: LoadType;
  robotSns?: string[];
  address?: string;
  dockingRadius?: number;
  rackSize?: RackSize;
};

export type PathLine = {
  id: string;
  fromId: string;
  toId: string;
  direction: LineDirection;
  lineType: "straight" | "curve" | "firewall";
  controlPoints?: { x: number; y: number }[];
};

export type PolygonShape = {
  id: string;
  points: { x: number; y: number }[];
  name: string;
  /** spotlight = 조명 노이즈 구역(로봇 뎁스 카메라 무시 구역, regionType 15)
   *  freespace = 장애물 지우기 구역(맵에 남은 불필요한 장애물을 지움, regionType 12) */
  shapeType?: "polygon" | "firewall" | "spotlight" | "freespace";
};

export type ConnectedRobot = {
  sn: string;
  name: string;
  ip: string;
} | null;

export type RobotPose = {
  pos: [number, number];
  ori: number;
} | null;

export type MapMeta = {
  grid_origin_x: number;
  grid_origin_y: number;
  grid_resolution: number;
} | null;

export type MapCanvasProps = {
  pois: POI[];
  lines: PathLine[];
  polygons: PolygonShape[];
  activeTool: MapTool;
  selectedPOI: string | null;
  lineStartPOI: string | null;
  zoom: number;
  offset: { x: number; y: number };
  rotation: number;
  mapImageUrl: string | null;
  robotPose?: RobotPose;
  mapMeta?: MapMeta;
  onCanvasClick: (x: number, y: number) => void;
  onPOIClick: (id: string) => void;
  onLineClick: (id: string) => void;
  onPolygonClick: (id: string) => void;
  onZoomChange: (zoom: number) => void;
  onOffsetChange: (offset: { x: number; y: number }) => void;
  onImageLoad?: (w: number, h: number) => void;
  vwTempPoints?: { x: number; y: number }[];
  /** 가상벽 오프셋 (SVG 픽셀). 미리보기를 실제 생성 위치에 그리기 위해 쓴다 */
  vwOffsetPx?: number;
  /** 가상벽 오프셋 방향 */
  vwSide?: "left" | "right";
  /** 캔버스 더블클릭 — 가상벽 그리기 종료 */
  onCanvasDoubleClick?: () => void;
  /** 통로 모드면 한 줄을 그려도 벽 2줄이 만들어진다 */
  vwMode?: "line" | "corridor";
  /** 통로 기준선이 '실제 벽'인지 '통로 중심'인지 */
  vwBase?: "wall" | "center";
  /** 각도 스냅 사용 여부 (미리보기에도 반영) */
  vwAngleSnap?: boolean;
  /** 통로 폭 (SVG 픽셀) */
  vwWidthPx?: number;
  /** 작업지점(R/J) 앞 벽을 자동으로 끊어 출입구를 낼지 */
  vwAutoGap?: boolean;
  /** 출입구 폭 (SVG 픽셀) */
  vwGapPx?: number;
  /** 조명 구역 그리는 중 — 첫 번째로 찍은 모서리 (두 번째 클릭에서 사각형 완성) */
  spotCorner?: { x: number; y: number } | null;
  /** 장애물 지우개 붓 반지름 (SVG 픽셀) */
  eraserRadiusPx?: number;
  /** 지우개 한 번 문지르기 끝 — 지나간 점들, erase=지우기 / restore=되살리기(오른쪽 버튼) */
  onEraseStroke?: (points: { x: number; y: number }[], mode: "erase" | "restore") => void;
};

export type MapToolbarTopProps = {
  onUndo: () => void;
  onFullscreen: () => void;
  isFullscreen: boolean;
  /** 활성 도구 모드 (포인트/작업 포인트/가상벽/삭제 등) */
  activeTool: MapTool;
  /** 모드 전환 핸들러 */
  onToolChange: (tool: MapTool) => void;
  /** 즉시 실행 — 로봇 현재 위치에 충전소 POI 자동 생성 */
  onChargingPile: () => void;
  /** 즉시 실행 — 로봇 현재 위치에 일반 POI 자동 생성 */
  onCurrentPos: () => void;
};

export type MapToolbarLeftProps = {
  activeTool: MapTool;
  onToolChange: (tool: MapTool) => void;
};

export type MapFloatingPanelProps = {
  open: boolean;
  onToggle: () => void;
  onStartMapping: () => void;
  onClearMap: () => void;
};

export type RobotConnectModalProps = {
  open: boolean;
  onClose: () => void;
  onConnect: (sn: string, name: string, ip: string) => void;
};

export type POIEditPopupProps = {
  poi: POI;
  onUpdate: (id: string, data: Partial<POI>) => void;
  onDelete: (id: string) => void;
  onClose: () => void;
  /** 유형이 바뀌면 자동으로 그 유형의 다음 이름(C1/J2/R3/W4) 으로 변경. */
  getNextNameForType?: (type: POIType) => string;
  /** slim 로봇 목록 — 있으면 [로봇으로 찍기] 를 보여 준다 */
  slimRobots?: { id: number; name: string }[];
  /** [로봇으로 찍기] — 로봇이 선 자리로 이 POI 를 옮기고 실측 방향(rad)을 돌려준다. 실패는 throw */
  onCapture?: (poiId: string, robotId: number, kind: "charger" | "cart" | "point", cart?: string) => Promise<number>;
};

export type LineDirectionPopupProps = {
  position: { x: number; y: number };
  onSelect: (direction: LineDirection) => void;
  onCancel: () => void;
};

export type LineEditPopupProps = {
  line: PathLine;
  fromPoiName: string;
  toPoiName: string;
  onUpdate: (id: string, data: Partial<PathLine>) => void;
  onDelete: (id: string) => void;
  onClose: () => void;
};

export type MappingSetupModalProps = {
  open: boolean;
  businesses: { business_id: number; name: string }[];
  onClose: () => void;
  onConfirm: (businessId: number, areaId: string, areaName: string) => void;
};

export type MappingStatus = "idle" | "mapping" | "finished" | "cancelled";

export type MappingModalProps = {
  open: boolean;
  businessId: number | null;
  areaId: string;
  areaName: string;
  connectedRobot: ConnectedRobot;
  onClose: () => void;
  onMappingComplete?: () => void;
};

export type MapSyncModalProps = {
  open: boolean;
  onClose: () => void;
  mappingId: number;
  mapId: number;
  areaName: string;
  onSyncComplete?: () => void;
  /** 툴바에서 어떤 버튼으로 열었는지 — "poi": overlay만(빠름) / "map": 맵 전체(재시작) */
  mode?: "map" | "poi";
  /** slim 지도 맵 — [맵 동기화] 하나로 지도(다를 때만)·POI·구역을 보낸다 (docs/13 §4-3) */
  slimMap?: boolean;
};
