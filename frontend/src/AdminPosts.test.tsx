// @vitest-environment jsdom
// The post editor's preview when a preview chunk is gone (an old page after a deploy): only a reload recovers.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, test, vi } from "vitest";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("./postPreview", () => ({
  previewShell: () => Promise.reject(new TypeError("Failed to fetch dynamically imported module")),
  previewHtml: () => Promise.resolve({ html: "", images: [] }),
}));

let root: Root | undefined;
afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  document.body.innerHTML = "";
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const flush = () => act(async () => await new Promise((resolve) => setTimeout(resolve, 0)));
// A Button holds its label and busy label; the shown one is the label that is not hidden.
const button = (name: string) =>
  [...document.querySelectorAll("button")].find((b) => [...b.childNodes].some((n) => n.textContent === name && !(n as HTMLElement).hidden));

test("a preview shell that fails to load offers a page reload, not a retry that cannot recover", async () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  const send = vi.fn(async (_method: string, url: string) =>
    url === "/api/admin/posts" ? { ok: true, data: [] } : { ok: true, data: { html: "<p>x</p>", images: [], blocks: 1 } },
  );
  // jsdom's location.reload is unforgeable; a stand-in location records the call.
  const reload = vi.fn();
  vi.stubGlobal("location", { ...location, reload });
  const { default: AdminPosts } = await import("./AdminPosts");
  const el = document.body.appendChild(document.createElement("div"));
  root = createRoot(el);
  act(() =>
    root!.render(
      <AdminPosts send={send as never} active expire={() => {}} profile={null} loadProfile={vi.fn()} setProfile={() => {}} />,
    ),
  );
  await flush();
  act(() => button("new post")!.click());
  act(() => button("preview")!.click());
  await flush();

  expect(document.querySelector(".preview [role=alert]")?.textContent).toBe("something went wrong");
  expect(button("retry")).toBeUndefined();
  act(() => button("reload")!.click());
  expect(reload).toHaveBeenCalledOnce();
});
