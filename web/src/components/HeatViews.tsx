// Heatmap views beside the Live Map (display only): Board, Session, Profiles, Price pane. Data from /api/heatmap.
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import type { HeatCandle, HeatMap, HeatPositions, HeatView } from "../api/types";
import { gex, nyTime, strike as fmtStrike } from "../lib/format";

const isoNy = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" });
const nyClock = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" });
import { futPx, toFut, type FutConv } from "../lib/futures";
import { useAsync, useMeasure } from "../lib/hooks";
import "./HeatViews.css";

const COL = {
  green: [120, 210, 2] as const,
  purple: [155, 75, 232] as const,
  // Neither heat color, on a black edge, so a wall still shows on the strike it shades brightest.
  callWall: "#2FE6FF",
  putWall: "#FF8AE2",
  flip: "#C9A25E",
  spot: "#FFFFFF",
  axis: "#2a2235",
  grid: "#130f19",
  muted: "#8A8F98",
  muted2: "#5c5966",
  bg: "#000000",
  future: "#0d0a14",
};
const FONT = "11px JetBrains Mono, ui-monospace, Consolas, monospace";
const AXIS_W = 62;
const TIME_H = 26;

export function heatColor(v: number | null | undefined, max: number, alphaMax = 0.9): string {
  if (v === null || v === undefined || !Number.isFinite(v) || max <= 0) return "transparent";
  const t = Math.min(1, Math.abs(v) / max);
  const a = alphaMax * Math.pow(t, 0.7);
  const c = v >= 0 ? COL.green : COL.purple;
  return `rgba(${c[0]},${c[1]},${c[2]},${a.toFixed(3)})`;
}

function absMax(rows: (number | null)[][]): number {
  let m = 0;
  for (const r of rows) for (const v of r) if (v !== null && Number.isFinite(v)) m = Math.max(m, Math.abs(v));
  return m;
}

function levelText(v: number | null, fut: FutConv | null | undefined, digits = 0): string {
  if (v === null) return "n/a";
  return fut ? futPx(toFut(v, fut)) : v.toLocaleString("en-US", { maximumFractionDigits: digits });
}

/** Canvas sized to its box at the device pixel ratio. Calls draw on every size or data change. */
function useCanvas(draw: (ctx: CanvasRenderingContext2D, w: number, h: number) => void, height: number, deps: unknown[]) {
  const [wrap, size] = useMeasure<HTMLDivElement>();
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const c = ref.current;
    if (!c || size.width <= 0) return;
    const dpr = window.devicePixelRatio || 1;
    c.width = Math.round(size.width * dpr);
    c.height = Math.round(height * dpr);
    c.style.width = `${size.width}px`;
    c.style.height = `${height}px`;
    const ctx = c.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, size.width, height);
    ctx.font = FONT;
    draw(ctx, size.width, height);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [size.width, height, ...deps]);
  return { wrap, ref, width: size.width };
}

/** Price to y on a strike axis (strikes highest first), half a strike step of room at each end. */
function priceScale(strikes: number[], top: number, bottom: number) {
  const hi = strikes[0];
  const lo = strikes[strikes.length - 1];
  const step = strikes.length > 1 ? (hi - lo) / (strikes.length - 1) : 1;
  const max = hi + step / 2;
  const min = lo - step / 2;
  const y = (p: number) => top + ((max - p) / (max - min)) * (bottom - top);
  const rowH = (bottom - top) / Math.max(1, strikes.length);
  return { y, rowH, min, max };
}

/** Each strike's row: from halfway to the strike above to halfway to the strike below (uneven ladders included). */
export function bands(ks: number[], y: (p: number) => number): { top: number; bot: number }[] {
  return ks.map((k, i) => {
    const yk = y(k);
    const up = i > 0 ? (y(ks[i - 1]) + yk) / 2 : null;
    const dn = i < ks.length - 1 ? (yk + y(ks[i + 1])) / 2 : null;
    const top = up ?? yk - ((dn ?? yk + 1) - yk);
    const bot = dn ?? yk + (yk - (up ?? yk - 1));
    return { top, bot };
  });
}

function nearestIdx(ks: number[], p: number): number {
  let best = 0;
  ks.forEach((k, i) => {
    if (Math.abs(k - p) < Math.abs(ks[best] - p)) best = i;
  });
  return best;
}

/** Rows that get a text label: at least `gap` px apart (strike steps can be uneven). `must` strikes always keep theirs. */
export function labelRows(strikes: number[], y: (p: number) => number, must: (number | null)[] = [], gap = 13): Set<number> {
  const out = new Set<number>();
  strikes.forEach((k, i) => must.includes(k) && out.add(i));
  const kept = [...out].map((i) => y(strikes[i]));
  let last = -Infinity;
  strikes.forEach((k, i) => {
    const yk = y(k);
    if (out.has(i)) last = yk;
    else if (yk - last >= gap && kept.every((q) => Math.abs(q - yk) >= gap)) {
      out.add(i);
      last = yk;
    }
  });
  return out;
}

function strikeLabels(ctx: CanvasRenderingContext2D, strikes: number[], y: (p: number) => number, x: number, fut?: FutConv | null, must: (number | null)[] = []) {
  const rows = labelRows(strikes, y, must);
  ctx.fillStyle = COL.muted;
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  strikes.forEach((k, i) => {
    if (!rows.has(i)) return;
    ctx.fillText(fut ? futPx(toFut(k, fut)) : fmtStrike(k), x, y(k));
  });
}

const UP = "#ffffff";
const DOWN = "#ff4d4d";

/** Room at the right of the Session chart for each strike's GEX. */
const GEX_W = 66;

/** Widest candle slot in px, so a few 30m or 1H candles do not cover the heat. */
const MAX_SLOT = 26;

/** Candle sizes in minutes. */
export const TIMEFRAMES: { value: number; label: string }[] = [
  { value: 1, label: "1m" },
  { value: 3, label: "3m" },
  { value: 5, label: "5m" },
  { value: 15, label: "15m" },
  { value: 30, label: "30m" },
  { value: 60, label: "1H" },
];

/** 1 minute bars grouped into `step` minute candles counted from the session open, so 1H candles run 9:30, 10:30, ... */
export function groupBars(bars: HeatCandle[], step: number, open: string | null | undefined): HeatCandle[] {
  if (step <= 1 || !bars.length) return bars;
  const ms = step * 60000;
  const t0 = Date.parse(open ?? bars[0].t);
  const out: HeatCandle[] = [];
  let cur: number | null = null;
  for (const b of bars) {
    const k = Math.floor((Date.parse(b.t) - t0) / ms);
    if (k !== cur) {
      out.push({ ...b, t: new Date(t0 + k * ms).toISOString() });
      cur = k;
    } else {
      const g = out[out.length - 1];
      g.h = Math.max(g.h, b.h);
      g.l = Math.min(g.l, b.l);
      g.c = b.c;
    }
  }
  return out;
}

