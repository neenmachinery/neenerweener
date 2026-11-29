// @vitest-environment jsdom
import { expect, test } from "vitest";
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
