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
