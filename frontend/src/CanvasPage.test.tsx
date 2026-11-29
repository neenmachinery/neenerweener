// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, test, vi } from "vitest";
import CanvasPage, { applyCanvasEvents, canvasSize, replayDelay, replayPositionToRevision, replayStep, type CanvasSnapshot } from "./CanvasPage";
import * as canvasLive from "./canvasLive";
import { replayBatch, useCanvasMode, useCanvasReplay } from "./canvasReplay";

vi.mock("./canvasLive", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./canvasLive")>();
  return { ...actual, applyCanvasEvents: vi.fn(actual.applyCanvasEvents) };
});

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const blank = new Uint8Array(64 * 64).fill(255);
const encoded = (pixels = blank) => btoa(String.fromCharCode(...pixels));
const snapshot: CanvasSnapshot = { width: 64, height: 64, palette: ["#000000", "#ffffff"], revision: 0, pixels: "" };
const liveSnapshot: CanvasSnapshot = { ...snapshot, revision: 1, pixels: encoded(Uint8Array.from(blank, (_, index) => index === 0 ? 0 : 255)) };

function mockCanvas() {
  const context = { imageSmoothingEnabled: false, clearRect: vi.fn(), drawImage: vi.fn(), createImageData: () => ({ data: new Uint8ClampedArray(64 * 64 * 4) }), putImageData: vi.fn() };
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
  return context;
}
async function flush() { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); }
let root: Root | undefined;

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

test("replay position seeks revisions, steps within bounds, and scales speed", () => {
  const history = [{ revision: 4, event_kind: "place" as const }, { revision: 9, event_kind: "place" as const }];
  expect(replayPositionToRevision(history, 0)).toBe(0);
  expect(replayPositionToRevision(history, 1)).toBe(4);
  expect(replayPositionToRevision(history, 8)).toBe(9);
  expect(replayStep(0, -1, 2)).toBe(0);
  expect(replayStep(1, 1, 2)).toBe(2);
  expect(replayStep(2, 1, 2)).toBe(2);
  expect(replayDelay(1)).toBe(35);
  // 16x applies 8 events every 17.5 ms instead of one event per (clamped) 2.2 ms timer.
  expect([replayBatch(16), replayDelay(16)]).toEqual([8, 17.5]);
});

test("canvas size stays on whole 64-cell units", () => {
  expect(canvasSize(900, 804)).toBe(768);
  expect(canvasSize(384, 700)).toBe(384);
});

test("canvas events apply placements and clear regions in order", () => {
  const pixels = new Uint8Array([255, 1, 2, 3, 4, 5, 6, 7, 8]);
  expect([...applyCanvasEvents(pixels, [
    { revision: 1, event_kind: "place", x: 0, y: 0, color: 9 },
    { revision: 2, event_kind: "clear", clear_bounds: { x: 1, y: 0, width: 2, height: 2 } },
  ], 3)]).toEqual([9, 255, 255, 3, 255, 255, 6, 7, 8]);
});

