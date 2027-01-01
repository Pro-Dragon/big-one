import { useEffect, useMemo, useRef, useState, type CSSProperties, type RefObject } from "react";
import { SEARCH_DISABLED_STATES, type DaemonStatus } from "../types";

export type SplashEntryMode = "piston" | "fan";

export const SPLASH_ENTRY_STORAGE_KEY = "bigone.splashEntry.v1";

export function loadSavedSplashEntry(): SplashEntryMode {
  try {
    const raw = localStorage.getItem(SPLASH_ENTRY_STORAGE_KEY);
    if (raw === "piston" || raw === "fan") return raw;
  } catch {
    // Ignore storage failures.
  }
  return "piston";
}

export function saveSplashEntry(mode: SplashEntryMode): void {
  try {
    localStorage.setItem(SPLASH_ENTRY_STORAGE_KEY, mode);
  } catch {
    // Ignore storage failures.
  }
}

interface StartupSplashProps {
  status: DaemonStatus | null;
  connectError: string | null;
  engineStopped: boolean;
  needsSetup: boolean;
  targetRef: RefObject<HTMLDivElement | null>;
  entryMode?: SplashEntryMode;
  onComplete: () => void;
}

type FileExt = "PDF" | "DOCX" | "MD" | "TXT";

interface FileTile {
  ext: FileExt;
  name: string;
  path: string;
  size: string;
  h: number;
  w1: number;
  w2: number;
}

interface ColumnConfig {
  dir: -1 | 1;
  speed: number;
  mergeStagger: number;
  files: FileTile[];
}

const BLOCK_GAP = 12;
const TRAVEL_DURATION = 3.25; // cinematic entry + opposite-direction column cruise
const MERGE_DURATION = 2.4;
const TOTAL_DURATION = TRAVEL_DURATION + MERGE_DURATION; // 5.65s total

const EXT_STYLE: Record<FileExt, { accent: string }> = {
  PDF: { accent: "#f87171" },
  DOCX: { accent: "#60a5fa" },
  MD: { accent: "#a78bfa" },
  TXT: { accent: "#94a3b8" },
};

