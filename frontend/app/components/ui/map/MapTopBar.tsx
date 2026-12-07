"use client";

import { useState } from "react";
import { apiPost, apiFetch } from "@/lib/api";
import type { ConnectedRobot } from "@/lib/types/map";

type BusinessItem = {
  business_id: number;
  name: string;
};

type AreaItem = {
  area_id: number;
  name: string;
  is_main_floor?: boolean;
};

type MapTopBarProps = {
  connectedRobot: ConnectedRobot;
  onConnectClick: () => void;
  businesses: BusinessItem[];
  selectedBusiness: string;
  onBusinessChange: (value: string) => void;
  areas: AreaItem[];
  selectedArea: string;
  onAreaChange: (value: string) => void;
  onSave: () => void;
  onSync: (mode: "map" | "poi") => void;
  onRelocalize: () => void;
  /** slim 로봇 지도(맵핑 화면·가져오기). slim 로봇이 있을 때만 넘긴다 */
  onSlimMap?: () => void;
  /** slim 지도 맵이면 [POI 동기화]를 숨기고 [맵 동기화] 하나로 지도·POI 를 함께 보낸다 (docs/13 결정 7 개정) */
  slimMapSelected?: boolean;
  onDelete: () => void;
  onApply?: () => void;
  /** 영역 복사 — 맵 + POI · 경로선 · 구역을 '<이름>_사본' 영역으로 (장애물 지우기 전/후 맵 보관용) */
  onCopy?: () => void;
  syncDisabled?: boolean;
  applyDisabled?: boolean;
  onBusinessCreated?: (id: number, name: string) => void;
  onAreaUpdated?: () => void;
};

export function MapTopBar({
  connectedRobot,
  onConnectClick,
  businesses,
  selectedBusiness,
  onBusinessChange,
  areas,
  selectedArea,
  onAreaChange,
  onSave,
  onSync,
  onRelocalize,
  onSlimMap,
  slimMapSelected = false,
  onDelete,
  onApply,
  onCopy,
  syncDisabled = true,
  applyDisabled = false,
  onBusinessCreated,
  onAreaUpdated,
}: MapTopBarProps) {
  const [newBusinessName, setNewBusinessName] = useState("");
  const [showBusinessInput, setShowBusinessInput] = useState(false);
  const handleBusinessSelect = (value: string) => {
    if (value === "__add__") {
      setShowBusinessInput(true);
      return;
    }
    onBusinessChange(value);
  };

  const handleCreateBusiness = async () => {
    if (!newBusinessName.trim()) return;
    try {
      const name = newBusinessName.trim();
      const res = await apiPost<{ business_id: number }>("/api/map/businesses", { name });
      setNewBusinessName("");
      setShowBusinessInput(false);
      onBusinessCreated?.(res.business_id, name);
    } catch { /* ignore */ }
  };

  return (
    <>
      <div className="map-top-bar">
        <div className="map-top-bar__left">
          <label>
            <span className="map-selector-row__label">사업장: </span>
            {showBusinessInput ? (
              <span style={{ display: "inline-flex", gap: "4px" }}>
                <input
                  className="input"
                  style={{ width: "120px", padding: "4px 8px", fontSize: "var(--font-size-sm)" }}
                  placeholder="사업장 이름"
                  value={newBusinessName}
                  onChange={(e) => setNewBusinessName(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && handleCreateBusiness()}
                  autoFocus
                />
                <button className="btn btn--primary" style={{ padding: "4px 8px", fontSize: "var(--font-size-sm)" }} onClick={handleCreateBusiness}>확인</button>
                <button className="btn btn--outline" style={{ padding: "4px 8px", fontSize: "var(--font-size-sm)" }} onClick={() => { setShowBusinessInput(false); setNewBusinessName(""); }}>취소</button>
              </span>
            ) : (
              <select
                className="map-top-bar__dropdown"
                value={selectedBusiness}
                onChange={(e) => handleBusinessSelect(e.target.value)}
              >
                <option value="">사업장 선택</option>
                {businesses.map((b) => (
                  <option key={b.business_id} value={String(b.business_id)}>
                    {b.name}
                  </option>
                ))}
                <option value="__add__">+ 새 사업장 추가</option>
              </select>
            )}
          </label>
          <label>
            <span className="map-selector-row__label">영역: </span>
            <select
              className="map-top-bar__dropdown"
              value={selectedArea}
              onChange={(e) => onAreaChange(e.target.value)}
              disabled={!selectedBusiness}
            >
              <option value="">영역 선택</option>
              {areas.map((a) => (
                <option key={a.area_id} value={String(a.area_id)}>
                  {a.name}
                </option>
              ))}
            </select>
          </label>
        </div>

        <div className="map-top-bar__center">
          {onApply && (
            <button
              className="map-top-bar__btn"
              onClick={onApply}
              disabled={applyDisabled}
              title="현재 영역의 맵을 모니터링 메인 디폴트로 등록"
            >적용</button>
          )}
          <button className="map-top-bar__btn" onClick={onSave}>저장</button>
          {!slimMapSelected && (
            <button
              className="map-top-bar__btn"
              onClick={() => onSync("poi")}
              disabled={syncDisabled}
              title="충전소·작업위치·가상벽만 전송합니다. 로봇 재시작 없이 몇 초면 끝납니다."
            >POI 동기화</button>
          )}
          <button
            className="map-top-bar__btn"
            onClick={() => onSync("map")}
            disabled={syncDisabled}
            title={slimMapSelected
              ? "이 맵의 지도(로봇과 다를 때만)와 POI 를 로봇에 보냅니다. POI 만 고쳤을 때도 이 버튼."
              : "SLAM 맵 자체를 교체합니다. 로봇 재시작 60~90초. 맵을 새로 만들었을 때만 쓰세요."}
          >맵 동기화</button>
          <button className="map-top-bar__btn" onClick={onRelocalize}>위치재조정</button>
          {onSlimMap && (
            <button
              className="map-top-bar__btn"
              onClick={onSlimMap}
              title="slim 로봇 지도 — 맵핑 진행 화면을 보고, 다 그린 지도를 이 구역 맵으로 가져옵니다."
            >slim 지도</button>
          )}
          {onCopy && (
            <button
              className="map-top-bar__btn"
              onClick={onCopy}
              disabled={applyDisabled}
              title="이 영역의 맵 · POI · 경로선 · 구역을 '<이름>_사본' 영역으로 복사합니다. 로봇에는 보내지 않습니다."
            >복사</button>
          )}
          <button className="map-top-bar__btn" onClick={onDelete}>삭제</button>
        </div>

        <div className="map-top-bar__right">
          {connectedRobot ? (
            <button
              className="map-top-bar__btn map-top-bar__btn--connected"
              onClick={onConnectClick}
            >
              🤖 {connectedRobot.name}
            </button>
          ) : (
            <button
              className="map-top-bar__btn map-top-bar__btn--connect"
              onClick={onConnectClick}
            >
              로봇 연결
            </button>
          )}
        </div>
      </div>
    </>
  );
}
