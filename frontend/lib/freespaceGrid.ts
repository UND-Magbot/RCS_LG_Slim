// 장애물 지우개 — 칸(격자) 계산 (2026-11-25)
//
// 지우개로 문지른 자리를 맵 이미지 위의 고정 칸(기본 10 cm)으로 기록하고,
// 저장·동기화할 때는 붙어 있는 칸들을 큰 직사각형 몇 개로 합쳐 Free space 구역(regionType 12)으로 보낸다.
//  - 칸 단위로만 다루므로 "지우기 / 되살리기"가 집합 더하기·빼기로 끝난다 (도형 겹침 계산 없음)
//  - 직사각형은 칸 경계에 딱 맞으므로 다시 불러오면 같은 칸으로 되돌아간다
//
// 좌표: SVG 좌표(x, y) = 이미지 픽셀 - 이미지 크기/2  (map/page.tsx svgToWorld 와 같은 기준)

export type Pt = { x: number; y: number };
export type CellRect = { i0: number; i1: number; j0: number; j1: number };   // 칸 번호, 양 끝 포함

export type Grid = {
  cellPx: number;   // 칸 한 변 (이미지 픽셀)
  halfW: number;    // 이미지 너비 / 2
  halfH: number;    // 이미지 높이 / 2
};

export const ERASER_CELL_M = 0.1;   // 칸 한 변 10 cm

export function makeGrid(gridResolution: number, imgW: number, imgH: number): Grid {
  return { cellPx: ERASER_CELL_M / (gridResolution || 0.05), halfW: imgW / 2, halfH: imgH / 2 };
}

const key = (i: number, j: number) => `${i},${j}`;

/** 기존 장애물 지우기 구역(다각형) → 칸 집합. 칸 중심이 구역 테두리 상자 안에 들면 그 칸. */
export function polygonsToCells(polys: { points: Pt[] }[], g: Grid): Set<string> {
  const cells = new Set<string>();
  for (const p of polys) {
    if (!p.points?.length) continue;
    const xs = p.points.map((q) => q.x + g.halfW);
    const ys = p.points.map((q) => q.y + g.halfH);
    const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
    const i0 = Math.ceil(minX / g.cellPx - 0.5), i1 = Math.floor(maxX / g.cellPx - 0.5);
    const j0 = Math.ceil(minY / g.cellPx - 0.5), j1 = Math.floor(maxY / g.cellPx - 0.5);
    for (let i = i0; i <= i1; i++) for (let j = j0; j <= j1; j++) cells.add(key(i, j));
  }
  return cells;
}

/** 붓 자국(마우스가 지나간 점들) → 칸 집합. 빠르게 끌어도 빈틈이 없게 점 사이를 촘촘히 채운다. */
export function strokeToCells(points: Pt[], radiusPx: number, g: Grid): Set<string> {
  const cells = new Set<string>();
  if (!points.length) return cells;
  const step = Math.max(g.cellPx / 2, 0.5);
  const dense: Pt[] = [points[0]];
  for (let k = 1; k < points.length; k++) {
    const a = points[k - 1], b = points[k];
    const n = Math.ceil(Math.hypot(b.x - a.x, b.y - a.y) / step);
    for (let s = 1; s <= n; s++) dense.push({ x: a.x + ((b.x - a.x) * s) / n, y: a.y + ((b.y - a.y) * s) / n });
  }
  const r = Math.max(radiusPx, g.cellPx / 2);
  const rc = Math.ceil(r / g.cellPx) + 1;
  for (const p of dense) {
    const px = p.x + g.halfW, py = p.y + g.halfH;
    const ci = Math.floor(px / g.cellPx), cj = Math.floor(py / g.cellPx);
    for (let i = ci - rc; i <= ci + rc; i++) {
      for (let j = cj - rc; j <= cj + rc; j++) {
        // 칸 중심이 붓 원 안이면 지움
        const cx = (i + 0.5) * g.cellPx, cy = (j + 0.5) * g.cellPx;
        if (Math.hypot(cx - px, cy - py) <= r) cells.add(key(i, j));
      }
    }
  }
  return cells;
}

/** 칸 집합 → 직사각형 목록. 줄마다 이어진 칸을 묶고, 위아래 줄에서 같은 폭이면 하나로 합친다. */
export function cellsToRects(cells: Set<string>): CellRect[] {
  const rows = new Map<number, number[]>();
  cells.forEach((k) => {
    const [i, j] = k.split(",").map(Number);
    if (!rows.has(j)) rows.set(j, []);
    rows.get(j)!.push(i);
  });
  const out: CellRect[] = [];
  let open = new Map<string, CellRect>();          // 아직 아래로 늘어날 수 있는 직사각형 (키 = i0,i1)
  let prevJ: number | null = null;
  for (const j of Array.from(rows.keys()).sort((a, b) => a - b)) {
    const xs = rows.get(j)!.sort((a, b) => a - b);
    const runs: [number, number][] = [];
    let s = xs[0], e = xs[0];
    for (let k = 1; k < xs.length; k++) {
      if (xs[k] === e + 1) e = xs[k];
      else { runs.push([s, e]); s = e = xs[k]; }
    }
    runs.push([s, e]);
    const next = new Map<string, CellRect>();
    for (const [a, b] of runs) {
      const rk = `${a},${b}`;
      const r = open.get(rk);
      if (r && prevJ === j - 1) { r.j1 = j; next.set(rk, r); open.delete(rk); }
      else { const nr = { i0: a, i1: b, j0: j, j1: j }; out.push(nr); next.set(rk, nr); }
    }
    open = next;
    prevJ = j;
  }
  return out;
}

/** 칸 직사각형 → SVG 좌표 네 꼭짓점 (다각형 points 형식) */
export function rectToPoints(r: CellRect, g: Grid): Pt[] {
  const x0 = r.i0 * g.cellPx - g.halfW, x1 = (r.i1 + 1) * g.cellPx - g.halfW;
  const y0 = r.j0 * g.cellPx - g.halfH, y1 = (r.j1 + 1) * g.cellPx - g.halfH;
  return [{ x: x0, y: y0 }, { x: x1, y: y0 }, { x: x1, y: y1 }, { x: x0, y: y1 }];
}
