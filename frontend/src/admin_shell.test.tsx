// @vitest-environment jsdom
// The admin shell: the page registry, signed-out deep links, nav, history, titles and focus, and the overview page.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, test, vi } from "vitest";
import cases from "./route_cases.json";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | undefined;

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.resetModules();
});

const ok = (body: unknown) => ({ ok: true, status: 200, headers: new Headers(), json: () => Promise.resolve(body) });
const bad = (status: number) => ({ ok: false, status, headers: new Headers(), json: () => Promise.resolve({ detail: "x" }) });
const profile = { display_name: "fixture name", handle: "fixture_handle", avatar_id: null, avatar_initial: "F" };
const entry = { id: 1, html: "<p>fixture entry</p>", created_at: "2026-01-02T03:04:05Z", created_zone: "EST", edited_at: null, edited_zone: null, media: [] };
const flush = () => act(async () => await new Promise((resolve) => setTimeout(resolve, 0)));

type Answers = { signedIn?: boolean; count?: number | (() => unknown); entries?: unknown[] };
function server({ signedIn = true, count = 12, entries = [entry] }: Answers = {}) {
  let session = signedIn;
  return vi.fn(async (url: string) => {
    if (url === "/api/admin/session") return ok(session ? { authenticated: true, csrf_token: "csrf" } : { authenticated: false });
    if (url === "/api/admin/login") return (session = true), { ok: true, status: 204, headers: new Headers(), json: () => Promise.reject() };
    if (url === "/api/admin/logout") return (session = false), { ok: true, status: 204, headers: new Headers(), json: () => Promise.reject() };
    if (url === "/api/profile") return ok(profile);
    if (url === "/api/admin/overview") return typeof count === "function" ? count() : ok({ entry_count: count });
    if (url === "/api/timeline") return ok({ entries, next_cursor: null, now: "2026-01-03T00:00:00Z" });
    return bad(404);
  });
}

async function render(path: string, fetch = server()) {
  vi.stubGlobal("fetch", fetch);
  history.replaceState(null, "", path);
  document.title = "server title";
  document.body.innerHTML = `<script id="preload" type="application/json">{"page":{"kind":"admin"}}</script><div id="root"></div>`;
  // The lazy chunks, loaded up front so each page renders within the waits.
  await Promise.all([import("./Admin"), import("./AdminOverview"), import("./AdminTimeline"), import("./AdminProfile")]);
  const { default: App } = await import("./App");
  await act(async () => {
    root = createRoot(document.getElementById("root")!);
    root.render(<App />);
  });
  for (let i = 0; i < 4; i++) await flush();
  return fetch;
}

const visible = (selector: string) => [...document.querySelectorAll<HTMLElement>(selector)].filter((el) => !el.closest("[hidden]"));
const h1s = () => visible("h1").map((h) => h.textContent);
const navLink = (label: string) => [...document.querySelectorAll<HTMLAnchorElement>("nav.admin-nav a")].find((a) => a.textContent === label)!;
const current = () => [...document.querySelectorAll("nav.admin-nav a[aria-current=page]")].map((a) => a.textContent);
const click = async (el: HTMLElement) => {
  await act(async () => el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 })));
  for (let i = 0; i < 3; i++) await flush();
};

test("the client page registry equals the shared admin_pages rows", async () => {
  const { adminPages } = await import("./adminPages");
  expect(adminPages.map(({ path, label }) => ({ path, label }))).toEqual(cases.admin_pages);
});

test("the nav lists every registered page in order and marks the shown one", async () => {
  await render("/admin/timeline");
  expect([...document.querySelectorAll("nav.admin-nav li a")].map((a) => [a.textContent, a.getAttribute("href")])).toEqual(
    cases.admin_pages.map((p) => [p.label, p.path]),
  );
  expect(current()).toEqual(["timeline"]);
  expect(h1s()).toEqual(["timeline"]);
});

