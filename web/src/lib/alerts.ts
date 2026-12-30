// Voice alerts: a pure rules engine fed one sample per map refresh (about every 60 s). No DOM here, so the replay
// check in tools can run it on recorded data. The thresholds come from a churn study over 35 recorded sessions
// (2026-10-19 to 2026-12-09): without a buffer a choppy day crossed the flip up to 45 times; with these values one
// ticker averages about 8 to 10 alerts a session. Context only, not a trade call.

export type AlertKind = "flip_cross" | "wall_near" | "wall_break" | "em_edge" | "wall_move" | "flip_move";

export const ALERT_KINDS: { kind: AlertKind; group: "price" | "levels"; label: string; hint: string }[] = [
  { kind: "flip_cross", group: "price", label: "Price crosses the gamma flip", hint: "Needs a 0.1% close past the flip, then 10 min quiet." },
  { kind: "wall_near", group: "price", label: "Price nears a wall", hint: "Within 0.1% of the call or put wall. Again only after price moves 0.25% away." },
  { kind: "wall_break", group: "price", label: "Price breaks a wall", hint: "0.1% above the call wall or below the put wall." },
  { kind: "em_edge", group: "price", label: "Price reaches an expected move edge", hint: "The 10:00 band. Once per edge per day." },
  { kind: "wall_move", group: "levels", label: "A wall moves to a new strike", hint: "Only after the new strike holds for 15 min (half of all wall changes undo sooner)." },
  { kind: "flip_move", group: "levels", label: "The gamma flip moves", hint: "0.3% or more, held for 15 min." },
];

export const RULES = {
  flipBuf: 0.001, // price must be 0.1% past the flip to count as a side
  cooldownMs: 10 * 60_000,
  wallQuietMs: 15 * 60_000, // per wall: no near within this of a near or break, no second break within this
  nearPct: 0.001,
  rearmPct: 0.0025,
  breakBuf: 0.001,
  holdMs: 15 * 60_000,
  flipMovePct: 0.003,
};

export interface AlertSample {
  t: number; // ms since epoch
  day: string; // New York session date, resets the state
  spot: number;
  flips: number[]; // every zero-gamma crossing; the engine tracks the one nearest spot
  callWall: number | null;
  putWall: number | null;
  emUpper: number | null;
  emLower: number | null;
}

export type Level = "flip" | "call wall" | "put wall" | "upper expected move" | "lower expected move";

export interface AlertEvent {
  kind: AlertKind;
  t: number;
  level: Level;
  dir: "up" | "down";
  price: number; // the level, in the map's units
  spot: number;
}

type Side = -1 | 0 | 1;
type Wall = "call" | "put";
interface WallState {
  seen: number | null; // last value seen, for near and break
  armed: boolean;
  side: -1 | 1; // last side past the break buffer
  lastNear: number;
  lastBreak: number;
  announced: number | null; // for wall_move
  cand: { value: number; since: number } | null;
}
export interface AlertState {
  day: string | null;
  lastT: number;
  flip: number | null; // the crossing being tracked
  flipSide: Side; // current side past the buffer
  flipSaid: Side; // the side last spoken (or the side at the start), so a cross back inside the cooldown is spoken later
  lastFlipCross: number;
  flipBase: number | null;
  flipCand: { sign: 1 | -1; since: number } | null;
  emUp: boolean;
  emDn: boolean;
  walls: Record<Wall, WallState>;
  prevSpot: number | null;
}

export const GAP_MS = 3 * 60_000; // longer than this between samples (stale feed, pause, hidden tab): start over quietly
const SAME_CROSSING = 0.005; // a tracked flip that moves more than 0.5% in one sample is treated as a different crossing

const wallState = (): WallState => ({ seen: null, armed: false, side: -1, lastNear: -Infinity, lastBreak: -Infinity, announced: null, cand: null });