test("the mobile activity modal traps the page and Escape returns focus", async () => {
  mockCanvas();
  vi.stubGlobal("innerWidth", 390);
  stubMedia({ "(max-width: 899.98px)": true });
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  const toggle = document.querySelector<HTMLButtonElement>('[aria-label="show activity"]')!;
  await act(async () => toggle.click());
  expect(document.querySelector("main")?.hasAttribute("inert")).toBe(true);
  expect(document.activeElement?.getAttribute("aria-label")).toBe("close activity");
  await act(async () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
  expect(document.querySelector("main")?.hasAttribute("inert")).toBe(false);
  expect(document.querySelector("#canvas-activity")?.hasAttribute("hidden")).toBe(true);
  expect(document.activeElement).toBe(toggle);
});

test("polling pages through a full response without skipping its tail", async () => {
  vi.useFakeTimers();
  const context = { imageSmoothingEnabled: false, clearRect: vi.fn(), drawImage: vi.fn(), save: vi.fn(), restore: vi.fn(), scale: vi.fn(), createImageData: () => ({ data: new Uint8ClampedArray(64 * 64 * 4) }), putImageData: vi.fn() };
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
  const firstPage = Array.from({ length: 500 }, (_, index) => ({ revision: index + 1, event_kind: "place" as const, x: 0, y: 0, color: 1 }));
  const fetch = vi.fn((url: string) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(url.includes("after=0") ? { reset: false, revision: 501, events: firstPage } : { reset: false, revision: 501, events: [{ revision: 501, event_kind: "place", x: 1, y: 1, color: 1 }] }) }));
  vi.stubGlobal("fetch", fetch);
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={snapshot} />); });
  await act(async () => {
    vi.advanceTimersByTime(3000);
    await Promise.resolve(); await Promise.resolve(); await Promise.resolve();
    vi.runOnlyPendingTimers();
    await Promise.resolve(); await Promise.resolve();
  });
  expect(fetch.mock.calls.map(([url]) => url)).toContain("/api/canvas/events?after=500");
});

test("unmount aborts pending replay history", async () => {
  const context = { imageSmoothingEnabled: false, clearRect: vi.fn(), drawImage: vi.fn(), save: vi.fn(), restore: vi.fn(), scale: vi.fn(), createImageData: () => ({ data: new Uint8ClampedArray(64 * 64 * 4) }), putImageData: vi.fn() };
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
  let historySignal: AbortSignal | undefined;
  vi.stubGlobal("fetch", vi.fn((_url: string, options?: RequestInit) => {
    historySignal = options?.signal ?? undefined;
    return new Promise((_resolve, reject) => options?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true }));
  }));
  const unhandled: PromiseRejectionEvent[] = [];
  const onUnhandled = (event: PromiseRejectionEvent) => { unhandled.push(event); event.preventDefault(); };
  window.addEventListener("unhandledrejection", onUnhandled);
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => { document.querySelector("button")?.click(); });
  act(() => root?.unmount());
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
  window.removeEventListener("unhandledrejection", onUnhandled);
  expect(historySignal?.aborted).toBe(true);
  expect(unhandled).toHaveLength(0);
});

test("a reset event reloads the live snapshot", async () => {
  vi.useFakeTimers();
  mockCanvas();
  const restored = { ...liveSnapshot, revision: 9 };
  const fetch = vi.fn((url: string) => Promise.resolve({ ok: true, json: () => Promise.resolve(url === "/api/canvas" ? restored : { reset: true, revision: 9, events: [] }) }));
  vi.stubGlobal("fetch", fetch);
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => { vi.advanceTimersByTime(3000); await flush(); vi.runOnlyPendingTimers(); await flush(); });
  expect(fetch.mock.calls.map(([url]) => url)).toContain("/api/canvas");
  expect(document.querySelector(".canvas-live")?.textContent).toContain("rev 9");
});

test("a poll response that arrives after replay starts cannot overwrite replay", async () => {
  vi.useFakeTimers();
  mockCanvas();
  let resolvePoll!: (value: unknown) => void;
  const fetch = vi.fn((url: string) => {
    if (url.startsWith("/api/canvas/events")) return new Promise((resolve) => { resolvePoll = resolve; });
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ reset: false, revision: 1, events: [] }) });
  });
  vi.stubGlobal("fetch", fetch);
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => { vi.advanceTimersByTime(3000); await flush(); });
  await act(async () => { (document.querySelector("button.canvas-pill-action") as HTMLButtonElement).click(); await flush(); });
  await act(async () => { resolvePoll({ ok: true, json: () => Promise.resolve({ reset: false, revision: 2, events: [{ revision: 2, event_kind: "place", x: 1, y: 1, color: 0, handle: "stale" }] }) }); await flush(); });
  expect(document.querySelector(".canvas-activity")?.textContent).not.toContain("stale");
  expect(document.querySelector(".canvas-position")?.textContent).toContain("rev 0");
});

