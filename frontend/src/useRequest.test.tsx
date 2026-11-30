// @vitest-environment jsdom
// useRequest when fn rejects: a superseded call or one after unmount never settles (so no unhandled rejection reaches
// the caller), and only the current call's rejection reaches it.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, test } from "vitest";
import { useRequest } from "./useRequest";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

type Run = ReturnType<typeof useRequest>["run"];
let root: Root | undefined;

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
});

function mount(policy: "submit" | "load", probe: { busy?: boolean } = {}) {
  let run!: Run;
  function Probe() {
    const r = useRequest(policy);
    run = r.run;
    probe.busy = r.busy;
    return null;
  }
  const el = document.createElement("div");
  act(() => {
    root = createRoot(el);
    root.render(<Probe />);
  });
  return () => run;
}

function deferred() {
  let reject!: (e: unknown) => void;
  const promise = new Promise<string>((_, no) => (reject = no));
  return { promise, reject };
}

// "settled" once the promise resolves or rejects, else "pending" after a few macrotasks.
async function outcome(p: Promise<unknown>) {
  let state = "pending";
  p.then(() => (state = "resolved"), () => (state = "rejected"));
  for (let i = 0; i < 5; i++) await act(async () => await new Promise((r) => setTimeout(r, 0)));
  return state;
}

test("a superseded call whose fn rejects never settles; the current call's rejection reaches the caller", async () => {
  const run = mount("load");
  const old = deferred();
  const stale = run()(() => old.promise);
  const latest = deferred();
  const current = run()(() => latest.promise);
  old.reject(new Error("chunk load failed"));
  // Without the catch in run, the stale call rethrows: it settles as rejected (an unhandled rejection in the caller).
  expect(await outcome(stale)).toBe("pending");
  latest.reject(new Error("current failure"));
  await expect(current).rejects.toThrow("current failure");
});

test("a call whose fn rejects after unmount never settles", async () => {
  const run = mount("submit");
  const d = deferred();
  const call = run()(() => d.promise);
  act(() => root?.unmount());
  root = undefined;
  d.reject(new Error("chunk load failed"));
  expect(await outcome(call)).toBe("pending");
});

test("a current submit call whose fn rejects clears busy, and the next run calls its fn", async () => {
  const probe: { busy?: boolean } = {};
  const run = mount("submit", probe);
  const d = deferred();
  let call!: Promise<string>;
  act(() => {
    call = run()(() => d.promise);
  });
  expect(probe.busy).toBe(true);
  d.reject(new Error("chunk load failed"));
  await act(async () => await expect(call).rejects.toThrow("chunk load failed"));
  expect(probe.busy).toBe(false);
  let called = false;
  await act(async () => {
    await run()(async () => {
      called = true;
      return "ok";
    });
  });
  expect(called).toBe(true);
});
