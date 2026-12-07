"use client";

/**
 * slim 로봇 지도 — 맵핑 조작·진행 화면·가져오기 (docs/13 §4-3·§4-4, 결정 7 개정: 지도 원본 = 관제)
 *
 * 맵 편집기 [맵핑 시작](사업장·새 영역 이름) → 이 창. AutoXing 맵핑 창(MappingModal)을 대신한다(2026-12-07).
 * [맵핑 시작] → 사람이 로봇을 몰거나 밀며 돈다 → [저장](이름) → 관제가 지도 묶음을 받아 이 구역 맵으로 → [맵핑 끝]
 *   - 새 영역은 [저장]·[이 지도 가져오기] 때 처음 만든다(POST /api/map/areas) — 취소하면 빈 영역이 남지 않게
 *   - 맵핑 조작 → POST /api/map/slim/{robotId}/mapping {action, name, area_id}
 *   - 2초마다 GET /api/map/slim/{robotId}/mapping-status — map.seq 가 바뀌면 그림을 다시 받는다
 *   - 로봇 위치(/rcs/state 의 pose)를 점과 지나온 길로 겹쳐 그린다
 *   - [이 지도 가져오기] → POST /api/map/slim/import (로봇이 이미 가진 지도를 가져올 때)
 * 로봇에 보내기는 맵 편집기 [맵 동기화]가 한다.
 *
 * 그림 방향은 ROS 관례(첫 줄 = 위쪽 = y 최대)로 본다 [추정 — 실로봇에서 확인].
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { Modal } from "../Modal";
import { apiFetch } from "@/lib/api";

type SlimRobot = { id: number; name: string };

type MappingStatus = {
  slam_mode: string | null;
  slam_running: boolean;
  paused: boolean;
  active_map: string | null;
  map: {
    available: boolean;
    width: number | null;
    height: number | null;
    resolution: number | null;
    origin: { x?: number; y?: number; yaw?: number };
    seq: number | null;
  };
  pose: { x: number; y: number; yaw?: number } | null;
};

type Props = {
  open: boolean;
  onClose: () => void;
  robots: SlimRobot[];
  /** 이미 있는 영역에 넣을 때. 비우면 businessId·areaName 으로 새 영역을 만든다 */
  areaId: string;
  areaName: string;
  /** 새 영역을 만들 사업장 */
  businessId?: number | null;
  onImported: (mapId: number, areaId: number) => void;
};

const POLL_MS = 2000;
const TRAIL_MAX = 600;