export function newState(): AlertState {
  return {
    day: null, lastT: -Infinity, flip: null, flipSide: 0, flipSaid: 0, lastFlipCross: -Infinity, flipBase: null, flipCand: null,
    emUp: false, emDn: false, walls: { call: wallState(), put: wallState() }, prevSpot: null,
  };
}

const sideOf = (spot: number, level: number, buf: number): Side => (spot > level * (1 + buf) ? 1 : spot < level * (1 - buf) ? -1 : 0);
const dist = (spot: number, level: number) => Math.abs(spot - level) / level;
const nearestTo = (xs: number[], x: number): number | null => (xs.length ? xs.reduce((a, b) => (Math.abs(b - x) < Math.abs(a - x) ? b : a)) : null);

/** Feed one sample; returns the alerts it fires (all kinds: the caller filters by the user's picks, so turning a
 *  kind on mid-session does not replay old state). A new session, or a gap of more than 3 minutes, only sets the
 *  state (the expected move flags survive a gap, so an edge is still spoken once a day). */
export function step(st: AlertState, s: AlertSample): AlertEvent[] {
  const out: AlertEvent[] = [];
  const newDay = st.day !== s.day;
  const first = newDay || s.t - st.lastT > GAP_MS;
  if (first) {
    const keep = newDay ? null : { emUp: st.emUp, emDn: st.emDn };
    Object.assign(st, newState(), { day: s.day }, keep ?? {});
  }
  st.lastT = s.t;

  // flip: follow one crossing. When the nearest crossing is a different one (several flips, or the flip vanished and
  // came back), start that crossing over quietly instead of reading it as a cross or a move.
  const near = nearestTo(s.flips, s.spot);
  if (near === null) {
    st.flip = null;
  } else {
    const tracked = st.flip === null ? null : nearestTo(s.flips, st.flip);
    const same = tracked !== null && tracked === near && dist(tracked, st.flip!) <= SAME_CROSSING;
    const side = sideOf(s.spot, near, RULES.flipBuf);
    if (!same || first) {
      st.flipSide = side;
      st.flipSaid = side;
      st.flipBase = near;
      st.flipCand = null;
    } else {
      if (side !== 0) st.flipSide = side;
      if (st.flipSide !== 0 && st.flipSaid !== 0 && st.flipSide !== st.flipSaid && s.t - st.lastFlipCross >= RULES.cooldownMs) {
        out.push({ kind: "flip_cross", t: s.t, level: "flip", dir: st.flipSide > 0 ? "up" : "down", price: near, spot: s.spot });
        st.lastFlipCross = s.t;
        st.flipSaid = st.flipSide;
      } else if (st.flipSaid === 0 && st.flipSide !== 0) st.flipSaid = st.flipSide; // started inside the buffer
      // flip move, held
      const d = (near - st.flipBase!) / st.flipBase!;
      if (Math.abs(d) >= RULES.flipMovePct) {
        const sign = d > 0 ? 1 : -1;
        if (!st.flipCand || st.flipCand.sign !== sign) st.flipCand = { sign, since: s.t };
        else if (s.t - st.flipCand.since >= RULES.holdMs) {
          out.push({ kind: "flip_move", t: s.t, level: "flip", dir: sign > 0 ? "up" : "down", price: near, spot: s.spot });
          st.flipBase = near;
          st.flipCand = null;
        }
      } else st.flipCand = null;
    }
    st.flip = near;
  }

  // walls
  for (const w of ["call", "put"] as Wall[]) {
    const v = w === "call" ? s.callWall : s.putWall;
    const ws = st.walls[w];
    const name: Level = w === "call" ? "call wall" : "put wall";
    if (v === null) {
      ws.seen = null;
      continue;
    }
    const d = dist(s.spot, v);
    const side = sideOf(s.spot, v, RULES.breakBuf);
    if (ws.seen !== v || first) {
      // new strike (or first sight): arm only when price is not already on it. Price sitting on the wall counts as
      // not broken yet (below a call wall, above a put wall), so a breakout from there is still spoken.
      ws.armed = d > RULES.nearPct;
      ws.side = side !== 0 ? side : w === "call" ? -1 : 1;
      ws.seen = v;
    } else {
      let broke = false;
      if (side !== 0 && side !== ws.side) {
        const isBreak = (w === "call" && side > 0) || (w === "put" && side < 0);
        // a break may follow a near at once; a second break on the same wall waits out the quiet window
        if (isBreak && s.t - ws.lastBreak >= RULES.wallQuietMs) {
          out.push({ kind: "wall_break", t: s.t, level: name, dir: side > 0 ? "up" : "down", price: v, spot: s.spot });
          ws.lastBreak = s.t;
          broke = true;
        }
        ws.side = side;
      }
      // near: inside the band, or jumped across the wall between two samples. A shared call and put strike speaks once.
      const crossed = st.prevSpot !== null && (st.prevSpot - v) * (s.spot - v) < 0;
      const shared = w === "put" && s.callWall === v;
      if (ws.armed && (d <= RULES.nearPct || crossed)) {
        const quiet = s.t - Math.max(ws.lastNear, ws.lastBreak) < RULES.wallQuietMs;
        if (!broke && !quiet && !shared) {
          out.push({ kind: "wall_near", t: s.t, level: name, dir: (st.prevSpot ?? s.spot) < v ? "up" : "down", price: v, spot: s.spot });
          ws.lastNear = s.t;
        }
        ws.armed = false;
      } else if (!ws.armed && d >= RULES.rearmPct) ws.armed = true;
    }
    // wall move, held
    if (ws.announced === null || first) {
      if (ws.announced === null) ws.announced = v;
      ws.cand = null;
    } else if (v === ws.announced) ws.cand = null;
    else if (!ws.cand || ws.cand.value !== v) ws.cand = { value: v, since: s.t };
    else if (s.t - ws.cand.since >= RULES.holdMs) {
      out.push({ kind: "wall_move", t: s.t, level: name, dir: v > ws.announced ? "up" : "down", price: v, spot: s.spot });
      ws.announced = v;
      ws.cand = null;
    }
  }

  // expected move edges, once each per day
  if (!first) {
    if (s.emUpper !== null && !st.emUp && s.spot >= s.emUpper) {
      out.push({ kind: "em_edge", t: s.t, level: "upper expected move", dir: "up", price: s.emUpper, spot: s.spot });
      st.emUp = true;
    }
    if (s.emLower !== null && !st.emDn && s.spot <= s.emLower) {
      out.push({ kind: "em_edge", t: s.t, level: "lower expected move", dir: "down", price: s.emLower, spot: s.spot });
      st.emDn = true;
    }
  } else {
    // already past an edge when alerts start: no alert for it today
    st.emUp = st.emUp || (s.emUpper !== null && s.spot >= s.emUpper);
    st.emDn = st.emDn || (s.emLower !== null && s.spot <= s.emLower);
  }

  st.prevSpot = s.spot;
  return out;
}

/** "S P X", "E S": letters spoken one by one. */
export const spell = (sym: string) => sym.replace(/^\//, "").split("").join(" ");

/** The spoken line. name is the spelled symbol, fmt formats a level in the units on screen. */
export function alertText(e: AlertEvent, name: string, fmt: (v: number) => string): string {
  const p = fmt(e.price);
  switch (e.kind) {
    case "flip_cross":
      return `${name} crossed ${e.dir === "up" ? "above" : "below"} the gamma flip, ${p}.`;
    case "wall_near":
      return `${name} is nearing the ${e.level}, ${p}.`;
    case "wall_break":
      return `${name} broke ${e.dir === "up" ? "above" : "below"} the ${e.level}, ${p}.`;
    case "em_edge":
      return `${name} reached the ${e.level}, ${p}.`;
    case "wall_move":
      return `The ${name} ${e.level} moved ${e.dir} to ${p}.`;
    case "flip_move":
      return `The ${name} gamma flip moved ${e.dir} to ${p}.`;
  }
}