const COLUMNS_DATA: ColumnConfig[] = [
  {
    dir: -1,
    speed: 96,
    mergeStagger: 0.08,
    files: [
      { ext: "PDF", name: "Q4_Budget_Forecast.pdf", path: "Finance", size: "2.4 MB", h: 168, w1: 86, w2: 62 },
      { ext: "MD", name: "roadmap-2027.md", path: "Projects / BigOne", size: "18 KB", h: 142, w1: 72, w2: 90 },
      { ext: "DOCX", name: "Launch_Checklist.docx", path: "Planning", size: "412 KB", h: 180, w1: 94, w2: 58 },
      { ext: "TXT", name: "meeting_notes_dec.txt", path: "Notes", size: "9.1 KB", h: 148, w1: 76, w2: 84 },
      { ext: "PDF", name: "Design_System_v4.pdf", path: "UI / Specs", size: "5.2 MB", h: 166, w1: 82, w2: 68 },
      { ext: "MD", name: "release-changelog.md", path: "Docs", size: "14 KB", h: 150, w1: 90, w2: 52 },
    ],
  },
  {
    dir: 1,
    speed: 112,
    mergeStagger: 0.04,
    files: [
      { ext: "DOCX", name: "Annual_Operating_Plan.docx", path: "Planning / 2026", size: "403 KB", h: 156, w1: 84, w2: 60 },
      { ext: "TXT", name: "api_notes.txt", path: "Engineering", size: "6.4 KB", h: 140, w1: 68, w2: 88 },
      { ext: "PDF", name: "Research_Summary.pdf", path: "Library", size: "3.1 MB", h: 182, w1: 92, w2: 74 },
      { ext: "MD", name: "architecture.md", path: "BigOne / Core", size: "22 KB", h: 150, w1: 78, w2: 62 },
      { ext: "PDF", name: "Tax_Receipts_2026.pdf", path: "Finance", size: "1.8 MB", h: 162, w1: 86, w2: 54 },
      { ext: "DOCX", name: "Team_Retro.docx", path: "Operations", size: "288 KB", h: 154, w1: 74, w2: 88 },
    ],
  },
  {
    dir: -1,
    speed: 128,
    mergeStagger: 0.0,
    files: [
      { ext: "MD", name: "quarterly-review.md", path: "Projects / BigOne", size: "18 KB", h: 174, w1: 90, w2: 68 },
      { ext: "PDF", name: "Architecture_Guide.pdf", path: "Docs", size: "4.6 MB", h: 154, w1: 78, w2: 86 },
      { ext: "DOCX", name: "Product_Brief_Q1.docx", path: "Strategy", size: "510 KB", h: 144, w1: 84, w2: 52 },
      { ext: "TXT", name: "scratch_ideas.txt", path: "Personal", size: "4.8 KB", h: 168, w1: 64, w2: 92 },
      { ext: "PDF", name: "Invoice_Batch_14.pdf", path: "Finance", size: "1.2 MB", h: 152, w1: 88, w2: 60 },
      { ext: "MD", name: "index-benchmarks.md", path: "Engineering", size: "11 KB", h: 176, w1: 72, w2: 78 },
    ],
  },
  {
    dir: 1,
    speed: 108,
    mergeStagger: 0.04,
    files: [
      { ext: "TXT", name: "expense_notes.txt", path: "Finance / Archive", size: "6.7 KB", h: 148, w1: 76, w2: 88 },
      { ext: "PDF", name: "Brand_Guidelines.pdf", path: "Design", size: "8.4 MB", h: 178, w1: 92, w2: 64 },
      { ext: "MD", name: "setup-checklist.md", path: "Onboarding", size: "8.9 KB", h: 144, w1: 70, w2: 82 },
      { ext: "DOCX", name: "Client_Proposal.docx", path: "Proposals", size: "740 KB", h: 170, w1: 86, w2: 58 },
      { ext: "PDF", name: "Security_Audit.pdf", path: "Compliance", size: "2.9 MB", h: 154, w1: 80, w2: 74 },
      { ext: "TXT", name: "reading_list.txt", path: "Library", size: "5.1 KB", h: 142, w1: 68, w2: 90 },
    ],
  },
  {
    dir: -1,
    speed: 98,
    mergeStagger: 0.08,
    files: [
      { ext: "PDF", name: "Travel_Itinerary.pdf", path: "Personal", size: "890 KB", h: 162, w1: 82, w2: 66 },
      { ext: "DOCX", name: "Contract_Draft_v2.docx", path: "Legal", size: "356 KB", h: 148, w1: 90, w2: 54 },
      { ext: "TXT", name: "daily_journal.txt", path: "Notes", size: "12 KB", h: 176, w1: 74, w2: 88 },
      { ext: "MD", name: "ui-redesign-spec.md", path: "BigOne / UI", size: "27 KB", h: 152, w1: 88, w2: 62 },
      { ext: "PDF", name: "Physics_Paper.pdf", path: "Research", size: "6.1 MB", h: 168, w1: 78, w2: 80 },
      { ext: "DOCX", name: "Workshop_Slides.docx", path: "Events", size: "980 KB", h: 146, w1: 92, w2: 48 },
    ],
  },
];

const clamp01 = (v: number) => (v < 0 ? 0 : v > 1 ? 1 : v);
const lerp = (a: number, b: number, t: number) => a + (b - a) * t;
const easeInOutCubic = (t: number) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
const easeOutQuint = (t: number) => 1 - Math.pow(1 - t, 5);
const easeOutExpo = (t: number) => (t >= 1 ? 1 : 1 - Math.pow(2, -10 * t));
const easeOutBackSoft = (t: number) => {
  const c1 = 0.85;
  const c3 = c1 + 1;
  return 1 + c3 * Math.pow(t - 1, 3) + c1 * Math.pow(t - 1, 2);
};

function getBlockHeight(baseH: number, isNarrow: boolean): number {
  return isNarrow ? Math.max(90, Math.round(baseH * 0.66)) : baseH;
}

function getSetHeight(files: FileTile[], isNarrow: boolean): number {
  const gap = isNarrow ? 8 : BLOCK_GAP;
  return files.reduce((sum, f) => sum + getBlockHeight(f.h, isNarrow) + gap, 0);
}