export function SlimMapModal({ open, onClose, robots, areaId, areaName, businessId, onImported }: Props) {
  const [robotId, setRobotId] = useState<number | null>(robots[0]?.id ?? null);
  const [status, setStatus] = useState<MappingStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [imgSeq, setImgSeq] = useState<string | null>(null);
  const [trail, setTrail] = useState<{ x: number; y: number }[]>([]);
  const [deactivateOthers, setDeactivateOthers] = useState(true);
  const [importing, setImporting] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);      // 진행 중인 맵핑 조작
  const [saveName, setSaveName] = useState("");
  const lastSeq = useRef<number | null>(null);
  // 새 영역 — 처음 [저장]·[가져오기] 때 만든 영역 번호(같은 창에서 두 번 만들지 않게)
  const [createdAreaId, setCreatedAreaId] = useState("");
  useEffect(() => {
    if (open) setCreatedAreaId("");
  }, [open, areaName, businessId]);
  const effAreaId = areaId || createdAreaId;
  const canPlace = !!effAreaId || (!!businessId && !!areaName.trim());
  const ensureArea = async (): Promise<string> => {
    if (effAreaId) return effAreaId;
    if (!businessId || !areaName.trim()) throw new Error("영역이 정해지지 않았습니다");
    const r = await apiFetch<{ area_id: number }>("/api/map/areas", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ business_id: businessId, name: areaName.trim() }),
    });
    const id = String(r.area_id);
    setCreatedAreaId(id);
    return id;
  };

  useEffect(() => {
    if (open && robotId == null && robots.length) setRobotId(robots[0].id);
  }, [open, robots, robotId]);

  // 로봇을 바꾸거나 창을 열 때 초기화
  useEffect(() => {
    setStatus(null);
    setError(null);
    setTrail([]);
    setResult(null);
    lastSeq.current = null;
    setImgSeq(null);
  }, [robotId, open]);

  useEffect(() => {
    if (!open || robotId == null) return;
    let alive = true;
    const tick = () => {
      apiFetch<MappingStatus>(`/api/map/slim/${robotId}/mapping-status`)
        .then((s) => {
          if (!alive) return;
          setStatus(s);
          setError(null);
          const seq = s.map?.seq ?? null;
          if (seq !== lastSeq.current) {
            lastSeq.current = seq;
            setImgSeq(`${seq ?? 0}-${Date.now()}`);
          }
          if (s.pose) {
            const p = { x: s.pose.x, y: s.pose.y };
            setTrail((prev) => {
              const last = prev[prev.length - 1];
              if (last && Math.hypot(last.x - p.x, last.y - p.y) < 0.05) return prev;
              const next = [...prev, p];
              return next.length > TRAIL_MAX ? next.slice(next.length - TRAIL_MAX) : next;
            });
          }
        })
        .catch((e: unknown) => {
          if (alive) setError(e instanceof Error ? e.message : "상태를 받지 못했습니다");
        });
    };
    tick();
    const t = setInterval(tick, POLL_MS);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [open, robotId]);

  const m = status?.map;
  const res = m?.resolution ?? 0;
  const ox = m?.origin?.x ?? 0;
  const oy = m?.origin?.y ?? 0;
  const w = m?.width ?? 0;
  const h = m?.height ?? 0;
  // 월드 → 그림 픽셀 (맵 편집기 worldToSvg 와 같은 관례)
  const toPx = useCallback(
    (x: number, y: number) => ({ px: (x - ox) / res, py: h - (y - oy) / res }),
    [ox, oy, res, h]
  );

  const mapping = !!status && status.slam_running && status.slam_mode !== "localization";

  // 맵핑을 시작하면 저장 이름 기본값(map_MMDD_HHMM)을 채워 둔다
  useEffect(() => {
    if (!open || !mapping || saveName) return;
    apiFetch<{ name: string }>(`/api/map/slim/default-map-name`)
      .then((r) => setSaveName(r.name))
      .catch(() => {});
  }, [open, mapping, saveName]);

  const doMapping = async (action: "start" | "pause" | "resume" | "save" | "stop") => {
    if (robotId == null) return;
    if (action === "save" && (!canPlace || !saveName.trim())) return;
    if (action === "stop" && !window.confirm("맵핑을 끝낼까요? 저장하지 않은 부분은 버려집니다.")) return;
    setBusy(action);
    setResult(null);
    try {
      const saveArea = action === "save" ? await ensureArea() : "";
      const r = await apiFetch<{ message?: string; import?: { map_id: number } }>(
        `/api/map/slim/${robotId}/mapping`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action,
            name: action === "save" ? saveName.trim() : undefined,
            area_id: action === "save" ? Number(saveArea) : undefined,
            deactivate_others: deactivateOthers,
          }),
        }
      );
      if (action === "start") setTrail([]);
      if (action === "save") {
        setResult({ ok: true, text: r.message ?? "저장했습니다" });
        if (r.import?.map_id) onImported(r.import.map_id, Number(saveArea));
        setSaveName("");
      }
    } catch (e: unknown) {
      setResult({ ok: false, text: e instanceof Error ? e.message : "맵핑 조작 실패" });
    } finally {
      setBusy(null);
    }
  };

  const handleImport = async () => {
    if (robotId == null || !canPlace) return;
    setImporting(true);
    setResult(null);
    try {
      const aid = await ensureArea();
      const r = await apiFetch<{ map_id: number; message: string }>(`/api/map/slim/import`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ robot_id: robotId, area_id: Number(aid), deactivate_others: deactivateOthers }),
      });
      setResult({ ok: true, text: r.message });
      onImported(r.map_id, Number(aid));
    } catch (e: unknown) {
      setResult({ ok: false, text: e instanceof Error ? e.message : "가져오기 실패" });
    } finally {
      setImporting(false);
    }
  };

  const pose = status?.pose ?? null;
  const pp = pose && res > 0 ? toPx(pose.x, pose.y) : null;

  return (
    <Modal open={open} onClose={onClose} title={`맵핑 — 영역 '${areaName || "-"}'`} width="760px">
      <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
          <span>로봇</span>
          <select
            className="input"
            style={{ width: 200 }}
            value={robotId ?? ""}
            onChange={(e) => setRobotId(Number(e.target.value))}
          >
            {robots.map((r) => (
              <option key={r.id} value={r.id}>
                {r.name}
              </option>
            ))}
          </select>
          {status && (
            <span style={{ fontSize: 13, opacity: 0.85 }}>
              {mapping ? "🟠 맵핑 중" : "🟢 위치추정"}
              {status.paused ? " (일시정지)" : ""} · 지도 <b>{status.active_map ?? "-"}</b>
              {m && m.width ? ` · ${m.width}×${m.height}px, ${m.resolution} m/px` : ""}
              {m?.seq != null ? ` · 갱신 #${m.seq}` : ""}
            </span>
          )}
        </div>

        {error && <div style={{ color: "#e74c3c", fontSize: 13 }}>{error}</div>}

        <div
          style={{
            position: "relative",
            background: "#cdcdcd",
            border: "1px solid #555",
            height: 460,
            overflow: "auto",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          {robotId != null && imgSeq && w > 0 ? (
            <svg
              viewBox={`0 0 ${w} ${h}`}
              style={{ imageRendering: "pixelated" }}
              width="100%"
              height="100%"
            >
              <image
                href={`${process.env.NEXT_PUBLIC_API_URL ?? ""}/api/map/slim/${robotId}/map.png?seq=${imgSeq}`}
                x={0}
                y={0}
                width={w}
                height={h}
              />
              {res > 0 && trail.length > 1 && (
                <polyline
                  points={trail.map((t) => {
                    const q = toPx(t.x, t.y);
                    return `${q.px},${q.py}`;
                  }).join(" ")}
                  fill="none"
                  stroke="#2980b9"
                  strokeWidth={Math.max(1, w / 300)}
                  opacity={0.8}
                />
              )}
              {pp && (
                <g transform={`translate(${pp.px},${pp.py}) rotate(${-((pose?.yaw ?? 0) * 180) / Math.PI})`}>
                  <circle r={Math.max(3, w / 80)} fill="#e74c3c" />
                  <line x1={0} y1={0} x2={Math.max(6, w / 40)} y2={0} stroke="#e74c3c" strokeWidth={Math.max(1, w / 200)} />
                </g>
              )}
            </svg>
          ) : (
            <span style={{ opacity: 0.7 }}>{robots.length ? "지도를 받는 중…" : "등록된 slim 로봇이 없습니다"}</span>
          )}
        </div>
        <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
          {!mapping ? (
            <button className="btn" onClick={() => doMapping("start")} disabled={!!busy || !status}>
              {busy === "start" ? "시작하는 중…" : "맵핑 시작"}
            </button>
          ) : (
            <>
              {status?.paused ? (
                <button className="btn" onClick={() => doMapping("resume")} disabled={!!busy}>이어서</button>
              ) : (
                <button className="btn" onClick={() => doMapping("pause")} disabled={!!busy}>일시정지</button>
              )}
              <input
                className="input"
                style={{ width: 170 }}
                value={saveName}
                onChange={(e) => setSaveName(e.target.value.replace(/[^A-Za-z0-9_-]/g, ""))}
                placeholder="지도 이름"
                maxLength={60}
              />
              <button
                className="btn btn--primary"
                onClick={() => doMapping("save")}
                disabled={!!busy || !saveName.trim() || !canPlace}
                title={!canPlace ? "영역이 정해지지 않았습니다" : "로봇에 저장하고 관제가 지도 묶음을 받아 이 영역 맵으로 만듭니다"}
              >
                {busy === "save" ? "저장·받는 중…" : "저장"}
              </button>
              <button className="btn" onClick={() => doMapping("stop")} disabled={!!busy}>맵핑 끝</button>
            </>
          )}
        </div>
        <div style={{ fontSize: 12, opacity: 0.7 }}>
          맵핑 중 로봇은 사람이 조이스틱(로봇 웹)으로 몰거나 손으로 밉니다. [저장]하면 관제가 지도(위치추정 자료 포함)를 받아
          구역 &apos;{areaName || "-"}&apos; 의 맵으로 만듭니다. 지도 이름은 다시 쓰지 않습니다. 로봇에 보내기는 맵 편집기 [맵 동기화].
          {status && !pose ? " 로봇 위치는 로봇에 /rcs/state 가 생기면 표시됩니다." : ""}
        </div>

        <div style={{ borderTop: "1px solid #444", paddingTop: 10, display: "flex", flexDirection: "column", gap: 6 }}>
          <label style={{ fontSize: 13 }}>
            <input
              type="checkbox"
              checked={deactivateOthers}
              onChange={(e) => setDeactivateOthers(e.target.checked)}
            />{" "}
            구역 &apos;{areaName || "-"}&apos; 의 다른 맵을 비활성으로 (좌표계가 다른 맵이 섞이지 않게 — 삭제는 아님)
          </label>
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <button
              className="btn btn--primary"
              onClick={handleImport}
              disabled={importing || robotId == null || !canPlace || mapping || !status}
              title={mapping ? "맵핑 중에는 [저장]을 쓰세요" : "로봇이 지금 쓰는 지도를 가져옵니다(로봇에서 만든 옛 지도)"}
            >
              {importing ? "가져오는 중…" : "이 지도 가져오기"}
            </button>
            <span style={{ fontSize: 12, opacity: 0.75 }}>
              로봇이 지금 쓰는 지도를 가져옵니다. 같은 이름으로 가져온 적이 있으면 그림·원점만 새로 고칩니다(POI 유지). 새 지도면 충전소·렉을 [로봇으로 찍기]로 다시 찍으세요.
            </span>
          </div>
          {result && (
            <div style={{ fontSize: 13, color: result.ok ? "#2ecc71" : "#e74c3c" }}>{result.text}</div>
          )}
        </div>
      </div>
    </Modal>
  );
}
