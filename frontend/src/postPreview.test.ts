// @vitest-environment jsdom
import { expect, test } from "vitest";
import { previewHtml, previewShell } from "./postPreview";
import { frameUrl } from "./previewFrame";

// The srcdoc frame inherits the site's enforced policy (script-src 'self' plus one hash, no nonce), so an inline
// script there never runs, whatever nonce it carries: the shell may only load external scripts.
test("the preview shell starts its controller from an external nonce script, with its data in a JSON block", async () => {
  const { doc, token } = await previewShell();
  const parsed = new DOMParser().parseFromString(doc, "text/html");
  const nonce = parsed.querySelector('meta[property="csp-nonce"]')!.getAttribute("nonce");
  const scripts = [...parsed.querySelectorAll("script")];
  const code = scripts.filter((s) => s.type !== "application/json");
  expect(code.map((s) => [s.type, s.getAttribute("nonce") === nonce, s.textContent, s.getAttribute("src")])).toEqual([
    ["module", true, "", frameUrl],
  ]);
  expect(JSON.parse(parsed.getElementById("ween-frame-start")!.textContent!)).toEqual({ token, origin: location.origin });
});

// The preview shows images where and as wide as the published post does (/posts/<slug>, measured in Chromium and WebKit
// at 1440, 1053, 900 and 390 px): jsdom has no layout, so this checks the rules that make it so.
test("the preview frame lays out the post as the published page does", async () => {
  const fs = "node:fs";
  const css: string = (await import(/* @vite-ignore */ fs)).readFileSync("src/index.css", "utf8");
  const { doc } = await previewShell();
  // An image sits on the text baseline, as an inline img does on the published page; not top-aligned in its line.
  expect(/\.ween-image\{[^}]*\}/.exec(doc)![0]).not.toContain("vertical-align");
  // In a captioned figure the published img is a block, with no descender gap below it: the box is top-aligned there.
  expect(doc).toContain("figure>.ween-image{vertical-align:top}");
  // The frame is the published main's width plus 1rem (its max-width, or the window), and the frame's main keeps the
  // published side padding, so the article inside has the published column width.
  const main = /\nmain \{([^}]*)\}/.exec(css)![1];
  expect(main).toContain("max-width: var(--main-width);");
  expect(css).toContain("--post-frame: calc(min(var(--main-width) + 1rem, 100vw) + 2px);");
  expect(/\n\.post-preview \{[^}]*\}/.exec(css)![0]).toContain("width: var(--post-frame);");
  const side = /padding: \S+ (\S+) /.exec(main)![1];
  expect(doc).toContain(`main{padding:${side}}`);
  // The post editor takes the narrow layout exactly while its shell (side padding, rail, inset, frame) does not fit.
  const px = (name: string) => {
    const [, n, unit] = new RegExp(`--${name}: ([\\d.]+)(px|rem);`).exec(css)!;
    return Number(n) * (unit === "rem" ? 15 : 1);
  };
  expect(css).toContain("font: 15px/");
  expect(css).toContain("max-width: calc(2.5rem + var(--admin-rail) + var(--admin-inset) + var(--post-frame));");
  const shell = 2.5 * 15 + px("admin-rail") + px("admin-inset") + px("main-width") + 15 + 2;
  expect(css).toContain(`@media (max-width: ${shell}px) {\n  main.admin-shell:has(> .admin-content > .admin-page:not([hidden]) .post-editor) {\n    display: flex;\n    flex-direction: column;\n    align-items: stretch;`);
  // Its top bar spans the window, as under 760px (the wide shell's align-items: start would shrink it to its content).
  expect(css).toContain("main.admin-shell {\n    display: flex;\n    flex-direction: column;\n    align-items: stretch;");
});

// The server lists only images that appear once (the ones it can edit); a repeated pasted image still needs its
// data: URL, and an image pasted but no longer in the text is not sent.
test("the preview sends the data: url of every pasted image in the post, repeated ones too", async () => {
  const html = '<p><img src="/media/m1/lg.webp" alt=""></p><p><img src="/media/m2/lg.webp" alt=""> <img src="/media/m2/lg.webp" alt=""></p>';
  const images = [{ id: "m1", block: 0, standalone: true, width: null }];
  const local = new Map([
    ["m1", "data:image/png;base64,AA=="],
    ["m2", "data:image/png;base64,BB=="],
    ["m3", "data:image/png;base64,CC=="],
  ]);
  const shown = await previewHtml({ html, blocks: 2, images }, local);
  expect(shown.local).toEqual({ m1: "data:image/png;base64,AA==", m2: "data:image/png;base64,BB==" });
});