test("the loaded admin page keeps one server robots tag", { timeout: 5000 }, async () => {
  document.head.innerHTML = '<meta name="robots" content="noindex">';
  await render("/admin", server({ signedIn: false }));
  const main = document.querySelector("main")!;
  const shell = main.firstElementChild!;
  expect(shell.matches("article.admin")).toBe(true);
  expect(shell.querySelector("h1")?.textContent).toBe("admin");
  expect(document.head.querySelectorAll('meta[name="robots"]').length).toBe(1);
  const footer = main.querySelector("footer")!;
  expect(shell.compareDocumentPosition(footer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("signed out, a deep link shows sign in without nav, then the requested page after login", async () => {
  await render("/admin/profile", server({ signedIn: false }));
  expect(h1s()).toEqual(["admin"]);
  expect(visible("h2").map((h) => h.textContent)).toEqual(["sign in"]);
  // Only the site links in the footer; no admin nav.
  expect(document.querySelector('nav:not([aria-label="site"])')).toBeNull();
  expect(document.title).toBe("sign in · admin");
  const password = document.querySelector<HTMLInputElement>("#password")!;
  password.value = "fixture";
  await act(async () => password.form!.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true })));
  for (let i = 0; i < 4; i++) await flush();
  expect(location.pathname).toBe("/admin/profile");
  expect(h1s()).toEqual(["profile"]);
  expect(current()).toEqual(["profile"]);
  expect(document.title).toBe("profile · admin");
});

test("a nav click swaps the page in place: url, title, current link and focused h1", async () => {
  const fetch = await render("/admin");
  expect(h1s()).toEqual(["overview"]);
  // Timeline content belongs to the timeline page only.
  expect(document.querySelector('[aria-label="new entry"]')).toBeNull();
  const push = vi.spyOn(history, "pushState");
  await click(navLink("timeline"));
  expect(location.pathname).toBe("/admin/timeline");
  expect(document.title).toBe("timeline · admin");
  expect(current()).toEqual(["timeline"]);
  expect(h1s()).toEqual(["timeline"]);
  expect(document.activeElement).toBe(visible("h1")[0]);
  expect(visible('[aria-label="new entry"]')).toHaveLength(1);
  // No document load: the session was checked once.
  expect(fetch.mock.calls.filter(([url]) => url === "/api/admin/session")).toHaveLength(1);

  // The current link does nothing.
  const textarea = visible('[aria-label="new entry"]')[0];
  textarea.focus();
  await click(navLink("timeline"));
  expect(push).toHaveBeenCalledTimes(1);
  expect(document.activeElement).toBe(textarea);
});

test("back restores the overview, its title and its focused h1", async () => {
  await render("/admin");
  await click(navLink("profile"));
  expect(document.title).toBe("profile · admin");
  await act(async () => {
    history.back();
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  await flush();
  expect(location.pathname).toBe("/admin");
  expect(document.title).toBe("overview · admin");
  expect(current()).toEqual(["overview"]);
  expect(h1s()).toEqual(["overview"]);
  expect(document.activeElement).toBe(visible("h1")[0]);
});

test("a modified click is left to the browser", async () => {
  await render("/admin");
  const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, metaKey: true });
  // jsdom cannot open a new tab; this runs after the app's handler, which must not have taken the click.
  document.addEventListener("click", (e) => (expect(e.defaultPrevented).toBe(false), e.preventDefault()), { once: true });
  await act(async () => navLink("timeline").dispatchEvent(event));
  expect(location.pathname).toBe("/admin");
});

test.each([
  [12, "12 entries"],
  [1, "1 entry"],
  [0, "0 entries"],
  [1234, "1,234 entries"],
])("the overview links timeline with %i as %s, and profile with the poster", async (count, text) => {
  await render("/admin", server({ count }));
  const rows = visible(".admin-links a");
  expect(rows.map((a) => a.getAttribute("href"))).toEqual(["/admin/timeline", "/admin/profile"]);
  expect(rows[0].textContent).toBe(`timeline${text}`);
  expect(rows[1].textContent).toBe("profileFfixture name@fixture_handle");
  await click(rows[0]);
  expect(location.pathname).toBe("/admin/timeline");
  expect(h1s()).toEqual(["timeline"]);
});

test("a failed overview count shows the error and retry loads it again", async () => {
  let fail = true;
  await render("/admin", server({ count: () => (fail ? bad(503) : ok({ entry_count: 2 })) }));
  expect(visible('[role="alert"]').map((p) => p.textContent)).toContain("unavailable, try again");
  expect(visible(".admin-links")).toHaveLength(0);
  fail = false;
  await click([...document.querySelectorAll("button")].find((b) => b.textContent?.startsWith("retry"))!);
  expect(visible(".admin-links a").map((a) => a.textContent)[0]).toBe("timeline2 entries");
});

test("a failed overview refresh keeps the shown count with the error, and a later success clears it", async () => {
  let fail = false;
  let n = 2;
  await render("/admin", server({ count: () => (fail ? bad(503) : ok({ entry_count: n })) }));
  const count = () => visible(".admin-links a")[0]?.textContent;
  const alerts = () => visible('[role="alert"]').map((p) => p.textContent);
  expect(count()).toBe("timeline2 entries");
  fail = true;
  await click(navLink("timeline"));
  await click(navLink("overview"));
  expect(count()).toBe("timeline2 entries");
  expect(alerts()).toContain("unavailable, try again");
  fail = false;
  n = 3;
  await click(navLink("timeline"));
  await click(navLink("overview"));
  expect(count()).toBe("timeline3 entries");
  expect(alerts()).not.toContain("unavailable, try again");
});

test("the overview count is current after a post and a delete on the timeline page", async () => {
  let n = 1;
  let gate: Promise<void> | undefined;
  const base = server({ count: async () => (await gate, ok({ entry_count: n })) });
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST" && url === "/api/admin/timeline") return n++, ok({ ...entry, id: 2, html: "<p>second</p>" });
    if (init?.method === "DELETE" && url === "/api/admin/timeline/2") return n--, { ok: true, status: 204, headers: new Headers(), json: () => Promise.reject() };
    return base(url);
  });
  await render("/admin", fetch);
  const count = () => visible(".admin-links a")[0]?.textContent;
  const button = (name: string) => visible("button").find((b) => b.textContent?.startsWith(name) || b.getAttribute("aria-label") === name)!;
  expect(count()).toBe("timeline1 entry");

  await click(navLink("timeline"));
  const draft = visible('[aria-label="new entry"]')[0] as HTMLTextAreaElement;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(draft, "fixture second");
    draft.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await click(button("post"));
  await click(navLink("overview"));
  expect(count()).toBe("timeline2 entries");

  await click(navLink("timeline"));
  await click(button("delete entry 2"));
  await click(button("confirm delete entry 2"));
  let open = () => {};
  gate = new Promise((resolve) => (open = resolve));
  await click(navLink("overview"));
  // While the refresh runs, the old count stays (no loading flash).
  expect(count()).toBe("timeline2 entries");
  await act(async () => open());
  await flush();
  expect(count()).toBe("timeline1 entry");
});

