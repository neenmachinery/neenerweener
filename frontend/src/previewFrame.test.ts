// @vitest-environment jsdom
import { expect, test, vi } from "vitest";
import type { FrameRender } from "./previewFrame";
import { previewShell } from "./postPreview";

const token = "t";
// Start the controller the way the frame does: an opaque origin and a start data block, then the module loads.
document.body.innerHTML = `<script type="application/json" id="ween-frame-start">${JSON.stringify({ token, origin: location.origin })}</script><main><article></article></main>`;
Object.defineProperty(window, "origin", { value: "null", configurable: true });
await import("./previewFrame");
const draw = (render: Omit<FrameRender, "token" | "seq" | "focus">) =>
  dispatchEvent(new MessageEvent("message", { data: { ...render, token, seq: 1, focus: null }, origin: location.origin, source: window }));
const rect = (left: number, top: number, width: number, height: number) =>
  ({ left, top, right: left + width, bottom: top + height, width, height }) as DOMRect;

test("the image tools sit outside the image box, move no layout, and are as wide as the image", async () => {
  draw({
    html: '<p><img src="/media/m1/lg.webp" alt="shot"></p>',
    blocks: 1,
    images: [{ id: "m1", block: 0, standalone: true, width: null }],
    local: {},
  });
  const box = document.querySelector<HTMLElement>(".ween-image")!;
  // The image stays first in its box, so it sits where it sits on the published page.
  expect([...box.children].map((el) => el.className || el.tagName)).toEqual(["IMG", "ween-tools", "ween-handle"]);

  // Out of the flow, just outside the box: above it by default, below it with .ween-below. As wide as the box
  // (at least its widest button, buttons wrap); .ween-end hangs a wider bar past the image's left edge instead.
  const { doc } = await previewShell();
  const rule = /\.ween-tools\{[^}]*\}/.exec(doc)![0];
  expect(rule).toContain("position:absolute");
  expect(rule).toContain("left:0;right:0;bottom:100%");
  expect(rule).toContain("flex-wrap:wrap");
  expect(rule).toContain("min-width:min-content");
  expect(rule).not.toContain("max-content");
  expect(doc).toContain(".ween-tools button{font:12px/1.4 -apple-system,BlinkMacSystemFont,sans-serif;white-space:nowrap;");
  expect(doc).toContain(".ween-below .ween-tools{bottom:auto;top:100%}");
  expect(doc).toContain(".ween-inside .ween-tools{bottom:auto;top:0}");
  expect(doc).toContain(".ween-end .ween-tools{left:auto}");
  // One bar shows: while the pointer is on an image, a focused other image hides its bar.
  expect(doc).toContain("article:has(.ween-image:hover) .ween-image:not(:hover) .ween-tools{opacity:0;pointer-events:none}");
});

// The tools bar as the frame CSS draws it (measured in Chromium): as wide as its image but at least its widest
// button plus padding, its 4 buttons wrapped into rows. Under the old CSS (one max-content row, 286 x 27 px) the
// same table runs, so it shows what that CSS got wrong.
const BUTTONS = [87.28, 77.16, 58.84, 50.8];
const [ROW, GAP, PAD] = [22.8, 4, 4];
const MIN_BAR = Math.max(...BUTTONS) + 2 * PAD;
const asWideAsImage = /\.ween-tools\{[^}]*left:0;right:0/.test((await previewShell()).doc);
const barSize = (imageWidth: number): [number, number] => {
  if (!asWideAsImage) return [286, 27];
  const w = Math.max(imageWidth, MIN_BAR);
  let [rows, line] = [1, -GAP];
  for (const b of BUTTONS) {
    if (line + GAP + b > w - 2 * PAD) [rows, line] = [rows + 1, b];
    else line += GAP + b;
  }
  return [Math.round(w), Math.round(rows * ROW + (rows - 1) * GAP + 2 * PAD)];
};

