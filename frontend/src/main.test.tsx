// @vitest-environment jsdom
import { afterEach, expect, test, vi } from "vitest";

// act() rethrows every uncaught render error, so let React schedule the render as in the browser.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;

let rendered = false;

afterEach(() => {
  vi.resetModules();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.documentElement.classList.remove("js");
  rendered = false;
});

async function bootThrowingApp(beforeThrow = () => {}) {
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.doMock("./App", () => ({
    default: () => {
      rendered = true;
      beforeThrow();
      throw new Error("render failed");
    },
  }));
  document.documentElement.classList.add("js");
  document.body.innerHTML = '<div id="root"><main><h1>server page</h1></main></div>';
  await import("./main");
  await vi.waitFor(() => expect(rendered).toBe(true));
  await new Promise((resolve) => setTimeout(resolve, 0));
}

test("a render error keeps the server markup in #root", async () => {
  await bootThrowingApp();
  expect(document.getElementById("root")!.innerHTML).toBe("<main><h1>server page</h1></main>");
  // The restored markup is the no-JS page, so its no-JS fallbacks must show again.
  expect(document.documentElement.classList.contains("js")).toBe(false);
});

test("a render error after a client-side navigation reloads the new URL", async () => {
  const reload = vi.fn();
  const fakeLocation = { pathname: "/", search: "", reload };
  vi.stubGlobal("location", fakeLocation);
  await bootThrowingApp(() => {
    fakeLocation.pathname = "/timeline";
  });
  expect(reload).toHaveBeenCalledOnce();
});
