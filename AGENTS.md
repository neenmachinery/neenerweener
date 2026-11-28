# ween

Henry's personal website: a blog for his projects and miscellaneous thoughts.

## Writing rule (strict)

- All writing on the site is Henry's own. Agents never write, edit, rewrite, expand, summarize, or "polish" posts, the about text, bios, taglines, or any other prose shown to readers. Do not add placeholder or example posts with invented prose.
- This includes "small" fixes: do not correct typos, grammar, or tone in Henry's writing. If you see a problem, tell Henry and let him fix it.
- Allowed: short functional UI labels (for example "posts", "back", "no posts yet"), code, config, tests, and test fixtures that never ship as site content. When you add a new user-visible label, tell Henry in your report.

## What agents do

Everything else: the site, backend, frontend, styling, deployment, demos, tooling, and tests.

## Layout

- `posts/` - Henry's posts as Markdown in `<slug>.md` files. Each file starts with YAML frontmatter, for example `title: ...`, `date: 2026-03-28`, and optional `excerpt: ...` and `tags: [a, b]` (lowercased; the home page filters by `/?tag=<tag>`). Rendering: CommonMark plus tables and strikethrough, `$...$` / `$$...$$` math, raw HTML allowed, code blocks highlighted by Pygments on the server, ` ```mermaid ` blocks drawn in the browser.
- `posts/images/` - post images, served at `/images/<file>`. Write them as `![alt](/images/<file>)`; `![alt](/images/<file> "caption")` shows the caption below the image.
- `/timeline` - public timeline page backed by `/api/timeline`; `/admin` is reserved for the private admin interface.
- `drafts/` - local-only draft posts in `<slug>.md` files; YAML frontmatter is optional. Drafts are shown when `SHOW_DRAFTS=1`.
- `code/<project>/` - snapshots from `make code-sync`; never edit by hand; contents are Henry's. Shown at `/code/<project>/<path>` for linking from posts; there is no project index or nav link.
- `scripts/code_sync.py` - the snapshot script behind `make code-sync`.
- `backend/` - FastAPI app (`uv`). Serves posts at `/api/posts` and `/api/posts/{slug}`, the timeline at `/api/timeline`, code at `/api/code/{project}` and raw code files at `/code-raw/<project>/<path>`.
- Server-rendered pages: for `/`, `/timeline` and `/posts/<slug>`, the backend fills `index.html` with the page title, description and link-preview tags, the API data the page needs (`<script id="preload">`, read by `useApi`), and the first timeline or post markup.
- `frontend/` - React + Vite (`pnpm`). The backend serves the built `frontend/dist` on port 8000, in dev as in production.

## Adding an admin page

1. Add one row `{ path, label, Page }` to `frontend/src/adminPages.tsx` (the nav link and the document title `<label> · admin` come from it).
2. Add the page file `frontend/src/Admin<Name>.tsx`: a default export taking `AdminPageProps`, starting with `<h1 tabIndex={-1}>{label}</h1>`. Load data with the `send` prop (a 401 ends the session).
3. Add the section and label to `ADMIN_PAGES` in `backend/routes.py` and one `admin_pages` row to `frontend/src/route_cases.json`; tests fail until all three agree.
4. Optional: an authenticated interface under `/api/admin/` using `require_browser_read` or `require_browser_mutation`.
5. Nothing else: `pnpm build` (the `chunk-guard` plugin in `frontend/chunkGuard.ts`) fails if an admin module reaches the public entry or a page in `adminPages.tsx` is not its own lazy chunk. A new admin-only helper module goes in its `ADMIN` pattern.

## Commands

- Dev: `make dev`, then open http://localhost:8000 (backend with drafts plus `vite build --watch`; reload after a frontend save; Ctrl-C stops both)
- All checks: `make test`
- Backend: `cd backend && uv run fastapi dev app.py` (serves the last `pnpm build` on port 8000)
- Backend tests: `cd backend && uv run pytest`
- CLI tests: `cd cli && uv run --locked pytest -q`
- Frontend: `cd frontend && pnpm exec vite build --watch`
- Frontend build and type check: `cd frontend && pnpm build`
- Snapshot a project's committed files: `make code-sync PROJECT=~/path/to/repo [NAME=name]` (skips files over 1 MB, warns on personal info, refuses secret-looking lines; uncommitted changes are not included)
- Ween has no CI: run `make test` before opening a PR.

## Deploy

Railway builds the root `Dockerfile` on push to `main`. Production has no drafts; `drafts/` is excluded from the image and `SHOW_DRAFTS` is not set.

`RATE_LIMIT_KEY` must be exactly 32 ASCII characters; generate it with `openssl rand -hex 16`.