function drawCandles(ctx: CanvasRenderingContext2D, bars: HeatCandle[], xOf: (i: number, t: number) => number, w: number,
                     y: (p: number) => number, clip: { top: number; bottom: number }) {
  ctx.save();
  ctx.beginPath();
  ctx.rect(0, clip.top, 100000, clip.bottom - clip.top);
  ctx.clip();
  const bw = Math.max(1, w * 0.62);
  bars.forEach((b, i) => {
    const cx = xOf(i, Date.parse(b.t));
    const color = b.c >= b.o ? UP : DOWN;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(cx, y(b.h));
    ctx.lineTo(cx, y(b.l));
    ctx.stroke();
    const yt = y(Math.max(b.o, b.c));
    const hh = Math.max(1, y(Math.min(b.o, b.c)) - yt);
    ctx.fillStyle = color;
    ctx.fillRect(cx - bw / 2, yt, bw, hh);
  });
  ctx.restore();
}

function hLine(ctx: CanvasRenderingContext2D, y: number, x0: number, x1: number, color: string, dash: number[] = []) {
  ctx.save();
  ctx.beginPath();
  ctx.moveTo(x0, y);
  ctx.lineTo(x1, y);
  edged(ctx, color, dash.length ? 1.5 : 2, dash);
  ctx.restore();
}

function tag(ctx: CanvasRenderingContext2D, text: string, x: number, y: number, bg: string, fg = "#000", align: "left" | "right" = "left") {
  ctx.save();
  ctx.font = "bold 10px JetBrains Mono, ui-monospace, Consolas, monospace";
  const w = ctx.measureText(text).width + 8;
  const x0 = align === "left" ? x : x - w;
  ctx.fillStyle = bg;
  ctx.fillRect(x0, y - 8, w, 16);
  ctx.fillStyle = fg;
  ctx.textAlign = "left";
  ctx.textBaseline = "middle";
  ctx.fillText(text, x0 + 4, y);
  ctx.restore();
}

/** Draws the walls, flip and spot over each span. Call it before the candles and bars, then the returned function for the labels. */
function levelLines(ctx: CanvasRenderingContext2D, d: HeatMap, y: (p: number) => number, spans: [number, number][], fut: FutConv | null | undefined, tagX: number, view: { top: number; bottom: number }): () => void {
  const L = d.levels;
  const items: [number | null, string, string, number[]][] = [
    [L.call_wall, "CALL WALL", COL.callWall, []],
    [L.put_wall, "PUT WALL", COL.putWall, []],
    [L.flip, "FLIP", COL.flip, [5, 4]],
  ];
  const used: number[] = [];
  const tags: (() => void)[] = [];
  for (const [v, name, color, dash] of items) {
    if (v === null) continue;
    const yy = y(v);
    // A level beyond the strikes on screen keeps its tag at that edge, with an arrow and no line.
    const off = yy < view.top ? " \u2191" : yy > view.bottom ? " \u2193" : "";
    if (!off) spans.forEach(([a, b]) => hLine(ctx, yy, a, b, color, dash));
    let ty = Math.min(Math.max(yy, view.top + 8), view.bottom - 8);
    const push = yy > view.bottom - 60 ? -17 : 17;
    while (used.some((u) => Math.abs(u - ty) < 17)) ty += push;
    used.push(ty);
    const at = ty;
    tags.push(() => tag(ctx, `${name} ${levelText(v, fut, 2)}${off}`, tagX, at, color, "#000", "right"));
  }
  if (y(d.spot) >= view.top && y(d.spot) <= view.bottom) {
    spans.forEach(([a, b]) => hLine(ctx, y(d.spot), a, b, "rgba(255,255,255,0.55)", [2, 3]));
  }
  return () => tags.forEach((t) => t());
}

/** A wall that changes is drawn at its new strike only once it has held there for `hold` columns. */
export function steadyPath(vals: (number | null)[], hold = 3): (number | null)[] {
  const out: (number | null)[] = [];
  let cur: number | null = null;
  for (let j = 0; j < vals.length; j++) {
    const v = vals[j];
    if (cur === null) cur = v;
    else if (v !== cur) {
      let ok = true;
      for (let k = 0; k < hold; k++) if (j + k >= vals.length || vals[j + k] !== v) ok = false;
      if (ok || j + hold > vals.length) cur = v;
    }
    out.push(cur);
  }
  return out;
}

/** Stroke the current path in its color over a wider black edge, so it reads on any shade. */
function edged(ctx: CanvasRenderingContext2D, color: string, width: number, dash: number[] = []) {
  ctx.setLineDash([]);
  if (!dash.length) {
    ctx.strokeStyle = "#000";
    ctx.lineWidth = width + 3;
    ctx.stroke();
  }
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.setLineDash(dash);
  ctx.stroke();
}

/** Every strike the range button asked for, uncut. */
const allStrikes = (strikes: number[]) => ({ strikes, idx: strikes.map((_, i) => i) });

/** Strikes (highest first) cut to the session's price range plus room, so the day's action fills the panel. */
export function fitStrikes(strikes: number[], bars: HeatCandle[], spot: number, keep: (number | null)[] = []): { strikes: number[]; idx: number[] } {
  if (!bars.length || strikes.length < 8) return { strikes, idx: strikes.map((_, i) => i) };
  let hi = -Infinity, lo = Infinity;
  for (const b of bars) {
    hi = Math.max(hi, b.h);
    lo = Math.min(lo, b.l);
  }
  for (const k of keep) {
    if (k === null || k > strikes[0] || k < strikes[strikes.length - 1]) continue;
    hi = Math.max(hi, k);
    lo = Math.min(lo, k);
  }
  const pad = Math.max((hi - lo) * 0.6, spot * 0.006);
  const idx: number[] = [];
  strikes.forEach((k, i) => {
    if (k >= lo - pad && k <= hi + pad) idx.push(i);
  });
  return idx.length >= 6 ? { strikes: idx.map((i) => strikes[i]), idx } : { strikes, idx: strikes.map((_, i) => i) };
}

function Empty({ text, height }: { text: string; height: number }) {
  return (
    <div className="heat-empty" style={{ height }}>
      {text}
    </div>
  );
}

// ---------------------------------------------------------------- Board

type BoardMetric = "gex" | "vex" | "align";
type BoardKind = "net" | "call" | "put";
type AlignState = "aligned_pos" | "aligned_neg" | "diverged" | "neutral";