test("an old poll cannot commit after replay restores and replaces it", async () => {
  vi.useFakeTimers();
  mockCanvas();
  let resolveOldJson!: (value: unknown) => void;
  let oldEvents = true;
  const fetch = vi.fn((url: string) => {
    if (url.startsWith("/api/canvas/events") && oldEvents) {
      oldEvents = false;
      return Promise.resolve({ ok: true, status: 200, json: () => new Promise((resolve) => { resolveOldJson = resolve; }) });
    }
    if (url.startsWith("/api/canvas/history")) return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ reset: false, revision: 0, events: [] }) });
    if (url === "/api/canvas") return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ...liveSnapshot, revision: 3 }) });
    return new Promise(() => {});
  });
  vi.stubGlobal("fetch", fetch);
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => { vi.advanceTimersByTime(3000); await flush(); });
  await act(async () => { document.querySelector<HTMLButtonElement>("button.canvas-pill-action")!.click(); await flush(); });
  await act(async () => { document.querySelector<HTMLButtonElement>(".canvas-stop")!.click(); await flush(); });
  await act(async () => { resolveOldJson({ reset: false, revision: 2, events: [{ revision: 2, event_kind: "place", x: 1, y: 1, color: 0, handle: "stale-old-poll" }] }); await flush(); });
  expect(document.querySelector(".canvas-activity")?.textContent).not.toContain("stale-old-poll");
});

test("stopping replay commits the restored live revision and empty state", async () => {
  mockCanvas();
  const restored = { ...liveSnapshot, revision: 7, pixels: encoded() };
  const fetch = vi.fn((url: string) => Promise.resolve({ ok: true, json: () => Promise.resolve(url === "/api/canvas" ? restored : url.startsWith("/api/canvas/history") ? { reset: false, revision: 1, events: [{ revision: 1, event_kind: "place", x: 0, y: 0, color: 0 }] } : { reset: false, revision: 7, events: [] }) }));
  vi.stubGlobal("fetch", fetch);
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => { (document.querySelector("button.canvas-pill-action") as HTMLButtonElement).click(); await flush(); });
  await act(async () => { (document.querySelector(".canvas-stop") as HTMLButtonElement).click(); await flush(); await flush(); });
  expect(fetch.mock.calls.map(([url]) => url)).toContain("/api/canvas");
  await act(async () => { await vi.waitFor(() => expect(document.querySelector(".canvas-live")?.textContent).toContain("rev 7")); });
  expect(document.querySelector(".canvas-empty-label")?.textContent).toBe("no pixels yet");
  expect(document.querySelector("button.canvas-pill-action")?.getAttribute("aria-disabled")).toBe("true");
});

function recordFrames() {
  const frames: Uint8ClampedArray[] = [];
  const context = { imageSmoothingEnabled: false, clearRect: vi.fn(), drawImage: vi.fn(), createImageData: () => ({ data: new Uint8ClampedArray(64 * 64 * 4) }), putImageData: (image: { data: Uint8ClampedArray }) => frames.push(image.data.slice()) };
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
  return frames;
}
const fs = "node:fs";
const styles: string = (await import(/* @vite-ignore */ fs)).readFileSync("src/index.css", "utf8");
const alphaAt = (frame: Uint8ClampedArray, cell: number) => frame[cell * 4 + 3];

test("a live placement draws new pixels onto the page canvas without reload", async () => {
  vi.useFakeTimers();
  const frames = recordFrames();
  vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ reset: false, revision: 2, events: [{ revision: 2, event_kind: "place", x: 1, y: 0, color: 1 }] }) })));
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => { vi.advanceTimersByTime(3000); await flush(); });
  expect(document.querySelector(".canvas-live")?.textContent).toContain("rev 2");
  const frame = frames.at(-1);
  expect(frame, "the live update drew no frame").toBeDefined();
  expect([alphaAt(frame!, 0), alphaAt(frame!, 1), alphaAt(frame!, 2)]).toEqual([255, 255, 0]);
  expect([...frame!.slice(4, 7)]).toEqual([255, 255, 255]);
});

