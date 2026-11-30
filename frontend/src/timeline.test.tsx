// @vitest-environment jsdom
// Drives the real TimelinePage in jsdom: server preload in the page, fetch stubbed per older page.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import type { Profile, Timeline } from "./timelineTypes";

// Counts loads of the composer chunk; the real module still renders. doMock per test, after resetModules,
// so each test loads it afresh (a hoisted vi.mock factory runs once per file).
let composerLoads = 0;
let editorLoads = 0;
beforeEach(() => {
  composerLoads = 0;
  editorLoads = 0;
  vi.doMock("./TimelineComposer", async (importOriginal) => {
    composerLoads++;
    return importOriginal();
  });
  vi.doMock("./EntryEditor", async (importOriginal) => {
    editorLoads++;
    return importOriginal();
  });
});

type Page = Timeline;
// The server's preload always has the profile (its defaults when the store cannot read it).
const PROFILE: Profile = { display_name: "fixture name", handle: null, avatar_id: null, avatar_initial: "F" };
const NOW = "2026-01-03T00:00:00+00:00";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const page = (ids: number[], next_cursor: number | null): Page => ({
  entries: ids.map((id) => ({
    id,
    html: `<p>entry ${id}</p>`,
    created_at: "2026-01-02T03:04:05+00:00",
    created_zone: "EST",
    edited_at: null,
    edited_zone: null,
    media: [],
  })),
  next_cursor,
  now: NOW,
});
const preload = (first: Page) =>
  `<script id="preload" type="application/json">${JSON.stringify({ page: { kind: "timeline" }, "/api/timeline": first, "/api/profile": PROFILE })}</script><div id="root"></div>`;

let root: Root | undefined;

afterEach(() => {
  document.cookie = "admin_hint=; Max-Age=0; Path=/";
  act(() => root?.unmount());
  root = undefined;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.resetModules();
});

// Older pages answer in order; each answer waits until release() so a test can act while it is in flight.
async function open(first: Page, older: Page[], query = "") {
  const releases: (() => void)[] = [];
  const fetch = vi.fn(
    () =>
      new Promise((resolve) => {
        const next = older.shift();
        releases.push(() => resolve({ ok: true, json: () => Promise.resolve(next) }));
      }),
  );
  vi.stubGlobal("fetch", fetch);
  history.replaceState(null, "", `/timeline${query}`);
  document.body.innerHTML = preload(first);
  const { default: App } = await import("./App");
  act(() => {
    root = createRoot(document.getElementById("root")!);
    root.render(<App />);
  });
  const release = async () => {
    await act(async () => {
      releases.shift()?.();
      await new Promise((r) => setTimeout(r, 0));
    });
  };
  return { fetch, release };
}

const text = () => document.querySelector("main > article")?.textContent ?? "";
const status = () => document.querySelector('[role="status"]')?.textContent;
const button = () => document.querySelector<HTMLAnchorElement>(".load-more a");
const ids = () => [...document.querySelectorAll(".timeline-entry")].map((e) => e.id);
const click = () => {
  expect(button(), "load more button").not.toBeNull();
  act(() => button()!.click());
};

test("the client uses the canonical preload despite duplicate URL cursors", async () => {
  const { fetch } = await open(page([4], 11), [], "?before=22&before=11");
  expect(ids()).toEqual(["entry-4"]);
  expect(button()?.getAttribute("href")).toBe("/timeline?before=11");
  expect(fetch).not.toHaveBeenCalled();
});

test("an empty page with a cursor keeps load more and shows the older entries", async () => {
  const { fetch, release } = await open(page([], 11), [page([5], null)]);
  expect(text()).not.toContain("nothing here yet");
  expect(button()?.textContent ?? "").toContain("load more");
  expect(button()?.getAttribute("href")).toBe("/timeline?before=11");
  click();
  expect(status()).toBe("loading");
  await release();
  expect(fetch).toHaveBeenCalledWith("/api/timeline?before=11", { signal: expect.any(AbortSignal) });
  expect(ids()).toEqual(["entry-5"]);
  expect(status()).toBe("1 more loaded, end of timeline");
});

test("rapid duplicate activation fetches one page", async () => {
  const { fetch, release } = await open(page([9], 9), [page([8], 8), page([7], null)]);
  click();
  click();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(button()?.getAttribute("aria-busy")).toBe("true");
  await release();
  expect(ids()).toEqual(["entry-9", "entry-8"]);
  expect(status()).toBe("1 more loaded");
});

test("entries repeated across pages render once", async () => {
  const { release } = await open(page([9, 8], 8), [page([8, 7], null)]);
  click();
  await release();
  expect(ids()).toEqual(["entry-9", "entry-8", "entry-7"]);
  expect(status()).toBe("1 more loaded, end of timeline");
});

test("the last page moves focus from the removed button to the first new entry", async () => {
  const { release } = await open(page([9], 9), [page([8, 7], null)]);
  button()?.focus();
  click();
  await release();
  expect(button()).toBeNull();
  expect(document.activeElement?.closest(".timeline-entry")?.id).toBe("entry-8");
  expect(status()).toBe("2 more loaded, end of timeline");
});

