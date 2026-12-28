// Shared short-form template: hook shot + title → footage under the voice → optional data card,
// with word-by-word captions (the spoken word is boxed in the accent colour as it's said). Voice-only.
// Each pipeline sets its look with `theme` (pipelines/<name>/pipeline.json). Defaults: bold white uppercase captions, red highlight.
import React from "react";
import {
  AbsoluteFill, Audio, Easing, OffthreadVideo, Sequence, continueRender, delayRender, interpolate, spring,
  staticFile, useCurrentFrame, useVideoConfig,
} from "remotion";
import { loadFont } from "@remotion/google-fonts/Montserrat";
import { loadFont as loadBarlow } from "@remotion/google-fonts/Barlow";

const { fontFamily: montserrat } = loadFont("normal", { weights: ["500", "600", "800"], subsets: ["latin"] });
const { fontFamily: barlow } = loadBarlow("normal", { weights: ["600", "700", "800"], subsets: ["latin"] });
loadBarlow("italic", { weights: ["600", "700", "800"], subsets: ["latin"] });
// Bundled fonts (any other name falls back to a font installed on the rendering machine).
const BUNDLED: Record<string, string> = { Montserrat: montserrat, Barlow: barlow };

export const FPS = 30;
const SIDE = 160; // px kept free of words left and right: the apps' buttons cover the right side
const whole = (s: string) => s.replace(/-/g, "-\u2060"); // a title never breaks inside a word like single-leg
const TWO_LINES = 38; // letters of a caption that fit on two lines, so a third never reaches down into the apps' own text

export type Theme = {
  font?: string;       // "Barlow" or "Montserrat" (bundled) or any font installed on the rendering machine
  italic?: boolean;
  outline?: number;    // outline thickness in px (0 = soft drop shadow instead)
  outlineColor?: string;
  fontFile?: string;   // optional brand font file (.ttf/.otf/.woff2) shipped with the job; overrides `font`
  accent?: string;     // highlight box behind the spoken word
  text?: string;       // caption/title colour
  uppercase?: boolean;
  titleTop?: number;   // px from top (frame is 1080×1920)
  captionTop?: number;
};
const DEFAULTS: Required<Theme> = {
  font: "Barlow", italic: false, outline: 7, outlineColor: "#000000", fontFile: "", accent: "#D7262E", text: "#FFFFFF", uppercase: true, titleTop: 240, captionTop: 1180,
};
const ThemeCtx = React.createContext<Required<Theme> & { family: string }>({ ...DEFAULTS, family: montserrat });
const useTheme = () => React.useContext(ThemeCtx);

// Load a brand font file before the first frame renders.
function useFontFile(file: string): boolean {
  const [handle] = React.useState(() => (file ? delayRender("brand font") : null));
  const [ok, setOk] = React.useState(false);
  React.useEffect(() => {
    if (!file || handle === null) return;
    new FontFace("BrandFont", `url(${staticFile(file)})`).load()
      .then((f) => { document.fonts.add(f); setOk(true); })
      .catch(() => setOk(false))
      .finally(() => continueRender(handle));
  }, [file, handle]);
  return ok;
}

export type Word = { w: string; start: number; end: number };
// A shot starts at `at` seconds (aligned to a sentence start by the director) and runs until the next shot.
// fadeOut: cross-fades into the next shot; fadeIn: starts `pad` s early and cross-fades in (clips over a noisy talking head)
export type Shot = { src: string; at: number; startFrom?: number; why?: string; fadeOut?: boolean; fadeIn?: boolean; pad?: number };
export type ShortProps = {
  durationInSeconds: number;
  theme?: Theme;
  voice: string | null; // path under public/
  hook: {
    src: string; startFrom?: number; end: number;
    title: string; subtitle?: string; stamp?: string[];
    stampSize?: number;     // px; default 40. A larger stamp reads better on a phone
    titleFrom?: number;     // seconds: title and subtitle fade in here, with the opener, when a face leads (unset or 0: from the first frame)
    persistTitle?: boolean; // keep title + subtitle on screen for the whole video
    subtitleUntil?: number; // seconds: the subtitle leaves here while the title stays (unset: as long as the title)
    stampUntil?: number;    // seconds: the stamp (such as measurements on an opener) leaves with that shot
    stampWindows?: { from: number; to: number }[]; // or: show the stamp only in these windows (the opener shots)
    dates?: { text: string; size?: string; side?: "left" | "right"; from: number; to: number; fade?: number }[]; // fade: seconds it fades in (not from the first frame) and, after `to`, out with its picture. A comparison: the day a shot was filmed, and the measurements known for that day, above it; with a side, above that half
    fadeOut?: boolean;      // the opening shot cross-fades into the next shot
  };
  captionsLow?: { until?: number; windows?: { from: number; to: number }[]; top: number }; // captions sit lower over close opener shots
  shots: Shot[];
  words: Word[]; // verbatim transcript, word timestamps in seconds
  dataCard?: { lines: string[]; from: number; to?: number; underTitle?: boolean }; // underTitle: small, just below the title
};