test("a replay frame at rev 0 is empty and covers the page-load png", async () => {
  const frames = recordFrames();
  vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => { document.querySelector<HTMLButtonElement>("button.canvas-pill-action")!.click(); await flush(); });
  expect(document.querySelector(".canvas-position")?.textContent).toContain("rev 0");
  const frame = frames.at(-1);
  expect(frame, "replay drew no frame").toBeDefined();
  expect(alphaAt(frame!, 0)).toBe(0);
  // empty cells are transparent, so the drawn canvas itself must be opaque over the <img src="/api/canvas.png">
  expect(document.querySelector(".canvas-frame canvas")?.hasAttribute("data-drawn")).toBe(true);
  expect(styles).toMatch(/\.canvas-frame canvas\[data-drawn\] \{ background: [^;}]*var\(--bg\); \}/);
});

function ReplayHarness({ restore }: { restore: () => Promise<boolean> }) {
  const canvas = { current: document.createElement("canvas") };
  const mode = useCanvasMode();
  const replay = useCanvasReplay({ mode, live: { snapshot: liveSnapshot, enterReplay: () => { mode.current = "replay"; }, restore, reportStatus: vi.fn() }, canvas, reduced: true });
  return <div data-active={replay.active} data-playing={replay.playing} data-revision={replay.revision} data-position={replay.position}>
    <button onClick={() => void replay.start()}>start</button><button onClick={replay.togglePlaying}>play</button><button onClick={() => replay.seek(1)}>seek</button><button onClick={replay.beginSeek}>drag</button><button onClick={replay.endSeek}>release</button><button onClick={() => void replay.stop()}>stop</button>
  </div>;
}

test("the replay module seeks, stops at the end, resumes after drag, and restores live", async () => {
  vi.useFakeTimers();
  mockCanvas();
  const restore = vi.fn(() => Promise.resolve(true));
  vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ ok: true, json: () => Promise.resolve({ reset: false, revision: 2, events: [{ revision: 1, event_kind: "place", x: 0, y: 0, color: 0 }, { revision: 2, event_kind: "place", x: 1, y: 0, color: 1 }] }) })));
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<ReplayHarness restore={restore} />); });
  const buttons = [...document.querySelectorAll("button")];
  await act(async () => { buttons[0].click(); await flush(); });
  await act(async () => { buttons[2].click(); });
  expect(document.querySelector("div[data-revision]")?.getAttribute("data-revision")).toBe("1");
  await act(async () => { buttons[1].click(); });
  await act(async () => { buttons[3].click(); });
  await act(async () => { buttons[4].click(); });
  expect(document.querySelector("div[data-playing]")?.getAttribute("data-playing")).toBe("true");
  await act(async () => { vi.advanceTimersByTime(40); await flush(); });
  await act(async () => { vi.advanceTimersByTime(40); await flush(); });
  expect(document.querySelector("div[data-playing]")?.getAttribute("data-playing")).toBe("false");
  await act(async () => { buttons[5].click(); await flush(); });
  expect(restore).toHaveBeenCalledOnce();
  expect(document.querySelector("div[data-active]")?.getAttribute("data-active")).toBe("false");
});

test("blocked localStorage keeps the canvas page working", async () => {
  mockCanvas();
  vi.stubGlobal("innerWidth", 1200);
  const blocked = () => {
    throw new DOMException("storage blocked", "SecurityError");
  };
  vi.stubGlobal("localStorage", { getItem: blocked, setItem: blocked });
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="show activity"]')!.click());
  expect(document.querySelector('[aria-label="hide activity"]')).not.toBeNull();
});

