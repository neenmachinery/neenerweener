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

test("the image tools sit outside the image box and move no layout; with no room above they go below", async () => {
  const render: FrameRender = {
    token,
    seq: 1,
    html: '<p><img src="/media/m1/lg.webp" alt="shot"></p>',
    blocks: 1,
    images: [{ id: "m1", block: 0, standalone: true, width: null }],
    local: {},
    focus: null,
  };
  dispatchEvent(new MessageEvent("message", { data: render, origin: location.origin, source: window }));
  const box = document.querySelector<HTMLElement>(".ween-image")!;
  // The image stays first in its box, so it sits where it sits on the published page.
  expect([...box.children].map((el) => el.className || el.tagName)).toEqual(["IMG", "ween-tools", "ween-handle"]);

  // Out of the flow, just outside the box: above it by default, below it with .ween-below.
  const { doc } = await previewShell();
  const rule = /\.ween-tools\{[^}]*\}/.exec(doc)![0];
  expect(rule).toContain("position:absolute");
  expect(rule).toContain("bottom:100%");
  expect(doc).toContain(".ween-below .ween-tools{bottom:auto;top:100%");

  // A 30 px bar fits above an image 100 px down the frame, but not above one 10 px down.
  const tools = box.querySelector<HTMLElement>(".ween-tools")!;
  Object.defineProperty(tools, "offsetHeight", { value: 30 });
  let top = 100;
  box.getBoundingClientRect = () => ({ top }) as DOMRect;
  box.dispatchEvent(new Event("pointerenter"));
  expect(box.classList.contains("ween-below")).toBe(false);
  top = 10;
  box.dispatchEvent(new FocusEvent("focusin"));
  expect(box.classList.contains("ween-below")).toBe(true);
});

test("the tools bar goes below when above it would cover the image in the paragraph or line above", () => {
  draw({
    html: '<p><img src="/media/m0/lg.webp" alt="a"></p><p><img src="/media/m1/lg.webp" alt="b"></p>',
    blocks: 2,
    images: [
      { id: "m0", block: 0, standalone: true, width: null },
      { id: "m1", block: 1, standalone: true, width: null },
    ],
    local: {},
  });
  const [first, second] = document.querySelectorAll<HTMLElement>(".ween-image");
  const tools = second.querySelector<HTMLElement>(".ween-tools")!;
  Object.defineProperty(tools, "offsetHeight", { value: 27 });
  Object.defineProperty(tools, "offsetWidth", { value: 300 });
  // The second image starts 15 px under the first (a paragraph gap): a 27 px bar above it would cover 12 px.
  first.querySelector("img")!.getBoundingClientRect = () => rect(0, 100, 220, 160);
  second.getBoundingClientRect = () => rect(0, 275, 140, 360);
  second.querySelector("img")!.getBoundingClientRect = () => rect(0, 275, 140, 360);
  second.dispatchEvent(new Event("pointerenter"));
  expect(second.classList.contains("ween-below")).toBe(true);

  // The same image with the first one beside the bar, not under it: the bar stays above.
  first.querySelector("img")!.getBoundingClientRect = () => rect(320, 100, 220, 160);
  second.dispatchEvent(new Event("pointerenter"));
  expect(second.classList.contains("ween-below")).toBe(false);
});

// Three stacked images 15 px apart: the 27 px bar of the middle one would cover 12 px of an image above and below.
const stacked = (top: number) => {
  draw({
    html: ["m0", "m1", "m2"].map((id) => `<p><img src="/media/${id}/lg.webp" alt="${id}"></p>`).join(""),
    blocks: 3,
    images: [0, 1, 2].map((block) => ({ id: `m${block}`, block, standalone: true, width: null })),
    local: {},
  });
  const boxes = [...document.querySelectorAll<HTMLElement>(".ween-image")];
  boxes.forEach((box, i) => {
    const r = rect(0, top + i * 175, 140, 160);
    box.getBoundingClientRect = () => r;
    box.querySelector("img")!.getBoundingClientRect = () => r;
  });
  const tools = boxes[1].querySelector<HTMLElement>(".ween-tools")!;
  Object.defineProperty(tools, "offsetHeight", { value: 27 });
  Object.defineProperty(tools, "offsetWidth", { value: 300 });
  return boxes;
};
const side = (box: HTMLElement) => ["ween-below", "ween-inside"].find((c) => box.classList.contains(c)) ?? "above";

test("when the bar would cover another image both above and below, it sits inside the top of its own image", async () => {
  const [first, middle] = stacked(100);
  middle.dispatchEvent(new Event("pointerenter"));
  expect(side(middle)).toBe("ween-inside");
  const { doc } = await previewShell();
  expect(doc).toContain(".ween-inside .ween-tools{bottom:auto;top:0;");

  // With the first image moved out of the way, above is free again.
  first.querySelector("img")!.getBoundingClientRect = () => rect(320, 100, 140, 160);
  middle.dispatchEvent(new Event("pointerenter"));
  expect(side(middle)).toBe("above");
});

test("with no room above and an image below, the bar sits inside the top of its own image", () => {
  // The middle image starts 10 px down the frame, so a 27 px bar does not fit above it; below covers the third image.
  const [, middle] = stacked(-165);
  middle.dispatchEvent(new Event("focusin"));
  expect(side(middle)).toBe("ween-inside");
});

test("the tap that shows the tools bar presses none of its buttons; a later tap on a button does", () => {
  // The middle of three stacked images: its bar sits inside the top of the image, under the finger that taps it.
  const [, middle] = stacked(100);
  const img = middle.querySelector("img")!;
  img.setPointerCapture = () => {};
  const earlier = middle.querySelector<HTMLButtonElement>('[data-control="earlier"]')!;
  const posted = vi.spyOn(parent, "postMessage").mockImplementation(() => {});
  // A tap: the press lands on the image (the hidden bar takes no pointer), then the browser sends its click to
  // whatever is under the finger by then, the bar that the press just showed.
  const tap = (pressed: Element, clicked: Element) => {
    pressed.dispatchEvent(new MouseEvent("pointerenter"));
    pressed.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true, button: 0 }));
    pressed.dispatchEvent(new MouseEvent("pointerup", { bubbles: true, button: 0 }));
    clicked.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 }));
  };
  try {
    tap(img, earlier);
    expect(side(middle)).toBe("ween-inside");
    expect(posted).not.toHaveBeenCalled();
    tap(earlier, earlier);
    expect(posted.mock.calls.map(([m]) => m)).toEqual([{ id: "m1", move_to: 0, control: "earlier", token, seq: 1 }]);
    // Enter or Space on a focused button: a click with no press, which acts.
    posted.mockClear();
    earlier.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0 }));
    expect(posted).toHaveBeenCalledTimes(1);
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
