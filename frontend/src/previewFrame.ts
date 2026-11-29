// The one script of the admin post preview. It runs only inside the sandboxed preview frame (opaque origin, see
// postPreview.ts), the frame's one nonce script; nothing else there may run. The frame loads once per
// editor; each rendering then arrives by postMessage and replaces the article. It draws mermaid diagrams and gives
// each managed web-post image move and resize controls. It never edits the post itself: it tells the parent "move
// image X before block N" or "make image X N px wide"; the server rewrites only that image's source.
// The parent imports this module only for its URL; importing it there does nothing.

export type FrameImage = { id: string; block: number; standalone: boolean; width: number | null };
export type FrameStart = {
  token: string; // this frame's channel: each side drops a message without it
  origin: string; // the admin page's: the only window this frame takes renderings from and sends edits to
};
// parent -> frame: one rendering. seq numbers it; an edit names the rendering it was made on.
export type FrameRender = {
  token: string;
  seq: number;
  html: string;
  blocks: number;
  images: FrameImage[];
  // Images pasted since the last save, as data: URLs: /media serves an image only once a saved post uses it.
  local: Record<string, string>;
  focus: { id: string; control: Control } | null; // the control to focus again after the edit that made this rendering
};
export type Control = "earlier" | "later" | "smaller" | "larger" | "width";
// frame -> parent: ready (send me the rendering), or one edit.
export type FrameEdit = { token: string; seq: number; id: string; move_to?: number; width?: number; control: Control | null };
export type FrameReady = { token: string; ready: true };

const LABELS: [Control, string][] = [
  ["earlier", "move earlier"],
  ["later", "move later"],
  ["smaller", "smaller"],
  ["larger", "larger"],
];
const MIN_WIDTH = 16;

let channel: FrameStart;
// Escape cancels whatever drag or resize is running; a new rendering cancels it too.
let cancel: (() => void) | null = null;
// The last press; a tools button takes a pointer click only if its press began on that button.
let pressed: PointerEvent | null = null;
// A touch press this soon after its bar showed is the second tap of a double tap on the image, not a choice.
const REVEAL_MS = 350;

function start(s: FrameStart) {
  channel = s;
  addEventListener("pointerdown", (e) => (pressed = e), true);
  addEventListener("keydown", (e) => {
    if (e.key === "Escape" && cancel) {
      e.preventDefault();
      cancel();
    }
  });
  // A link in the preview never navigates: the frame would lose its controller (and WebKit the page's undo history).
  addEventListener("click", (e) => e.target instanceof Element && e.target.closest("a[href]") && e.preventDefault());
  addEventListener("message", (e: MessageEvent) => {
    const m = e.data as Partial<FrameRender> | null;
    if (e.source !== parent || e.origin !== s.origin || typeof m !== "object" || m === null || m.token !== s.token) return;
    draw(m as FrameRender);
  });
  parent.postMessage({ token: s.token, ready: true } satisfies FrameReady, s.origin);
}