/**
 * Locked 5-column opposite-direction file-block startup morph (v2 tiles).
 *
 * Supports two production-switchable entry animations:
 * - `"piston"` — High-momentum off-screen alternating launch with soft overshoot
 * - `"fan"`    — Left-to-right spatial glass domino tilt unfolding flat toward camera
 *
 * Flows directly into opposite-direction scrolling across 5 widely spaced equal columns,
 * then smoothly converges & fuses into the real centered `.command-dock` (~5.65s total).
 * Ongoing daemon reconciliation or model loading surfaces via `StartupActivityToast`.
 * Immediately bypasses on error, setup, recovery, or `prefers-reduced-motion`.
 */
export function StartupSplash({
  status,
  connectError,
  engineStopped,
  needsSetup,
  targetRef,
  entryMode = "piston",
  onComplete,
}: StartupSplashProps) {
  const [done, setDone] = useState(false);
  const [isNarrow, setIsNarrow] = useState(() =>
    typeof window !== "undefined" ? window.innerWidth < 720 : false,
  );

  const colRefs = useRef<Array<HTMLDivElement | null>>([]);
  const flashTopRefs = useRef<Array<HTMLDivElement | null>>([]);
  const flashBotRefs = useRef<Array<HTMLDivElement | null>>([]);
  const fadeRefs = useRef<Array<HTMLDivElement | null>>([]);
  const trackRefs = useRef<Array<HTMLDivElement | null>>([]);
  const bridgeRef = useRef<HTMLDivElement | null>(null);
  const sheenRef = useRef<HTMLDivElement | null>(null);
  const completedRef = useRef(false);
  const onCompleteRef = useRef(onComplete);
  onCompleteRef.current = onComplete;

  const recoveryBlocked =
    status?.recovery_state != null && SEARCH_DISABLED_STATES.has(status.recovery_state);
  const mustBypass = Boolean(connectError || engineStopped || needsSetup || recoveryBlocked);

  const finish = () => {
    if (completedRef.current) return;
    completedRef.current = true;
    const shell = document.querySelector<HTMLElement>(".app-shell");
    if (shell) shell.classList.remove("intro-hidden");
    const dock = targetRef.current;
    if (dock) {
      dock.style.opacity = "";
      dock.style.pointerEvents = "";
      const inner = dock.querySelector<HTMLElement>(".dock-inner");
      if (inner) {
        inner.style.opacity = "";
        inner.style.transform = "";
      }
    }
    setDone(true);
    onCompleteRef.current();
  };

  useEffect(() => {
    const onResize = () => setIsNarrow(window.innerWidth < 720);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // Immediate bypass on error / setup / recovery / reduced motion.
  useEffect(() => {
    if (done) return;
    const prefersReduced =
      typeof window !== "undefined" &&
      window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    if (mustBypass || prefersReduced) {
      finish();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mustBypass, done]);

  // GPU-clean requestAnimationFrame morph engine (React StrictMode safe).
  useEffect(() => {
    if (done || mustBypass) return;

    let rafId = 0;
    let lastTs: number | null = null;
    let elapsed = 0;
    let revealed = false;
    const scrollOffsets = COLUMNS_DATA.map((_, idx) => idx * 170);

    const shellEl = document.querySelector<HTMLElement>(".app-shell");
    if (shellEl) shellEl.classList.add("intro-hidden");
    const dockEl = targetRef.current;
    const dockInnerEl = dockEl?.querySelector<HTMLElement>(".dock-inner") ?? null;
    if (dockEl) {
      dockEl.style.opacity = "0";
      dockEl.style.pointerEvents = "none";
      if (dockInnerEl) dockInnerEl.style.opacity = "0";
    }

    // Measure viewport & target dock geometry only on mount / resize (zero layout thrashing inside rAF).
    let winW = window.innerWidth;
    let winH = window.innerHeight;
    let dockRect = { left: 0, top: 0, width: 720, height: 48 };
    const measureLayout = () => {
      winW = window.innerWidth;
      winH = window.innerHeight;
      const curDock = targetRef.current;
      dockRect = curDock
        ? curDock.getBoundingClientRect()
        : {
            left: Math.max(24, (winW - Math.min(720, winW - 48)) / 2),
            top: winH * 0.48 - 24,
            width: Math.min(720, winW - 48),
            height: 48,
          };
      const narrow = winW < 720;
      const padX = winW >= 1024 ? 30 : narrow ? 8 : 18;
      const gapX = winW >= 1024 ? 30 : narrow ? 8 : 18;
      const colW0 = (winW - padX * 2 - gapX * 4) / 5;
      COLUMNS_DATA.forEach((_, i) => {
        const colEl = colRefs.current[i];
        if (!colEl) return;
        colEl.style.width = `${colW0.toFixed(2)}px`;
        colEl.style.height = `${winH.toFixed(2)}px`;
        colEl.style.borderRadius = "0px";
      });
      const bridgeEl = bridgeRef.current;
      if (bridgeEl) {
        bridgeEl.style.width = `${dockRect.width.toFixed(2)}px`;
        bridgeEl.style.height = `${dockRect.height.toFixed(2)}px`;
      }
    };
    measureLayout();
    window.addEventListener("resize", measureLayout);

    const lastBr = COLUMNS_DATA.map(() => "0px");
    let wasMerging = false;

    const tick = (ts: number) => {
      if (completedRef.current) return;
      if (lastTs === null) lastTs = ts;
      const dt = Math.min(0.05, Math.max(0, (ts - lastTs) / 1000));
      lastTs = ts;
      elapsed = Math.min(TOTAL_DURATION, elapsed + dt);

      const W = winW;
      const H = winH;
      const narrow = W < 720;
      const padX = W >= 1024 ? 30 : narrow ? 8 : 18;
      const gapX = W >= 1024 ? 30 : narrow ? 8 : 18;
      const colW0 = (W - padX * 2 - gapX * 4) / 5;
      const colH0 = H;
      const rect = dockRect;

      const mergeRaw = clamp01((elapsed - TRAVEL_DURATION) / MERGE_DURATION);
      const isMerging = mergeRaw > 0;
      const scrollFactor =
        mergeRaw <= 0 ? 1 : Math.pow(1 - clamp01(mergeRaw / 0.6), 2.1);

      const hEase = easeInOutCubic(clamp01(mergeRaw / 0.72));
      const bridgeIn = easeInOutCubic(clamp01((mergeRaw - 0.56) / 0.28));
      const dockReveal = easeOutQuint(clamp01((mergeRaw - 0.74) / 0.26));
      const innerReveal = easeOutQuint(clamp01((mergeRaw - 0.76) / 0.24));

      // Reveal background text & chrome once when the search dock has formed.
      if (!revealed && mergeRaw >= 0.88) {
        revealed = true;
        if (shellEl) shellEl.classList.remove("intro-hidden");
      }

      COLUMNS_DATA.forEach((cfg, i) => {
        const colEl = colRefs.current[i];
        const fadeEl = fadeRefs.current[i];
        const trackEl = trackRefs.current[i];
        if (!colEl || !fadeEl || !trackEl) return;

        scrollOffsets[i] += cfg.speed * scrollFactor * dt;

        // Dual production entry modes: "piston" (off-screen whip) | "fan" (spatial domino tilt).
        const distFromCenter = Math.abs(i - 2);
        let entryY = 0;
        let entryScale = 1;
        let entryRotX = 0;
        let entryOpacity = 1;
        let flashAlpha = 0;

        if (entryMode === "piston") {
          const delay = distFromCenter * 0.085;
          const t = clamp01((elapsed - delay) / 0.78);
          const e = easeOutBackSoft(t);
          const startY = cfg.dir < 0 ? H * 1.06 : -H * 1.06;
          entryY = lerp(startY, 0, e);
          entryOpacity = clamp01(t / 0.18);
        } else {
          const delay = i * 0.09;
          const t = clamp01((elapsed - delay) / 0.74);
          const e = easeOutQuint(t);
          entryRotX = lerp(cfg.dir < 0 ? 18 : -18, 0, e);
          entryScale = lerp(0.8, 1, e);
          entryY = lerp(cfg.dir < 0 ? 90 : -90, 0, e);
          entryOpacity = easeOutQuint(clamp01(t / 0.75));
          flashAlpha = Math.sin(t * Math.PI) * 0.55;
        }

        // Symmetrical center-lead collapse during merge.
        const localRaw =
          mergeRaw <= 0
            ? 0
            : clamp01((mergeRaw - cfg.mergeStagger * 0.5) / (0.86 - cfg.mergeStagger * 0.5));
        const vEase = easeInOutCubic(localRaw);

        const x0 = padX + i * (colW0 + gapX);
        const sliceW = rect.width / 5;
        const x1 = rect.left + sliceW * i;

        const curX = lerp(x0, x1, hEase);
        const curY = lerp(entryY, rect.top, vEase);
        const mergeFadeOut = 1 - clamp01((mergeRaw - 0.78) / 0.2);

        const rotPart =
          mergeRaw <= 0 && Math.abs(entryRotX) > 0.05
            ? ` rotateX(${entryRotX.toFixed(2)}deg)`
            : "";
        const scalePart =
          mergeRaw <= 0 && Math.abs(entryScale - 1) > 0.002
            ? ` scale(${entryScale.toFixed(4)})`
            : "";

        colEl.style.transform = `translate3d(${curX.toFixed(2)}px, ${curY.toFixed(2)}px, 0)${rotPart}${scalePart}`;
        colEl.style.opacity = (entryOpacity * mergeFadeOut).toFixed(3);

        // Only update box dimensions / borders during the merge phase so cruise stays pure GPU.
        if (isMerging || wasMerging) {
          const seamPad = i < 4 ? lerp(0, 0.9, clamp01((mergeRaw - 0.48) / 0.24)) : 0;
          const curW = lerp(colW0, sliceW, hEase) + seamPad;
          const curH = lerp(colH0, rect.height, vEase);
          colEl.style.width = `${curW.toFixed(2)}px`;
          colEl.style.height = `${curH.toFixed(2)}px`;

          const rEdge = lerp(0, 12, clamp01((mergeRaw - 0.25) / 0.45));
          let br = "0px";
          if (i === 0) br = `${rEdge.toFixed(1)}px 0px 0px ${rEdge.toFixed(1)}px`;
          else if (i === 4) br = `0px ${rEdge.toFixed(1)}px ${rEdge.toFixed(1)}px 0px`;
          if (br !== lastBr[i]) {
            colEl.style.borderRadius = br;
            lastBr[i] = br;
          }

          const borderAlpha = lerp(0.08, 0, clamp01((mergeRaw - 0.44) / 0.28));
          const bgAlpha = lerp(0.022, 0.095, clamp01((mergeRaw - 0.15) / 0.55));
          colEl.style.borderColor = `rgba(255,255,255,${borderAlpha.toFixed(3)})`;
          colEl.style.backgroundColor = `rgba(255,255,255,${bgAlpha.toFixed(3)})`;
          fadeEl.style.opacity = (1 - clamp01(localRaw / 0.5)).toFixed(3);
        }

        const fTop = flashTopRefs.current[i];
        const fBot = flashBotRefs.current[i];
        if (fTop) fTop.style.opacity = flashAlpha.toFixed(3);
        if (fBot) fBot.style.opacity = flashAlpha.toFixed(3);

        // Exact integer modulo wrap — zero subpixel jump or blur-animation glitching.
        const setH = getSetHeight(cfg.files, narrow);
        const mod = ((scrollOffsets[i] % setH) + setH) % setH;
        const yTrack = cfg.dir < 0 ? -mod : mod - setH;
        const contentFade = isMerging
          ? 1 - easeInOutCubic(clamp01((mergeRaw - 0.14) / 0.44))
          : 1;
        const contentScale = isMerging ? lerp(1, 0.91, vEase) : 1;

        trackEl.style.transform = isMerging
          ? `translate3d(0, ${yTrack.toFixed(2)}px, 0) scale(${contentScale.toFixed(4)})`
          : `translate3d(0, ${yTrack.toFixed(2)}px, 0)`;
        if (isMerging || wasMerging) {
          trackEl.style.opacity = contentFade.toFixed(3);
        }
      });
      wasMerging = isMerging;

      const bridgeEl = bridgeRef.current;
      if (bridgeEl && bridgeIn > 0) {
        const bridgeScaleX = lerp(0.985, 1, easeOutExpo(bridgeIn));
        const bridgeOut = 1 - clamp01((mergeRaw - 0.84) / 0.16);
        bridgeEl.style.transform = `translate3d(${rect.left.toFixed(2)}px, ${rect.top.toFixed(2)}px, 0) scaleX(${bridgeScaleX.toFixed(4)})`;
        bridgeEl.style.opacity = (bridgeIn * bridgeOut).toFixed(3);
      }

      const sheenEl = sheenRef.current;
      if (sheenEl && mergeRaw > 0.58) {
        const sheenT = clamp01((mergeRaw - 0.6) / 0.36);
        sheenEl.style.setProperty(
          "--sheen-x",
          `${lerp(-140, 360, easeInOutCubic(sheenT)).toFixed(1)}%`,
        );
        sheenEl.style.setProperty(
          "--sheen-o",
          `${(Math.sin(sheenT * Math.PI) * 0.95).toFixed(3)}`,
        );
      }

      if (dockEl && dockReveal > 0) {
        dockEl.style.opacity = dockReveal.toFixed(3);
        dockEl.style.pointerEvents = dockReveal > 0.8 ? "auto" : "none";
        if (dockInnerEl) {
          dockInnerEl.style.opacity = innerReveal.toFixed(3);
          dockInnerEl.style.transform = `scale(${lerp(0.975, 1, innerReveal).toFixed(4)})`;
        }
      }

      if (elapsed >= TOTAL_DURATION) {
        finish();
        return;
      }
      rafId = window.requestAnimationFrame(tick);
    };

    rafId = window.requestAnimationFrame(tick);
    return () => {
      window.cancelAnimationFrame(rafId);
      window.removeEventListener("resize", measureLayout);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [done, mustBypass]);

  const tripledColumns = useMemo(
    () =>
      COLUMNS_DATA.map((cfg) => [...cfg.files, ...cfg.files, ...cfg.files]),
    [],
  );

  if (done) return null;

  return (
    <div className="morph-layer" aria-hidden="true">
      {COLUMNS_DATA.map((_, colIdx) => (
        <div
          key={colIdx}
          className="morph-col"
          ref={(el) => {
            colRefs.current[colIdx] = el;
          }}
        >
          <div
            className="col-edge-flash top"
            ref={(el) => {
              flashTopRefs.current[colIdx] = el;
            }}
          />
          <div
            className="col-edge-flash bottom"
            ref={(el) => {
              flashBotRefs.current[colIdx] = el;
            }}
          />
          <div
            className="morph-col-fade"
            ref={(el) => {
              fadeRefs.current[colIdx] = el;
            }}
          />
          <div
            className="morph-track"
            ref={(el) => {
              trackRefs.current[colIdx] = el;
            }}
          >
            {tripledColumns[colIdx].map((file, idx) => {
              const st = EXT_STYLE[file.ext];
              const h = getBlockHeight(file.h, isNarrow);
              const bar3 = Math.max(36, Math.round((file.w1 + file.w2) * 0.34));
              return (
                <div
                  key={`${colIdx}-${idx}`}
                  className="file-block"
                  style={
                    {
                      height: `${h}px`,
                      "--doc-col": st.accent,
                    } as CSSProperties
                  }
                >
                  <div className="fb-top">
                    <span className="fb-icon-group">
                      <span className="fb-doc-ico">
                        <svg
                          width="13"
                          height="13"
                          viewBox="0 0 16 16"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="1.5"
                          strokeLinejoin="round"
                        >
                          <path d="M4 1.8h5.2L12.5 5v9.2H4z" />
                          <path d="M9 1.8V5.2h3.4" />
                          <path d="M6 8.2h4.2M6 10.7h3" strokeLinecap="round" />
                        </svg>
                      </span>
                      <span className="fb-ext">{file.ext}</span>
                    </span>
                    <span className="fb-size mono">{file.size}</span>
                  </div>

                  <div className="fb-preview">
                    <div className="fb-line lead" style={{ width: `${file.w1}%` }} />
                    <div className="fb-line" style={{ width: `${file.w2}%` }} />
                    <div className="fb-line" style={{ width: `${bar3}%` }} />
                  </div>

                  <div className="fb-footer">
                    <div className="fb-meta">
                      <div className="fb-name">{file.name}</div>
                      <div className="fb-path mono">{file.path}</div>
                    </div>
                    <span className="fb-status-dot" />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      ))}

      <div className="morph-bridge" ref={bridgeRef}>
        <div className="morph-sheen" ref={sheenRef} />
      </div>
    </div>
  );
}
