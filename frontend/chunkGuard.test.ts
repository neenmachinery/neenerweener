import { expect, test } from "vitest";
import type { Rolldown } from "vite";
import { adminLeaks } from "./chunkGuard";

const page = "/app/src/AdminTimeline.tsx";

const chunk = (fileName: string, moduleIds: string[], imports: string[] = [], more: Partial<Rolldown.OutputChunk> = {}) =>
  ({ type: "chunk", fileName, moduleIds, imports, isEntry: false, isDynamicEntry: false, facadeModuleId: null, ...more }) as Rolldown.OutputChunk;

const bundle = (...chunks: Rolldown.OutputChunk[]) => Object.fromEntries(chunks.map((c) => [c.fileName, c])) as Rolldown.OutputBundle;

const lazyPage = chunk("AdminTimeline.js", [page], [], { isDynamicEntry: true, facadeModuleId: page });

test("a clean bundle passes", () => {
  const clean = bundle(chunk("index.js", ["/app/src/main.tsx", "/app/src/App.tsx"], ["shared.js"], { isEntry: true }), chunk("shared.js", ["/app/src/time.ts"]), lazyPage);
  expect(adminLeaks(clean, [page], () => [])).toEqual([]);
});

test("an admin module in a chunk the entry imports statically fails with its import chain", () => {
  const leaked = bundle(
    chunk("index.js", ["/app/src/main.tsx", "/app/src/App.tsx"], ["shared.js"], { isEntry: true }),
    chunk("shared.js", ["/app/src/time.ts"], ["deep.js"]),
    chunk("deep.js", ["/app/src/adminApi.ts"]),
    lazyPage,
  );
  expect(adminLeaks(leaked, [page], () => ["/app/src/App.tsx", "/app/src/AdminOverview.tsx"])).toEqual([
    "admin module src/adminApi.ts (imported by src/App.tsx) is in the public entry: index.js -> shared.js -> deep.js",
  ]);
});

test("an admin page that is not its own lazy chunk fails", () => {
  const merged = bundle(chunk("index.js", ["/app/src/main.tsx"], [], { isEntry: true }), chunk("admin.js", [page], [], { isDynamicEntry: true, facadeModuleId: "/app/src/Admin.tsx" }));
  expect(adminLeaks(merged, [page], () => [])).toEqual(["admin page src/AdminTimeline.tsx is not its own lazy chunk"]);
});