// The timeline answers its first page from entries and cursor (or fails while fail is set), and older pages from
// older[before]. Post, edit and delete answer as the server would. hold("first") or hold("more") holds those answers.
function liveTimeline(first: unknown[]) {
  const state = {
    entries: first,
    cursor: null as number | null,
    fail: false,
    profileFail: false,
    older: {} as Record<number, { entries: unknown[]; next_cursor: number | null }>,
    gates: {} as Record<"first" | "more", Promise<void> | undefined>,
    posted: undefined as unknown,
    saved: undefined as unknown,
  };
  const base = server();
  const now = "2026-01-03T00:00:00Z";
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/timeline") {
      // Read before waiting: the answer is what the server had when the request arrived.
      const [entries, cursor, fail] = [state.entries, state.cursor, state.fail];
      await state.gates.first;
      return fail ? bad(503) : ok({ entries, next_cursor: cursor, now });
    }
    if (url.startsWith("/api/timeline?before=")) {
      const page = state.older[Number(url.split("=")[1])] ?? { entries: [], next_cursor: null };
      await state.gates.more;
      return ok({ ...page, now });
    }
    if (url === "/api/profile" && state.profileFail) return bad(503);
    if (url === "/api/admin/timeline" && init?.method === "POST") return ok(state.posted);
    if (url.startsWith("/api/admin/timeline/") && init?.method === "DELETE") return { ok: true, status: 204, headers: new Headers(), json: () => Promise.reject() };
    if (url === "/api/admin/timeline/1" && init?.method === "PATCH") return ok(state.saved);
    if (url === "/api/admin/timeline/1" && init?.method === "GET") return ok({ ...entry, body_markdown: "fixture markdown" });
    return base(url);
  });
  // Holds the next answers of that kind until the returned function is called.
  const hold = (kind: "first" | "more" = "first") => {
    let open = () => {};
    state.gates[kind] = new Promise((resolve) => (open = resolve));
    return async () => {
      state.gates[kind] = undefined;
      await act(async () => open());
      for (let i = 0; i < 3; i++) await flush();
    };
  };
  return { state, fetch, hold };
}
const second = { ...entry, id: 2, html: "<p>fixture second</p>" };
const third = { ...entry, id: 3, html: "<p>fixture third</p>" };
const shownEntries = () => visible(".timeline-entry").map((e) => e.id);
const typeInto = (el: HTMLTextAreaElement, value: string) =>
  act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
