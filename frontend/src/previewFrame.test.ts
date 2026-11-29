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
  // Where every place outside would cover another image: inside its own image box, cut to it, scrolling the rest.
  expect(doc).toContain(".ween-fit .ween-tools{box-sizing:border-box;min-width:0;max-height:100%;overflow:auto}");
  // It fades in (a press during the fade presses nothing); one bar shows: while the pointer is on an image, a
  // focused other image hides its bar at once.
  expect(doc).toContain(`.ween-image:hover .ween-tools,.ween-image:focus-within .ween-tools{opacity:1;pointer-events:auto;transition:opacity ${SHOW_MS / 1000}s linear}`);
  expect(doc).toContain("article:has(.ween-image:hover) .ween-image:not(:hover) .ween-tools{opacity:0;pointer-events:none;transition:none}");
});

// The bar's fade-in as the frame CSS draws it (checked above): linear from opacity 0 to 1 in SHOW_MS.
const SHOW_MS = 350;
const fade = (ms: number) => String(Math.min(1, Math.max(0, ms / SHOW_MS)));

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
type Layout = { name: string; at?: 1440 | 390; images: (article: number) => Box[]; active: number; expect: string };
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
  // A 40 px image with full-width images 15 px above and below: every place outside covers one; inside is too short.
  { name: "tiny image boxed in", images: (a) => [[0, 40, a, 150], [100, 205, 40, 40], [0, 260, a, 150]], active: 1, expect: "inside fit" },
  // A banner shorter than one row of buttons, images 15 px above and below.
  { name: "thin banner", images: () => [[0, 100, 300, 200], [0, 315, 340, 20], [0, 350, 300, 200]], active: 1, expect: "inside fit" },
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

// Where the classes put a box's bar (r: the box's rect), and the area two rects share.
const placed = (box: HTMLElement, r: DOMRect) => {
  const [w, h] = barSize(r.width);
  const side = box.classList.contains("ween-below") ? "below" : box.classList.contains("ween-inside") ? "inside" : "above";
  const end = box.classList.contains("ween-end");
  const fit = box.classList.contains("ween-fit");
  const top = side === "above" ? r.top - h : side === "below" ? r.bottom : r.top;
  const chosen = fit ? rect(r.left, r.top, r.width, Math.min(h, r.height)) : rect(end ? r.right - w : r.left, top, w, h);
  return { side, end, fit, chosen, h };
};
const overlap = (a: DOMRect, b: DOMRect) =>
  Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left)) * Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));

test.each(ROWS)("tools bar: $name at $at, $input", ({ images, at, active, expect: expected, input }) => {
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
  const { side, end, fit, chosen, h } = placed(box, r);
  const covered = (b: DOMRect) => rects.filter((_, i) => i !== active).reduce((area, o) => area + overlap(b, o), 0);

  expect(chosen.left >= 0 && chosen.right <= frame && chosen.top >= -scrollY, "bar inside the frame").toBe(true);
  expect(fit || side !== "inside" || h <= r.height, "an inside bar fits its image").toBe(true);
  // Invariant 1: the bar never overlaps any image but its own.
  expect(covered(chosen), "px² of other images covered").toBe(0);
  // Box and bar make one rectangle, so a straight pointer path from the image to a button never leaves the box.
  if (r.width >= MIN_BAR || fit) expect([chosen.left, chosen.right], "bar spans the image").toEqual([r.left, r.right]);
  expect([side, ...(end ? ["end"] : []), ...(fit ? ["fit"] : [])].join(" ")).toBe(expected);

  // Invariant 2: a bar button acts only on a press that began on it once the bar was fully shown. The load input
  // shows no bar; the others show it with a fade, mid-way and then done.
  const tools = box.querySelector<HTMLElement>(".ween-tools")!;
  const button = [...tools.querySelectorAll("button")].find((b) => !b.disabled && b.dataset.control !== "larger")!;
  if (!Object.hasOwn(img, "naturalWidth")) Object.defineProperties(img, { complete: { value: true }, naturalWidth: { value: r.width } });
  const posted = vi.spyOn(parent, "postMessage").mockImplementation(() => {});
  const press = (opacity: string) => {
    tools.style.opacity = opacity;
    button.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, button: 0, pointerType: input === "touch" ? "touch" : "mouse" }));
    button.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 }));
    return posted.mock.calls.length;
  };
  try {
    if (input === "load") expect(press("0"), "a press on the hidden bar").toBe(0);
    else {
      expect(press(fade(SHOW_MS / 2)), "a press during the fade-in").toBe(0);
      expect(press(fade(SHOW_MS)), "a press on the fully shown bar").toBe(1);
    }
  } finally {
    posted.mockRestore();
  }
});

