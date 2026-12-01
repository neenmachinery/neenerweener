// @vitest-environment jsdom
// The React half of the route table: given the server's preload for each URL, the page renders what the server
// decided, with no route list of its own. backend/test_routes.py runs the same rows against the server.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, test, vi } from "vitest";
import cases from "./route_cases.json";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

type Row = { path: string; page?: object; data?: object; fetched?: Record<string, unknown>; h1?: string[]; markup?: string };

let root: Root | undefined;

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.resetModules();
  vi.useRealTimers();
});

async function render(path: string, preload: object, fetched: Record<string, unknown> = {}, title = "server title") {
  const fetch = vi.fn((url: string) =>
    Promise.resolve({ ok: true, status: 200, headers: new Headers(), json: () => Promise.resolve(fetched[url]) }),
  );
  vi.stubGlobal("fetch", fetch);
  history.replaceState(null, "", path);
  // Escaped like the server's preload, so data holding "</script>" stays inside the script.
  const json = JSON.stringify(preload).replace(/</g, "\\u003c");
  document.body.innerHTML = `<script id="preload" type="application/json">${json}</script><div id="root"></div>`;
  document.title = title;
  await import("./Admin"); // the lazy chunk, loaded up front so the admin page renders within the wait
  const { default: App } = await import("./App");
  await act(async () => {
    root = createRoot(document.getElementById("root")!);
    root.render(<App />);
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  return fetch;
}

const pages = (cases.rows as Row[]).filter((row) => row.page);

test.each(pages.map((row) => [row.path, row] as const))("%s renders the server's page", async (_, row) => {
  const fetch = await render(row.path, { page: row.page, ...row.data }, row.fetched);
  const headings = [...document.querySelectorAll('h1, [role="heading"][aria-level="1"]')];
  expect(headings.map((h) => h.textContent?.trim())).toEqual(row.h1);
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(Object.keys(row.fetched ?? {}));
  if (row.markup) expect(document.getElementById("root")!.innerHTML).toBe(row.markup);
});

test.each(pages.map((row) => [row.path, row] as const))("%s has one footer rss link", async (_, row) => {
  await render(row.path, { page: row.page, ...row.data }, row.fetched);
  expect(document.querySelectorAll("footer")).toHaveLength(1);
  // The site links are a navigation landmark, so screen readers can list and jump to them.
  const footer = document.querySelector('main > footer > nav[aria-label="site"]')!;
  expect(footer.parentElement!.children).toHaveLength(1);
  expect(footer.querySelectorAll('a[href="/feed.xml"]')).toHaveLength(1);
  expect(footer.querySelector('a[href="/canvas"], a[href="/forum"]')).toBeNull();
  expect(footer.querySelector('a[href="/feed.xml"]')!.outerHTML).toBe('<a href="/feed.xml">rss</a>');
  const current = [...footer.querySelectorAll('a[aria-current="page"]')].map((a) => a.getAttribute("href"));
  expect(current).toEqual(({ "/": ["/"], "/timeline": ["/timeline"] } as Record<string, string[]>)[row.path] ?? []);
});

test("rendering a code page keeps the server document title", async () => {
  await render("/code/demo/hello.py", { page: { kind: "code", project: "demo", path: "hello.py" } }, { "/api/code/demo": { name: "demo", files: ["hello.py"], readme_html: null }, "/api/code/demo/file/hello.py": { path: "hello.py", html: "<span>print(1)</span>" } }, "hello.py · demo");
  expect(document.title).toBe("hello.py · demo");
});

test("a post title links nowhere; the back arrow sits beside it", async () => {
  await render("/posts/hello", { page: { kind: "post", slug: "hello" }, "/api/posts/hello": { slug: "hello", title: "hello", excerpt: null, tags: [], draft: false, html: "<p>body</p>" } });
  expect(document.querySelector("h1 a")).toBeNull();
  expect(document.querySelector('a[aria-label="back"]')).not.toBeNull();
});

test("a project README's h1 is demoted below the page h1", async () => {
  await render("/code/demo", { page: { kind: "code", project: "demo" } }, { "/api/code/demo": { name: "demo", files: ["hello.py"], readme_html: '<h2 class="readme-h1">demo</h2>' } });
  expect(document.querySelectorAll("h1")).toHaveLength(1);
  expect(document.querySelector(".readme-body h1")).toBeNull();
});

test("the admin page shows its login form", async () => {
  await render("/admin", { page: { kind: "admin" } }, { "/api/admin/session": { authenticated: false } });
  expect(document.querySelector('input[type="password"]')).not.toBeNull();
});

test("a page kind this bundle does not know shows not found", async () => {
  await render("/new", { page: { kind: "from-a-newer-server" } });
  expect([...document.querySelectorAll("h1")].map((h) => h.textContent)).toEqual(["not found"]);
});

test.each([
  ["post", "/posts/hello", { page: { kind: "post", slug: "hello" }, "/api/posts/hello": { slug: "hello", title: "hello", excerpt: null, tags: [], draft: false, html: "<pre>x</pre>" } }, {}, "button.copy"],
  ["code file", "/code/demo/hello.py", { page: { kind: "code", project: "demo", path: "hello.py" } }, { "/api/code/demo": { name: "demo", files: ["hello.py"], readme_html: null }, "/api/code/demo/file/hello.py": { path: "hello.py", html: '<span class="line">x</span>\n' } }, ".box-head button"],
] as const)("leaving a %s page clears the copy button's reset timer", async (_, path, preload, fetched, selector) => {
  Object.defineProperty(navigator, "clipboard", { value: { writeText: () => Promise.resolve() }, configurable: true });
  await render(path, preload, fetched);
  const set = vi.spyOn(window, "setTimeout");
  const clear = vi.spyOn(window, "clearTimeout");
  try {
    await act(async () => (document.querySelector(selector) as HTMLButtonElement).click());
    const timer = set.mock.results.find((r, i) => set.mock.calls[i][1] === 1500)?.value;
    expect(timer).toBeDefined();
    act(() => root?.unmount());
    root = undefined;
    expect(clear.mock.calls.map(([id]) => id)).toContain(timer);
  } finally {
    set.mockRestore();
    clear.mockRestore();
  }
});

// Annotated post markup as backend/annotations.py renders it: a sidenote inside the .ann span, a narrow <details> note.
const annotated = {
  page: { kind: "post", slug: "hello" },
  "/api/posts/hello": {
    slug: "hello", title: "hello", excerpt: null, tags: [], draft: false,
    html:
      '<p><span class="ann" id="ann-3"><mark>x</mark><sup class="ann-ref-wide"><a href="#note-3-narrow">3</a></sup>' +
      '<span class="sidenote" id="note-3" role="note"><span class="sidenote-text">n</span></span></span></p>' +
      '<details class="ann-note" id="note-3-narrow"><summary>note 3</summary><p>n</p></details>',
  },
};

// createRoot replaced the server nodes the browser matched to the fragment, so without PostPage redoing it there is
// no .target and the <details> stays closed. It must not scroll: the reader may have scrolled away from the fragment
// before the deferred script mounted. jsdom has no scrollIntoView, so it is stubbed.
test.each([
  ["#note-3", "#note-3"],
  ["#ann-3", "#ann-3"],
  ["#note-3-narrow", "#note-3-narrow"],
])("loading a post at %s marks that element as the target without scrolling", async (hash, selector) => {
  const scroll = vi.fn();
  Element.prototype.scrollIntoView = scroll;
  try {
    await render(`/posts/hello${hash}`, annotated);
    expect([...document.querySelectorAll(".target")].map((el) => "#" + el.id)).toEqual([selector]);
    expect(scroll).not.toHaveBeenCalled();
  } finally {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  }
});

test("loading a post at a narrow note's fragment opens its details", async () => {
  Element.prototype.scrollIntoView = vi.fn();
  try {
    await render("/posts/hello#note-3-narrow", annotated);
    expect(document.querySelector<HTMLDetailsElement>("#note-3-narrow")!.open).toBe(true);
  } finally {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  }
});

test("a post fragment that names nothing in the post marks nothing", async () => {
  Element.prototype.scrollIntoView = vi.fn();
  try {
    await render("/posts/hello#nowhere", annotated);
    expect(document.querySelector(".target")).toBeNull();
    expect(document.querySelector<HTMLDetailsElement>("#note-3-narrow")!.open).toBe(false);
  } finally {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  }
});

test("a hash change moves the target mark off the loaded fragment without scrolling", async () => {
  const scroll = vi.fn();
  Element.prototype.scrollIntoView = scroll;
  try {
    await render("/posts/hello#note-3", annotated);
    history.replaceState(null, "", "/posts/hello#note-3-narrow");
    act(() => {
      dispatchEvent(new HashChangeEvent("hashchange"));
    });
    expect([...document.querySelectorAll(".target")].map((el) => el.id)).toEqual(["note-3-narrow"]);
    // The browser scrolls to a new fragment itself.
    expect(scroll).not.toHaveBeenCalled();
  } finally {
    delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
  }
});

test("the annotation highlight treats .target as :target", async () => {
  const fs = "node:fs";
  const css: string = (await import(/* @vite-ignore */ fs)).readFileSync("src/index.css", "utf8");
  const rules = css.split("\n").filter((line) => line.startsWith(".ann:is("));
  expect(rules.length).toBeGreaterThan(0);
  for (const rule of rules) expect(rule).toContain(":has(:is(:target, .target))");
});

// The two copy buttons: the page, its preload and fetches, the button, and its screen reader status.
const copyPages = [
  ["post", "/posts/hello", { page: { kind: "post", slug: "hello" }, "/api/posts/hello": { slug: "hello", title: "hello", excerpt: null, tags: [], draft: false, html: "<pre>x</pre>" } }, {}, "button.copy", ".pre-wrap [role=status]"],
  ["code file", "/code/demo/hello.py", { page: { kind: "code", project: "demo", path: "hello.py" } }, { "/api/code/demo": { name: "demo", files: ["hello.py"], readme_html: null }, "/api/code/demo/file/hello.py": { path: "hello.py", html: '<span class="line">x</span>\n' } }, ".box-head button", ".box-head [role=status]"],
] as const;

const setClipboard = (clipboard: unknown) => Object.defineProperty(navigator, "clipboard", { value: clipboard, configurable: true });

// Clicks the button and lets the clipboard promise settle; returns the button's label and the announced status.
async function clickCopy(button: string, status: string) {
  await act(async () => (document.querySelector(button) as HTMLButtonElement).click());
  return [document.querySelector(button)!.textContent, document.querySelector(status)?.textContent];
}

test.each(copyPages)("a %s copy button without a clipboard (http origin) neither throws nor claims a copy", async (_, path, preload, fetched, button, status) => {
  setClipboard(undefined);
  await render(path, preload, fetched);
  const errors: unknown[] = [];
  const onError = (e: ErrorEvent) => errors.push(e.error);
  addEventListener("error", onError);
  try {
    // Before the fix the click threw a TypeError reading writeText of undefined.
    expect(await clickCopy(button, status)).toEqual(["copy", ""]);
    expect(errors).toEqual([]);
  } finally {
    removeEventListener("error", onError);
  }
});

test.each(copyPages)("a %s copy button the browser refuses does not claim a copy", async (_, path, preload, fetched, button, status) => {
  const writeText = vi.fn((_text: string) => Promise.resolve());
  setClipboard({ writeText });
  await render(path, preload, fetched);
  expect(await clickCopy(button, status)).toEqual(["copied", "copied"]);
  // A refused copy while "copied" still shows puts "copy" back; before the fix the old "copied" stayed, and the
  // rejection went unhandled.
  writeText.mockImplementation(() => Promise.reject(new DOMException("denied", "NotAllowedError")));
  expect(await clickCopy(button, status)).toEqual(["copy", ""]);
  expect(writeText).toHaveBeenCalledTimes(2);
});

test.each(copyPages)("a %s copy button shows and announces copied once the clipboard takes the text", async (_, path, preload, fetched, button, status) => {
  const writeText = vi.fn((_text: string) => Promise.resolve());
  setClipboard({ writeText });
  await render(path, preload, fetched);
  // The status region is there, empty, before the click, so screen readers read the change.
  expect(document.querySelector(status)?.textContent).toBe("");
  expect(await clickCopy(button, status)).toEqual(["copied", "copied"]);
  expect(writeText).toHaveBeenCalledWith(path === "/posts/hello" ? "x" : "x\n");
});

test.each(copyPages)("a second %s copy click keeps copied for the full time after it", async (_, path, preload, fetched, button, status) => {
  setClipboard({ writeText: () => Promise.resolve() });
  await render(path, preload, fetched);
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  await clickCopy(button, status);
  act(() => vi.advanceTimersByTime(1000));
  expect(await clickCopy(button, status)).toEqual(["copied", "copied"]);
  // Before the fix the post button's first timer still fired 1.5 s after the first click.
  act(() => vi.advanceTimersByTime(1000));
  expect([document.querySelector(button)!.textContent, document.querySelector(status)?.textContent]).toEqual(["copied", "copied"]);
  act(() => vi.advanceTimersByTime(500));
  expect([document.querySelector(button)!.textContent, document.querySelector(status)?.textContent]).toEqual(["copy", ""]);
});
