import { useEffect, useRef, useState } from "react";
import type { GexMap } from "../api/types";
import { ALERT_KINDS, alertText, newState, spell, step, type AlertKind, type AlertState } from "../lib/alerts";
import { nyTime, nyToday, px } from "../lib/format";
import { futPx, toFut, type FutConv } from "../lib/futures";
import { liveOf, spotOf } from "../lib/live";
import { canSpeak, isOnline, pickVoice, saveVoice, soundAllowed, speak, voices } from "../lib/voice";

const KEY = "gexlab.alerts";
interface Settings {
  on: boolean;
  kinds: Record<AlertKind, boolean>;
}
const ALL_ON = Object.fromEntries(ALERT_KINDS.map((k) => [k.kind, true])) as Record<AlertKind, boolean>;

function readSettings(): Settings {
  try {
    const v = JSON.parse(window.localStorage.getItem(KEY) || "null");
    if (v && typeof v === "object") {
      const kinds = { ...ALL_ON };
      for (const k of ALERT_KINDS) if (typeof v.kinds?.[k.kind] === "boolean") kinds[k.kind] = v.kinds[k.kind];
      return { on: v.on === true, kinds };
    }
  } catch {
    /* fall through to the defaults */
  }
  return { on: false, kinds: ALL_ON };
}
function writeSettings(s: Settings) {
  try {
    window.localStorage.setItem(KEY, JSON.stringify(s));
  } catch {
    /* storage blocked: the settings hold for this page view */
  }
}

interface Logged {
  at: string;
  text: string;
}

/** Spoken alerts for the ticker on screen: price crossing the flip, nearing or breaking a wall, reaching an expected
 *  move edge, and walls or the flip moving. One sample per map refresh, market hours and a fresh feed only. */
/** resetKey: anything that changes the levels by choice (ticker, expiries, sign mode). A change starts the engine over
 *  quietly, so picking other expiries is never announced as a wall or flip move. */