function stubMedia(initial: Record<string, boolean>) {
  const matches = { ...initial };
  const listeners = new Map<string, Set<() => void>>();
  const listenersFor = (query: string) => listeners.get(query) ?? listeners.set(query, new Set()).get(query)!;
  vi.stubGlobal("matchMedia", vi.fn((query: string) => ({
    get matches() { return matches[query] ?? false; },
    addEventListener: (_: string, listener: () => void) => listenersFor(query).add(listener),
    removeEventListener: (_: string, listener: () => void) => listenersFor(query).delete(listener),
  })));
  return {
    set(query: string, value: boolean) { matches[query] = value; listenersFor(query).forEach((listener) => listener()); },
    listening: () => [...listeners.values()].reduce((total, set) => total + set.size, 0),
  };
}

const historyResponse = (events: canvasLive.CanvasEvent[]) => ({ ok: true, json: () => Promise.resolve({ reset: false, revision: events.length, events }) });

test("a failed history load returns to live and says replay failed", async () => {
  mockCanvas();
  let historyFails = true;
  vi.stubGlobal("fetch", vi.fn((url: string) => url.startsWith("/api/canvas/history") ? (historyFails ? Promise.resolve({ ok: false, status: 500 }) : new Promise(() => {})) : url === "/api/canvas" ? Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(liveSnapshot) }) : Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ reset: false, revision: 1, events: [] }) })));
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  // The live region exists before any message, so screen readers announce the message when it comes.
  expect(document.querySelector('[role="status"]')?.textContent).toBe("");
  // Without a message the status line is hidden on desktop (the pill shows the revision there).
  expect(document.querySelector(".canvas-status")?.hasAttribute("data-message")).toBe(false);
  await act(async () => { document.querySelector<HTMLButtonElement>("button.canvas-pill-action")!.click(); await flush(); await flush(); });
  await act(async () => { await vi.waitFor(() => expect(document.querySelector(".canvas-transport")).toBe(null)); });
  // The restore polls /api/canvas/events at once; let that poll succeed before checking the status.
  await act(async () => { await vi.waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).startsWith("/api/canvas/events"))).toBe(true)); await flush(); await flush(); });
  expect(document.querySelector("[aria-busy]")).toBe(null);
  expect(document.querySelector(".canvas-live")?.textContent).toContain("rev 1");
  expect(document.querySelector(".canvas-status")?.textContent).toBe("replay failed");
  // data-message keeps the status line shown at every width (index.css hides it on desktop only without one).
  expect(document.querySelector(".canvas-status")?.hasAttribute("data-message")).toBe(true);
  expect(document.querySelector('[role="status"]')?.textContent).toBe("replay failed");
  historyFails = false;
  await act(async () => { document.querySelector<HTMLButtonElement>("button.canvas-pill-action")!.click(); await flush(); });
  expect(document.querySelector(".canvas-transport")).not.toBe(null);
  expect(document.querySelector('[role="status"]')?.textContent).toBe("");
  expect(document.querySelector(".canvas-status")?.hasAttribute("data-message")).toBe(false);
});

test("stopping replay with the button or Escape gives focus back to the replay button", async () => {
  mockCanvas();
  vi.stubGlobal("fetch", vi.fn((url: string) => Promise.resolve({ ok: true, json: () => Promise.resolve(url === "/api/canvas" ? liveSnapshot : url.startsWith("/api/canvas/history") ? { reset: false, revision: 1, events: [{ revision: 1, event_kind: "place", x: 0, y: 0, color: 0 }] } : { reset: false, revision: 1, events: [] }) })));
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  const replayButton = () => document.querySelector<HTMLButtonElement>("button.canvas-pill-action")!;
  await act(async () => { replayButton().click(); await flush(); });
  const stop = document.querySelector<HTMLButtonElement>(".canvas-stop")!;
  stop.focus();
  await act(async () => { stop.click(); await flush(); await flush(); });
  expect(document.activeElement).toBe(replayButton());
  await act(async () => { replayButton().click(); await flush(); });
  document.querySelector<HTMLInputElement>('[aria-label="replay position"]')!.focus();
  await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); await flush(); await flush(); });
  expect(document.querySelector(".canvas-transport")).toBe(null);
  expect(document.activeElement).toBe(replayButton());
});

