"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";
import type { POIEditPopupProps, POIType, RackSize } from "@/lib/types/map";

const poiTypes: { value: POIType; label: string }[] = [
  { value: "waypoint", label: "경유지" },
  { value: "jack", label: "작업 위치" },
  { value: "standby", label: "랙 위치" },
];

// 렉 이름 = slim 로봇 carts.yaml 의 렉 규격 이름(2026-12-07 — AutoXing S600·S300·LG·LG2 선택지 없앰).
//   선택지는 로봇에서 읽는다(GET /api/map/slim/{robotId}/carts → 로봇 /carts/specs).
const AUTOXING_RACKS = ["S600", "S300", "LG", "LG2"];
type SlimCart = { name: string; width: number | null; depth: number | null; note: string };

// 맵 편집기 유형 → slim poi_capture 종류 (docs/13 §4-2). 경유지는 화면에서 찍는다
const CAPTURE_KIND: Partial<Record<POIType, "charger" | "cart" | "point">> = {
  charging: "charger",
  standby: "cart",
  jack: "point",
};

export function POIEditPopup({
  poi,
  onUpdate,
  onDelete,
  onClose,
  getNextNameForType,
  slimRobots,
  onCapture,
}: POIEditPopupProps) {
  const [name, setName] = useState(poi.name);
  const [type, setType] = useState<POIType>(poi.type);
  const [angle, setAngle] = useState(poi.angle != null ? String(poi.angle) : "");
  // AutoXing 렉 이름이 남아 있으면 비워 두고 고르게 한다(slim 로봇은 받지 않는다 — bad_poi)
  const oldAutoXing = !!poi.rackSize && AUTOXING_RACKS.includes(String(poi.rackSize));
  const [rackSize, setRackSize] = useState<RackSize>(oldAutoXing ? "" : (poi.rackSize ?? ""));
  const [carts, setCarts] = useState<SlimCart[] | null>(null);
  const [cartsErr, setCartsErr] = useState<string | null>(null);
  const [captureRobot, setCaptureRobot] = useState<number | null>(slimRobots?.[0]?.id ?? null);
  const [capturing, setCapturing] = useState(false);
  const [captureMsg, setCaptureMsg] = useState<{ ok: boolean; text: string } | null>(null);

  // 렉 규격 목록 — 랙 위치일 때 로봇에서 읽는다
  useEffect(() => {
    if (type !== "standby" || captureRobot == null) return;
    let alive = true;
    setCartsErr(null);
    apiFetch<{ carts: SlimCart[] }>(`/api/map/slim/${captureRobot}/carts`)
      .then((r) => { if (alive) setCarts(r.carts); })
      .catch((e: unknown) => {
        if (alive) setCartsErr(e instanceof Error ? e.message : "렉 목록을 읽지 못했습니다");
      });
    return () => { alive = false; };
  }, [type, captureRobot]);

  const captureKind = CAPTURE_KIND[type];
  const canCapture = !!onCapture && !!slimRobots?.length && !!captureKind;

  const handleTypeChange = (newType: POIType) => {
    setType(newType);
    if (getNextNameForType) {
      setName(getNextNameForType(newType));
    }
  };

  const handleConfirm = () => {
    const parsedAngle = angle.trim() !== "" ? parseFloat(angle) : undefined;
    onUpdate(poi.id, {
      name: name.trim() || poi.name,
      type,
      angle: parsedAngle != null && !isNaN(parsedAngle) ? parsedAngle : undefined,
      rackSize: type === "standby" ? (String(rackSize).trim() as RackSize) : undefined,
    });
  };

  const handleCapture = async () => {
    if (!onCapture || captureRobot == null || !captureKind) return;
    const cart = captureKind === "cart" ? String(rackSize).trim() : undefined;
    if (captureKind === "cart" && !cart) {
      setCaptureMsg({ ok: false, text: "렉 이름을 먼저 적어 주세요." });
      return;
    }
    setCapturing(true);
    setCaptureMsg(null);
    try {
      const yaw = await onCapture(poi.id, captureRobot, captureKind, cart);
      setAngle(String(Number(yaw.toFixed(4))));
      setCaptureMsg({ ok: true, text: "로봇이 선 자리로 옮겼습니다. [확인] → [저장] 하면 로봇에도 보냅니다." });
    } catch (e: unknown) {
      setCaptureMsg({ ok: false, text: e instanceof Error ? e.message : "찍기 실패" });
    } finally {
      setCapturing(false);
    }
  };

  return (
    <div className="poi-edit-overlay" onClick={onClose}>
      <div className="poi-edit-panel" onClick={(e) => e.stopPropagation()}>
        <h3 className="poi-edit-panel__title">POI 편집</h3>

        <div className="poi-edit-panel__body">
          {/* Name */}
          <div className="poi-edit-panel__field">
            <label className="poi-edit-panel__label">이름</label>
            <input
              className="poi-edit-panel__input"
              value={name}
              onChange={(e) => setName(e.target.value)}
              autoFocus
            />
          </div>

          {/* Location (read-only) */}
          <div className="poi-edit-panel__field">
            <label className="poi-edit-panel__label">위치</label>
            <input
              className="poi-edit-panel__input poi-edit-panel__input--readonly"
              value={`${poi.x.toFixed(4)}, ${poi.y.toFixed(4)}`}
              readOnly
            />
          </div>

          {/* Orientation */}
          <div className="poi-edit-panel__field">
            <label className="poi-edit-panel__label">방향 (rad)</label>
            <input
              className="poi-edit-panel__input"
              type="number"
              step="0.0001"
              placeholder="N/A"
              value={angle}
              onChange={(e) => setAngle(e.target.value)}
            />
          </div>

          {/* General Type of Points */}
          <div className="poi-edit-panel__section">
            <span className="poi-edit-panel__section-title">포인트 유형</span>
            <div className="poi-edit-panel__radio-group">
              {poiTypes.map((t) => (
                <label key={t.value} className="poi-edit-panel__radio">
                  <input
                    type="radio"
                    name="poiType"
                    value={t.value}
                    checked={type === t.value}
                    onChange={() => handleTypeChange(t.value)}
                  />
                  <span>{t.label}</span>
                </label>
              ))}
            </div>
          </div>

          {/* Rack — 랙 위치(standby) 일 때만 */}
          {type === "standby" && (
            <div className="poi-edit-panel__section">
              <span className="poi-edit-panel__section-title">랙 이름</span>
              <input
                className="poi-edit-panel__input"
                value={String(rackSize ?? "")}
                maxLength={10}
                placeholder="로봇 carts.yaml 의 렉 이름 (예: lg_custom)"
                onChange={(e) => setRackSize(e.target.value as RackSize)}
              />
              {oldAutoXing && !rackSize && (
                <span style={{ fontSize: 12, color: "#e67e22" }}>
                  예전 AutoXing 렉 이름 &apos;{String(poi.rackSize)}&apos; 이 있었습니다 — 아래에서 slim 렉을 골라 주세요.
                </span>
              )}
              <div className="poi-edit-panel__radio-group">
                {(carts ?? []).map((c) => (
                  <label key={c.name} className="poi-edit-panel__radio">
                    <input
                      type="radio"
                      name="rackSize"
                      value={c.name}
                      checked={rackSize === c.name}
                      onChange={() => setRackSize(c.name as RackSize)}
                    />
                    <span>
                      {c.name}{" "}
                      <span style={{ opacity: 0.6, fontSize: 12 }}>
                        {c.width != null && c.depth != null ? `${c.width} × ${c.depth}m (다리 간격)` : ""}
                        {c.note ? ` · ${c.note}` : ""}
                      </span>
                    </span>
                  </label>
                ))}
              </div>
              <span style={{ opacity: 0.6, fontSize: 12 }}>
                {cartsErr
                  ? `렉 목록을 로봇에서 읽지 못했습니다 — ${cartsErr}`
                  : carts == null
                  ? (slimRobots?.length ? "로봇에서 렉 목록을 읽는 중…" : "slim 로봇이 없어 렉 목록을 읽을 수 없습니다 — 이름을 직접 적으세요")
                  : "로봇에 등록된 렉 규격입니다(로봇 carts.yaml). 새 렉은 로봇에서 먼저 등록하세요."}
              </span>
            </div>
          )}

          {/* [로봇으로 찍기] — slim, 충전소·랙·작업 위치 (docs/13 결정 6) */}
          {canCapture && (
            <div className="poi-edit-panel__section">
              <span className="poi-edit-panel__section-title">로봇으로 찍기</span>
              <span style={{ opacity: 0.7, fontSize: 12 }}>
                {captureKind === "cart"
                  ? "로봇을 렉 앞에 세우면 로봇이 렉 다리를 재서 자리를 정합니다."
                  : captureKind === "charger"
                  ? "로봇을 충전소에 도킹시킨 뒤 누르세요."
                  : "로봇을 그 자리에 세운 뒤 누르세요."}
              </span>
              <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <select
                  className="poi-edit-panel__input"
                  value={captureRobot ?? ""}
                  onChange={(e) => setCaptureRobot(Number(e.target.value))}
                  disabled={capturing}
                >
                  {slimRobots!.map((r) => (
                    <option key={r.id} value={r.id}>
                      {r.name}
                    </option>
                  ))}
                </select>
                <button
                  className="poi-edit-panel__btn poi-edit-panel__btn--confirm"
                  onClick={handleCapture}
                  disabled={capturing || captureRobot == null}
                >
                  {capturing ? "재는 중…" : "찍기"}
                </button>
              </div>
              {captureMsg && (
                <span style={{ fontSize: 12, color: captureMsg.ok ? "#2ecc71" : "#e74c3c" }}>
                  {captureMsg.text}
                </span>
              )}
            </div>
          )}
        </div>

        {/* Actions */}
        <div className="poi-edit-panel__actions">
          <button
            className="poi-edit-panel__btn poi-edit-panel__btn--delete"
            onClick={() => onDelete(poi.id)}
          >
            삭제
          </button>
          <button
            className="poi-edit-panel__btn poi-edit-panel__btn--confirm"
            onClick={handleConfirm}
          >
            확인
          </button>
        </div>
      </div>
    </div>
  );
}