const at = (id: number) => ({ ...entry, id, html: `<p>fixture ${id}</p>` });
const button = (label: string) => visible("button").find((b) => b.textContent?.startsWith(label));
const named = (name: string) => visible("button").find((b) => b.getAttribute("aria-label") === name)!;
const away = async () => {
  await click(navLink("overview"));
  await click(navLink("timeline"));
};

test("showing the timeline page again fetches it again, quietly, and shows an entry added elsewhere", async () => {
  const { state, fetch, hold } = liveTimeline([entry]);
  await render("/admin/timeline", fetch);
  expect(shownEntries()).toEqual(["entry-1"]);
  // Posted with the tweet CLI or from another tab while the page was hidden.
  state.entries = [second, entry];
  const release = hold();
  await away();
  expect(fetch.mock.calls.filter(([url]) => url === "/api/timeline")).toHaveLength(2);
  // While the refresh runs, the shown entries stay and no loading line shows.
  expect(shownEntries()).toEqual(["entry-1"]);
  expect(visible(".entries .admin-state")).toEqual([]);
  await release();
  expect(shownEntries()).toEqual(["entry-2", "entry-1"]);
});

test("a timeline refresh keeps an open edit's unsaved text and the compose draft, and shows changes made elsewhere", async () => {
  const { state, fetch } = liveTimeline([second, entry]);
  await render("/admin/timeline", fetch);
  await typeInto(visible('[aria-label="new entry"]')[0] as HTMLTextAreaElement, "unsaved draft");
  await click(named("edit entry 1"));
  const box = () => visible('[aria-label="edit entry 1"]')[0] as HTMLTextAreaElement | undefined;
  expect(box()?.value).toBe("fixture markdown");
  await typeInto(box()!, "unsaved edit");
  state.entries = [third, { ...second, html: "<p>fixture changed</p>", edited_at: "2026-01-02T05:00:00Z" }, entry];
  await away();
  expect(shownEntries()).toEqual(["entry-3", "entry-2", "entry-1"]);
  expect(visible("#entry-2")[0].textContent).toContain("fixture changed");
  expect(box()?.value).toBe("unsaved edit");
  expect((visible('[aria-label="new entry"]')[0] as HTMLTextAreaElement).value).toBe("unsaved draft");
});

test("an entry deleted here while a timeline refresh runs stays deleted", async () => {
  const { fetch, hold } = liveTimeline([second, entry]);
  await render("/admin/timeline", fetch);
  const release = hold();
  await away();
  await click(named("delete entry 2"));
  await click(named("confirm delete entry 2"));
  expect(shownEntries()).toEqual(["entry-1"]);
  // The refresh was answered before the delete, so it still has entry 2.
  await release();
  expect(shownEntries()).toEqual(["entry-1"]);
});

test("an entry posted here while a timeline refresh runs stays on top, in order with the refreshed ones", async () => {
  const { state, fetch, hold } = liveTimeline([entry]);
  await render("/admin/timeline", fetch);
  state.entries = [second, entry];
  const release = hold();
  await away();
  state.posted = third;
  await typeInto(visible('[aria-label="new entry"]')[0] as HTMLTextAreaElement, "fixture third");
  await click(visible("button").find((b) => b.textContent?.startsWith("post"))!);
  expect(shownEntries()).toEqual(["entry-3", "entry-1"]);
  await release();
  expect(shownEntries()).toEqual(["entry-3", "entry-2", "entry-1"]);
});