const shadow = "0 2px 6px rgba(0,0,0,0.85), 0 0 2px rgba(0,0,0,0.9)";
// Outline (stroke drawn behind the fill so letters keep their weight) or a soft shadow.
const edge = (th: Required<Theme>, scale = 1): React.CSSProperties => th.outline > 0
  ? { WebkitTextStroke: `${th.outline * 2 * scale}px ${th.outlineColor}`, paintOrder: "stroke fill", textShadow: "none" }
  : { textShadow: shadow };

type Group = { words: Word[]; start: number; end: number };

// Caption groups: ~2 short lines; break at sentence ends, pauses, commas (2+ words), or 5 words.
export function groupWords(words: Word[]): Group[] {
  const groups: Group[] = [];
  let cur: Word[] = [];
  const flush = () => {
    if (cur.length) groups.push({ words: cur, start: cur[0].start, end: cur[cur.length - 1].end });
    cur = [];
  };
  // Words left until the next clause end (., ?, ! or comma), counting from index i.
  const toClauseEnd = (i: number) => {
    let n = 0;
    for (let j = i; j < words.length; j++) { n++; if (/[.?!,]$/.test(words[j].w)) break; }
    return n;
  };
  words.forEach((w, i) => {
    const prev = words[i - 1];
    // At the 5-word cap, keep going (up to 7) rather than strand 1–2 words before a clause end ("9 to 5,").
    const full = cur.length >= 7 || (cur.length >= 5 && toClauseEnd(i) > 2);
    const long = cur.reduce((n, x) => n + x.w.length + 1, w.w.length) > TWO_LINES;
    if (cur.length && (full || long || w.start - prev.end > 0.5 || /[.?!]$/.test(prev.w) || (/,$/.test(prev.w) && cur.length >= 2))) flush();
    cur.push(w);
  });
  flush();
  // Hold each caption until the next one starts if the gap is short (no flicker).
  groups.forEach((g, i) => {
    const next = groups[i + 1];
    g.end = next ? (next.start - g.end < 0.6 ? next.start : g.end + 0.3) : g.end + 0.4;
  });
  return groups;
}

const inLow = (t: number, low?: { until?: number; windows?: { from: number; to: number }[]; top: number }) =>
  !!low && ((low.until !== undefined && t < low.until) || (low.windows || []).some((w) => t >= w.from && t < w.to));

const Captions: React.FC<{ words: Word[]; low?: { until?: number; windows?: { from: number; to: number }[]; top: number } }> = ({ words, low }) => {
  const th = useTheme();
  const frame = useCurrentFrame();
  const t = frame / FPS;
  const groups = React.useMemo(() => groupWords(words), [words]);
  const g = groups.find((x) => t >= x.start && t < x.end);
  if (!g) return null;
  // Active word = the last word that has started; stays lit through short pauses.
  let active = -1;
  g.words.forEach((w, i) => { if (t >= w.start) active = i; });
  const pop = spring({ frame: frame - Math.round(g.start * FPS), fps: FPS, config: { damping: 14, stiffness: 220 }, durationInFrames: 6 });
  return (
    <div style={{
      position: "absolute", top: low && inLow(t, low) ? low.top : th.captionTop, left: SIDE, right: SIDE, textAlign: "center",
      fontFamily: th.family, fontWeight: 800, fontSize: 62, lineHeight: 1.25, color: th.text,
      textTransform: th.uppercase ? "uppercase" : "none", ...edge(th), letterSpacing: 0.5,
      fontStyle: th.italic ? "italic" : "normal",
      transform: `scale(${interpolate(pop, [0, 1], [0.88, 1])})`, opacity: interpolate(pop, [0, 1], [0.4, 1]),
    }}>
      {g.words.map((w, i) => (
        <React.Fragment key={i}>
          <span style={i === active ? {
            background: th.accent, padding: "0 8px", margin: "0 -5px", borderRadius: 8, ...edge(th, 0.5),
            boxDecorationBreak: "clone", WebkitBoxDecorationBreak: "clone",
          } : { padding: "0 8px", margin: "0 -5px" }}>{w.w}</span>{" "}
        </React.Fragment>
      ))}
    </div>
  );
};