// Presses on the middle of 3 stacked images at 390, whose bar sits inside the top of the image. The first step shows
// the bar at 0 ms (a tap focuses the image, a hover enters it) and it fades in over SHOW_MS. A touch press on the image
// lands on the image (the hidden bar takes no pointer) and the browser sends its click to what is under the finger by
// then: the "move earlier" button that the press just showed. A mouse or pen click on the image stays on the image. A
// key press (Enter, Space) on a focused button is a click with detail 0 and no press.
type Step = [input: "touch" | "mouse" | "pen" | "key", on: "image" | "hover" | "button", at: number];
const TAPS: { name: string; steps: Step[]; posts: number }[] = [
  { name: "the touch tap that shows the bar", steps: [["touch", "image", 0]], posts: 0 },
  { name: "a double tap 60 ms apart", steps: [["touch", "image", 0], ["touch", "button", 60]], posts: 0 },
  { name: "a double tap 250 ms apart", steps: [["touch", "image", 0], ["touch", "button", 250]], posts: 0 },
  { name: "a tap, then a deliberate tap on the button once the bar is fully shown", steps: [["touch", "image", 0], ["touch", "button", 400]], posts: 1 },
  { name: "a mouse press on the button during the fade-in", steps: [["mouse", "hover", 0], ["mouse", "button", 100]], posts: 0 },
  { name: "a mouse hover, then a single click once the bar is fully shown", steps: [["mouse", "hover", 0], ["mouse", "button", 400]], posts: 1 },
  { name: "a pen press on the button during the fade-in", steps: [["pen", "hover", 0], ["pen", "button", 200]], posts: 0 },
  { name: "a pen hover, then a tap once the bar is fully shown", steps: [["pen", "hover", 0], ["pen", "button", SHOW_MS]], posts: 1 },
  { name: "a mouse click on the image, then on the button once the bar is fully shown", steps: [["mouse", "image", 0], ["mouse", "button", 400]], posts: 1 },
  { name: "a key press on the button right after a touch press on the image", steps: [["touch", "image", 0], ["key", "button", 0]], posts: 1 },
  { name: "a key press on the button right after a mouse press on the image", steps: [["mouse", "image", 0], ["key", "button", 10]], posts: 1 },
];

test.each(TAPS)("tools bar presses: $name -> $posts edit(s)", ({ steps, posts }) => {
  const { boxes } = drawLayout(LAYOUTS.find((l) => l.name === "middle of 3 stacked")!.images, 390);
  const box = boxes[1];
  const img = box.querySelector("img")!;
  const tools = box.querySelector<HTMLElement>(".ween-tools")!;
  const earlier = box.querySelector<HTMLButtonElement>('[data-control="earlier"]')!;
  const posted = vi.spyOn(parent, "postMessage").mockImplementation(() => {});
  try {
    steps.forEach(([input, on, ms], i) => {
      tools.style.opacity = i === 0 ? "0" : fade(ms); // the bar as it is when this step's press begins
      if (input === "key") return earlier.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0 }));
      box.dispatchEvent(new PointerEvent("pointerenter", { pointerType: input }));
      if (on === "hover") return;
      const target = on === "image" ? img : earlier;
      const pointer = { bubbles: true, button: 0, pointerType: input };
      target.dispatchEvent(new PointerEvent("pointerdown", pointer));
      target.dispatchEvent(new PointerEvent("pointerup", pointer));
      (input === "touch" ? earlier : target).dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 }));
      expect(box.classList.contains("ween-inside"), "the bar sits inside the image").toBe(true);
    });
    expect(posted.mock.calls.map(([m]) => m)).toEqual(Array(posts).fill({ id: "m1", move_to: 0, control: "earlier", token, seq: 1 }));
  } finally {
    posted.mockRestore();
  }
});