// The frame at each window width (measured): its width, and the article's left edge and width in it.
const FRAMES = { 1440: { frame: 795, left: 26, article: 742 }, 390: { frame: 390, left: 19, article: 352 } };
type Box = [x: number, top: number, width: number, height: number]; // x from the article's left edge, frame px
type Layout = { name: string; at?: 1440 | 390; images: (article: number) => Box[]; active: number; expect: string; unsatisfiable?: true };
// Paragraph images sit 15 px apart; a wrapped row line 6 px (the descender under the baseline). Row images share a
// bottom (baseline aligned, as published).
const LAYOUTS: Layout[] = [
  { name: "single", images: () => [[0, 100, 300, 200]], active: 0, expect: "above" },
  { name: "single at the frame top", images: () => [[0, 10, 300, 200]], active: 0, expect: "below" },
  { name: "first of 2 stacked", images: () => [[0, 100, 220, 160], [0, 275, 140, 360]], active: 0, expect: "above" },
  { name: "last of 2 stacked", images: () => [[0, 100, 220, 160], [0, 275, 140, 360]], active: 1, expect: "below" },
  { name: "middle of 3 stacked", images: () => [[0, 100, 220, 160], [0, 275, 140, 160], [0, 450, 220, 160]], active: 1, expect: "inside" },
  { name: "first of 2 stacked at the frame top", images: () => [[0, 10, 140, 160], [0, 185, 140, 160]], active: 0, expect: "inside" },
  { name: "row of 2, first", at: 1440, images: () => [[0, 300, 220, 160], [220, 100, 140, 360]], active: 0, expect: "above" },
  { name: "row of 2, second", at: 1440, images: () => [[0, 300, 220, 160], [220, 100, 140, 360]], active: 1, expect: "above" },
  { name: "row of 2 wrapped, first", at: 390, images: () => [[0, 100, 220, 160], [0, 266, 140, 360]], active: 0, expect: "above" },
  { name: "row of 2 wrapped, second", at: 390, images: () => [[0, 100, 220, 160], [0, 266, 140, 360]], active: 1, expect: "below" },
  { name: "row of 2 narrow ones, second", images: () => [[0, 100, 140, 180], [140, 100, 140, 180]], active: 1, expect: "above" },
  { name: "row of 3, narrow middle", at: 1440, images: () => [[0, 120, 220, 160], [220, 100, 140, 180], [360, 120, 220, 160]], active: 1, expect: "above" },
  { name: "row of 3 wrapped, middle", at: 390, images: () => [[0, 100, 220, 160], [0, 266, 140, 180], [0, 452, 220, 160]], active: 1, expect: "inside" },
  {
    name: "stacked over a row, the row's shorter first image",
    images: (a) => [[0, 100, 220, 160], [Math.min(220, a - 140), 275, 140, 180], [0, 295, Math.min(220, a - 140), 160], [0, 470, 220, 160]],
    active: 2,
    expect: "inside",
  },
  { name: "narrow", images: () => [[0, 100, 140, 180]], active: 0, expect: "above" },
  { name: "wide, stacked between two", images: (a) => [[0, 100, 220, 160], [0, 275, a, 300], [0, 590, 220, 160]], active: 1, expect: "inside" },
  { name: "narrower than the widest button", images: () => [[100, 200, 60, 80]], active: 0, expect: "above" },
  { name: "narrower than the widest button, at the right edge", images: (a) => [[a - 60, 200, 60, 80]], active: 0, expect: "above end" },
  // U1: a 40 px image with full-width images 15 px above and below: every place covers one; inside is too short.
  { name: "U1 tiny image boxed in", images: (a) => [[0, 40, a, 150], [100, 205, 40, 40], [0, 260, a, 150]], active: 1, expect: "above", unsatisfiable: true },
  // U2: a banner shorter than the bar, images 15 px above and below.
  { name: "U2 thin banner", images: () => [[0, 100, 300, 200], [0, 315, 340, 20], [0, 350, 300, 200]], active: 1, expect: "above", unsatisfiable: true },
];
// load: where the hidden bar rests once its image has a size (it still counts in the frame's scroll width).
const INPUTS = ["hover", "focus", "touch", "load"] as const;
const ROWS = LAYOUTS.flatMap((layout) =>
  ([1440, 390] as const).filter((at) => (layout.at ?? at) === at).flatMap((at) => INPUTS.map((input) => ({ ...layout, at, input }))),
);

// Draw a layout at a window width: the image boxes, with their rects and bar sizes mocked as the browser draws them.
const drawLayout = (images: Layout["images"], at: 1440 | 390) => {
  const { frame, left, article } = FRAMES[at];
  const ids = images(article).map((_, i) => `m${i}`);
  draw({
    html: ids.map((id) => `<p><img src="/media/${id}/lg.webp" alt="${id}"></p>`).join(""),
    blocks: ids.length,
    images: ids.map((id, block) => ({ id, block, standalone: true, width: null })),
    local: {},
  });
  Object.defineProperty(document.documentElement, "clientWidth", { value: frame, configurable: true });
  const boxes = [...document.querySelectorAll<HTMLElement>(".ween-image")];
  const rects = images(article).map(([x, top, width, height]) => rect(left + x, top, width, height));
  boxes.forEach((box, i) => {
    box.getBoundingClientRect = () => rects[i];
    box.querySelector("img")!.getBoundingClientRect = () => rects[i];
    const [w, h] = barSize(rects[i].width);
    Object.defineProperties(box.querySelector(".ween-tools"), { offsetWidth: { value: w }, offsetHeight: { value: h } });
    box.querySelector("img")!.setPointerCapture = () => {};
  });
  return { boxes, rects };
};