test("an edit saved here while a timeline refresh runs is not reverted by the refresh", async () => {
  const { state, fetch, hold } = liveTimeline([entry]);
  await render("/admin/timeline", fetch);
  await click(named("edit entry 1"));
  const release = hold();
  await away();
  state.saved = { ...entry, html: "<p>fixture saved</p>", edited_at: "2026-01-03T00:00:00Z", edited_zone: "EST", body_markdown: "fixture saved" };
  await typeInto(visible('[aria-label="edit entry 1"]')[0] as HTMLTextAreaElement, "fixture saved");
  await click(named("save entry 1"));
  expect(visible("#entry-1")[0].textContent).toContain("fixture saved");
  await release();
  expect(visible("#entry-1")[0].textContent).toContain("fixture saved");
});

test("a failed timeline refresh keeps the entries and load more, and shows the error with a retry", async () => {
  const { state, fetch } = liveTimeline([second]);
  state.cursor = 2;
  await render("/admin/timeline", fetch);
  state.fail = true;
  await away();
  expect(shownEntries()).toEqual(["entry-2"]);
  const alerts = () => visible(".entries .admin-state [role='alert']");
  expect(alerts()).toHaveLength(1);
  expect(alerts()[0].textContent).not.toBe("");
  expect(visible("button").some((b) => b.textContent?.startsWith("load more"))).toBe(true);
  state.fail = false;
  await click(visible("button").find((b) => b.textContent?.startsWith("retry"))!);
  expect(alerts()).toHaveLength(0);
  expect(shownEntries()).toEqual(["entry-2"]);
});

test("when the profile fails on the first load, retry shows the list and load more", async () => {
  const { state, fetch } = liveTimeline([second]);
  state.cursor = 2;
  state.profileFail = true;
  await render("/admin/timeline", fetch);
  expect(visible(".entries .admin-state [role='alert']")).toHaveLength(1);
  state.profileFail = false;
  await click(button("retry")!);
  expect(visible(".entries .admin-state [role='alert']")).toHaveLength(0);
  expect(shownEntries()).toEqual(["entry-2"]);
  expect(button("load more")).toBeDefined();
});

test("a refresh past a gap keeps the older entries and an open edit, and load more fills the gap in order", async () => {
  const { state, fetch } = liveTimeline([at(11), at(10)]);
  state.cursor = 10;
  state.older[10] = { entries: [entry], next_cursor: null };
  await render("/admin/timeline", fetch);
  await click(button("load more")!);
  expect(shownEntries()).toEqual(["entry-11", "entry-10", "entry-1"]);
  expect(button("load more")).toBeUndefined();
  await click(named("edit entry 1"));
  await typeInto(visible('[aria-label="edit entry 1"]')[0] as HTMLTextAreaElement, "unsaved edit");
  // More than a page was posted elsewhere: the fresh first page ends above everything shown.
  [state.entries, state.cursor] = [[at(30), at(29)], 29];
  await away();
  expect(shownEntries()).toEqual(["entry-30", "entry-29", "entry-11", "entry-10", "entry-1"]);
  expect((visible('[aria-label="edit entry 1"]')[0] as HTMLTextAreaElement).value).toBe("unsaved edit");
  state.older[29] = { entries: [at(13), at(12), at(11)], next_cursor: 11 };
  state.older[11] = { entries: [at(10), entry], next_cursor: null };
  await click(button("load more")!);
  expect(shownEntries()).toEqual(["entry-30", "entry-29", "entry-13", "entry-12", "entry-11", "entry-10", "entry-1"]);
  await click(button("load more")!);
  expect(button("load more")).toBeUndefined();
  expect((visible('[aria-label="edit entry 1"]')[0] as HTMLTextAreaElement).value).toBe("unsaved edit");
});