// A pointer that crosses from an image to its neighbour: the neighbour's bar shows over no part of the image the
// pointer left, and a press that lands on that bar while it fades in presses nothing.
const CROSSINGS = [
  { layout: "stacked over a row, the row's shorter first image", at: 1440, from: 1, to: 2 },
  { layout: "stacked over a row, the row's shorter first image", at: 390, from: 3, to: 2 },
  { layout: "middle of 3 stacked", at: 390, from: 0, to: 1 },
  { layout: "row of 3, narrow middle", at: 1440, from: 0, to: 1 },
  { layout: "row of 2 narrow ones, second", at: 390, from: 0, to: 1 },
] as const;
test.each(CROSSINGS)("tools bar: the pointer crosses into $layout at $at, image $from -> $to", ({ layout, at, from, to }) => {
  const { boxes, rects } = drawLayout(LAYOUTS.find((l) => l.name === layout)!.images, at);
  boxes[from].dispatchEvent(new PointerEvent("pointerenter", { pointerType: "mouse" }));
  boxes[from].querySelector<HTMLElement>(".ween-tools")!.style.opacity = "1";
  boxes[to].dispatchEvent(new PointerEvent("pointerenter", { pointerType: "mouse" }));
  expect(overlap(placed(boxes[to], rects[to]).chosen, rects[from]), "px² of the image the pointer left under the new bar").toBe(0);

  const img = boxes[to].querySelector("img")!;
  Object.defineProperties(img, { complete: { value: true }, naturalWidth: { value: rects[to].width } });
  const tools = boxes[to].querySelector<HTMLElement>(".ween-tools")!;
  const button = [...tools.querySelectorAll("button")].find((b) => !b.disabled && b.dataset.control !== "larger")!;
  const posted = vi.spyOn(parent, "postMessage").mockImplementation(() => {});
  const press = (opacity: string) => {
    tools.style.opacity = opacity;
    button.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, button: 0, pointerType: "mouse" }));
    button.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 }));
    return posted.mock.calls.length;
  };
  try {
    expect(press(fade(50)), "a press on the new bar 50 ms after the crossing").toBe(0);
    expect(press(fade(SHOW_MS)), "a press on the new bar once fully shown").toBe(1);
  } finally {
    posted.mockRestore();
  }
});

// A mouse path from a narrow image's bottom left corner straight to its bar's far corner (where the last button
// sits) stays on the image or its bar, so the image keeps :hover and its bar stays shown the whole way.
test.each([
  { layout: "narrow", at: 1440 },
  { layout: "narrow", at: 390 },
  { layout: "row of 2 narrow ones, second", at: 1440 },
  { layout: "row of 3, narrow middle", at: 1440 },
] as const)("tools bar: a diagonal path to the farthest button of $layout at $at keeps the bar", ({ layout, at }) => {
  const l = LAYOUTS.find((x) => x.name === layout)!;
  const { boxes, rects } = drawLayout(l.images, at);
  const r = rects[l.active];
  boxes[l.active].dispatchEvent(new PointerEvent("pointerenter", { pointerType: "mouse" }));
  const bar = placed(boxes[l.active], r).chosen;
  const [x0, y0] = [r.left + 1, r.bottom - 1];
  const [x1, y1] = [bar.right - 1, bar.top === r.bottom ? bar.bottom - 1 : bar.top + 1];
  const inside = (b: DOMRect, x: number, y: number) => x >= b.left && x <= b.right && y >= b.top && y <= b.bottom;
  const off = Array.from({ length: 101 }, (_, i) => [x0 + ((x1 - x0) * i) / 100, y0 + ((y1 - y0) * i) / 100]).filter(
    ([x, y]) => !inside(r, x, y) && !inside(bar, x, y),
  );
  expect(off.length, "points of the path off the image and its bar").toBe(0);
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

test("every copy of a repeated pasted image goes into the frame with its data: url; only the first is managed", () => {
  const observer = new MutationObserver(() => {});
  observer.observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ["src"], attributeOldValue: true });
  const data = "data:image/png;base64,iVBORw0KGgo=";
  draw({
    html: '<p><img src="/media/m4/lg.webp" alt="a"></p><p><img src="/media/m4/lg.webp" alt="b"></p><p>row: <img src="/media/m4/lg.webp" alt="c"> <img src="/media/m4/lg.webp" alt="d"> <img src="/media/m5/lg.webp" alt="e"></p>',
    blocks: 3,
    images: [{ id: "m4", block: 0, standalone: true, width: null }],
    local: { m4: data },
  });
  const records = observer.takeRecords();
  observer.disconnect();
  expect(records.filter((r) => r.type === "attributes").map((r) => r.oldValue)).toEqual([]);
  const imgs = [...document.querySelectorAll("article img")];
  expect(imgs.map((i) => [i.getAttribute("alt"), i.getAttribute("src"), !!i.closest(".ween-image")])).toEqual([
    ["a", data, true],
    ["b", data, false],
    ["c", data, false],
    ["d", data, false],
    ["e", "/media/m5/lg.webp", false],
  ]);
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
