// @vitest-environment jsdom
import { expect, test } from "vitest";
import type { FrameRender } from "./previewFrame";
import { previewShell } from "./postPreview";

test("the image tools sit outside the image box and move no layout; with no room above they go below", async () => {
  const token = "t";
  // Start the controller the way the frame does: an opaque origin and a start data block, then the module loads.
  document.body.innerHTML = `<script type="application/json" id="ween-frame-start">${JSON.stringify({ token, origin: location.origin })}</script><main><article></article></main>`;
  Object.defineProperty(window, "origin", { value: "null", configurable: true });
  await import("./previewFrame");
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
