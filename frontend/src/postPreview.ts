// The admin post preview document: a page that may only show the server's rendered html. It is shown only as the
// srcDoc of <iframe sandbox="allow-scripts"> (no allow-same-origin): an opaque origin, so nothing in the html can
// reach the admin document, its cookies or its API. The meta CSP is enforced: the one script that may run is the
// frame controller (previewFrame.ts), loaded by a script element carrying this frame's random nonce, and the modules
// it imports. Authored scripts and event handlers in the post have no nonce, so they never run. Only this site's
// styles, fonts and images load.

import type { FrameImage, FrameStart } from "./previewFrame";

const escapeAttr = (s: string) => s.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
const random = () => [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");

// The controls the frame controller adds around each managed image (previewFrame.ts). The tools bar is as wide as
// its image (its buttons wrap), at least as wide as its widest button. It sits just above the image box, below it
// (.ween-below) or inside its top (.ween-inside); a bar wider than its image hangs past the image's left edge with
// .ween-end, else past its right edge. Where each of these would cover another image, .ween-fit keeps it inside its
// own image box: as wide and at most as tall as the image, scrolling what does not fit. place() in previewFrame.ts
// picks these classes. Out of the flow, it moves no layout. It fades in, and its buttons take only presses that begin
// once it is fully shown, so the second tap of a double tap does not press the bar the first tap showed. Box and bar
// make one rectangle, so every straight pointer path from the image to a button keeps the box's :hover. One bar
// shows: the hovered image's, else the focused one's (a tap focuses the image). Its solid background keeps the text
// it may sit over from showing between the buttons. The box keeps the baseline alignment of an inline
// img (an inline-block whose only child is a block sits on its bottom edge), so rows line up as on the published page;
// in a captioned figure the published img is a block, so there the box is top-aligned and leaves no descender gap.
const CONTROLLER_CSS = `
.ween-image{position:relative;display:inline-block;max-width:100%;touch-action:none;border-radius:6px}
figure>.ween-image{vertical-align:top}
.ween-image img{display:block;cursor:grab;margin:0}
.ween-image.ween-dragging img{cursor:grabbing;opacity:.6}
.ween-image:focus-visible{outline:2px solid var(--accent,Highlight);outline-offset:2px}
.ween-tools{position:absolute;left:0;right:0;bottom:100%;z-index:2;display:flex;flex-wrap:wrap;gap:4px;min-width:min-content;padding:4px;border-radius:4px;background:var(--bg,Canvas);opacity:0;pointer-events:none}
.ween-below .ween-tools{bottom:auto;top:100%}
.ween-inside .ween-tools{bottom:auto;top:0}
.ween-end .ween-tools{left:auto}
.ween-fit .ween-tools{box-sizing:border-box;min-width:0;max-height:100%;overflow:auto}
.ween-image:hover .ween-tools,.ween-image:focus-within .ween-tools{opacity:1;pointer-events:auto;transition:opacity 0.35s linear}
article:has(.ween-image:hover) .ween-image:not(:hover) .ween-tools{opacity:0;pointer-events:none;transition:none}
.ween-tools button{font:12px/1.4 -apple-system,BlinkMacSystemFont,sans-serif;white-space:nowrap;padding:2px 8px;border-radius:4px;border:1px solid color-mix(in srgb,CanvasText 25%,transparent);background:Canvas;color:CanvasText;cursor:pointer}
.ween-tools button:disabled{opacity:.45;cursor:default}
.ween-handle{position:absolute;right:-7px;bottom:-7px;width:14px;height:14px;border-radius:4px;background:var(--accent,Highlight);border:2px solid Canvas;cursor:nwse-resize;touch-action:none}
.ween-handle:focus-visible{outline:2px solid CanvasText;outline-offset:1px}
.ween-drop{position:absolute;height:3px;border-radius:2px;background:var(--accent,Highlight);pointer-events:none}`;

export type Preview = { html: string; blocks: number; images: FrameImage[] };

// The preview frame's document, made once per editor: WebKit drops the page's undo history (the markdown textarea's
// too) whenever a frame navigates, so the frame loads once and every rendering then reaches it by postMessage
// (previewFrame.ts). token: the channel's secret, which every message in either direction must carry.
export async function previewShell(): Promise<{ doc: string; token: string }> {
  const token = random();
  const nonce = random();
  const origin = location.origin;
  const [{ frameUrl }, { default: katexCss }] = await Promise.all([import("./previewFrame"), import("katex/dist/katex.min.css?url")]);
  const styles = [...document.querySelectorAll<HTMLLinkElement>('link[rel="stylesheet"]')].map((l) => l.href);
  styles.push(new URL(katexCss, origin).href);
  // JSON in a script: < escaped, so no text in it can close the script element.
  const data = (v: unknown) => JSON.stringify(v).replace(/</g, "\\u003c");
  const start: FrameStart = { token, origin };
  const csp = `default-src 'none'; script-src 'nonce-${nonce}' 'strict-dynamic'; img-src ${origin} data: blob:; style-src ${origin} 'unsafe-inline'; font-src ${origin} data:; base-uri ${origin}; form-action 'none'`;
  // target=_blank without allow-popups: a link click does nothing, so the preview never navigates away.
  const doc = `<!doctype html><html lang="en"><head><meta http-equiv="Content-Security-Policy" content="${csp}"><meta charset="utf-8"><meta property="csp-nonce" nonce="${nonce}"><meta name="color-scheme" content="light dark"><base href="${origin}/" target="_blank">${styles.map((h) => `<link rel="stylesheet" href="${escapeAttr(h)}">`).join("")}<style>main{padding:1.25rem}${CONTROLLER_CSS}</style><script type="application/json" id="ween-frame-start">${data(start)}</script><script type="module" nonce="${nonce}" src="${escapeAttr(frameUrl)}"></script></head><body><main><article></article></main></body></html>`;
  return { doc, token };
}

// The server's rendering as the frame draws it: math drawn here, in an inert parsed document (no script runs and
// nothing loads in it), as on the public page. local: data: URLs of images pasted since the last save, by media id.
export async function previewHtml(p: Preview, local: ReadonlyMap<string, string>) {
  let html = p.html;
  if (html.includes('class="math')) {
    const { default: katex } = await import("katex");
    const doc = new DOMParser().parseFromString(html, "text/html");
    doc.querySelectorAll(".math").forEach((el) => {
      el.innerHTML = katex.renderToString(el.textContent ?? "", { displayMode: el.classList.contains("block"), throwOnError: false });
    });
    html = doc.body.innerHTML;
  }
  // Every pasted image in the post, managed or not: a repeated image is not in p.images.
  const pasted = Object.fromEntries([...local].filter(([id]) => html.includes(`/media/${id}/`)));
  return { html, blocks: p.blocks, images: p.images, local: pasted };
}
