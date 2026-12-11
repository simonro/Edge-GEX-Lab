// Spoken alerts through the browser's own voices (the same approach as Edge Trader for Schwab). Edge's
// "Online (Natural)" voices and Chrome's "Google" voices sound the most human; both send the spoken text to
// Microsoft or Google. The Windows voices stay on this computer.

const VOICE_KEY = "gexlab.voiceName";

export const canSpeak = () => typeof window !== "undefined" && "speechSynthesis" in window;

export function voices(): SpeechSynthesisVoice[] {
  return canSpeak() ? speechSynthesis.getVoices().filter((v) => /^en/i.test(v.lang)) : [];
}

export function savedVoice(): string | null {
  try {
    return window.localStorage.getItem(VOICE_KEY);
  } catch {
    return null;
  }
}

export function saveVoice(name: string) {
  try {
    window.localStorage.setItem(VOICE_KEY, name);
  } catch {
    /* storage blocked: the pick holds for this page view */
  }
}

/** The picked voice, else the most natural English one offered. */
export function pickVoice(): SpeechSynthesisVoice | null {
  if (!canSpeak()) return null;
  const vs = speechSynthesis.getVoices();
  const us = (v: SpeechSynthesisVoice) => /en-US/i.test(v.lang);
  const want = savedVoice();
  return (
    (want && vs.find((v) => v.name === want)) ||
    vs.find((v) => us(v) && /natural/i.test(v.name)) ||
    vs.find((v) => us(v) && /google/i.test(v.name)) ||
    vs.find((v) => us(v) && /aria|jenny|guy|zira|david/i.test(v.name)) ||
    vs.find((v) => /^en/i.test(v.lang)) ||
    null
  );
}

/** Online voices send the text to Microsoft or Google; local ones do not. */
export const isOnline = (v: SpeechSynthesisVoice | null) => !!v && !v.localService;

export function speak(text: string, queue = true): boolean {
  if (!canSpeak()) return false;
  const u = new SpeechSynthesisUtterance(text);
  const v = pickVoice();
  if (v) u.voice = v;
  u.rate = 1.0;
  if (!queue) speechSynthesis.cancel();
  speechSynthesis.speak(u);
  return true;
}

/** Browsers speak only after the page has had a click or key press since it loaded. */
export function soundAllowed(): boolean {
  const ua = (navigator as Navigator & { userActivation?: { hasBeenActive: boolean } }).userActivation;
  return ua ? ua.hasBeenActive : true;
}
