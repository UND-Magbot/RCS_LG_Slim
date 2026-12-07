"use client";

import { useState, useEffect } from "react";
import { Modal } from "../Modal";
import { apiFetch } from "@/lib/api";
import type { MappingSetupModalProps } from "@/lib/types/map";

let areaCounter = 6;

type AreaItem = { area_id: number; name: string };

export function MappingSetupModal({
  open,
  businesses,
  onClose,
  onConfirm,
}: MappingSetupModalProps) {
  const [selectedBusinessId, setSelectedBusinessId] = useState<number | null>(null);
  const [areaName, setAreaName] = useState("");
  const [existingAreas, setExistingAreas] = useState<AreaItem[]>([]);
  // 이미 있는 영역 이름이면 그 영역에 새 맵을 더한다(slim — 2026-12-07, 저장 실패로 빈 영역만 남았을 때 다시 쓰게)
  const [existingArea, setExistingArea] = useState<AreaItem | null>(null);

  // 사업장 변경 시 해당 영역 목록 로드
  useEffect(() => {
    if (!selectedBusinessId) {
      setExistingAreas([]);
      return;
    }
    apiFetch<{ items: AreaItem[] }>(
      `/api/map/businesses/${selectedBusinessId}/areas`
    )
      .then((data) => setExistingAreas(data.items))
      .catch((err) => {
        console.error("[매핑설정 영역 목록 로드 실패]", err);
        setExistingAreas([]);
      });
  }, [selectedBusinessId]);

  // 영역 이름 — 이미 있으면 그 영역
  useEffect(() => {
    const trimmed = areaName.trim().toLowerCase();
    setExistingArea(
      trimmed ? existingAreas.find((a) => a.name.toLowerCase() === trimmed) ?? null : null
    );
  }, [areaName, existingAreas]);

  const handleConfirm = () => {
    if (selectedBusinessId === null || !areaName.trim()) return;
    // 있는 영역이면 그 번호(숫자), 새 영역이면 임시 번호(area-NNN — 맵핑 창이 [저장] 때 만든다)
    const areaId = existingArea
      ? String(existingArea.area_id)
      : `area-${String(areaCounter++).padStart(3, "0")}`;
    onConfirm(selectedBusinessId, areaId, existingArea ? existingArea.name : areaName.trim());
    setSelectedBusinessId(null);
    setAreaName("");
  };

  const handleClose = () => {
    setSelectedBusinessId(null);
    setAreaName("");
    setExistingArea(null);
    onClose();
  };

  const isValid = selectedBusinessId !== null && areaName.trim().length > 0;

  return (
    <Modal open={open} onClose={handleClose} title="맵핑 설정" width="460px">
      <div className="mapping-setup">
        <div className="mapping-setup__field">
          <label className="mapping-setup__label">사업장</label>
          <select
            className="mapping-setup__select"
            value={selectedBusinessId ?? ""}
            onChange={(e) =>
              setSelectedBusinessId(e.target.value ? Number(e.target.value) : null)
            }
          >
            <option value="">-- 사업장 선택 --</option>
            {businesses.map((b) => (
              <option key={b.business_id} value={b.business_id}>
                {b.name}
              </option>
            ))}
          </select>
        </div>

        <div className="mapping-setup__field">
          <label className="mapping-setup__label">영역 이름</label>
          <input
            className="mapping-setup__input"
            type="text"
            placeholder="영역 이름 (새 이름이면 새 영역)"
            value={areaName}
            onChange={(e) => setAreaName(e.target.value)}
          />
          {existingArea && (
            <span style={{ fontSize: 12, opacity: 0.8 }}>
              이미 있는 영역입니다 — 이 영역에 새 맵을 더합니다(다른 맵은 맵핑 창에서 비활성으로 돌릴 수 있음).
            </span>
          )}
        </div>

        <div className="mapping-setup__actions">
          <button className="mapping-setup__btn mapping-setup__btn--close" onClick={handleClose}>
            닫기
          </button>
          <button
            className="mapping-setup__btn mapping-setup__btn--confirm"
            onClick={handleConfirm}
            disabled={!isValid}
          >
            확인
          </button>
        </div>
      </div>
    </Modal>
  );
}