const ALIGN_META: Record<AlignState, { short: string; label: string; cls: string }> = {
  aligned_pos: { short: "+/+", label: "aligned +/+", cls: "hb-align hb-align-pos" },
  aligned_neg: { short: "-/-", label: "aligned -/-", cls: "hb-align hb-align-neg" },
  diverged: { short: "Div", label: "diverged", cls: "hb-align hb-align-div" },
  neutral: { short: "Neu", label: "neutral", cls: "hb-align hb-align-neu" },
};

function classifyAlign(gVal: number, vVal: number, gMax: number, vMax: number, relFloor: number): AlignState {
  if (gMax <= 0 || vMax <= 0 || Math.abs(gVal) < gMax * relFloor || Math.abs(vVal) < vMax * relFloor) {
    return "neutral";
  }
  if (gVal > 0 && vVal > 0) return "aligned_pos";
  if (gVal < 0 && vVal < 0) return "aligned_neg";
  return "diverged";
}

export function HeatBoard({ d, fut, height, selected }: { d: HeatMap; fut?: FutConv | null; height: number; selected: string[] }) {
  const [metric, setMetric] = useState<BoardMetric>("gex");
  const [kind, setKind] = useState<BoardKind>("net");
  const exps = d.expiries ?? [];
  const relFloor = d.align_rel_floor ?? 0.02;
  const minTHours = d.vex_min_t_hours ?? 0.5;
  const gNetCells = useMemo(
    () => d.strikes.map((_, i) => exps.map((e) => (e.call[i] ?? 0) + (e.put[i] ?? 0))),
    [d.strikes, exps],
  );
  const vNetCells = useMemo(
    () => d.strikes.map((_, i) => exps.map((e) => (e.vex_call?.[i] ?? 0) + (e.vex_put?.[i] ?? 0))),
    [d.strikes, exps],
  );
  const gNetRows = useMemo(() => gNetCells.map((r) => r.reduce((a, b) => a + b, 0)), [gNetCells]);
  const vNetRows = useMemo(() => vNetCells.map((r) => r.reduce((a, b) => a + b, 0)), [vNetCells]);
  const gNetMax = absMax(gNetCells);
  const vNetMax = absMax(vNetCells);
  const gNetRowMax = absMax([gNetRows]);
  const vNetRowMax = absMax([vNetRows]);
  const cells = useMemo(
    () =>
      d.strikes.map((_, i) =>
        exps.map((e) => {
          if (metric === "vex") {
            const c = e.vex_call?.[i] ?? 0;
            const p = e.vex_put?.[i] ?? 0;
            return kind === "net" ? c + p : kind === "call" ? c : p;
          }
          const c = e.call[i] ?? 0;
          const p = e.put[i] ?? 0;
          return kind === "net" ? c + p : kind === "call" ? c : p;
        }),
      ),
    [d.strikes, exps, metric, kind],
  );
  const net = cells.map((r) => r.reduce((a, b) => a + b, 0));
  const max = absMax(cells);
  const nmax = absMax([net]);
  let bi = -1, bj = -1, best = 0;
  if (metric !== "align") {
    cells.forEach((r, i) => r.forEach((v, j) => {
      if (Math.abs(v) > best) {
        best = Math.abs(v);
        bi = i;
        bj = j;
      }
    }));
  }
  const spotIdx = d.strikes.findIndex((k) => k <= d.spot);
  const today = isoNy.format(new Date(d.as_of));
  // The walls follow the selected expiries while the rows show every expiry, so each badge names what it covers.
  const sel = exps.filter((e) => selected.includes(e.expiry)).map((e) => `${Number(e.expiry.slice(5, 7))}/${Number(e.expiry.slice(8))}`);
  const scope = sel.length === exps.length ? "all" : sel.length === 1 ? sel[0] : `${sel.length} exp`;
  const scopeTitle = `for ${sel.join(", ")}`;
  const refSuffix = metric === "gex" ? "" : " (GEX structural reference)";
  const boxRef = useRef<HTMLDivElement>(null);
  const centered = useRef<string>("");
  useEffect(() => {
    const box = boxRef.current;
    const key = `${d.ticker}|${d.range_pct}`;
    if (!box || centered.current === key) return;
    const row = box.querySelector("tr.spot") as HTMLElement | null;
    if (row) box.scrollTop = Math.max(0, row.offsetTop - box.clientHeight / 2);
    centered.current = key;
  }, [d]);
  if (!exps.length) return <Empty text="No expiries with usable contracts in this range." height={height} />;
  return (
    <div className="heat-board" ref={boxRef} style={{ maxHeight: height }}>
      <div className="heat-sub">
        <div className="seg" role="group" aria-label="Board metric">
          {(["gex", "vex", "align"] as BoardMetric[]).map((m) => (
            <button key={m} type="button" aria-pressed={metric === m} onClick={() => setMetric(m)}>
              {m === "gex" ? "GEX" : m === "vex" ? "VEX" : "Align"}
            </button>
          ))}
        </div>
        {metric !== "align" && (
          <div className="seg" role="group" aria-label="Board values">
            {(["net", "call", "put"] as BoardKind[]).map((k) => (
              <button key={k} type="button" aria-pressed={kind === k} onClick={() => setKind(k)}>
                {k === "net" ? "Net" : k === "call" ? "Calls" : "Puts"}
              </button>
            ))}
          </div>
        )}
        {metric === "gex" ? (
          <span className="muted">Every expiry in the 0 to 7 day window. Largest cell outlined. Color scale: the largest cell on screen.</span>
        ) : metric === "vex" ? (
          <span className="muted">USD per +1 vol pt (+0.01 IV), calls +, puts -. T &lt; {minTHours}h clamped to 0. Largest cell outlined.</span>
        ) : (
          <span className="hb-align-key" aria-label="Align legend">
            <span><i className="hb-sw pos" />+/+</span>
            <span><i className="hb-sw neg" />-/-</span>
            <span><i className="hb-sw div" />Div</span>
            <span><i className="hb-sw neu" />Neu</span>
            <span>(floor: {Math.round(relFloor * 100)}% of max |GEX| / |VEX|)</span>
          </span>
        )}
      </div>
      <table>
        <thead>
          <tr>
            <th className="k">Strike</th>
            {exps.map((e) => {
              const days = Math.round((Date.parse(e.expiry) - Date.parse(today)) / 86400000);
              return (
                <th key={e.expiry}>
                  {new Date(`${e.expiry}T12:00:00`).toLocaleDateString("en-US", { weekday: "short", month: "numeric", day: "numeric" })}
                  <small>{days <= 0 ? "0DTE" : `+${days}d`}</small>
                </th>
              );
            })}
            <th className="net">
              Net<small>all</small>
            </th>
          </tr>
        </thead>
        <tbody>
          {d.strikes.map((k, i) => {
            const labels: [string, string, string][] = [];
            const L = d.levels;
            const cg = L.call_wall_gex != null ? ` ${gex(L.call_wall_gex)}` : "";
            const pg = L.put_wall_gex != null ? ` ${gex(L.put_wall_gex)}` : "";
            if (k === L.call_wall && k === L.put_wall) {
              // Both walls on one strike: the largest call and put GEX cancel in the Net column, so show both sides.
              labels.push([`CALL + PUT WALL ${scope}${cg}${pg ? " /" + pg : ""}`, "cpw", `Largest call GEX and largest put GEX ${scopeTitle}. They offset in the Net column.${refSuffix}`]);
            } else {
              if (k === L.call_wall) labels.push([`CALL WALL ${scope}${cg}`, "cw", `Largest call GEX ${scopeTitle}${refSuffix}`]);
              if (k === L.put_wall) labels.push([`PUT WALL ${scope}${pg}`, "pw", `Largest put GEX ${scopeTitle}${refSuffix}`]);
            }
            const rowAlign = classifyAlign(gNetRows[i], vNetRows[i], gNetRowMax, vNetRowMax, relFloor);
            const rowMeta = ALIGN_META[rowAlign];
            return (
              <tr key={k} className={i === spotIdx ? "spot" : ""}>
                <td className="k">
                  {fut ? futPx(toFut(k, fut)) : fmtStrike(k)}
                  {labels.map(([t, c, tip]) => (
                    <span key={c} className={`hb-lbl ${c}`} title={tip}>{t}</span>
                  ))}
                  {i === spotIdx && <span className="hb-lbl sp">SPOT {levelText(d.spot, fut, 2)}</span>}
                </td>
                {cells[i].map((v, j) => {
                  const e = exps[j];
                  const gCall = e.call[i];
                  const gPut = e.put[i];
                  const gNet = gNetCells[i][j];
                  const vCall = e.vex_call?.[i] ?? 0;
                  const vPut = e.vex_put?.[i] ?? 0;
                  const vNet = vNetCells[i][j];
                  const clamped = Boolean(e.vex_clamped?.[i]);
                  const align = classifyAlign(gNet, vNet, gNetMax, vNetMax, relFloor);
                  const meta = ALIGN_META[align];
                  const tip = metric === "gex"
                    ? `${fmtStrike(k)} ${e.expiry}: net ${gex(gNet)} (calls ${gex(gCall)}, puts ${gex(gPut)})`
                    : `${fmtStrike(k)} ${e.expiry}: GEX ${gex(gNet)} | VEX ${gex(vNet)} (calls ${gex(vCall)}, puts ${gex(vPut)}) | ${meta.label}${clamped ? ` (0DTE clamped: T < ${minTHours}h)` : ""}`;
                  if (metric === "align") {
                    return (
                      <td key={j} className={meta.cls} title={tip}>
                        {meta.short}
                      </td>
                    );
                  }
                  return (
                    <td key={j} className={i === bi && j === bj ? "max" : ""} style={{ background: heatColor(v, max, 0.85) }} title={tip}>
                      {gex(v)}
                    </td>
                  );
                })}
                {metric === "align" ? (
                  <td className={`net ${rowMeta.cls}`} title={`${fmtStrike(k)} Net all: GEX ${gex(gNetRows[i])} | VEX ${gex(vNetRows[i])} | ${rowMeta.label}`}>
                    {rowMeta.short}
                  </td>
                ) : (
                  <td
                    className="net"
                    style={{ background: heatColor(net[i], nmax, 0.85) }}
                    title={metric === "vex" ? `${fmtStrike(k)} Net all: GEX ${gex(gNetRows[i])} | VEX ${gex(vNetRows[i])} | ${rowMeta.label}` : undefined}
                  >
                    {gex(net[i])}
                  </td>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// ---------------------------------------------------------------- Session

export function HeatSession({ d, fut, height, tf, fitDay }: { d: HeatMap; fut?: FutConv | null; height: number; tf: number; fitDay: boolean }) {
  const s = d.session;
  const cd = d.candles;
  const [hover, setHover] = useState<{ x: number; y: number; j: number; text: string } | null>(null);
  // Minute whose GEX is printed at the right: the one under the cursor, else the latest.
  const hj = hover && s && hover.j < s.times.length ? hover.j : (s?.times.length ?? 0) - 1;
  const geo = useRef<{ x0: number; colW: number; open: number; top: number; bottom: number; min: number; max: number; ks: number[]; idx: number[] } | null>(null);
  const { wrap, ref, width } = useCanvas(
    (ctx, w, h) => {
      if (!s || !cd?.open || !cd.close || !d.strikes.length) return;
      const top = 6;
      const bottom = h - TIME_H;
      const x0 = AXIS_W;
      const x1 = w - GEX_W;
      const open = Date.parse(cd.open);
      const close = Date.parse(cd.close);
      const mins = Math.max(1, (close - open) / 60000);
      const colW = (x1 - x0) / mins;
      const fit = fitDay ? fitStrikes(d.strikes, cd.bars, d.spot) : allStrikes(d.strikes);
      const ks = fit.strikes;
      const { y, rowH, min, max: pmax } = priceScale(ks, top, bottom);
      const rows = bands(ks, y);
      geo.current = { x0, colW, open, top, bottom, min, max: pmax, ks, idx: fit.idx };
      const xOfT = (t: number) => x0 + ((t - open) / 60000) * colW;
      ctx.fillStyle = COL.future;
      ctx.fillRect(x0, top, x1 - x0, bottom - top);
      s.times.forEach((t, j) => {
        const x = xOfT(Date.parse(t));
        const thin = s.kind[j] === "modeled" && s.coverage[j] < s.coverage_min;
        ctx.fillStyle = COL.bg;
        ctx.fillRect(x, top, colW + 0.6, bottom - top);
        // Each minute has its own scale: same-day gamma and volume grow so much into the close that one scale for the
        // whole day leaves the earlier hours black.
        const max = absMax([fit.idx.map((i) => s.net[j][i])]);
        ctx.globalAlpha = thin ? 0.35 : 1;
        fit.idx.forEach((si, i) => {
          const v = s.net[j][si];
          if (v === null || v === 0) return;
          ctx.fillStyle = heatColor(v, max);
          ctx.fillRect(x, rows[i].top, colW + 0.6, rows[i].bot - rows[i].top + 0.6);
        });
        ctx.globalAlpha = 1;
        // time-axis strip: live green, held gray, modeled amber
        ctx.fillStyle = s.kind[j] === "live" ? "rgba(120,210,2,0.8)" : s.kind[j] === "held" ? "rgba(138,143,152,0.6)" : "rgba(201,162,94,0.55)";
        ctx.fillRect(x, bottom + 1, colW + 0.6, 4);
      });
      // With volume on, rebuilt minutes still use open interest alone: the lines break there instead of jumping.
      const breaks = (j: number) => d.positions_used === "oi_vol" && j > 0 && (s.kind[j] === "modeled") !== (s.kind[j - 1] === "modeled");
      const path = (vals: (number | null)[], color: string, dash: number[] = []) => {
        ctx.save();
        ctx.lineJoin = "round";
        ctx.beginPath();
        let on = false;
        vals.forEach((v, j) => {
          if (v === null || v < ks[ks.length - 1] || v > ks[0]) {
            on = false;
            return;
          }
          const x = xOfT(Date.parse(s.times[j])) + colW / 2;
          if (on && !breaks(j)) ctx.lineTo(x, y(v));
          else ctx.moveTo(x, y(v));
          on = true;
        });
        edged(ctx, color, dash.length ? 2 : 2.5, dash);
        ctx.restore();
      };
      // A wall beyond the strikes on screen runs along the edge it left through, with its strike on the longest run.
      const offView = (vals: (number | null)[], color: string, name: string) => {
        const side = (v: number | null) => (v === null ? 0 : v > ks[0] ? 1 : v < ks[ks.length - 1] ? -1 : 0);
        const runs: { a: number; b: number; v: number; dir: number }[] = [];
        vals.forEach((v, j) => {
          const dir = side(v);
          if (!dir || v === null) return;
          const last = runs[runs.length - 1];
          if (last && last.b === j - 1 && last.v === v) last.b = j;
          else runs.push({ a: j, b: j, v, dir });
        });
        if (!runs.length) return;
        const xs = (j: number) => xOfT(Date.parse(s.times[j]));
        runs.forEach((r) => hLine(ctx, r.dir > 0 ? top + 2 : bottom - 2, xs(r.a), xs(r.b) + colW, color));
        const long = runs.reduce((m, r) => (r.b - r.a > m.b - m.a ? r : m));
        const text = `${name} ${levelText(long.v, fut, 2)} ${long.dir > 0 ? "\u2191" : "\u2193"}`;
        tag(ctx, text, Math.min(xs(long.a), x1 - 130), long.dir > 0 ? top + 14 : bottom - 14, color);
      };
      const cwPath = steadyPath(s.call_wall);
      const pwPath = steadyPath(s.put_wall);
      path(cwPath, COL.callWall);
      path(pwPath, COL.putWall);
      offView(cwPath, COL.callWall, "CALL WALL");
      offView(pwPath, COL.putWall, "PUT WALL");
      path(s.flip, COL.flip, [5, 4]);
      // The last 1H candle (15:30) is cut at the close, so it is centered on the minutes it covers.
      const mid = (t: number) => (xOfT(t) + xOfT(Math.min(t + tf * 60000, close))) / 2;
      drawCandles(ctx, groupBars(cd.bars, tf, cd.open), (_i, t) => mid(t), Math.min(colW * tf, MAX_SLOT), y, { top, bottom });
      const walls = hj >= 0 ? [cwPath[hj], pwPath[hj]] : [];
      strikeLabels(ctx, ks, y, x0 - 6, fut, walls);
      if (hj >= 0) {
        const shown = labelRows(ks, y, walls);
        const cell = absMax([fit.idx.map((i) => s.net[hj][i])]);
        ctx.save();
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        fit.idx.forEach((si, i) => {
          const v = s.net[hj][si];
          const wall = ks[i] === cwPath[hj] || ks[i] === pwPath[hj];
          ctx.fillStyle = heatColor(v, cell, 0.6);
          ctx.fillRect(x1 + 4, rows[i].top, GEX_W - 4, Math.max(1, rows[i].bot - rows[i].top - (rowH > 8 ? 1 : 0)));
          // With many strikes on screen the labels thin out, but the walls always keep theirs.
          if (v === null || !shown.has(i)) return;
          ctx.font = wall ? `bold ${FONT}` : FONT;
          ctx.fillStyle = wall ? "#ffffff" : "#c9cdd4";
          ctx.fillText(gex(v), w - 4, y(ks[i]));
        });
        ctx.restore();
        ctx.fillStyle = COL.muted;
        ctx.textAlign = "right";
        ctx.textBaseline = "top";
        ctx.fillText(`GEX ${nyTime(s.times[hj])}`, w - 4, bottom + 9);
      }
      ctx.fillStyle = COL.muted;
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (let m = 0; m <= mins; m += 60) {
        const t = open + m * 60000;
        ctx.fillText(nyTime(new Date(t).toISOString()), xOfT(t), bottom + 9);
      }
    },
    height,
    [d, fut, tf, hj, fitDay],
  );
  if (!s || !cd) return <Empty text="No session data." height={height} />;
  if (!cd.bars.length) return <Empty text={cd.reason ?? "No candles yet for this session."} height={height} />;
  const onMove = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const g = geo.current;
    if (!g) return;
    const r = e.currentTarget.getBoundingClientRect();
    const mx = e.clientX - r.left;
    const my = e.clientY - r.top;
    const t = g.open + Math.floor((mx - g.x0) / g.colW) * 60000;
    const j = s.times.findIndex((x) => Date.parse(x) === t);
    const inside = my >= g.top && my <= g.bottom;
    const i = nearestIdx(g.ks, g.max - ((my - g.top) / (g.bottom - g.top)) * (g.max - g.min));
    if (j < 0 || !inside) {
      setHover(null);
      return;
    }
    const kind = s.kind[j] === "live" ? "live" : s.kind[j] === "held" ? "held from the last live minute" : "modeled";
    setHover({ x: mx, y: my, j, text: `${nyTime(s.times[j])}  ${fut ? futPx(toFut(g.ks[i], fut)) : fmtStrike(g.ks[i])}  ${gex(s.net[j][g.idx[i]])}  (${kind})` });
  };
  return (
    <div className="heat-canvas" ref={wrap}>
      <canvas ref={ref} onMouseMove={onMove} onMouseLeave={() => setHover(null)} />
      {hover && (
        <div className="heat-tip" style={{ ...(hover.x > width / 2 ? { right: width - hover.x + 12 } : { left: hover.x + 12 }), ...(hover.y > height - 60 ? { bottom: height - hover.y + 12 } : { top: hover.y + 12 }) }}>
          {hover.text}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------- bars panels (Price pane, Profiles)

/** Profiles: where each bar ended 15, 30 and 60 minutes ago. Shape and color both differ, so neither has to carry it alone. */
type PastMark = "circle" | "square" | "triangle";
const PAST: { ago: "15" | "30" | "60"; mark: PastMark; color: string }[] = [
  { ago: "15", mark: "circle", color: "#FFFFFF" },
  { ago: "30", mark: "square", color: "#FFE04A" },
  { ago: "60", mark: "triangle", color: "#FF8A3D" },
];

function pastMark(ctx: CanvasRenderingContext2D, mark: PastMark, x: number, y: number, r: number, color: string) {
  ctx.beginPath();
  if (mark === "circle") ctx.arc(x, y, r, 0, Math.PI * 2);
  else if (mark === "square") ctx.rect(x - r * 0.9, y - r * 0.9, r * 1.8, r * 1.8);
  else {
    ctx.moveTo(x, y - r * 1.2);
    ctx.lineTo(x + r * 1.15, y + r * 0.9);
    ctx.lineTo(x - r * 1.15, y + r * 0.9);
    ctx.closePath();
  }
  ctx.strokeStyle = "#000";
  ctx.lineWidth = 2;
  ctx.stroke();
  ctx.fillStyle = color;
  ctx.fill();
}

function barsPanel(ctx: CanvasRenderingContext2D, strikes: number[], vals: (number | null)[], y: (p: number) => number, rowH: number,
                   x0: number, x1: number, ghosts: { vals: (number | null)[] | null; color: string; mark: PastMark | "tick" }[]) {
  let max = 0;
  for (const v of vals) if (v !== null) max = Math.max(max, Math.abs(v));
  for (const g of ghosts) for (const v of g.vals ?? []) if (v !== null) max = Math.max(max, Math.abs(v));
  if (max <= 0) return;
  const mid = (x0 + x1) / 2;
  const half = (x1 - x0) / 2 - 6;
  ctx.strokeStyle = COL.axis;
  ctx.beginPath();
  ctx.moveTo(mid, y(strikes[0]) - rowH / 2);
  ctx.lineTo(mid, y(strikes[strikes.length - 1]) + rowH / 2);
  ctx.stroke();
  const rows = bands(strikes, y);
  const bhOf = (i: number) => Math.max(1, (rows[i].bot - rows[i].top) * 0.72);
  const bh = Math.max(1, rowH * 0.72);
  strikes.forEach((k, i) => {
    const v = vals[i];
    if (v === null || v === 0) return;
    const len = (v / max) * half;
    const h = bhOf(i);
    ctx.fillStyle = v >= 0 ? "#5B990A" : "#6C2AAE";
    ctx.fillRect(len >= 0 ? mid : mid + len, y(k) - h / 2, Math.abs(len), h);
  });
  for (const g of ghosts) {
    if (!g.vals) continue;
    ctx.fillStyle = g.color;
    strikes.forEach((k, i) => {
      const v = g.vals![i];
      if (v === null || v === 0) return;
      const x = mid + (v / max) * half;
      if (g.mark !== "tick") {
        // Strikes with next to nothing, now and then, would stack their marks on the axis and hide the ones that matter.
        if (Math.abs(x - mid) < 4 && Math.abs(((vals[i] ?? 0) / max) * half) < 4) return;
        pastMark(ctx, g.mark, x, y(k), Math.max(2.2, Math.min(4.5, rowH * 0.36)), g.color);
      } else ctx.fillRect(x - 1, y(k) - bh / 2 - 1, 2, bh + 2);
    });
  }
}

function useCandleGeometry(d: HeatMap) {
  return useMemo(() => {
    const bars = d.candles?.bars ?? [];
    return bars;
  }, [d]);
}

export function HeatPane({ d, fut, height, tf, fitDay }: { d: HeatMap; fut?: FutConv | null; height: number; tf: number; fitDay: boolean }) {
  const bars = useCandleGeometry(d);
  const { wrap, ref } = useCanvas(
    (ctx, w, h) => {
      if (!d.strikes.length || !d.now) return;
      const top = 6;
      const bottom = h - TIME_H;
      const candleW = Math.max(220, (w - AXIS_W) * 0.5);
      const cx0 = 8;
      const cx1 = cx0 + candleW;
      const ax = cx1 + AXIS_W;
      const L = d.levels;
      const fit = fitDay ? fitStrikes(d.strikes, bars, d.spot, [L.call_wall, L.put_wall, L.flip]) : allStrikes(d.strikes);
      const ks = fit.strikes;
      const pick = (v: (number | null)[] | null | undefined) => (v ? fit.idx.map((i) => v[i]) : null);
      const gNow = pick(d.now.gex)!;
      const { y, rowH } = priceScale(ks, top, bottom);
      const gmax = Math.max(...gNow.map((v) => Math.abs(v ?? 0)), 1);
      bands(ks, y).forEach((r, i) => {
        ctx.fillStyle = heatColor(gNow[i], gmax, 0.35);
        ctx.fillRect(cx0, r.top, candleW, r.bot - r.top + 0.5);
      });
      const tags = levelLines(ctx, d, y, [[cx0, cx1], [ax, w - 8]], fut, w - 10, { top, bottom });
      const grouped = groupBars(bars, tf, d.candles?.open);
      const slot = candleW / Math.max(grouped.length, 1);
      drawCandles(ctx, grouped, (i) => cx0 + slot * i + slot / 2, Math.min(slot, MAX_SLOT), y, { top, bottom });
      strikeLabels(ctx, ks, y, ax - 6, fut, [L.call_wall, L.put_wall]);
      const ago = d.ago?.["15"] ?? null;
      barsPanel(ctx, ks, gNow, y, rowH, ax + 4, w - 8, [{ vals: pick(ago?.gex), color: "#ffffff", mark: "tick" }]);
      tags();
      ctx.fillStyle = COL.muted;
      ctx.textBaseline = "top";
      ctx.textAlign = "left";
      if (bars.length) {
        ctx.fillText(nyTime(bars[0].t), cx0, bottom + 9);
        ctx.textAlign = "right";
        ctx.fillText(nyTime(bars[bars.length - 1].t), cx1, bottom + 9);
      }
      ctx.textAlign = "left";
      ctx.fillText(ago ? `white tick: ${nyTime(ago.t)}${ago.kind === "live" ? "" : ` (${ago.kind})`}` : "", ax + 4, bottom + 9);
    },
    height,
    [d, fut, bars, tf, fitDay],
  );
  if (!d.now) return <Empty text="No data." height={height} />;
  return (
    <div className="heat-canvas" ref={wrap}>
      <canvas ref={ref} />
    </div>
  );
}

export function HeatProfiles({ d, fut, height, tf, fitDay }: { d: HeatMap; fut?: FutConv | null; height: number; tf: number; fitDay: boolean }) {
  const bars = useCandleGeometry(d);
  const { wrap, ref } = useCanvas(
    (ctx, w, h) => {
      if (!d.strikes.length || !d.now) return;
      const top = 18;
      const bottom = h - TIME_H;
      const candleW = Math.max(200, (w - AXIS_W) * 0.38);
      const cx0 = 8;
      const cx1 = cx0 + candleW;
      const ax = cx1 + AXIS_W;
      const pw = (w - ax - 16) / 2;
      const L = d.levels;
      const fit = fitDay ? fitStrikes(d.strikes, bars, d.spot, [L.call_wall, L.put_wall, L.flip]) : allStrikes(d.strikes);
      const ks = fit.strikes;
      const pick = (v: (number | null)[] | null | undefined) => (v ? fit.idx.map((i) => v[i]) : null);
      const { y, rowH } = priceScale(ks, top, bottom);
      ctx.strokeStyle = COL.grid;
      ks.forEach((k) => {
        ctx.beginPath();
        ctx.moveTo(cx0, y(k));
        ctx.lineTo(w - 8, y(k));
        ctx.stroke();
      });
      const tags = levelLines(ctx, d, y, [[cx0, cx1]], fut, cx1, { top, bottom });
      const grouped = groupBars(bars, tf, d.candles?.open);
      const slot = candleW / Math.max(grouped.length, 1);
      drawCandles(ctx, grouped, (i) => cx0 + slot * i + slot / 2, Math.min(slot, MAX_SLOT), y, { top, bottom });
      strikeLabels(ctx, ks, y, ax - 6, fut, [L.call_wall, L.put_wall]);
      const ghost = (key: "gex" | "charm") =>
        [...PAST].reverse().map((p) => ({   // oldest first, so the newest mark lands on top
          vals: pick(d.ago?.[p.ago]?.[key] as (number | null)[] | null | undefined),
          color: p.color,
          mark: p.mark,
        }));
      barsPanel(ctx, ks, pick(d.now.gex)!, y, rowH, ax + 4, ax + pw, ghost("gex"));
      barsPanel(ctx, ks, pick(d.now.charm)!, y, rowH, ax + pw + 12, w - 8, ghost("charm"));
      tags();
      ctx.fillStyle = COL.muted;
      ctx.textBaseline = "top";
      ctx.textAlign = "center";
      ctx.fillText("Net GEX ($ per 1% move)", ax + 4 + pw / 2, 2);
      ctx.fillText("Charm ($ of dealer delta per hour)", ax + pw + 12 + pw / 2, 2);
      ctx.textAlign = "left";
      if (bars.length) {
        ctx.fillText(nyTime(bars[0].t), cx0, bottom + 9);
        ctx.textAlign = "right";
        ctx.fillText(nyTime(bars[bars.length - 1].t), cx1, bottom + 9);
      }
    },
    height,
    [d, fut, bars, tf, fitDay],
  );
  if (!d.now) return <Empty text="No data." height={height} />;
  return (
    <div className="heat-canvas" ref={wrap}>
      <canvas ref={ref} />
    </div>
  );
}

// ---------------------------------------------------------------- panel body (fetch, positions toggle, notes)

export type MapView = "map" | HeatView;
const VIEW_KEY = "gexlab.view";
const POS_KEY = "gexlab.heatPositions";
const TF_KEY = "gexlab.heatTimeframe";

export const VIEW_OPTIONS: { value: MapView; label: string; title: string }[] = [
  { value: "map", label: "Map", title: "GEX by strike, the map you know" },
  { value: "board", label: "Board", title: "Strike by expiry heatmap" },
  { value: "session", label: "Session", title: "Strike by minute heatmap with candles" },
  { value: "profiles", label: "Profiles", title: "Candles beside GEX and charm, with 15, 30 and 60 minutes ago" },
  { value: "pane", label: "Price pane", title: "Candles on a GEX-shaded background beside the bars" },
];

export function readView(): MapView {
  try {
    const v = window.localStorage.getItem(VIEW_KEY);
    return VIEW_OPTIONS.some((o) => o.value === v) ? (v as MapView) : "map";
  } catch {
    return "map";
  }
}

export function storeView(v: MapView) {
  try {
    window.localStorage.setItem(VIEW_KEY, v);
  } catch {
    /* storage blocked: the choice lasts this visit */
  }
}

function readPositions(): HeatPositions {
  try {
    return window.localStorage.getItem(POS_KEY) === "oi_vol" ? "oi_vol" : "oi";
  } catch {
    return "oi";
  }
}

function readTimeframe(): number {
  try {
    const v = Number(window.localStorage.getItem(TF_KEY));
    return TIMEFRAMES.some((o) => o.value === v) ? v : 5;
  } catch {
    return 5;
  }
}

export const POS_NOTE: Record<HeatPositions, string> = {
  oi: "Positions: open interest from the last OCC count.",
  oi_vol:
    "Positions: open interest plus today's traded volume. Volume has no side and counts closing trades too, so each side is an upper bound on today's positions and net can land either way. The chart, headline, levels and expiry table follow this switch. Guidance and alerts stay on open interest.",
};

/** The positions switch, shared by the Map and the heat views, kept for the next visit. */
export function usePositions(): [HeatPositions, (p: HeatPositions) => void] {
  const [positions, setState] = useState<HeatPositions>(readPositions);
  const set = (p: HeatPositions) => {
    setState(p);
    try {
      window.localStorage.setItem(POS_KEY, p);
    } catch {
      /* storage blocked: the choice lasts this visit */
    }
  };
  return [positions, set];
}

export function PositionsSwitch({ positions, setPositions }: { positions: HeatPositions; setPositions: (p: HeatPositions) => void }) {
  return (
    <div className="seg" role="group" aria-label="Positions">
      <button type="button" aria-pressed={positions === "oi"} onClick={() => setPositions("oi")} title={POS_NOTE.oi}>
        Open interest
      </button>
      <button type="button" aria-pressed={positions === "oi_vol"} onClick={() => setPositions("oi_vol")} title={POS_NOTE.oi_vol}>
        OI + today's volume
      </button>
    </div>
  );
}

export function HeatPanel({ ticker, view, positions, setPositions, expiries, rangePct, fitDay, fut, height, refreshKey, signedMode }: {
  ticker: string;
  positions: HeatPositions;
  setPositions: (p: HeatPositions) => void;
  view: HeatView;
  expiries: string[];
  rangePct: number;
  /** Auto range: zoom the candle views to the day's prices. Off when the user picked a +-% range. */
  fitDay: boolean;
  fut?: FutConv | null;
  height: number;
  refreshKey: string | null;
  signedMode: boolean;
}) {
  const [tf, setTfState] = useState<number>(readTimeframe);
  const setTf = (v: number) => {
    setTfState(v);
    try {
      window.localStorage.setItem(TF_KEY, String(v));
    } catch {
      /* ignore */
    }
  };
  const ek = expiries.join(",");
  const res = useAsync<HeatMap>(() => api.heatmap(ticker, view, positions, expiries, rangePct), [ticker, view, positions, ek, rangePct, refreshKey], expiries.length > 0);
  const d = res.data && res.data.ticker === ticker && res.data.view === view && res.data.range_pct === rangePct && res.data.positions === positions ? res.data : null;
  const bodyH = Math.max(380, height - 34);
  const s = d?.session;
  const counts = s ? { live: s.kind.filter((k) => k === "live").length, held: s.kind.filter((k) => k === "held").length, modeled: s.kind.filter((k) => k === "modeled").length } : null;
  return (
    <div className="heat-panel">
      <div className="heat-bar">
        <PositionsSwitch positions={positions} setPositions={setPositions} />
        {view !== "board" && (
          <div className="seg" role="group" aria-label="Candle size">
            {TIMEFRAMES.map((o) => (
              <button key={o.value} type="button" aria-pressed={tf === o.value} onClick={() => setTf(o.value)} title={o.value === 60 ? "1 hour candles, from the open" : `${o.value} minute candles`}>
                {o.label}
              </button>
            ))}
          </div>
        )}
        {d?.candles?.label && <span className="muted">{d.candles.label}</span>}
        {d && view !== "board" && (
          <span className="heat-key">
            <i className="cw" /> call wall <i className="pw" /> put wall <i className="fl" /> flip
          </span>
        )}
        {d && view === "profiles" && (
          <span className="heat-key">
            {PAST.map((p) => (
              <Fragment key={p.ago}>
                <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true" fill={p.color}>
                  {p.mark === "circle" ? <circle cx="6" cy="6" r="4.5" /> : p.mark === "square" ? <rect x="2" y="2" width="8" height="8" /> : <path d="M6 1 11 10.5H1z" />}
                </svg>{" "}
                {p.ago} min ago
              </Fragment>
            ))}
          </span>
        )}
        {res.loading && <span className="muted">Loading…</span>}
      </div>
      {res.error && !d ? (
        <Empty text={`Could not load this view: ${res.error.message}`} height={bodyH} />
      ) : !d ? (
        <div className="heat-empty" style={{ height: bodyH }} />
      ) : view === "board" ? (
        <HeatBoard d={d} fut={fut} height={bodyH} selected={expiries} />
      ) : view === "session" ? (
        <HeatSession d={d} fut={fut} height={bodyH} tf={tf} fitDay={fitDay} />
      ) : view === "profiles" ? (
        <HeatProfiles d={d} fut={fut} height={bodyH} tf={tf} fitDay={fitDay} />
      ) : (
        <HeatPane d={d} fut={fut} height={bodyH} tf={tf} fitDay={fitDay} />
      )}
      <div className="chart-notes">
        <p>
          <b>{positions === "oi" ? "Open interest." : "OI + today's volume."}</b> {POS_NOTE[positions]}
        </p>
        {d && positions === "oi_vol" && !d.volume_available && <p className="warn">No volume for today yet (before the open, or this source sends none), so the view shows open interest.</p>}
        {!signedMode && <p>Heat views are always signed (calls +, puts -). The unsigned switch applies to the Map tab only.</p>}
        {view === "board" && (
          <p>
            <b>Walls:</b> the strike with the most call GEX (call wall) or put GEX (put wall) in the expiries selected above, the same as the Map. Cells show calls minus puts, so a call wall can sit on a negative row when the puts there are bigger. Hover a cell for the split.
          </p>
        )}
        {view === "board" && (
          <p>
            <b>VEX / Align:</b> VEX is dealer vanna exposure in USD per +1 vol point (+0.01 IV move, calls +, puts -) using the same positions and multiplier as GEX. Contracts with less than {d?.vex_min_t_hours ?? 0.5}h to settlement are clamped to 0 to avoid 0DTE spikes (noted in cell tooltips). Align compares net GEX and net VEX signs; cells below {Math.round((d?.align_rel_floor ?? 0.02) * 100)}% of peak |GEX| or |VEX| are labeled neutral. Wall badges always mark GEX structural reference levels.
          </p>
        )}
        {view === "session" && d?.modeled_allowed === false && (
          <p className="warn">Outside this session's hours the chain has moved on (settled expiries gone, new open interest), so only the minutes the lab recorded are shown. Candles stay.</p>
        )}
        {view === "session" && (
          <p>
            <b>Shading:</b> each minute has its own scale, the brightest strike being the biggest one on screen at that minute. Compare strikes within a minute, not brightness between two times; the dollars are in the right column.
          </p>
        )}
        {view === "session" && (
          <p>
            <b>Right column:</b> net GEX at each strike for the latest minute, $ per 1% move. Point at any minute to see that minute's numbers. Walls in bold.
          </p>
        )}
        {view === "session" && counts && (
          <p>
            <b>Columns:</b> {counts.live} live (the lab fetched that minute), {counts.held} held (a gap of up to 3 minutes repeats the last live chain at that minute's price), {counts.modeled} modeled (before the lab opened or a longer gap: today's open
            interest with today's IV smile slid with price, so it shows where the walls sat for that price, not a recorded chain). Held minutes keep the last live volume. Modeled minutes use open interest in both modes, so with volume on the lines break there. Faded columns: the smile did not cover that price well. After the close, contracts that expired today are gone from the chain, so the rebuilt day shows the expiries still listed.
          </p>
        )}
        {(view === "profiles" || view === "pane") && (
          <p>
            {view === "profiles"
              ? "Marks: where each bar ended 15 (white circle), 30 (yellow square) and 60 (orange triangle) minutes ago; left out where the bar is next to nothing, now and then. Charm: how much the dealers' delta changes per hour with price unchanged (calendar time, a same-day option counts at least 30 minutes left); their hedge trade is the opposite sign."
              : "Background shade: net GEX at each strike now. White ticks on the bars: 15 minutes ago."}
          </p>
        )}
        {view !== "board" && d?.now_from && (
          <p>
            <b>After the close:</b> {view === "session" ? "the wall and flip labels show" : view === "profiles" ? "the bars, levels and marks show" : "the bars, levels and ticks show"} {nyClock.format(new Date(d.now_from.t))} ET, the last minute the lab saw live. A chain fetched after the close can differ (expired contracts gone, after hours open interest), so the view stays on the session.
          </p>
        )}
        {(view === "profiles" || view === "pane") && d?.marks_other_session && (
          <p>
            <b>Before today's session:</b> the bars use the latest chain. The minutes the lab saved belong to the last session, so the {view === "profiles" ? "15, 30 and 60 minute marks" : "15 minute ticks"} return once today's session is on screen.
          </p>
        )}
        {(view === "profiles" || view === "pane") && !!d?.ago_no_volume?.length && (
          <p className="warn">
            No marks for {d.ago_no_volume.join(", ")} minutes ago: the lab has no volume saved from then. It saves a ticker's volume only while that ticker is on screen.
          </p>
        )}
        {d?.candles?.reason && <p className="warn">{d.candles.reason}</p>}
      </div>
    </div>
  );
}