function draw(s: FrameRender) {
  cancel?.();
  const article = document.querySelector("article")!;
  // Parsed inert first, then put in: a <meta http-equiv> in the post would act on insertion (a refresh navigates
  // the frame and drops WebKit's undo history again).
  const parsed = document.createElement("template");
  parsed.innerHTML = s.html;
  parsed.content.querySelectorAll("meta[http-equiv]").forEach((m) => m.remove());
  // Pasted images get their data: URL while still inert: once in the document, WebKit would fetch the /media URL,
  // which 404s until a saved post uses the image.
  const managed = new Map<string, HTMLImageElement>();
  for (const meta of s.images) {
    const img = [...parsed.content.querySelectorAll("img")].find((i) => i.getAttribute("src") === `/media/${meta.id}/lg.webp`);
    if (!img) continue;
    if (s.local[meta.id]) img.src = s.local[meta.id];
    managed.set(meta.id, img);
  }
  article.replaceChildren(parsed.content);

  const diagrams = document.querySelectorAll<HTMLElement>("pre.mermaid");
  if (diagrams.length) {
    // The same mermaid set-up as the post page (App.tsx).
    import("mermaid").then(({ default: mermaid }) => {
      mermaid.initialize({
        startOnLoad: false,
        theme: matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "neutral",
        fontFamily: "-apple-system, BlinkMacSystemFont, sans-serif",
      });
      mermaid.run({ nodes: diagrams });
    });
  }
  const post = (edit: Omit<FrameEdit, "token" | "seq">) => parent.postMessage({ ...edit, token: channel.token, seq: s.seq } satisfies FrameEdit, channel.origin);

  // Where an image can land: before each top-level block, marked by the server with <!--ween-block:N-->.
  const markers: { block: number; y: () => number }[] = [];
  const walker = document.createTreeWalker(article, NodeFilter.SHOW_COMMENT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const found = /^ween-block:(\d+)$/.exec(node.nodeValue ?? "");
    if (found) markers.push({ block: Number(found[1]), y: edgeOf(node) });
  }

  for (const meta of s.images) {
    const img = managed.get(meta.id);
    if (!img) continue;
    // Each move lands just before block `earlier` or `later`; for an image alone in its block, landing next to
    // itself is no move.
    const earlier = meta.standalone ? meta.block - 1 : meta.block;
    const later = meta.standalone ? meta.block + 2 : meta.block + 1;
    const canLand = (block: number) => block >= 0 && block <= s.blocks && !(meta.standalone && (block === meta.block || block === meta.block + 1));

    const box = document.createElement("span");
    box.className = "ween-image";
    box.tabIndex = 0;
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", img.alt || "image");
    img.replaceWith(box);
    box.append(img);
    img.draggable = false;

    const widest = () => Math.max(MIN_WIDTH, Math.min(img.naturalWidth || Infinity, article.clientWidth));
    const shown = () => img.clientWidth; // the CSS width, without the border
    const step = () => Math.max(1, Math.round(widest() / 10));
    // A size step waits for the image: until it loads there is no width to start from.
    const loaded = (then: () => void) => (img.complete && img.naturalWidth ? then() : img.addEventListener("load", then, { once: true }));
    // `from` is the width before the change; a drag passes its start width, as shown() already follows the pointer.
    const resize = (width: number, control: Control, from = meta.width ?? shown()) => {
      const next = Math.round(Math.min(widest(), Math.max(MIN_WIDTH, width)));
      if (next !== from) post({ id: meta.id, width: next, control });
    };

    const tools = document.createElement("span");
    tools.className = "ween-tools";
    for (const [control, label] of LABELS) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = label;
      button.dataset.control = control;
      button.disabled = (control === "earlier" && !canLand(earlier)) || (control === "later" && !canLand(later));
      button.addEventListener("click", (e) => {
        // On a touch screen the tap that shows the bar gets its click on the bar it just drew (inside the image,
        // under the finger), so a pointer click whose press began elsewhere is not this button's; nor is a touch
        // press that came right after the bar showed (a double tap). Keys: detail 0.
        const target = pressed?.target;
        const chosen = target instanceof Node && button.contains(target) && (pressed!.pointerType !== "touch" || pressed!.timeStamp - shownAt >= REVEAL_MS);
        if (e.detail && !chosen) return;
        if (control === "earlier" || control === "later") post({ id: meta.id, move_to: control === "earlier" ? earlier : later, control });
        else loaded(() => resize(shown() + (control === "larger" ? step() : -step()), control));
      });
      tools.append(button);
    }

    const handle = document.createElement("span");
    handle.className = "ween-handle";
    handle.tabIndex = 0;
    handle.dataset.control = "width";
    handle.setAttribute("role", "slider");
    handle.setAttribute("aria-label", "width");
    const describe = () => {
      handle.setAttribute("aria-valuemin", String(MIN_WIDTH));
      handle.setAttribute("aria-valuemax", String(widest()));
      handle.setAttribute("aria-valuenow", String(shown()));
    };
    if (img.complete) describe();
    else img.addEventListener("load", describe, { once: true });
    handle.addEventListener("keydown", (e) => {
      const sign = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1 }[e.key];
      if (!sign) return;
      e.preventDefault();
      loaded(() => resize(shown() + sign * step(), "width"));
    });
    box.append(tools, handle);
    // The one owner of the tools bar's place: the only code that reads its geometry and sets its classes. Candidates:
    // above, below, inside the top of the image; a bar wider than its image (an image narrower than the widest
    // button) also tries the same three hung past the image's left edge (.ween-end). The first that stays in the frame
    // and covers no other image wins, else the least cover. That fails only for an image narrower than the widest
    // button boxed in by images (U1), or an image shorter than the bar with images just above and below it (U2).
    let shownAt = -Infinity; // when a pointer last showed this bar (entered the box while it held no focus)
    const place = (e?: Event) => {
      if (e?.type === "pointerenter" && !box.contains(document.activeElement)) shownAt = e.timeStamp;
      box.classList.remove("ween-end"); // measure the bar as it is at the start edge: as wide as the image
      const r = box.getBoundingClientRect();
      const [w, h] = [tools.offsetWidth, tools.offsetHeight];
      const others = [...article.querySelectorAll("img")].filter((other) => other !== img).map((other) => other.getBoundingClientRect());
      const overlap = (from: number, size: number, start: number, end: number) => Math.max(0, Math.min(from + size, end) - Math.max(from, start));
      const covered = (left: number, top: number) => others.reduce((area, o) => area + overlap(left, w, o.left, o.right) * overlap(top, h, o.top, o.bottom), 0);
      const fits = (left: number, side: string | null) =>
        left >= 0 && left + w <= document.documentElement.clientWidth && (side !== null || r.top + scrollY >= h) && (side !== "ween-inside" || h <= r.height);
      const sides: [string | null, number][] = [
        [null, r.top - h],
        ["ween-below", r.bottom],
        ["ween-inside", r.top],
      ];
      const edges: [boolean, number][] = w > Math.round(r.width) /* offsetWidth is rounded */ ? [[false, r.left], [true, r.right - w]] : [[false, r.left]];
      const candidates = edges.flatMap(([end, left]) => sides.map(([side, top]) => ({ end, side, area: fits(left, side) ? covered(left, top) : Infinity })));
      const best = candidates.find((c) => c.area === 0) ?? candidates.reduce((least, c) => (c.area < least.area ? c : least));
      box.classList.toggle("ween-below", best.side === "ween-below");
      box.classList.toggle("ween-inside", best.side === "ween-inside");
      box.classList.toggle("ween-end", best.end);
    };
    box.addEventListener("pointerenter", place);
    box.addEventListener("focusin", place);
    // Placed once it has a size too: a hidden bar still widens the frame's scroll area (a sideways pan) if it hangs past the frame.
    loaded(() => place());

    // Resize: the corner handle follows the pointer; one width is sent on release.
    handle.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      handle.focus({ preventScroll: true }); // keys (Escape) now reach this frame
      handle.setPointerCapture(e.pointerId);
      const [x, from] = [e.clientX, shown()];
      let width = from;
      const move = (m: PointerEvent) => {
        width = Math.min(widest(), Math.max(MIN_WIDTH, from + m.clientX - x));
        img.style.width = `${width}px`;
      };
      const end = (commit: boolean) => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
        handle.removeEventListener("pointercancel", lost);
        cancel = null;
        if (commit && Math.round(width) !== from) resize(width, "width", from);
        else img.style.width = "";
      };
      const up = () => end(true);
      const lost = () => end(false);
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up);
      handle.addEventListener("pointercancel", lost);
      cancel = lost;
    });

    // Move: drag the image; a line shows the nearest place it can land, and releasing there moves it.
    img.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      box.focus({ preventScroll: true }); // keys (Escape) now reach this frame
      img.setPointerCapture(e.pointerId);
      const [x, y] = [e.clientX, e.clientY];
      let target: number | null = null;
      let line: HTMLElement | null = null;
      const move = (m: PointerEvent) => {
        if (!line && Math.hypot(m.clientX - x, m.clientY - y) < 4) return;
        // Near the frame's top or bottom edge the preview scrolls, so the image can go anywhere in a long post.
        if (m.clientY < 40) scrollBy(0, -24);
        else if (m.clientY > innerHeight - 40) scrollBy(0, 24);
        if (!line) {
          line = document.body.appendChild(document.createElement("div"));
          line.className = "ween-drop";
          box.classList.add("ween-dragging");
        }
        const places = markers.filter((p) => canLand(p.block)).map((p) => ({ block: p.block, y: p.y() }));
        const near = places.reduce<(typeof places)[number] | null>((best, p) => (!best || Math.abs(p.y - m.clientY) < Math.abs(best.y - m.clientY) ? p : best), null);
        target = near?.block ?? null;
        line.hidden = !near;
        if (near) {
          const r = article.getBoundingClientRect();
          Object.assign(line.style, { top: `${near.y + scrollY - 1}px`, left: `${r.left + scrollX}px`, width: `${r.width}px` });
        }
      };
      const end = (commit: boolean) => {
        img.removeEventListener("pointermove", move);
        img.removeEventListener("pointerup", up);
        img.removeEventListener("pointercancel", lost);
        cancel = null;
        line?.remove();
        box.classList.remove("ween-dragging");
        if (commit && target !== null) post({ id: meta.id, move_to: target, control: null });
      };
      const up = () => end(true);
      const lost = () => end(false);
      img.addEventListener("pointermove", move);
      img.addEventListener("pointerup", up);
      img.addEventListener("pointercancel", lost);
      cancel = lost;
    });

    if (s.focus?.id === meta.id) {
      const again = s.focus.control === "width" ? handle : tools.querySelector<HTMLButtonElement>(`[data-control="${s.focus.control}"]`);
      (again && !(again as HTMLButtonElement).disabled ? again : box).focus();
    }
  }
}

// The page y of the gap a block marker stands for: the top of the next element, or the bottom of the one before.
function edgeOf(marker: Node): () => number {
  let next = marker.nextSibling;
  while (next && !(next instanceof Element)) next = next.nextSibling;
  let before = marker.previousSibling;
  while (before && !(before instanceof Element)) before = before.previousSibling;
  return () => {
    if (next) return next.getBoundingClientRect().top - Math.min(8, parseFloat(getComputedStyle(next).marginTop) / 2);
    if (before) return before.getBoundingClientRect().bottom + Math.min(8, parseFloat(getComputedStyle(before).marginBottom) / 2);
    return marker.parentElement?.getBoundingClientRect().top ?? 0;
  };
}

// The shell loads this module as the frame's one nonce script (an external 'self' script, so the site policy
// that the srcdoc frame inherits allows it too), with its start data in a JSON block. Only the opaque-origin frame
// starts: in the admin page, which imports this module for its URL, nothing runs.
const startData = self.origin === "null" ? document.getElementById("ween-frame-start") : null;
if (startData) start(JSON.parse(startData.textContent!) as FrameStart);
export const frameUrl = import.meta.url;