// How visible a date is while the picture it belongs to fades in and out.
export function softly(frame: number, d: { from: number; to: number; fade?: number }): number {
  if (!d.fade) return 1;
  const t = frame / FPS;
  const into = d.from > 0 ? (t - d.from) / d.fade : 1;
  return Math.max(0, Math.min(1, into, 1 - (t - d.to) / d.fade));
}

// Fade + slight rise, used for title, subtitle, stamp and each data-card line.
const Reveal: React.FC<{ delay?: number; rise?: number; children: React.ReactNode }> = ({ delay = 0, rise = 9, children }) => {
  const frame = useCurrentFrame();
  const p = rise <= 0 ? 1
    : interpolate(frame - delay, [0, rise], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp", easing: Easing.out(Easing.cubic) });
  return <div style={{ opacity: p, transform: `translateY(${(1 - p) * 18}px)` }}>{children}</div>;
};

// Result lines (data card under the title) rise one after another, 8 frames apart. When the card is on screen too
// briefly for the last line to finish rising, all lines rise together (faster on a very short card), so every
// approved line is shown in full.
export function resultReveal(lines: number, len: number): { step: number; rise: number } {
  if ((lines - 1) * 8 + 9 < len) return { step: 8, rise: 9 };  // the last line is fully up before the card's last frame
  return { step: 0, rise: Math.min(9, Math.floor(len / 3)) };
}

// The subtitle's box under the title (its visible copies and the invisible copy that reserves its space).
const SUBTITLE: React.CSSProperties = { fontWeight: 600, fontSize: 42, marginTop: 12 };

// Shirtless/opener footage fades out (cross-fades into the next shot) over FADE frames.
const FADE = 15;
const PHOTO = { single: 305, half: 528, halfWidth: 534, captions: 1440 }; // where the text goes; the photos' own places are in cards/clip.py
const FadeOut: React.FC<{ len: number; fade: number; fadeIn?: number; children: React.ReactNode }> = ({ len, fade, fadeIn = 0, children }) => {
  const frame = useCurrentFrame();
  const out = fade ? interpolate(frame, [len - fade, len], [1, 0], { extrapolateLeft: "clamp", extrapolateRight: "clamp" }) : 1;
  const inn = fadeIn ? interpolate(frame, [0, fadeIn], [0, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" }) : 1;
  const o = Math.min(out, inn);
  return <div style={{ opacity: o, width: "100%", height: "100%" }}>{children}</div>;
};

const Fill: React.FC<{ src: string; startFrom?: number }> = ({ src, startFrom = 0 }) => (
  <OffthreadVideo src={staticFile(src)} muted startFrom={Math.round(startFrom * FPS)}
    style={{ width: "100%", height: "100%", objectFit: "cover" }} />
);

export const Short: React.FC<ShortProps> = (p) => {
  const { durationInFrames } = useVideoConfig();
  const frame = useCurrentFrame();
  const t = { ...DEFAULTS, ...(p.theme || {}) };
  const brandLoaded = useFontFile(t.fontFile);
  const family = brandLoaded ? "BrandFont" : BUNDLED[t.font] ?? `"${t.font}", ${barlow}`;
  const th = { ...t, family };
  const fontFamily = family;
  const hookFrames = Math.round(p.hook.end * FPS);
  const shots = [...p.shots].sort((a, b) => a.at - b.at);
  const titleFrames = p.hook.persistTitle ? durationInFrames : hookFrames;
  const dates = p.hook.dates ?? [];
  const low = dates.length ? { windows: dates, top: PHOTO.captions } : p.captionsLow;
  const titleFrom = Math.min(titleFrames - 1, Math.round((p.hook.titleFrom ?? 0) * FPS));

  return (
    <ThemeCtx.Provider value={th}>
    <AbsoluteFill style={{ backgroundColor: "black" }}>
      {!p.hook.fadeOut && (
        <Sequence durationInFrames={hookFrames}>
          <Fill src={p.hook.src} startFrom={p.hook.startFrom} />
        </Sequence>
      )}

      {/* fading shots are drawn after the others so they fade over the next shot; text comes later still */}
      {shots.map((s, i) => ({ s, i })).sort((a, b) => Number(!!(a.s.fadeOut || a.s.fadeIn)) - Number(!!(b.s.fadeOut || b.s.fadeIn))).map(({ s, i }) => {
        const from = Math.max(hookFrames, Math.round(s.at * FPS));
        const to = i + 1 < shots.length ? Math.round(shots[i + 1].at * FPS) : durationInFrames;
        const pre = s.fadeIn ? Math.round((s.pad ?? 0) * FPS) : 0; // starts early and fades in over the talking head
        const post = s.fadeOut ? FADE : 0;
        return to > from ? (
          <Sequence key={i} from={from - pre} durationInFrames={to - from + pre + post}>
            {s.fadeOut || s.fadeIn
              ? <FadeOut len={to - from + pre + post} fade={post} fadeIn={pre}><Fill src={s.src} startFrom={s.startFrom} /></FadeOut>
              : <Fill src={s.src} startFrom={s.startFrom} />}
          </Sequence>
        ) : null;
      })}
      {p.hook.fadeOut && (
        <Sequence durationInFrames={hookFrames + FADE}>
          <FadeOut len={hookFrames + FADE} fade={FADE}><Fill src={p.hook.src} startFrom={p.hook.startFrom} /></FadeOut>
        </Sequence>
      )}

      <Sequence from={titleFrom} durationInFrames={titleFrames - titleFrom}>
        <FadeOut len={titleFrames - titleFrom} fade={0} fadeIn={titleFrom ? FADE : 0}>
        <div style={{ position: "absolute", top: th.titleTop, left: SIDE, right: SIDE, textAlign: "center", fontFamily, color: th.text, ...edge(th, 0.8) }}>
          <div style={{ fontWeight: 800, fontSize: 56, lineHeight: 1.15, textWrap: "balance" } as React.CSSProperties}>{whole(p.hook.title)}</div>
          {p.hook.subtitle && p.hook.subtitleUntil === undefined && <div style={SUBTITLE}>{p.hook.subtitle}</div>}
        </div>
        </FadeOut>
      </Sequence>
      {p.hook.subtitle && p.hook.subtitleUntil !== undefined && Math.round(p.hook.subtitleUntil * FPS) > 0 && (
        <Sequence durationInFrames={Math.min(titleFrames, Math.round(p.hook.subtitleUntil * FPS))}>
          {/* under an invisible copy of the title, so it sits exactly where a full-length subtitle would */}
          <div style={{ position: "absolute", top: th.titleTop, left: SIDE, right: SIDE, textAlign: "center", fontFamily, color: th.text }}>
            <div style={{ visibility: "hidden", fontWeight: 800, fontSize: 56, lineHeight: 1.15, textWrap: "balance" } as React.CSSProperties}>{whole(p.hook.title)}</div>
            <div style={{ ...SUBTITLE, ...edge(th, 0.8) }}>
              <FadeOut len={Math.min(titleFrames, Math.round(p.hook.subtitleUntil * FPS))} fade={FADE}>{p.hook.subtitle}</FadeOut>
            </div>
          </div>
        </Sequence>
      )}
      {p.hook.stamp && (p.hook.stampWindows && p.hook.stampWindows.length
        ? p.hook.stampWindows.map((w) => ({ from: Math.round(w.from * FPS), len: Math.round((w.to - w.from) * FPS) }))
        : [{ from: 0, len: p.hook.stampUntil ? Math.round(p.hook.stampUntil * FPS) : titleFrames }]
      ).filter((w) => w.len > 0).map((w, i) => (
        <Sequence key={`stamp${i}`} from={w.from} durationInFrames={w.len}>
          {/* laid out under an invisible copy of the title block, so the stamp always sits below however many lines the title wraps to */}
          <div style={{ position: "absolute", top: th.titleTop, left: SIDE, right: SIDE, textAlign: "center", fontFamily, color: th.text }}>
            <div style={{ visibility: "hidden" }}>
              <div style={{ fontWeight: 800, fontSize: 56, lineHeight: 1.15, textWrap: "balance" } as React.CSSProperties}>{whole(p.hook.title)}</div>
              {p.hook.subtitle && <div style={{ fontWeight: 600, fontSize: 42, marginTop: 12 }}>{p.hook.subtitle}</div>}
            </div>
            <div style={{ marginTop: 14, marginLeft: 20, marginRight: 20, fontWeight: p.hook.stampSize ? 800 : 700, fontSize: p.hook.stampSize ?? 40, lineHeight: 1.25, ...edge(th, 0.7) }}>
              <FadeOut len={w.len} fade={FADE}>{p.hook.stamp!.map((s) => <div key={s}>{s}</div>)}</FadeOut>
            </div>
          </div>
        </Sequence>
      ))}

      {dates.map((d) => (
        <Sequence key={`date${d.from}${d.side ?? ""}`} from={Math.round(d.from * FPS)} durationInFrames={Math.max(1, Math.round((d.to - d.from + (d.fade ?? 0)) * FPS))}>
          <div style={{ position: "absolute", opacity: softly(frame, d), top: d.side ? PHOTO.half : PHOTO.single, [d.side ?? "left"]: 0, width: d.side ? PHOTO.halfWidth : "100%",
            textAlign: "center", fontFamily, color: "#fff", fontWeight: 700, fontSize: d.side ? 44 : 54, lineHeight: 1.15 }}>
            <div>{d.text}</div>{d.size && <div>{d.size}</div>}
          </div>
        </Sequence>
      ))}

      {p.dataCard && p.dataCard.underTitle && ((dc: NonNullable<ShortProps["dataCard"]>) => {
        const from = Math.round(dc.from * FPS);
        const len = Math.max(1, Math.round(((dc.to ?? p.durationInSeconds) - dc.from) * FPS));
        // the subtitle is still on screen when the result appears: reserve its exact box too (same text, font, size,
        // margin and width, so it wraps to the same lines), so the result sits below it instead of over it
        const subtitleEnd = p.hook.subtitleUntil === undefined ? titleFrames : Math.min(titleFrames, Math.round(p.hook.subtitleUntil * FPS));
        const underSubtitle = !!p.hook.subtitle && subtitleEnd > from;
        const { step, rise } = resultReveal(dc.lines.length, len);
        return (
          <Sequence from={from} durationInFrames={len}>
            <div style={{ position: "absolute", top: th.titleTop, left: SIDE, right: SIDE, textAlign: "center", fontFamily, color: th.text }}>
              <div style={{ visibility: "hidden", fontWeight: 800, fontSize: 56, lineHeight: 1.15, textWrap: "balance" } as React.CSSProperties}>{whole(p.hook.title)}</div>
              {underSubtitle && <div style={{ visibility: "hidden", ...SUBTITLE }}>{p.hook.subtitle}</div>}
              <div style={{ marginTop: 26, fontWeight: 700, fontSize: 38, lineHeight: 1.3, textWrap: "balance", ...edge(th, 0.7) } as React.CSSProperties}>
                {/* keyed by position: two identical approved lines are both shown */}
                {dc.lines.map((l, i) => <Reveal key={`line${i}`} delay={i * step} rise={rise}>{l}</Reveal>)}
              </div>
            </div>
          </Sequence>
        );
      })(p.dataCard)}
      {p.dataCard && !p.dataCard.underTitle && (
        <Sequence from={Math.round(p.dataCard.from * FPS)}
          durationInFrames={p.dataCard.to !== undefined ? Math.max(1, Math.round((p.dataCard.to - p.dataCard.from) * FPS)) : undefined}>
          <div style={{ position: "absolute", top: 820, left: 100, right: 100, textAlign: "center", fontFamily, fontWeight: 700, fontSize: 44, lineHeight: 1.6, color: th.text, ...edge(th, 0.7) }}>
            {p.dataCard.lines.map((l, i) => <Reveal key={l} delay={i * 8}>{l}</Reveal>)}
          </div>
        </Sequence>
      )}

      <Captions words={p.words} low={low} />
      {p.voice && <Audio src={staticFile(p.voice)} />}
    </AbsoluteFill>
    </ThemeCtx.Provider>
  );
};