test.each(ROWS)("tools bar: $name at $at, $input", ({ images, at, active, expect: expected, unsatisfiable, input }) => {
  const { frame } = FRAMES[at];
  const { boxes, rects } = drawLayout(images, at);
  const box = boxes[active];
  const img = box.querySelector("img")!;
  if (input === "hover") box.dispatchEvent(new Event("pointerenter"));
  if (input === "focus") box.focus();
  if (input === "load") {
    Object.defineProperties(img, { complete: { value: true }, naturalWidth: { value: rects[active].width } });
    img.dispatchEvent(new Event("load"));
  }
  if (input === "touch") {
    // A tap focuses the image; the move drag it starts ends with the tap.
    img.dispatchEvent(new PointerEvent("pointerdown", { button: 0, pointerType: "touch" }));
    img.dispatchEvent(new PointerEvent("pointercancel"));
    expect(document.activeElement).toBe(box);
  }

  // The bar where the classes put it, and what it covers of the other images.
  const r = rects[active];
  const [w, h] = barSize(r.width);
  const bar = (side: string, end: boolean) => rect(end ? r.right - w : r.left, side === "above" ? r.top - h : side === "below" ? r.bottom : r.top, w, h);
  const covered = (b: DOMRect) =>
    rects
      .filter((_, i) => i !== active)
      .reduce((area, o) => area + Math.max(0, Math.min(b.right, o.right) - Math.max(b.left, o.left)) * Math.max(0, Math.min(b.bottom, o.bottom) - Math.max(b.top, o.top)), 0);
  const inFrame = (b: DOMRect, side: string) => b.left >= 0 && b.right <= frame && b.top >= -scrollY && (side !== "inside" || h <= r.height);
  const side = box.classList.contains("ween-below") ? "below" : box.classList.contains("ween-inside") ? "inside" : "above";
  const end = box.classList.contains("ween-end");
  const chosen = bar(side, end);

  expect(inFrame(chosen, side), "bar inside the frame").toBe(true);
  if (unsatisfiable) {
    const places = ["above", "below", "inside"].flatMap((s) => [false, true].map((e) => [s, bar(s, e)] as const)).filter(([s, b]) => inFrame(b, s));
    expect(covered(chosen), "the least cover of any place in the frame").toBe(Math.min(...places.map(([, b]) => covered(b))));
  } else expect(covered(chosen), "px² of other images covered").toBe(0);
  // Box and bar make one rectangle, so a straight pointer path from the image to a button never leaves the box.
  if (r.width >= MIN_BAR) expect([chosen.left, chosen.right], "bar spans the image").toEqual([r.left, r.right]);
  expect([side, ...(end ? ["end"] : [])].join(" ")).toBe(expected);
});

// Taps on the middle of 3 stacked images at 390, whose bar sits inside the top of the image. A touch press lands on
// the image (the hidden bar takes no pointer) and the browser sends its click to what is under the finger by then:
// the "move earlier" button that the press just showed. A mouse click on the image stays on the image. A key press
// (Enter, Space) on a focused button is a click with detail 0 and no press.
type Step = [input: "touch" | "mouse" | "key", on: "image" | "button", at: number];
const TAPS: { name: string; steps: Step[]; posts: number }[] = [
  { name: "the touch tap that shows the bar", steps: [["touch", "image", 0]], posts: 0 },
  { name: "a double tap 60 ms apart", steps: [["touch", "image", 0], ["touch", "button", 60]], posts: 0 },
  { name: "a double tap 250 ms apart", steps: [["touch", "image", 0], ["touch", "button", 250]], posts: 0 },
  { name: "a tap, then a deliberate tap on the button 400 ms later", steps: [["touch", "image", 0], ["touch", "button", 400]], posts: 1 },
  { name: "a mouse click on the image, then on the button 60 ms later", steps: [["mouse", "image", 0], ["mouse", "button", 60]], posts: 1 },
  { name: "a key press on the button right after a touch press on the image", steps: [["touch", "image", 0], ["key", "button", 0]], posts: 1 },
  { name: "a key press on the button right after a mouse press on the image", steps: [["mouse", "image", 0], ["key", "button", 10]], posts: 1 },
];