test("a load more answered after a refresh found a gap keeps the gap loadable", async () => {
  const { state, fetch, hold } = liveTimeline([at(11), at(10)]);
  state.cursor = 10;
  state.older[10] = { entries: [entry], next_cursor: null };
  await render("/admin/timeline", fetch);
  const release = hold("more");
  await click(button("load more")!);
  [state.entries, state.cursor] = [[at(30), at(29)], 29];
  await away();
  await release();
  expect(shownEntries()).toEqual(["entry-30", "entry-29", "entry-11", "entry-10", "entry-1"]);
  state.older[29] = { entries: [at(12), at(11)], next_cursor: 11 };
  state.older[11] = { entries: [at(10), entry], next_cursor: null };
  await click(button("load more")!);
  expect(fetch.mock.calls.map(([url]) => url).filter((url) => url.startsWith("/api/timeline?"))).toEqual(["/api/timeline?before=10", "/api/timeline?before=29"]);
  expect(shownEntries()).toEqual(["entry-30", "entry-29", "entry-12", "entry-11", "entry-10", "entry-1"]);
  await click(button("load more")!);
  expect(button("load more")).toBeUndefined();
});

// Each overview request waits until the test answers it with a count.
function heldCounts() {
  const pending: ((n: number) => void)[] = [];
  const fetch = server({ count: () => new Promise((resolve) => pending.push((n) => resolve(ok({ entry_count: n })))) });
  const answer = async (i: number, n: number) => {
    await act(async () => pending[i](n));
    for (let j = 0; j < 3; j++) await flush();
  };
  return { fetch, pending, answer };
}

test("an older overview refresh that answers last does not replace the newer count", async () => {
  const { fetch, pending, answer } = heldCounts();
  await render("/admin", fetch);
  await answer(0, 1);
  const count = () => visible(".admin-links a")[0]?.textContent;
  expect(count()).toBe("timeline1 entry");
  await click(navLink("timeline"));
  await click(navLink("overview"));
  await click(navLink("timeline"));
  await click(navLink("overview"));
  expect(pending).toHaveLength(3);
  await answer(2, 2);
  expect(count()).toBe("timeline2 entries");
  await answer(1, 1);
  expect(count()).toBe("timeline2 entries");
});

test("a refresh that answers after logout writes nothing and logs no error", async () => {
  const error = vi.spyOn(console, "error");
  try {
    const { fetch, pending, answer } = heldCounts();
    await render("/admin", fetch);
    await answer(0, 1);
    await click(navLink("timeline"));
    await click(navLink("overview"));
    expect(pending).toHaveLength(2);
    await click(visible("button").find((b) => b.textContent?.startsWith("log out"))!);
    expect(visible("h2").map((h) => h.textContent)).toEqual(["sign in"]);
    await answer(1, 5);
    expect(document.querySelector(".admin-links")).toBeNull();
    expect(document.body.textContent).not.toContain("entries");
    expect(error).not.toHaveBeenCalled();
  } finally {
    error.mockRestore();
  }
});

test("attach images is the label right after its file input, which the focus ring rule needs", async () => {
  await render("/admin/timeline");
  const inputs = visible('.attachments input[type="file"]');
  expect(inputs).toHaveLength(1);
  for (const input of inputs) expect(input.matches(`.attachments input:has(+ label.button[for="${input.id}"])`)).toBe(true);
});

test("an empty timeline says nothing here yet under entries", async () => {
  await render("/admin/timeline", server({ entries: [] }));
  expect(visible("h2").map((h) => h.textContent)).toEqual(["new entry", "entries"]);
  const entries = visible("h2")[1].parentElement!;
  expect(entries.textContent).toContain("nothing here yet");
});

test("the shell shows the poster and log out; log out keeps the url and drops the pages", async () => {
  await render("/admin/timeline");
  expect(document.querySelector(".admin-session .identity")!.textContent).toBe("Ffixture name");
  expect(document.querySelector(".admin-session button")!.textContent).toMatch(/^log out/);
  const draft = visible('[aria-label="new entry"]')[0] as HTMLTextAreaElement;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(draft, "unsaved");
    draft.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await click([...document.querySelectorAll("button")].find((b) => b.textContent?.startsWith("log out"))!);
  expect(location.pathname).toBe("/admin/timeline");
  expect(h1s()).toEqual(["admin"]);
  expect(document.querySelector('[aria-label="new entry"]')).toBeNull();
});
