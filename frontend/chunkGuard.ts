import type { Plugin, Rolldown } from "vite";

// Admin-only modules: every src/Admin*.tsx plus the editor code only admin pages use. They are lazy chunks for
// signed-in admins and must never load with the public site.
const ADMIN = /\/src\/(Admin\w*|PostAnnotationAdmin|adminApi|adminPages|EntryEditor|TimelineComposer|attachments|postPreview|previewFrame|postPaste|textEdit)\.tsx?$/;

const short = (id: string) => id.replace(/^.*\/src\//, "src/");

// Problems in a built bundle: an admin module (or admin page) in a chunk the entry loads through static imports,
// named with the import chain from the entry; or an admin page that is not its own lazy chunk.
export function adminLeaks(bundle: Rolldown.OutputBundle, pages: string[], importers: (id: string) => string[]): string[] {
  const chunks = Object.values(bundle).filter((c): c is Rolldown.OutputChunk => c.type === "chunk");
  const isAdmin = (id: string) => ADMIN.test(id) || pages.includes(id);
  const problems: string[] = [];
  for (const entry of chunks.filter((c) => c.isEntry)) {
    // Every chunk the entry loads through static imports, with the chunk that imports it (a Map iterates added keys).
    const via = new Map<string, string | null>([[entry.fileName, null]]);
    for (const file of via.keys()) {
      for (const next of (bundle[file] as Rolldown.OutputChunk).imports) if (!via.has(next)) via.set(next, file);
    }
    const reached = [...via.keys()].map((file) => bundle[file] as Rolldown.OutputChunk);
    const loaded = new Set(reached.flatMap((c) => c.moduleIds));
    for (const chunk of reached) {
      for (const id of chunk.moduleIds.filter(isAdmin)) {
        const chain: string[] = [];
        for (let f: string | null | undefined = chunk.fileName; f; f = via.get(f)) chain.unshift(f);
        const by = importers(id).filter((i) => loaded.has(i)).map(short).join(", ");
        problems.push(`admin module ${short(id)} (imported by ${by || "?"}) is in the public entry: ${chain.join(" -> ")}`);
      }
    }
  }
  for (const page of pages) {
    if (!chunks.some((c) => c.isDynamicEntry && c.facadeModuleId === page)) {
      problems.push(`admin page ${short(page)} is not its own lazy chunk`);
    }
  }
  return problems;
}

// Fails the production build when admin code leaks into the public entry. The admin pages are the modules
// adminPages.tsx imports lazily, so a new page is checked without listing it here.
export function chunkGuard(): Plugin {
  return {
    name: "chunk-guard",
    apply: "build",
    generateBundle(_, bundle) {
      const list = [...this.getModuleIds()].find((id) => id.endsWith("/src/adminPages.tsx"));
      const pages = list ? (this.getModuleInfo(list)?.dynamicallyImportedIds ?? []) : [];
      if (!list || !pages.length) this.error("chunk-guard: no admin pages found in src/adminPages.tsx");
      const postEditor = list.replace(/adminPages\.tsx$/, "PostAnnotationAdmin.tsx");
      const problems = adminLeaks(bundle, [...pages, postEditor], (id) => this.getModuleInfo(id)?.importers ?? []);
      if (problems.length) this.error(`chunk-guard:\n${problems.join("\n")}`);
    },
  };
}