export default function VoiceAlerts({ map, ticker, resetKey, fut }: { map: GexMap | null; ticker: string; resetKey: string; fut: FutConv | null }) {
  const [settings, setSettingsState] = useState<Settings>(readSettings);
  const [open, setOpen] = useState(false);
  const [alignRight, setAlignRight] = useState(false); // the chip can sit at the toolbar's right end on wide screens
  const [log, setLog] = useState<Logged[]>([]);
  const [toast, setToast] = useState<string | null>(null);
  const [, setVoicesTick] = useState(0);
  const engine = useRef<{ key: string; st: AlertState; asOf: string | null }>({ key: "", st: newState(), asOf: null });
  const box = useRef<HTMLDivElement>(null);
  const settingsRef = useRef(settings);
  settingsRef.current = settings;

  const setSettings = (f: (s: Settings) => Settings) =>
    setSettingsState((cur) => {
      const next = f(cur);
      writeSettings(next);
      return next;
    });

  const name = fut ? spell(fut.root) : spell(ticker);
  const fmt = (v: number) => (fut ? futPx(toFut(v, fut)) : px(v, ticker));
  const fmtRef = useRef({ name, fmt });
  fmtRef.current = { name, fmt };

  // The browser loads its voice list late; redraw the picker when it arrives.
  useEffect(() => {
    if (!canSpeak()) return;
    const on = () => setVoicesTick((n) => n + 1);
    speechSynthesis.addEventListener("voiceschanged", on);
    return () => speechSynthesis.removeEventListener("voiceschanged", on);
  }, []);

  // Close the menu on an outside click or Escape.
  useEffect(() => {
    if (!open) return;
    const down = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) setOpen(false);
    };
    const key = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", down);
    document.addEventListener("keydown", key);
    return () => {
      document.removeEventListener("mousedown", down);
      document.removeEventListener("keydown", key);
    };
  }, [open]);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 9000);
    return () => window.clearTimeout(t);
  }, [toast]);

  // One engine step per new map. The engine runs even with alerts off, so switching them on never replays old moves.
  useEffect(() => {
    if (!map || map.ticker !== ticker || map.as_of === engine.current.asOf) return;
    if (!map.feed.market_open || map.feed.stale || map.quotes?.usable === false) return;
    const live = liveOf(map);
    // SPX/NDX: no sample from the prior session's index value, and a switch between the live estimate and the
    // 15-minute-late Cboe value starts over, so the jump between the two is never read as a cross.
    if (!live && (map.spot.basis === "prior_close" || map.spot.basis === "regular_close")) return;
    const key = `${resetKey}|${live ? "live" : "map"}`;
    if (engine.current.key !== key) engine.current = { key, st: newState(), asOf: null };
    engine.current.asOf = map.as_of;
    const band = map.straddle_move?.phase === "anchored" ? map.straddle_move.band : null;
    const events = step(engine.current.st, {
      t: Date.now(),
      day: nyToday(),
      spot: spotOf(map),
      flips: map.levels.zero_gamma,
      callWall: map.levels.call_wall,
      putWall: map.levels.put_wall,
      emUpper: band?.upper ?? null,
      emLower: band?.lower ?? null,
    });
    const s = settingsRef.current;
    if (!s.on) return;
    const said = events.filter((ev) => s.kinds[ev.kind]).map((ev) => alertText(ev, fmtRef.current.name, fmtRef.current.fmt));
    if (!said.length) return;
    said.forEach((t) => speak(t));
    const at = nyTime(new Date().toISOString(), true);
    setLog((cur) => [...[...said].reverse().map((text) => ({ at, text })), ...cur].slice(0, 8));
    setToast(said[0]);
  }, [map, ticker, resetKey]);

  const toggleOn = () => {
    const on = !settings.on;
    setSettings((s) => ({ ...s, on }));
    if (on) speak("Voice alerts on.", false);
    else if (canSpeak()) speechSynthesis.cancel();
  };
  const test = () => {
    const f = map ? map.levels.nearest_zero_gamma : null;
    speak(f !== null ? `${name} crossed above the gamma flip, ${fmt(f)}.` : `${name} voice alerts are working.`, false);
  };

  const vs = voices();
  const cur = pickVoice();
  const needClick = settings.on && !soundAllowed();
  const onCount = ALERT_KINDS.filter((k) => settings.kinds[k.kind]).length;

  return (
    <div className="va" ref={box}>
      <button
        type="button"
        className={`chip ${settings.on && !needClick ? "on" : ""} ${needClick ? "va-blocked" : ""}`}
        aria-expanded={open}
        aria-haspopup="dialog"
        onClick={() => {
          const r = box.current?.getBoundingClientRect();
          setAlignRight(!!r && r.left + 348 > window.innerWidth);
          setOpen((o) => !o);
        }}
        title={needClick ? "Voice alerts are on, but the browser holds sound until you click or press a key on this page." : settings.on ? `Voice alerts on for ${ticker} (${onCount} of ${ALERT_KINDS.length} kinds)` : "Voice alerts are off. Open to switch them on and pick what to hear."}
      >
        <span className={`va-dot ${settings.on && !needClick ? "on" : ""}`} aria-hidden />
        {needClick ? "Click to allow sound" : "Voice alerts"}
      </button>
      {open && (
        <div className={`va-pop ${alignRight ? "right" : ""}`} role="dialog" aria-label="Voice alerts">
          <label className="va-row va-master">
            <input type="checkbox" checked={settings.on} onChange={toggleOn} />
            <span>
              <b>Speak alerts for {fut ? `${ticker} as ${fut.root}` : ticker}</b>
              <small>Follows the ticker on screen. Market hours and a fresh feed only.</small>
            </span>
          </label>
          {!canSpeak() && <p className="va-note warn">This browser cannot speak. Edge or Chrome can.</p>}
          {needClick && <p className="va-note warn">Click anywhere on the page once so the browser allows sound.</p>}
          {(["price", "levels"] as const).map((g) => (
            <fieldset key={g} className="va-group" disabled={!settings.on}>
              <legend>{g === "price" ? "Price action" : "Level moves"}</legend>
              {ALERT_KINDS.filter((k) => k.group === g).map((k) => (
                <label key={k.kind} className="va-row" title={k.hint}>
                  <input
                    type="checkbox"
                    checked={settings.kinds[k.kind]}
                    onChange={() => setSettings((s) => ({ ...s, kinds: { ...s.kinds, [k.kind]: !s.kinds[k.kind] } }))}
                  />
                  <span>
                    {k.label}
                    <small>{k.hint}</small>
                  </span>
                </label>
              ))}
            </fieldset>
          ))}
          {canSpeak() && (
            <div className="va-voice">
              <select
                aria-label="Voice"
                value={cur?.name ?? ""}
                onChange={(e) => {
                  saveVoice(e.target.value);
                  setVoicesTick((n) => n + 1);
                }}
              >
                {vs.length === 0 && <option value="">No English voice yet</option>}
                {vs.map((v) => (
                  <option key={v.name} value={v.name}>
                    {v.name}
                    {v.localService ? "" : " (online)"}
                  </option>
                ))}
              </select>
              <button type="button" className="chip" onClick={test}>
                Test
              </button>
            </div>
          )}
          <p className="va-note">
            The most natural voices are Edge's "Online (Natural)" and Chrome's "Google" ones.{" "}
            {isOnline(cur) ? "This voice is online: the alert text goes to Microsoft or Google to be spoken." : "This voice stays on this computer."} Keep this
            tab open: browsers slow hidden tabs, so an alert can arrive up to a minute late. Context only, not a trade call.
          </p>
          {log.length > 0 && (
            <ul className="va-log" aria-label="Recent alerts">
              {log.map((l, i) => (
                <li key={i}>
                  <span>{l.at}</span>
                  {l.text}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {toast && (
        <div className="va-toast" role="status" aria-live="polite" onClick={() => setToast(null)}>
          {toast}
        </div>
      )}
    </div>
  );
}