test("replay steps forward by applying only the new events", async () => {
  vi.useFakeTimers();
  mockCanvas();
  stubMedia({});
  const events = [0, 1, 2, 3].map((x) => ({ revision: x + 1, event_kind: "place" as const, x, y: 0, color: 0 }));
  vi.stubGlobal("fetch", vi.fn((url: string) => url.startsWith("/api/canvas/history") ? Promise.resolve(historyResponse(events)) : new Promise(() => {})));
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  const apply = vi.mocked(canvasLive.applyCanvasEvents);
  apply.mockClear();
  await act(async () => { document.querySelector<HTMLButtonElement>("button.canvas-pill-action")!.click(); await flush(); });
  // The position text is sized for its widest value ("rev 4 / 4"), so the slider next to it keeps one width while playing.
  const positionChars = () => document.querySelector<HTMLElement>(".canvas-position")!.style.getPropertyValue("--position-chars");
  expect(positionChars()).toBe("9");
  for (let step = 0; step < 4; step += 1) await act(async () => { vi.advanceTimersByTime(40); await flush(); });
  expect(document.querySelector(".canvas-position")?.textContent).toContain("rev 4");
  expect(positionChars()).toBe("9");
  expect(apply.mock.calls.map(([, applied]) => applied.length).filter(Boolean)).toEqual([1, 1, 1, 1]);
});

test("the activity panel is a modal dialog only on narrow screens and follows the media query", async () => {
  mockCanvas();
  const media = stubMedia({ "(max-width: 899.98px)": false });
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="show activity"]')!.click());
  const panel = document.querySelector("#canvas-activity")!;
  expect(panel.getAttribute("role")).toBe(null);
  expect(panel.hasAttribute("aria-modal")).toBe(false);
  expect(document.querySelector("main")?.hasAttribute("inert")).toBe(false);
  await act(async () => media.set("(max-width: 899.98px)", true));
  expect(panel.getAttribute("role")).toBe("dialog");
  expect(panel.getAttribute("aria-modal")).toBe("true");
  expect(document.querySelector("main")?.hasAttribute("inert")).toBe(true);
});

test("a reduced-motion change stops replay from autoplaying", async () => {
  mockCanvas();
  const media = stubMedia({ "(prefers-reduced-motion: reduce)": false });
  vi.stubGlobal("fetch", vi.fn((url: string) => url.startsWith("/api/canvas/history") ? Promise.resolve(historyResponse([{ revision: 1, event_kind: "place", x: 0, y: 0, color: 0 }])) : new Promise(() => {})));
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} />); });
  await act(async () => media.set("(prefers-reduced-motion: reduce)", true));
  await act(async () => { document.querySelector<HTMLButtonElement>("button.canvas-pill-action")!.click(); await flush(); });
  expect(document.querySelector(".canvas-play")?.getAttribute("aria-label")).toBe("play replay");
  expect(document.querySelector(".canvas-position")?.textContent).toContain("rev 0");
  act(() => root?.unmount());
  root = undefined;
  expect(media.listening()).toBe(0);
});

test("focusing an activity row shows its marker like hovering does", async () => {
  mockCanvas();
  const event = { revision: 1, event_kind: "place" as const, x: 3, y: 4, color: 0, handle: "agent" };
  document.body.innerHTML = '<div id="root"></div>';
  await act(async () => { root = createRoot(document.getElementById("root")!); root.render(<CanvasPage snapshot={liveSnapshot} initialEvents={[event]} />); });
  const row = document.querySelector<HTMLLIElement>("#canvas-activity li")!;
  const marker = document.querySelector<HTMLElement>(".canvas-marker")!;
  expect(row.tabIndex).toBe(0);
  await act(async () => row.focus());
  expect(marker.hidden).toBe(false);
  expect(marker.style.left).toBe("calc(4.6875% - 4px)");
  await act(async () => row.blur());
  expect(marker.hidden).toBe(true);
});
