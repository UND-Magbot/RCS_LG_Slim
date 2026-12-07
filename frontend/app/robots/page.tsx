"use client";

import { useState, useMemo, useCallback, useEffect } from "react";
import { TopBar } from "../components/shell/TopBar";
import { SideNav, defaultNavItems } from "../components/shell/SideNav";
import { RobotFilter } from "../components/ui/robots/RobotFilter";
import { RobotTable } from "../components/ui/robots/RobotTable";
import { RobotDeviceInfo } from "../components/ui/RobotDeviceInfo";
import { ConfirmModal } from "../components/ui/robots/ConfirmModal";
import { Modal } from "../components/ui/Modal";
import type { RobotFilterState, RobotDevice } from "@/lib/types/robots";

import "./robots.css";

function formatDateTime() {
  const now = new Date();
  const yyyy = now.getFullYear();
  const mm = String(now.getMonth() + 1).padStart(2, "0");
  const dd = String(now.getDate()).padStart(2, "0");
  const hh = String(now.getHours()).padStart(2, "0");
  const min = String(now.getMinutes()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd} ${hh}:${min}`;
}

function getDistinctModels(devices: RobotDevice[]): string[] {
  return Array.from(
    new Set(devices.map((d) => d.model).filter((m): m is string => !!m))
  ).sort();
}

const defaultFilters: RobotFilterState = {
  searchText: "",
  model: "",
  runState: "",
  online: "",
};

function applyFilters(
  devices: RobotDevice[],
  filters: RobotFilterState
): RobotDevice[] {
  return devices.filter((d) => {
    if (filters.searchText) {
      const keyword = filters.searchText.toLowerCase();
      if (
        !d.sn.toLowerCase().includes(keyword) &&
        !d.robotName.toLowerCase().includes(keyword)
      ) {
        return false;
      }
    }
    if (filters.model && d.model !== filters.model) return false;
    if (filters.runState && d.runState !== filters.runState) return false;
    if (filters.online) {
      const isOnline = filters.online === "Online";
      if (d.online !== isOnline) return false;
    }
    return true;
  });
}

export default function RobotsPage() {
  const [navCollapsed, setNavCollapsed] = useState(true);
  const [currentDateTime, setCurrentDateTime] = useState(formatDateTime);
  const [devices, setDevices] = useState<RobotDevice[]>([]);
  const [filters, setFilters] = useState<RobotFilterState>(defaultFilters);
  const [appliedFilters, setAppliedFilters] = useState<RobotFilterState>(defaultFilters);
  const [selectedDeviceId, setSelectedDeviceId] = useState<string | null>(null);
  const [togglingDeviceId, setTogglingDeviceId] = useState<string | null>(null);

  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [syncMessage, setSyncMessage] = useState<string | null>(null);
  const [showRegisterModal, setShowRegisterModal] = useState(false);
  const [registerIp, setRegisterIp] = useState("");
  // slim 로봇은 SN 이 없다 — 여기 적은 값을 SN 으로 쓴다. 비우면 서버가 slim-<로봇 이름> 으로 만든다(AutoXing 은 무시)
  const [registerSn, setRegisterSn] = useState("");
  const [isRegistering, setIsRegistering] = useState(false);
  const [confirmModal, setConfirmModal] = useState<{
    deviceId: string;
  } | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [currentPage, setCurrentPage] = useState(1);
  const PAGE_SIZE = 10;
  const PAGE_GROUP = 5;

  useEffect(() => {
    const timer = setInterval(() => setCurrentDateTime(formatDateTime()), 1000);
    return () => clearInterval(timer);
  }, []);

  const mapLivePayload = useCallback(
    (payload: any): RobotDevice[] =>
      (payload.items ?? []).map((r: any, idx: number) => ({
        id: r.ID != null ? String(r.ID) : r.SN || r.IP || `robot-${idx}`,
        sn: r.SN ?? "-",
        robotName: r.ROBOTNAME ?? "-",
        model: r.MODEL ?? "-",
        runState: r.RUNSTATE ?? null,
        online: String(r.ONLINE).toLowerCase() === "online",
        signal: r.SIGNAL ?? null,
        power: r["POWER(%)"] ?? null,
        enable: true,
        nickname: r.NICKNAME ?? null,
        ip: r.IP ?? null,
        axbotVersion: r.AXBOT_VERSION ?? null,
        platform: r.PLATFORM ?? null,
        busiName: null,
        buildingName: null,
        robotType: (r.ROBOT_TYPE ?? "lifting") as "lifting" | "serving",
        currentTask: [],
      })),
    []
  );

  const fetchRobots = useCallback(async () => {
    try {
      const res = await fetch(`${process.env.NEXT_PUBLIC_API_URL}/api/robots/live`, {
        cache: "no-store",
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const payload = await res.json();
      setDevices(mapLivePayload(payload));
      setErrorMessage(null);
      setIsLoading(false);
    } catch (e) {
      setErrorMessage(`로봇 목록 조회 실패: ${String(e)}`);
      setIsLoading(false);
    }
  }, [mapLivePayload]);

  useEffect(() => {
    fetchRobots();
    const interval = setInterval(fetchRobots, 10000);
    return () => clearInterval(interval);
  }, [fetchRobots]);

  const models = useMemo(() => getDistinctModels(devices), [devices]);

  const displayDevices = useMemo(
    () => applyFilters(devices, appliedFilters),
    [devices, appliedFilters]
  );

  const totalPages = Math.max(1, Math.ceil(displayDevices.length / PAGE_SIZE));
  const pagedDevices = useMemo(
    () => displayDevices.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE),
    [displayDevices, currentPage]
  );

  // Reset to page 1 when applied filters change
  useEffect(() => {
    setCurrentPage(1);
  }, [appliedFilters]);

  useEffect(() => {
    if (currentPage > totalPages) setCurrentPage(totalPages);
  }, [totalPages, currentPage]);

  const pageGroupStart = Math.floor((currentPage - 1) / PAGE_GROUP) * PAGE_GROUP + 1;
  const pageNumbers = Array.from(
    { length: Math.min(PAGE_GROUP, totalPages - pageGroupStart + 1) },
    (_, i) => pageGroupStart + i
  );

  const performToggle = useCallback(
    (deviceId: string) => {
      const device = devices.find((d) => d.id === deviceId);
      if (!device) return;

      const previousValue = device.enable;
      setTogglingDeviceId(deviceId);
      setErrorMessage(null);

      setDevices((prev) =>
        prev.map((d) =>
          d.id === deviceId ? { ...d, enable: !previousValue } : d
        )
      );

      setTimeout(() => {
        if (Math.random() < 0.1) {
          setDevices((prev) =>
            prev.map((d) =>
              d.id === deviceId ? { ...d, enable: previousValue } : d
            )
          );
          setErrorMessage(`Failed to update enable state for ${device.robotName}`);
        }
        setTogglingDeviceId(null);
      }, 300);
    },
    [devices]
  );

  const handleEnableToggle = useCallback(
    (deviceId: string) => {
      const device = devices.find((d) => d.id === deviceId);
      if (!device) return;

      if (device.runState !== "IDLE" && device.runState !== null) {
        setConfirmModal({ deviceId });
        return;
      }

      performToggle(deviceId);
    },
    [devices, performToggle]
  );

  const handleConfirm = useCallback(() => {
    if (confirmModal) {
      performToggle(confirmModal.deviceId);
    }
    setConfirmModal(null);
  }, [confirmModal, performToggle]);

  const handleSearch = useCallback(() => {
    setAppliedFilters({ ...filters });
  }, [filters]);

  const handleRegisterByIp = useCallback(async () => {
    if (!registerIp.trim()) return;
    setIsRegistering(true);
    setErrorMessage(null);
    setSyncMessage(null);
    try {
      const res = await fetch(
        `${process.env.NEXT_PUBLIC_API_URL}/api/robots/register-by-ip?ip=${encodeURIComponent(registerIp.trim())}` +
          (registerSn.trim() ? `&sn=${encodeURIComponent(registerSn.trim())}` : ""),
        { method: "POST" }
      );
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      setSyncMessage(data.message);
      setShowRegisterModal(false);
      setRegisterIp("");
      setRegisterSn("");
      fetchRobots();
    } catch (e) {
      setErrorMessage(`로봇 등록 실패: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setIsRegistering(false);
    }
  }, [registerIp, registerSn]);

  const selectedDevice = selectedDeviceId
    ? devices.find((d) => d.id === selectedDeviceId) ?? null
    : null;

  // ── 편집 · 삭제 (2026-11-25) ─────────────────────────────────────────
  //  편집 = PUT /api/robots/{id} (이름 · IP · 모델). IP 를 바꾸면 서버가 속도 설정 키도 옮긴다.
  //  삭제 = DELETE /api/robots/{id} — 행을 지우지 않고 사용 안 함(is_active=0)으로 바꾼다.
  //         같은 로봇을 IP 로 다시 등록하면 서버가 그 행을 되살린다(기록 유지).
  const [editTarget, setEditTarget] = useState<RobotDevice | null>(null);
  const [editForm, setEditForm] = useState({ name: "", ip: "", model: "" });
  const [isSavingEdit, setIsSavingEdit] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<RobotDevice | null>(null);

  const openEdit = useCallback((deviceId: string) => {
    const d = devices.find((x) => x.id === deviceId);
    if (!d) return;
    setEditTarget(d);
    setEditForm({
      name: d.robotName === "-" ? "" : d.robotName,
      ip: d.ip ?? "",
      model: d.model === "-" ? "" : d.model,
    });
  }, [devices]);

  const saveEdit = useCallback(async () => {
    if (!editTarget) return;
    setIsSavingEdit(true);
    setErrorMessage(null);
    setSyncMessage(null);
    try {
      const res = await fetch(`${process.env.NEXT_PUBLIC_API_URL}/api/robots/${editTarget.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: editForm.name.trim() || undefined,
          ip_address: editForm.ip.trim(),
          model: editForm.model.trim() || undefined,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      const ipChanged = (editTarget.ip ?? "") !== editForm.ip.trim();
      setSyncMessage(
        `로봇 정보 수정 완료: ${data.name ?? editForm.name} (ID ${editTarget.id})` +
          (ipChanged ? " — IP 를 바꿨으면 서버를 다시 켜야 음성·감시가 새 IP 로 붙습니다" : "")
      );
      setEditTarget(null);
      fetchRobots();
    } catch (e) {
      setErrorMessage(`로봇 수정 실패: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setIsSavingEdit(false);
    }
  }, [editTarget, editForm, fetchRobots]);

  const confirmDelete = useCallback(async () => {
    const target = deleteTarget;
    setDeleteTarget(null);
    if (!target) return;
    setErrorMessage(null);
    setSyncMessage(null);
    try {
      const res = await fetch(`${process.env.NEXT_PUBLIC_API_URL}/api/robots/${target.id}`, {
        method: "DELETE",
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      setSyncMessage(`로봇 삭제 완료: ${target.robotName} (ID ${target.id}, SN ${target.sn})`);
      if (selectedDeviceId === target.id) setSelectedDeviceId(null);
      fetchRobots();
    } catch (e) {
      // 작업 중인 로봇은 서버가 409 로 거부한다 — 그 메시지를 그대로 보여 준다
      setErrorMessage(`로봇 삭제 실패: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, [deleteTarget, selectedDeviceId, fetchRobots]);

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
          <div className="robots-page">
            <header className="robots-page__header">
              <h1 className="robots-page__title">로봇 관리</h1>
              <button
                className="robots-page__sync-btn"
                onClick={() => setShowRegisterModal(true)}
              >
                로봇 등록
              </button>
            </header>

            {showRegisterModal && (
              <div style={{
                padding: "16px",
                background: "var(--bg-surface-2)",
                border: "1px solid var(--border-strong)",
                borderRadius: "var(--radius-card)",
                marginBottom: "8px",
                display: "flex",
                gap: "8px",
                alignItems: "center",
              }}>
                <input
                  className="input"
                  type="text"
                  placeholder="로봇 IP 주소 (예: 192.168.0.34)"
                  value={registerIp}
                  onChange={(e) => setRegisterIp(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && handleRegisterByIp()}
                  style={{ flex: 1 }}
                  disabled={isRegistering}
                />
                <input
                  className="input"
                  type="text"
                  placeholder="SN (slim 로봇만 · 비우면 slim-로봇이름)"
                  value={registerSn}
                  maxLength={100}
                  onChange={(e) => setRegisterSn(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && handleRegisterByIp()}
                  style={{ width: 280 }}
                  disabled={isRegistering}
                />
                <button
                  className="btn btn--primary"
                  onClick={handleRegisterByIp}
                  disabled={!registerIp.trim() || isRegistering}
                >
                  {isRegistering ? "등록 중..." : "등록"}
                </button>
                <button
                  className="btn btn--outline"
                  onClick={() => { setShowRegisterModal(false); setRegisterIp(""); setRegisterSn(""); }}
                >
                  취소
                </button>
              </div>
            )}

            {syncMessage && (
              <div
                style={{
                  padding: "8px 16px",
                  background: "var(--bg-success-subtle, #e6f9e6)",
                  border: "1px solid var(--color-success, #2e7d32)",
                  borderRadius: "var(--radius-control)",
                  color: "var(--color-success, #2e7d32)",
                  fontSize: "14px",
                  marginBottom: "8px",
                }}
              >
                {syncMessage}
              </div>
            )}

            <RobotFilter
              filters={filters}
              models={models}
              onFilterChange={setFilters}
              onSearch={handleSearch}
            />

            {errorMessage && (
              <div
                style={{
                  padding: "8px 16px",
                  background: "var(--bg-error-subtle)",
                  border: "1px solid var(--color-error)",
                  borderRadius: "var(--radius-control)",
                  color: "var(--color-error)",
                  fontSize: "14px",
                }}
              >
                {errorMessage}
              </div>
            )}

            {isLoading ? (
              <div className="robots-loading">
                <div className="spinner" />
              </div>
            ) : (
              <RobotTable
                devices={pagedDevices}
                onEnableToggle={handleEnableToggle}
                onInfoClick={setSelectedDeviceId}
                onEditClick={openEdit}
                onDeleteClick={(id) => setDeleteTarget(devices.find((d) => d.id === id) ?? null)}
                togglingDeviceId={togglingDeviceId}
              />
            )}

            <div className="pagination">
              <button
                className="pagination__btn"
                disabled={currentPage <= 1}
                onClick={() => setCurrentPage((p) => p - 1)}
              >
                이전
              </button>
              {pageNumbers.map((num) => (
                <button
                  key={num}
                  className={`pagination__num${num === currentPage ? " pagination__num--active" : ""}`}
                  onClick={() => setCurrentPage(num)}
                >
                  {num}
                </button>
              ))}
              <button
                className="pagination__btn"
                disabled={currentPage >= totalPages}
                onClick={() => setCurrentPage((p) => p + 1)}
              >
                다음
              </button>
              <span className="pagination__info">
                총 {displayDevices.length} 개
              </span>
            </div>
          </div>

          {selectedDevice && (
            <RobotDeviceInfo
              device={selectedDevice}
              onClose={() => setSelectedDeviceId(null)}
              onEnableToggle={handleEnableToggle}
              togglingDeviceId={togglingDeviceId}
            />
          )}

          <ConfirmModal
            open={!!confirmModal}
            title="Enable Confirmation"
            message={`This device is currently ${confirmModal ? devices.find((d) => d.id === confirmModal.deviceId)?.runState ?? "" : ""}. Are you sure you want to change its enable state?`}
            onConfirm={handleConfirm}
            onCancel={() => setConfirmModal(null)}
          />

          {/* 로봇 삭제 확인 (2026-11-25) */}
          <ConfirmModal
            open={!!deleteTarget}
            title="로봇 삭제"
            message={
              deleteTarget
                ? `${deleteTarget.robotName} (ID ${deleteTarget.id}, SN ${deleteTarget.sn}, IP ${deleteTarget.ip ?? "-"}) 를 삭제합니다. 작업 중이면 삭제되지 않습니다. 같은 로봇은 [로봇 등록]으로 다시 등록할 수 있습니다.`
                : ""
            }
            onConfirm={confirmDelete}
            onCancel={() => setDeleteTarget(null)}
          />

          {/* 로봇 편집 (2026-11-25) — 이름 · IP · 모델. 충전소·대기장소는 [정보]에서 */}
          <Modal
            open={!!editTarget}
            onClose={() => !isSavingEdit && setEditTarget(null)}
            title={editTarget ? `로봇 편집 — ID ${editTarget.id} (SN ${editTarget.sn})` : "로봇 편집"}
            width="440px"
          >
            <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
              {([
                ["name", "로봇 이름", "예: RC1"],
                ["ip", "IP 주소", "예: 192.168.30.170"],
                ["model", "모델", "예: longjack"],
              ] as const).map(([key, label, ph]) => (
                <label key={key} style={{ display: "flex", flexDirection: "column", gap: "4px", fontSize: "14px" }}>
                  {label}
                  <input
                    className="input"
                    type="text"
                    placeholder={ph}
                    value={editForm[key]}
                    onChange={(e) => setEditForm((f) => ({ ...f, [key]: e.target.value }))}
                    onKeyDown={(e) => e.key === "Enter" && saveEdit()}
                    disabled={isSavingEdit}
                  />
                </label>
              ))}
              <p style={{ margin: 0, fontSize: "13px", color: "var(--text-muted)" }}>
                IP 를 바꾸면 속도 설정도 새 IP 로 옮겨집니다. 바꾼 뒤 서버를 다시 켜 주세요.
                충전소·대기장소는 [정보]에서 지정합니다.
              </p>
              <div style={{ display: "flex", gap: "8px", justifyContent: "flex-end" }}>
                <button className="btn" onClick={() => setEditTarget(null)} disabled={isSavingEdit}>
                  취소
                </button>
                <button
                  className="btn btn--primary"
                  onClick={saveEdit}
                  disabled={isSavingEdit || !editForm.ip.trim()}
                >
                  {isSavingEdit ? "저장 중..." : "저장"}
                </button>
              </div>
            </div>
          </Modal>
        </main>
      </div>
    </div>
    </>
  );
}
