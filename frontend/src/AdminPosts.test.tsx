// @vitest-environment jsdom
// The post editor while a pasted image uploads: delete, restore and reload wait for it, so its markdown never lands in
// a deleted post or in text the server has since replaced. And its preview when a preview chunk is gone (an old page
// after a deploy): only a reload recovers.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, test, vi } from "vitest";
import type { Result } from "./adminApi";
import AdminPosts from "./AdminPosts";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// The preview shell loads for real unless a test makes its chunk fail.
const chunk = vi.hoisted(() => ({ gone: false }));
vi.mock("./postPreview", async (load) => {
  const real = await load<typeof import("./postPreview")>();
  return {
    ...real,
    previewShell: () =>
      chunk.gone ? Promise.reject(new TypeError("Failed to fetch dynamically imported module")) : real.previewShell(),
  };
});

let root: Root | undefined;
afterEach(() => {
  chunk.gone = false;
  act(() => root?.unmount());
  root = undefined;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const post = {
  id: 1,
  title: "fixture title",
  slug: "fixture",
  body_markdown: "fixture body",
  excerpt: null,
  status: "draft",
  published_on: null,
  version: 3,
  deleted_at: null,
  tags: [],
};
const revision = { id: 7, version: 2, title: "fixture title", status: "draft", recorded_at: "2026-01-01T00:00:00Z" };
const IMAGE = "![](/media/m1/lg.webp)";

const ok = <T,>(data: T): Result<T> => ({ ok: true, data });
const bad = (status: number, message: string): Result<never> => ({ ok: false, status, message });
const flush = () => act(async () => await new Promise((resolve) => setTimeout(resolve, 0)));

// The upload answers only when the test says so; every other request answers at once.
function server() {
  const calls: { method: string; url: string }[] = [];
  let answer: (r: Result<unknown>) => void = () => {};
  const send = vi.fn(async (method: string, url: string) => {
    calls.push({ method, url });
    if (method === "GET" && url === "/api/admin/posts") return ok([post]);
    if (method === "GET" && url === "/api/admin/posts/1/revisions") return ok([revision]);
    if (method === "POST" && url === "/api/admin/media") return new Promise<Result<unknown>>((resolve) => (answer = resolve));
    if (method === "PATCH" && url === "/api/admin/posts/1") return bad(409, "fixture conflict");
    if (method === "DELETE" && url === "/api/admin/posts/1") return ok({ ...post, version: 4, deleted_at: "2026-01-02T00:00:00Z" });
    if (method === "POST" && url === "/api/admin/posts/1/revisions/7/restore") return ok({ ...post, version: 4, body_markdown: "fixture restored" });
    if (method === "GET" && url === "/api/admin/posts/1") return ok({ ...post, version: 4, body_markdown: "fixture reloaded" });
    return bad(404, "fixture not found");
  });
  const sent = (method: string, url: string) => calls.filter((c) => c.method === method && c.url === url);
  const finishUpload = async () => {
    await act(async () => answer(ok({ id: "m1", width: 4, height: 3 })));
    for (let i = 0; i < 4; i++) await flush(); // the data: URL for the preview is read before the markdown goes in
  };
  return { send, sent, finishUpload };
}

async function open(s: ReturnType<typeof server>) {
  vi.stubGlobal("confirm", vi.fn(() => true));
  // jsdom has no execCommand; replaceText then sets the value directly.
  Object.defineProperty(document, "execCommand", { value: () => false, configurable: true });
  document.body.innerHTML = `<div id="root"></div>`;
  await act(async () => {
    root = createRoot(document.getElementById("root")!);
    root.render(
      <AdminPosts send={s.send as never} expire={() => {}} profile={null} loadProfile={async () => bad(500, "x")} setProfile={() => {}} active />,
    );
  });
  await flush();
  await click("fixture title");
  await flush();
}

// A Button shows its label or busy label in a span; the tab buttons hold plain text.
const shown = (b: HTMLButtonElement) =>
  b.getAttribute("aria-label") ?? b.querySelector("span:not([hidden])")?.textContent ?? b.textContent;
const button = (label: string) => [...document.querySelectorAll("button")].find((b) => shown(b) === label)!;
const click = async (label: string) => {
  await act(async () => button(label).click());
  await flush();
};
const textarea = () => document.querySelector<HTMLTextAreaElement>("textarea.markdown")!;
const uploadStatus = () => document.querySelector(".post-body [role=status]")!.textContent;
const paste = () =>
  act(() => {
    const file = new File([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], "fixture.png", { type: "image/png" });
    const e = new Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(e, "clipboardData", { value: { files: [file], types: ["Files"] } });
    textarea().dispatchEvent(e);
  });

test("delete waits for an image that is uploading, so the image never goes into a deleted post", async () => {
  const s = server();
  await open(s);
  await click("delete");
  await paste();
  expect(s.sent("POST", "/api/admin/media")).toHaveLength(1);
  expect(uploadStatus()).toBe("uploading");
  expect(button("confirm delete").getAttribute("aria-disabled")).toBe("true");
  await click("confirm delete");
  expect(s.sent("DELETE", "/api/admin/posts/1")).toEqual([]);

  await s.finishUpload();
  expect(textarea().value).toContain(IMAGE);
  expect(textarea().readOnly).toBe(false);
  expect(button("confirm delete").getAttribute("aria-disabled")).toBe("false");
});

test("delete is off while an image uploads", async () => {
  const s = server();
  await open(s);
  await paste();
  expect(button("delete").getAttribute("aria-disabled")).toBe("true");
  await click("delete");
  expect(button("confirm delete")).toBeUndefined();
  await s.finishUpload();
  expect(textarea().value).toContain(IMAGE);
  expect(button("delete").getAttribute("aria-disabled")).toBe("false");
});

test("restore waits for an image that is uploading, so the image never goes into the restored text", async () => {
  const s = server();
  await open(s);
  await paste();
  expect(uploadStatus()).toBe("uploading");
  expect(button("restore revision 7").getAttribute("aria-disabled")).toBe("true");
  await click("restore revision 7");
  expect(s.sent("POST", "/api/admin/posts/1/revisions/7/restore")).toEqual([]);

  await s.finishUpload();
  expect(textarea().value).toContain("fixture body");
  expect(textarea().value).toContain(IMAGE);
  expect(button("restore revision 7").getAttribute("aria-disabled")).toBe("false");
});

test("reload after a conflict waits for an image that is uploading", async () => {
  const s = server();
  await open(s);
  await click("publish");
  expect(s.sent("PATCH", "/api/admin/posts/1")).toHaveLength(1);
  await paste();
  expect(uploadStatus()).toBe("uploading");
  expect(button("reload").getAttribute("aria-disabled")).toBe("true");
  await click("reload");
  expect(s.sent("GET", "/api/admin/posts/1")).toEqual([]);

  await s.finishUpload();
  expect(textarea().value).toContain("fixture body");
  expect(textarea().value).toContain(IMAGE);
  expect(button("reload").getAttribute("aria-disabled")).toBe("false");
});

test("delete, restore and reload stay off after the upload answers, until the image markdown is in", async () => {
  // The browser reads the image for its preview after the upload answers; hold that read open.
  const reads: (() => void)[] = [];
  vi.stubGlobal(
    "FileReader",
    class {
      result: string | null = null;
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      readAsDataURL() {
        reads.push(() => {
          this.result = "data:image/png;base64,iVBO";
          this.onload?.();
        });
      }
    },
  );
  const s = server();
  await open(s);
  await click("publish");
  await click("delete");
  await paste();
  await s.finishUpload();
  expect(reads).toHaveLength(1);
  expect(textarea().value).not.toContain(IMAGE);
  for (const label of ["confirm delete", "restore revision 7", "reload"]) {
    expect(button(label).getAttribute("aria-disabled"), label).toBe("true");
    await click(label);
  }
  expect(s.sent("DELETE", "/api/admin/posts/1")).toEqual([]);
  expect(s.sent("POST", "/api/admin/posts/1/revisions/7/restore")).toEqual([]);
  expect(s.sent("GET", "/api/admin/posts/1")).toEqual([]);

  await act(async () => reads[0]());
  await flush();
  expect(textarea().value).toContain("fixture body");
  expect(textarea().value).toContain(IMAGE);
  expect(button("confirm delete").getAttribute("aria-disabled")).toBe("false");
});

test("a preview shell that fails to load offers a page reload, not a retry that cannot recover", async () => {
  chunk.gone = true;
  vi.spyOn(console, "error").mockImplementation(() => {});
  const send = vi.fn(async (_method: string, url: string) =>
    url === "/api/admin/posts" ? ok([]) : ok({ html: "<p>x</p>", images: [], blocks: 1 }),
  );
  // jsdom's location.reload is unforgeable; a stand-in location records the call.
  const reload = vi.fn();
  vi.stubGlobal("location", { ...location, reload });
  document.body.innerHTML = `<div id="root"></div>`;
  await act(async () => {
    root = createRoot(document.getElementById("root")!);
    root.render(<AdminPosts send={send as never} active expire={() => {}} profile={null} loadProfile={vi.fn()} setProfile={() => {}} />);
  });
  await flush();
  await click("new post");
  await click("preview");

  expect(document.querySelector(".preview [role=alert]")?.textContent).toBe("something went wrong");
  expect(button("retry")).toBeUndefined();
  act(() => button("reload").click());
  expect(reload).toHaveBeenCalledOnce();
});