test("an empty last page after an empty page ends on the empty state, with focus on it", async () => {
  const { release } = await open(page([], 11), [page([], null)]);
  button()?.focus();
  click();
  await release();
  expect(button()).toBeNull();
  expect(text()).toContain("nothing here yet");
  expect(document.activeElement?.textContent).toBe("nothing here yet");
  expect(status()).toBe("0 more loaded, end of timeline");
});

// The admin compose box: a hint cookie decides whether to check the session; the session decides the composer.
type Call = [string, RequestInit | undefined];
const reply = (status: number, body: unknown) => ({ ok: status < 300, status, headers: new Headers(), json: () => Promise.resolve(body) });
const photo = (n: number, alt: string) => ({ id: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`, width: 2048, height: 1536, alt });
// The create API returns the entry with its images, as /api/timeline does.
const created = {
  id: 10,
  html: "<p>new</p>",
  created_at: "2026-01-03T00:00:00+00:00",
  created_zone: "EST",
  edited_at: null,
  edited_zone: null,
  media: [photo(1, '<script>alert("x")</script>'), photo(2, ""), photo(3, "c")],
  body_markdown: "new",
};

async function openAdmin(hint: boolean, handle: (url: string, init?: RequestInit) => unknown, first = page([4], null)) {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push([url, init]);
      return handle(url, init);
    }),
  );
  if (hint) document.cookie = "admin_hint=1; Path=/";
  history.replaceState(null, "", "/timeline");
  document.body.innerHTML = preload(first);
  const { default: App } = await import("./App");
  await act(async () => {
    root = createRoot(document.getElementById("root")!);
    root.render(<App />);
  });
  return calls;
}
const signedIn = (url: string) => (url === "/api/admin/session" ? reply(200, { authenticated: true, csrf_token: "csrf-secret" }) : reply(201, created));
const textarea = () => document.querySelector<HTMLTextAreaElement>('textarea[aria-label="new timeline entry"]');
const tweet = () => [...document.querySelectorAll("button")].find((b) => b.textContent === "tweet");
const settle = () => act(async () => {
  for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 0));
});
const type = (value: string) =>
  act(() => {
    const el = textarea()!;
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
const submit = () => act(() => textarea()!.form!.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true })));
// Waits in act()-wrapped steps (at most 2 s) for the lazy imports and the session check.
async function until(check: () => boolean, what: string) {
  for (let i = 0; i < 200 && !check(); i++) await act(async () => await new Promise((r) => setTimeout(r, 10)));
  expect(check(), what).toBe(true);
}
const showsComposer = () => until(() => !!tweet(), "tweet button");
// After a 401: the composer's alert says so and links to /admin in a new tab, so this page and its text stay.
const notice = () => document.querySelector<HTMLElement>("#compose-error");
function expectExpired() {
  expect(notice()?.textContent).toBe("session expired, log in again");
  const link = notice()?.querySelector("a");
  expect(link?.getAttribute("href")).toBe("/admin");
  expect(link?.getAttribute("target")).toBe("_blank");
  expect(link?.getAttribute("rel")).toBe("noopener");
  expect(document.cookie).not.toContain("admin_hint");
  expect(document.activeElement).not.toBe(document.body);
}

test("without the hint there is no session request and no composer chunk", { timeout: 5000 }, async () => {
  const calls = await openAdmin(false, signedIn);
  await settle();
  expect(calls).toEqual([]);
  expect(composerLoads).toBe(0);
  expect(editorLoads).toBe(0);
  expect(textarea()).toBeNull();
  expect(document.querySelector("#entry-4 button")).toBeNull();
});

test("hint and a signed-in session show the composer, with the CSRF token kept out of the page", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, signedIn);
  await showsComposer();
  expect(calls.map(([url]) => url)).toEqual(["/api/admin/session"]);
  expect(composerLoads).toBe(1);
  // Right after the heading, before the entries.
  expect(document.querySelector("h1 + form textarea")).toBe(textarea());
  expect(document.documentElement.outerHTML).not.toContain("csrf-secret");
  expect(JSON.stringify({ ...localStorage, ...sessionStorage })).not.toContain("csrf-secret");
});

test("the composer shows the poster's avatar beside the box, only after the session check", { timeout: 5000 }, async () => {
  // The session answers only on release(), so the pending state is real even when the admin chunks are already loaded.
  let release!: () => void;
  const answered = new Promise<void>((r) => (release = r));
  await openAdmin(true, (url) => (url === "/api/admin/session" ? answered.then(() => signedIn(url)) : signedIn(url)), page([4, 3], null));
  await settle();
  // While the session is pending: one avatar per entry, inside its entry, and no composer at all.
  expect(document.querySelectorAll(".timeline-entry .avatar")).toHaveLength(2);
  expect(document.querySelector("form.composer")).toBeNull();
  await act(async () => release());
  await showsComposer();
  const form = textarea()!.form!;
  expect(form.matches("form.composer")).toBe(true); // the selector the pending check uses
  // After it answers: the composer has its own avatar, and the entries still have exactly one each.
  expect(form.querySelectorAll(".avatar")).toHaveLength(1);
  expect(document.querySelectorAll(".timeline-entry .avatar")).toHaveLength(2);
  expect(form.firstElementChild?.outerHTML).toBe('<div class="avatar" aria-hidden="true">F</div>');
  expect(form.children[1].contains(textarea())).toBe(true);
});

test("a profile saved in another tab changes the composer's avatar; the server's entries keep theirs; unmount closes", { timeout: 5000 }, async () => {
  const other = new BroadcastChannel("profile"); // the profile page in another tab
  const open = new Set<BroadcastChannel>();
  vi.stubGlobal(
    "BroadcastChannel",
    class extends BroadcastChannel {
      constructor(name: string) {
        super(name);
        open.add(this);
      }
      close() {
        open.delete(this);
        super.close();
      }
    },
  );
  try {
    await openAdmin(true, signedIn, page([4], null));
    await showsComposer();
    const avatar = "00000000-0000-4000-8000-00000000000a";
    other.postMessage({ display_name: "new name", handle: "new_handle", avatar_id: avatar, avatar_initial: "N" });
    await until(() => !!textarea()!.form!.querySelector("img.avatar"), "composer picture");
    expect(textarea()!.form!.querySelector("img.avatar")!.getAttribute("src")).toBe(`/media/${avatar}/sm.webp`);
    expect(document.querySelector("#entry-4 .avatar")!.outerHTML).toBe('<div class="avatar" aria-hidden="true">F</div>');
    expect(open.size).toBe(1);
    act(() => root!.unmount());
    root = undefined;
    expect(open.size).toBe(0);
  } finally {
    other.close();
  }
});

test("entries share the first page's now: a new entry says now, an older page keeps the first page's clock", { timeout: 5000 }, async () => {
  const older = { ...page([3], null), now: "2027-06-01T00:00:00+00:00" };
  await openAdmin(true, (url) => (url === "/api/timeline?before=4" ? reply(200, older) : signedIn(url)), page([4], 4));
  await showsComposer();
  type("new");
  submit();
  await settle();
  click();
  await settle();
  const times = [...document.querySelectorAll(".timeline-entry time")].map((t) => t.textContent);
  // 10 is created at the page's now; 4 and 3 are 20h older than it, whatever the older page's own clock says.
  expect(ids()).toEqual(["entry-10", "entry-4", "entry-3"]);
  expect(times).toEqual(["now", "20h", "20h"]);
  expect(document.querySelector("#entry-4 time")?.getAttribute("title")).toBe("January 1, 2026 at 10:04 PM EST");
});

test("hint and a signed-out session clear the hint and never load the composer", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, () => reply(200, { authenticated: false }));
  await until(() => !document.cookie.includes("admin_hint"), "hint cleared");
  await settle();
  expect(calls.map(([url]) => url)).toEqual(["/api/admin/session"]);
  expect(composerLoads).toBe(0);
  expect(textarea()).toBeNull();
});

test("a session check that fails keeps the hint for a later visit", { timeout: 5000 }, async () => {
  await openAdmin(true, () => reply(503, { detail: "admin unavailable" }));
  await settle();
  expect(document.cookie).toContain("admin_hint=1");
  expect(textarea()).toBeNull();
});

test("tweet posts with the CSRF token and shows the new entry first, without a reload", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, signedIn);
  await showsComposer();
  const href = location.href;
  type("new");
  submit();
  await settle();
  const [url, init] = calls[1];
  expect(url).toBe("/api/admin/timeline");
  expect(init?.method).toBe("POST");
  expect(init?.body).toBe('{"body_markdown":"new"}');
  expect(init?.headers).toMatchObject({ "Content-Type": "application/json", "X-CSRF-Token": "csrf-secret" });
  expect(ids()).toEqual(["entry-10", "entry-4"]);
  // The new entry's images use the same markup as the server's: a three-image grid, alt kept as text.
  const media = document.querySelector("#entry-10 .entry-main > .media");
  expect(media?.className).toBe("media media-3");
  expect([...media!.querySelectorAll("img")].map((img) => img.getAttribute("alt"))).toEqual(['<script>alert("x")</script>', "", "c"]);
  expect(media!.querySelector("script")).toBeNull();
  expect(media!.querySelector("a")?.getAttribute("href")).toBe("/media/00000000-0000-4000-8000-000000000001/lg.webp");
  expect(document.querySelector("#entry-4 .entry-main > .media")).toBeNull();
  expect(textarea()!.value).toBe("");
  expect(document.activeElement).toBe(textarea());
  expect(location.href).toBe(href);
});

test("a server error shows inline and keeps the draft; two submits in one task post once", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, (url) =>
    url === "/api/admin/session" ? signedIn(url) : reply(422, { detail: "invalid timeline entry" }),
  );
  await showsComposer();
  type("draft");
  submit();
  submit();
  await settle();
  expect(calls.filter(([url]) => url === "/api/admin/timeline")).toHaveLength(1);
  expect(document.querySelector("#compose-error")?.textContent).toBe("invalid timeline entry");
  expect(textarea()!.value).toBe("draft");
  expect(ids()).toEqual(["entry-4"]);
});

test("tweet stays off only for whitespace-only text", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, signedIn);
  await showsComposer();
  type("\x85 ");
  expect(tweet()!.getAttribute("aria-disabled")).toBe("true");
  submit();
  await settle();
  expect(calls).toHaveLength(1);
  type("ok");
  expect(tweet()!.getAttribute("aria-disabled")).toBe("false");
});

// The server owns NUL, length and link rules: the client sends the text and shows the 422 inline.
test.each([
  ["NUL", "a\0b", "text must not contain NUL"],
  ["10,001 characters", "x".repeat(10_001), "text is too long"],
])("%s text is sent and the server's 422 shows inline with the draft kept", { timeout: 5000 }, async (_, body, detail) => {
  const calls = await openAdmin(true, (url) => (url === "/api/admin/session" ? signedIn(url) : reply(422, { detail })));
  await showsComposer();
  type(body);
  expect(tweet()!.getAttribute("aria-disabled")).toBe("false");
  submit();
  await settle();
  const posts = calls.filter(([url]) => url === "/api/admin/timeline");
  expect(posts).toHaveLength(1);
  expect(posts[0][1]?.body).toBe(JSON.stringify({ body_markdown: body }));
  expect(document.querySelector("#compose-error")?.textContent).toBe(detail);
  expect(textarea()!.value).toBe(body);
});

test("a 401 on tweet keeps the text read-only and focused, says the session expired and sends nothing more", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, (url) =>
    url === "/api/admin/session" ? signedIn(url) : reply(401, { detail: "authentication required" }),
  );
  await showsComposer();
  type("new");
  act(() => textarea()!.focus());
  submit();
  await settle();
  expect(textarea()!.value).toBe("new");
  expect(textarea()!.readOnly).toBe(true);
  expectExpired();
  expect(document.activeElement).toBe(textarea());
  expect(tweet()!.getAttribute("aria-disabled")).toBe("true");
  submit();
  await settle();
  expect(calls.filter(([url]) => url === "/api/admin/timeline")).toHaveLength(1);
  expect(ids()).toEqual(["entry-4"]);
});

test("load more after a tweet uses the preload cursor, appends the older page and shows each entry once", { timeout: 5000 }, async () => {
  // The older page repeats a preload entry (8) and the new entry (10).
  const calls = await openAdmin(
    true,
    (url) => (url === "/api/timeline?before=8" ? reply(200, page([8, 10, 7], null)) : signedIn(url)),
    page([9, 8], 8),
  );
  await showsComposer();
  type("new");
  submit();
  await settle();
  expect(ids()).toEqual(["entry-10", "entry-9", "entry-8"]);
  expect(button()?.getAttribute("href")).toBe("/timeline?before=8");
  click();
  await settle();
  expect(calls.map(([url]) => url)).toEqual(["/api/admin/session", "/api/admin/timeline", "/api/timeline?before=8"]);
  expect(ids()).toEqual(["entry-10", "entry-9", "entry-8", "entry-7"]);
  // The composer has its own status region ("posted"); the page's comes last.
  expect([...document.querySelectorAll('[role="status"]')].at(-1)?.textContent).toBe("1 more loaded, end of timeline");
});

// Attaching images in the composer: the shared upload module, generated in-memory files only.
const png = (name: string) => new File([new Uint8Array([0x89, 0x50, 0x4e, 0x47, name.length])], name, { type: "image/png" });
function previews() {
  let n = 0;
  const revoked: string[] = [];
  URL.createObjectURL = vi.fn(() => `blob:preview-${n++}`);
  URL.revokeObjectURL = vi.fn((url: string) => void revoked.push(url));
  return revoked;
}
const pick = (files: File[]) =>
  act(() => {
    const field = document.querySelector<HTMLInputElement>("#compose-files")!;
    Object.defineProperty(field, "files", { value: files, configurable: true });
    field.dispatchEvent(new Event("change", { bubbles: true }));
  });
const rows = () => document.querySelectorAll("form .attachment");
const alt = (n: number, value: string) =>
  act(() => {
    const el = document.querySelectorAll<HTMLInputElement>("form .attachment input")[n];
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
// Uploads answer id-0, id-1, ... unless upload() says otherwise.
const withMedia =
  (create: () => unknown = () => reply(201, created), upload: (n: number) => unknown = (n) => reply(201, { id: `id-${n}`, width: 4, height: 3 })) => {
    let n = 0;
    return (url: string) => (url === "/api/admin/media" ? upload(n++) : url === "/api/admin/timeline" ? create() : signedIn(url));
  };

test("attached images upload with the CSRF token, go in the create payload in order with alt, and the entry shows them first", { timeout: 5000 }, async () => {
  const revoked = previews();
  const calls = await openAdmin(true, withMedia());
  await showsComposer();
  expect(document.querySelector('label[for="compose-files"]')?.textContent).toBe("attach images");
  const files = [png("a.png"), png("bb.png")];
  pick(files);
  await settle();
  const uploads = calls.filter(([url]) => url === "/api/admin/media");
  expect(uploads.map(([, init]) => init?.body)).toEqual(files);
  for (const [, init] of uploads) expect(init?.headers).toMatchObject({ "X-CSRF-Token": "csrf-secret", "Content-Type": "image/png" });
  expect(rows()).toHaveLength(2);
  alt(1, "second");
  type("new");
  submit();
  await settle();
  const post = calls.find(([url]) => url === "/api/admin/timeline");
  expect(JSON.parse(post?.[1]?.body as string)).toEqual({
    body_markdown: "new",
    attachments: [
      { id: "id-0", alt: "" },
      { id: "id-1", alt: "second" },
    ],
  });
  expect(ids()).toEqual(["entry-10", "entry-4"]);
  expect(document.querySelector("#entry-10 .entry-main > .media")?.className).toBe("media media-3");
  // The form is empty again and the previews are freed.
  expect(rows()).toHaveLength(0);
  expect(revoked).toEqual(["blob:preview-0", "blob:preview-1"]);
});

test("tweet is off while an image uploads and on once it is done", { timeout: 5000 }, async () => {
  previews();
  let release!: () => void;
  const calls = await openAdmin(
    true,
    withMedia(undefined, () => new Promise((resolve) => (release = () => resolve(reply(201, { id: "id-0", width: 4, height: 3 }))))),
  );
  await showsComposer();
  type("new");
  expect(document.querySelector('label[for="compose-files"]')?.textContent).toBe("attach images");
  pick([png("slow")]);
  await settle();
  expect(document.querySelector("#compose-files-status")?.textContent).toBe("uploading");
  expect(tweet()!.getAttribute("aria-disabled")).toBe("true");
  submit();
  await settle();
  expect(calls.filter(([url]) => url === "/api/admin/timeline")).toHaveLength(0);
  release();
  await settle();
  expect(tweet()!.getAttribute("aria-disabled")).toBe("false");
});

test("a create failure shows the server's detail and keeps the text, the images and their alt", { timeout: 5000 }, async () => {
  const revoked = previews();
  await openAdmin(true, withMedia(() => reply(422, { detail: "unknown image" })));
  await showsComposer();
  expect(document.querySelector('label[for="compose-files"]')?.textContent).toBe("attach images");
  pick([png("a")]);
  await settle();
  alt(0, "kept alt");
  type("draft");
  submit();
  await settle();
  expect(document.querySelector("#compose-error")?.textContent).toBe("unknown image");
  expect(textarea()!.value).toBe("draft");
  expect(rows()).toHaveLength(1);
  expect(document.querySelector<HTMLInputElement>("form .attachment input")!.value).toBe("kept alt");
  expect(revoked).toEqual([]);
  expect(ids()).toEqual(["entry-4"]);
});

test("an upload failure shows the server's detail; a 401 on upload keeps the text, the row and its alt read-only and says the session expired", { timeout: 5000 }, async () => {
  previews();
  let status = 413;
  await openAdmin(true, withMedia(undefined, () => reply(status, { detail: "image too large" })));
  await showsComposer();
  expect(document.querySelector('label[for="compose-files"]')?.textContent).toBe("attach images");
  pick([png("big")]);
  await settle();
  expect(document.querySelector("#compose-files-error")?.textContent).toBe("image too large");
  expect(rows()).toHaveLength(0);
  status = 401;
  type("draft");
  pick([png("a")]);
  // Alt typed while the upload is still in flight.
  alt(0, "typed alt");
  await settle();
  expect(textarea()!.value).toBe("draft");
  expect(textarea()!.readOnly).toBe(true);
  expect(rows()).toHaveLength(1);
  expect(rows()[0].textContent).toContain("upload failed");
  const altInput = document.querySelector<HTMLInputElement>("form .attachment input")!;
  expect(altInput.value).toBe("typed alt");
  expect(altInput.readOnly).toBe(true);
  expectExpired();
  // Focus was never in the form here, so it goes to the notice.
  expect(document.activeElement).toBe(notice());
  const field = document.querySelector<HTMLInputElement>("#compose-files")!;
  expect(field.getAttribute("aria-disabled")).toBe("true");
  expect(tweet()!.getAttribute("aria-disabled")).toBe("true");
  // Clicking the locked input or its label opens no picker.
  for (const el of [field, document.querySelector('label[for="compose-files"]')!]) {
    const click = new MouseEvent("click", { bubbles: true, cancelable: true });
    act(() => void el.dispatchEvent(click));
    expect(click.defaultPrevented).toBe(true);
  }
  // A pick after expiry uploads nothing.
  pick([png("late")]);
  await settle();
  expect(rows()).toHaveLength(1);
});

// Edit and delete on each entry: the shared admin entry editor, after the same hint and session gate.
const control = (name: string) => document.querySelector<HTMLButtonElement>(`button[aria-label="${name}"]`);
// The visible label; the busy one is a hidden span beside it.
const shown = (name: string) => control(name)?.querySelector("span:not([hidden])")?.textContent;
const press = (name: string) => {
  expect(control(name), name).not.toBeNull();
  act(() => control(name)!.click());
};
const fill = (el: HTMLTextAreaElement, value: string) =>
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
const editBox = (id: number) => document.querySelector<HTMLTextAreaElement>(`textarea[aria-label="edit entry ${id}"]`);
const escape = () => act(() => document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
const entry = (id: number, html: string, extra: object = {}) => ({
  id,
  html,
  created_at: "2026-01-02T03:04:05+00:00",
  created_zone: "EST",
  edited_at: null,
  edited_zone: null,
  media: [],
  ...extra,
});
// The private GET has the Markdown; the PATCH answer is the saved entry; anything else is the session or a page.
const admin =
  (more: (url: string, init?: RequestInit) => unknown = () => undefined) =>
  (url: string, init?: RequestInit) =>
    more(url, init) ??
    (url === "/api/admin/timeline/4" && init?.method === "GET"
      ? reply(200, entry(4, "<p>entry 4</p>", { body_markdown: "entry 4 *md*", media: [photo(1, "kept")] }))
      : url === "/api/admin/timeline/4" && init?.method === "PATCH"
        ? reply(200, entry(4, "<p>changed</p>", { edited_at: "2026-01-03T00:00:00+00:00", edited_zone: "EST", body_markdown: "changed" }))
        : url === "/api/admin/timeline/4" && init?.method === "DELETE"
          ? reply(204, undefined)
          : signedIn(url));
const showsControls = () => until(() => !!control("edit entry 4"), "edit entry 4");

test("a signed-in admin gets edit and delete on preloaded, new and older entries", { timeout: 5000 }, async () => {
  await openAdmin(
    true,
    admin((url) => (url === "/api/timeline?before=8" ? reply(200, page([7], null)) : undefined)),
    page([9, 8, 4], 8),
  );
  await until(() => !!control("edit entry 9"), "edit entry 9");
  expect(editorLoads).toBe(1);
  for (const id of [9, 8, 4]) expect(shown(`delete entry ${id}`)).toBe("delete");
  expect(shown("edit entry 9")).toBe("edit");
  // The entry markup is the public one, with the controls added in its footer.
  expect(document.querySelector("#entry-9 header a")?.getAttribute("href")).toBe("#entry-9");
  expect(document.querySelector("#entry-9 .entry-main > footer > .admin-actions")).not.toBeNull();
  type("new");
  submit();
  await settle();
  expect(control("edit entry 10")).not.toBeNull();
  click();
  await settle();
  expect(ids()).toEqual(["entry-10", "entry-9", "entry-8", "entry-4", "entry-7"]);
  expect(control("delete entry 7")).not.toBeNull();
});

test("edit loads the private Markdown, saves with the CSRF token and the image list, and updates in place", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, admin(), page([4, 3], 3));
  await showsControls();
  press("edit entry 4");
  await settle();
  const get = calls.find(([url]) => url === "/api/admin/timeline/4");
  expect(get?.[1]?.method).toBe("GET");
  expect(editBox(4)?.value).toBe("entry 4 *md*");
  expect(document.activeElement).toBe(editBox(4));
  // The private Markdown is only in the edit box, never in the public entry markup.
  expect(document.querySelector("#entry-4 .entry-body")).toBeNull();
  fill(editBox(4)!, "changed");
  press("save entry 4");
  await settle();
  const patch = calls.find(([url, init]) => url === "/api/admin/timeline/4" && init?.method === "PATCH");
  expect(patch?.[1]?.headers).toMatchObject({ "X-CSRF-Token": "csrf-secret", "Content-Type": "application/json" });
  expect(JSON.parse(patch?.[1]?.body as string)).toEqual({ body_markdown: "changed", attachments: [{ id: photo(1, "").id, alt: "kept" }] });
  expect(editBox(4)).toBeNull();
  expect(document.querySelector("#entry-4 .entry-body")?.innerHTML).toBe("<p>changed</p>");
  expect(document.querySelector("#entry-4 .edited")).not.toBeNull();
  expect(ids()).toEqual(["entry-4", "entry-3"]);
  expect(document.activeElement).toBe(control("edit entry 4"));
  expect([...document.querySelectorAll('[role="status"]')].at(-1)?.textContent).toBe("saved");
  expect(button()?.getAttribute("href")).toBe("/timeline?before=3");
});

test("cancel and Escape close the edit box without a request", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, admin());
  await showsControls();
  // As a keyboard user: focus on the button, activate, the edit box takes focus, then close it.
  const openEdit = async () => {
    act(() => control("edit entry 4")!.focus());
    press("edit entry 4");
    await settle();
    expect(document.activeElement).toBe(editBox(4));
  };
  await openEdit();
  escape();
  expect(editBox(4)).toBeNull();
  expect(document.activeElement).toBe(control("edit entry 4"));
  await openEdit();
  act(() => control("cancel edit entry 4")!.focus());
  press("cancel edit entry 4");
  expect(editBox(4)).toBeNull();
  expect(document.activeElement).toBe(control("edit entry 4"));
  expect(calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(0);
});

test("Escape in an alt text field keeps the edit; Escape with no changes closes it without asking", { timeout: 5000 }, async () => {
  const ask = vi.fn((_message?: string) => true);
  vi.stubGlobal("confirm", ask);
  await openAdmin(true, admin());
  await showsControls();
  press("edit entry 4");
  await settle();
  const altText = document.querySelector<HTMLInputElement>("form .attachment input")!;
  expect(altText.value).toBe("kept");
  act(() => altText.focus());
  escape();
  expect(editBox(4)).not.toBeNull();
  // A changed alt text, then Escape in it: still open, nothing asked.
  alt(0, "described");
  act(() => altText.focus());
  escape();
  expect(editBox(4)).not.toBeNull();
  expect(ask).not.toHaveBeenCalled();
  // Back to what was opened: Escape during IME composition does nothing, then Escape in the text closes without asking.
  alt(0, "kept");
  act(() => editBox(4)!.focus());
  act(() => editBox(4)!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, isComposing: true })));
  expect(editBox(4)).not.toBeNull();
  escape();
  expect(editBox(4)).toBeNull();
  expect(ask).not.toHaveBeenCalled();
});

test("an entry saved with CRLF line breaks is not changed until edited", { timeout: 5000 }, async () => {
  const ask = vi.fn((_message?: string) => true);
  vi.stubGlobal("confirm", ask);
  await openAdmin(
    true,
    admin((url, init) =>
      url === "/api/admin/timeline/4" && init?.method === "GET" ? reply(200, entry(4, "<p>a b</p>", { body_markdown: "a\r\nb", media: [] })) : undefined,
    ),
  );
  await showsControls();
  press("edit entry 4");
  await settle();
  // The same text as a browser textarea reports it, with LF line breaks.
  fill(editBox(4)!, "a\nb");
  act(() => editBox(4)!.focus());
  escape();
  expect(editBox(4)).toBeNull();
  expect(ask).not.toHaveBeenCalled();
});

test("Escape on a changed edit asks first and closes only when confirmed", { timeout: 5000 }, async () => {
  const ask = vi.fn((_message?: string) => false);
  vi.stubGlobal("confirm", ask);
  const calls = await openAdmin(true, admin());
  await showsControls();
  press("edit entry 4");
  await settle();
  fill(editBox(4)!, "changed");
  act(() => editBox(4)!.focus());
  escape();
  expect(ask).toHaveBeenCalledWith("discard unsaved changes?");
  expect(editBox(4)?.value).toBe("changed");
  // A changed alt text alone also asks, from the text box.
  fill(editBox(4)!, "entry 4 *md*");
  alt(0, "described");
  act(() => editBox(4)!.focus());
  escape();
  expect(ask).toHaveBeenCalledTimes(2);
  expect(editBox(4)).not.toBeNull();
  // The "attach images" file input is not an alt text field: Escape there asks too.
  const files = document.querySelector<HTMLInputElement>("#edit-4-files")!;
  act(() => files.focus());
  expect(document.activeElement).toBe(files);
  escape();
  expect(ask).toHaveBeenCalledTimes(3);
  expect(editBox(4)).not.toBeNull();
  ask.mockReturnValue(true);
  escape();
  expect(ask).toHaveBeenCalledTimes(4);
  expect(editBox(4)).toBeNull();
  expect(document.activeElement).toBe(control("edit entry 4"));
  expect(calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(0);
});

test("a save failure keeps the draft and shows the server's detail", { timeout: 5000 }, async () => {
  await openAdmin(
    true,
    admin((url, init) => (init?.method === "PATCH" ? reply(422, { detail: "text must not contain NUL" }) : undefined)),
  );
  await showsControls();
  press("edit entry 4");
  await settle();
  fill(editBox(4)!, "a\0b");
  press("save entry 4");
  await settle();
  expect(editBox(4)?.value).toBe("a\0b");
  expect(document.querySelector("#edit-4-error")?.textContent).toBe("text must not contain NUL");
});

test("delete arms inline, cancel and Escape disarm, confirm deletes with the CSRF token and removes in place", { timeout: 5000 }, async () => {
  const calls = await openAdmin(true, admin(), page([4, 3], 3));
  await showsControls();
  press("delete entry 4");
  expect(document.activeElement).toBe(control("cancel delete entry 4"));
  expect(document.querySelector('[role="group"]')?.getAttribute("aria-label")).toBe("delete entry 4?");
  escape();
  expect(control("confirm delete entry 4")).toBeNull();
  expect(document.activeElement).toBe(control("delete entry 4"));
  press("delete entry 4");
  press("cancel delete entry 4");
  expect(document.activeElement).toBe(control("delete entry 4"));
  press("delete entry 4");
  expect(shown("confirm delete entry 4")).toBe("confirm delete");
  press("confirm delete entry 4");
  await settle();
  const del = calls.filter(([, init]) => init?.method === "DELETE");
  expect(del.map(([url]) => url)).toEqual(["/api/admin/timeline/4"]);
  expect(del[0][1]?.headers).toMatchObject({ "X-CSRF-Token": "csrf-secret" });
  expect(ids()).toEqual(["entry-3"]);
  expect(document.activeElement).toBe(control("edit entry 3"));
  expect([...document.querySelectorAll('[role="status"]')].at(-1)?.textContent).toBe("deleted");
  expect(button()?.getAttribute("href")).toBe("/timeline?before=3");
});

test("a delete failure stays armed and shows the server's detail", { timeout: 5000 }, async () => {
  await openAdmin(true, admin((url, init) => (init?.method === "DELETE" ? reply(503, { detail: "x" }) : undefined)));
  await showsControls();
  press("delete entry 4");
  press("confirm delete entry 4");
  await settle();
  expect(ids()).toEqual(["entry-4"]);
  expect(control("confirm delete entry 4")).not.toBeNull();
  expect(document.querySelector("#entry-4 .entry-main > p.error")?.textContent).toBe("unavailable, try again");
});

test("a 401 from an entry action removes the entry controls, keeps the composer's text and moves focus to the notice", { timeout: 5000 }, async () => {
  await openAdmin(
    true,
    admin((url) => (url === "/api/admin/timeline/4" ? reply(401, { detail: "authentication required" }) : undefined)),
    page([4, 3], null),
  );
  await showsControls();
  await showsComposer();
  type("composer draft");
  // A real click focuses the button; the 401 then removes it.
  act(() => control("edit entry 4")!.focus());
  press("edit entry 4");
  await settle();
  expect(document.querySelector(".timeline button")).toBeNull();
  expect(textarea()!.value).toBe("composer draft");
  expect(textarea()!.readOnly).toBe(true);
  expectExpired();
  expect(document.activeElement).toBe(notice());
  expect(ids()).toEqual(["entry-4", "entry-3"]);
});

test("a 401 on save keeps the open edit's text and alt read-only; nothing can be sent and the other controls go", { timeout: 5000 }, async () => {
  const calls = await openAdmin(
    true,
    admin((_, init) => (init?.method === "PATCH" ? reply(401, { detail: "authentication required" }) : undefined)),
    page([4, 3], null),
  );
  await showsControls();
  await showsComposer();
  type("composer draft");
  press("edit entry 4");
  await settle();
  fill(editBox(4)!, "edited draft");
  expect(document.activeElement).toBe(editBox(4));
  press("save entry 4");
  await settle();
  expect(calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
  expect(editBox(4)?.value).toBe("edited draft");
  expect(editBox(4)!.readOnly).toBe(true);
  const altInput = document.querySelector<HTMLInputElement>("#entry-4 .attachment input")!;
  expect(altInput.value).toBe("kept");
  expect(altInput.readOnly).toBe(true);
  expect(control("save entry 4")!.getAttribute("aria-disabled")).toBe("true");
  // The form says it too, since the composer's notice may be far above.
  expect(document.querySelector("#edit-4-error")?.textContent).toBe("session expired, log in again");
  expect(control("edit entry 3")).toBeNull();
  expect(control("delete entry 3")).toBeNull();
  expect(textarea()!.value).toBe("composer draft");
  expectExpired();
  expect(document.activeElement).toBe(editBox(4));
  // Neither the save button, a submit, nor Escape sends or discards it.
  press("save entry 4");
  act(() => editBox(4)!.form!.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true })));
  escape();
  await settle();
  expect(calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
  expect(editBox(4)?.value).toBe("edited draft");
  // cancel still closes it; the edit button is gone, so focus goes to the notice.
  press("cancel edit entry 4");
  expect(editBox(4)).toBeNull();
  expect(control("edit entry 4")).toBeNull();
  expect(document.activeElement).toBe(notice());
});

test("a 401 on delete removes the confirm group and moves focus to the notice", { timeout: 5000 }, async () => {
  const calls = await openAdmin(
    true,
    admin((_, init) => (init?.method === "DELETE" ? reply(401, { detail: "authentication required" }) : undefined)),
    page([4, 3], null),
  );
  await showsControls();
  await showsComposer();
  press("delete entry 4");
  act(() => control("confirm delete entry 4")!.focus());
  press("confirm delete entry 4");
  await settle();
  expect(calls.filter(([, init]) => init?.method === "DELETE")).toHaveLength(1);
  expect(document.querySelector('[role="group"]')).toBeNull();
  expect(document.querySelector(".timeline button")).toBeNull();
  expect(ids()).toEqual(["entry-4", "entry-3"]);
  expectExpired();
  expect(document.activeElement).toBe(notice());
});

test("load more after a delete and an edit shows no deleted entry, no duplicate and no old version", { timeout: 5000 }, async () => {
  // The older page repeats the deleted entry 9 and the old version of the edited entry 4.
  const calls = await openAdmin(
    true,
    admin((url, init) =>
      url === "/api/timeline?before=4"
        ? reply(200, page([9, 4, 2], null))
        : url === "/api/admin/timeline/9" && init?.method === "DELETE"
          ? reply(204, undefined)
          : undefined,
    ),
    page([9, 4], 4),
  );
  await showsControls();
  press("delete entry 9");
  press("confirm delete entry 9");
  await settle();
  press("edit entry 4");
  await settle();
  fill(editBox(4)!, "changed");
  press("save entry 4");
  await settle();
  click();
  await settle();
  expect(calls.filter(([url]) => url.startsWith("/api/timeline")).map(([url]) => url)).toEqual(["/api/timeline?before=4"]);
  expect(ids()).toEqual(["entry-4", "entry-2"]);
  expect(document.querySelector("#entry-4 .entry-body")?.innerHTML).toBe("<p>changed</p>");
});
