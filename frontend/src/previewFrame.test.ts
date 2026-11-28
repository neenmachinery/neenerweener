// @vitest-environment jsdom
import { expect, test } from "vitest";
import { frame, type FrameRender } from "./previewFrame";
import { previewShell } from "./postPreview";

test("the image tools sit in the flow above the image, not over it", async () => {
  document.body.innerHTML = "<main><article></article></main>";
  const token = "t";
  frame.start({ token, origin: location.origin });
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
  const box = document.querySelector(".ween-image")!;
  expect([...box.children].map((el) => el.className || el.tagName)).toEqual(["ween-tools", "IMG", "ween-handle"]);

  const { doc } = await previewShell();
  const rule = /\.ween-tools\{[^}]*\}/.exec(doc)![0];
  expect(rule).not.toContain("position:absolute");
});
