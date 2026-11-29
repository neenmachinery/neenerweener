// @vitest-environment jsdom
import { expect, test } from "vitest";
import { previewShell } from "./postPreview";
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
// at 1440 and 390 px): jsdom has no layout, so this checks the rules that make it so.
test("the preview frame lays out the post as the published page does", async () => {
  const fs = "node:fs";
  const css: string = (await import(/* @vite-ignore */ fs)).readFileSync("src/index.css", "utf8");
  const { doc } = await previewShell();
  // An image sits on the text baseline, as an inline img does on the published page; not top-aligned in its line.
  expect(/\.ween-image\{[^}]*\}/.exec(doc)![0]).not.toContain("vertical-align");
  // The frame is at least as wide as the published main (its max-width, or the window), and the frame's main keeps
  // the published side padding, so the article inside has the published column width.
  const main = /\nmain \{([^}]*)\}/.exec(css)![1];
  const maxWidth = /max-width: (\d+)rem/.exec(main)![1];
  const side = /padding: \S+ (\S+) /.exec(main)![1];
  expect(/\n\.post-preview \{[^}]*\}/.exec(css)![0]).toMatch(new RegExp(`width: calc\\(min\\(${Number(maxWidth) + 1}rem, 100vw\\) \\+ 2px\\)`));
  expect(doc).toContain(`main{padding:${side}}`);
});