test.each(TAPS)("tools bar taps: $name -> $posts edit(s)", ({ steps, posts }) => {
  const { boxes } = drawLayout(LAYOUTS.find((l) => l.name === "middle of 3 stacked")!.images, 390);
  const box = boxes[1];
  const img = box.querySelector("img")!;
  const earlier = box.querySelector<HTMLButtonElement>('[data-control="earlier"]')!;
  const at = <E extends Event>(event: E, ms: number) => Object.defineProperty(event, "timeStamp", { value: 10_000 + ms }) as E;
  const posted = vi.spyOn(parent, "postMessage").mockImplementation(() => {});
  try {
    steps.forEach(([input, on, ms], i) => {
      if (input === "key") return earlier.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0 }));
      const target = on === "image" ? img : earlier;
      const pointer = { bubbles: true, button: 0, pointerType: input };
      if (input === "touch" || i === 0) box.dispatchEvent(at(new PointerEvent("pointerenter", { pointerType: input }), ms));
      target.dispatchEvent(at(new PointerEvent("pointerdown", pointer), ms));
      target.dispatchEvent(at(new PointerEvent("pointerup", pointer), ms));
      (input === "touch" ? earlier : target).dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 }));
      expect(box.classList.contains("ween-inside"), "the bar sits inside the image").toBe(true);
    });
    expect(posted.mock.calls.map(([m]) => m)).toEqual(Array(posts).fill({ id: "m1", move_to: 0, control: "earlier", token, seq: 1 }));
  } finally {
    posted.mockRestore();
  }
});

test("the tools bar has a solid background, so text under it does not show between the buttons", async () => {
  const { doc } = await previewShell();
  const rule = /\.ween-tools\{[^}]*\}/.exec(doc)![0];
  expect(rule).toMatch(/background:var\(--bg,Canvas\)/);
});

test("a pasted image goes into the frame with its data: url, never with its unattached /media url", () => {
  const observer = new MutationObserver(() => {});
  observer.observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ["src"], attributeOldValue: true });
  const data = "data:image/png;base64,iVBORw0KGgo=";
  draw({
    html: '<p><img src="/media/m2/lg.webp" alt="pasted"></p>',
    blocks: 1,
    images: [{ id: "m2", block: 0, standalone: true, width: null }],
    local: { m2: data },
  });
  const records = observer.takeRecords();
  observer.disconnect();
  // Any src change on an image already in the document means it was in the document with the old url first.
  expect(records.filter((r) => r.type === "attributes").map((r) => r.oldValue)).toEqual([]);
  expect(document.querySelector("article img")!.getAttribute("src")).toBe(data);
});

test("a resize drag on an image with no width yet posts the dragged width; a drag back to the start posts nothing", async () => {
  const token = "t";
  document.body.innerHTML = `<script type="application/json" id="ween-frame-start">${JSON.stringify({ token, origin: location.origin })}</script><main><article></article></main>`;
  Object.defineProperty(window, "origin", { value: "null", configurable: true });
  await import("./previewFrame");
  const render: FrameRender = {
    token,
    seq: 1,
    html: '<p><img src="/media/m3/lg.webp" alt="wide"></p>',
    blocks: 1,
    images: [{ id: "m3", block: 0, standalone: true, width: null }],
    local: {},
    focus: null,
  };
  dispatchEvent(new MessageEvent("message", { data: render, origin: location.origin, source: window }));
  const img = document.querySelector<HTMLImageElement>("article img")!;
  const handle = document.querySelector<HTMLElement>(".ween-handle")!;
  // A loaded 800 px image shown 300 px wide in a 600 px article; during a drag it shows its inline width.
  Object.defineProperty(img, "complete", { value: true });
  Object.defineProperty(img, "naturalWidth", { value: 800 });
  Object.defineProperty(img, "clientWidth", { get: () => parseInt(img.style.width) || 300 });
  Object.defineProperty(document.querySelector("article")!, "clientWidth", { value: 600 });
  handle.setPointerCapture = () => {};
  const posted = vi.spyOn(parent, "postMessage").mockImplementation(() => {});
  const drag = (...xs: number[]) => {
    handle.dispatchEvent(new MouseEvent("pointerdown", { button: 0, clientX: xs[0] }));
    for (const clientX of xs.slice(1)) handle.dispatchEvent(new MouseEvent("pointermove", { clientX }));
    handle.dispatchEvent(new MouseEvent("pointerup"));
  };
  try {
    drag(500, 550, 600);
    expect(posted.mock.calls.map(([m]) => m)).toEqual([{ id: "m3", width: 400, control: "width", token, seq: 1 }]);
    posted.mockClear();
    img.style.width = "";
    drag(500, 600, 500);
    expect(posted).not.toHaveBeenCalled();
  } finally {
    posted.mockRestore();
  }
});
