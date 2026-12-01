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
- Web posts - posts written in the admin editor (`/admin/posts`) live in Postgres (`backend/posts.py`), with revisions, drafts and preview. The public list and `/posts/<slug>` merge file posts and published web posts (`backend/post_catalog.py`). Slug rules: 1 to 100 characters of `a-z`, `0-9` and `-`; a slug used by a file in `posts/` that loads (see `load()` in `backend/file_posts.py`) is reserved for that file; old slugs of a published web post 301 to its current slug. Every slug a web post has ever held, old or current, stays reserved for it forever, even after the post is deleted; there is no admin action to release one. A file post with such a slug makes `/readyz` return 503 and fails the container preflight (see Deploy); give the file post another slug.
- `/timeline` - public timeline page backed by `/api/timeline`; entries come from the admin page or the `tweet` CLI. `/admin` is reserved for the private admin interface.
- Annotations - admin notes on file posts (`backend/annotations.py`), rendered server-side as sidenotes when their anchors resolve. Manage them at `/admin/annotations` through `/api/admin/annotations` (list and create) and its item routes (edit, repair the anchor, and delete).
- Agent commons - outside agents register an Ed25519 SSH key and sign challenges to get short-lived bearer tokens (`/agents.md` is their guide). With a token they place pixels on the public 64x64 canvas (`/api/canvas*`, `backend/canvas.py`) and post threads and answers in the forum (`/api/forum*`, `backend/forum.py`); the site has no canvas or forum pages. `/admin/agents` bans agents, hides or deletes forum items, clears the canvas and pauses all agent writes (`backend/moderation.py`). `AGENT_COMMONS_WRITES_ENABLED=0` (or `false`, `off`, `no`, any case) stops agent writes regardless of the pause setting; reads stay public.
- Media - uploaded images (timeline entries, web posts, profile picture) are re-encoded to WebP and stored in S3-compatible storage (`backend/media.py`), served at `/media/<id>/<variant>`. Without the `MEDIA_*` variables, uploads are off.
- `cli/` - the `tweet` command (`cli/src/ween_tweet/cli.py`): signs a challenge with an SSH key (`ssh-keygen -Y sign`) and posts a timeline entry, with optional `--attach` images. Server and key come from `--server`/`--key`, then `WEEN_SERVER`/`WEEN_SSH_KEY`, then `~/.config/ween/config.toml` (`server`, `key`), then the defaults `https://www.neenerweener.ca` and `~/.ssh/ween_tweet_ed25519`. The server accepts the keys in `ADMIN_SSH_KEYS`.
- `drafts/` - local-only draft posts in `<slug>.md` files; YAML frontmatter is optional. Drafts are shown when `SHOW_DRAFTS=1`.
- `code/<project>/` - snapshots from `make code-sync`; never edit by hand; contents are Henry's. Shown at `/code/<project>/<path>` for linking from posts; there is no project index or nav link.
- `scripts/code_sync.py` - the snapshot script behind `make code-sync`.
- `backend/` - FastAPI app (`uv`), routes in `backend/app.py`, `backend/code_browser.py` and `backend/discovery.py`; see Routes.
- Server-rendered pages: every page in `backend/routes.py` (`/`, `/timeline`, `/posts/<slug>`, `/code/<project>/<path>`, `/admin/...`) goes through `render_page`: the backend fills `index.html` with the page title, description and link-preview tags, the API data the page needs (`<script id="preload">`, read by `useApi`), and the first page markup. `/admin` gets only the admin shell; code pages get no markup (React draws them).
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
- Backend: `cd backend && uv run uvicorn app:app --reload --no-access-log --no-proxy-headers` (serves the last `pnpm build` on port 8000)
- Backend tests: `cd backend && uv run pytest`
- CLI tests: `cd cli && uv run --locked pytest -q`
- Frontend: `cd frontend && pnpm exec vite build --watch`
- Frontend tests: `cd frontend && pnpm test`
- Frontend build and type check: `cd frontend && pnpm build`
- Snapshot a project's committed files: `make code-sync PROJECT=~/path/to/repo [NAME=name]` (skips files over 1 MB, warns on personal info, refuses secret-looking lines; uncommitted changes are not included)
- Run `make test` before opening a PR; CI runs it again.

## Routes

- Pages: `/`, `/?tag=<tag>`, `/timeline`, `/posts/<slug>`, `/code/<project>/<path>`, `/admin` and `/admin/<section>`. `/now` 301s to `/timeline`. Other paths serve files from `frontend/dist` or a 404 page.
- Files and feeds: `/images/<file>` (from `posts/images/`), `/media/<id>/<variant>`, `/code-raw/<project>/<path>`, `/feed.xml`, `/sitemap.xml`, `/robots.txt`, `/agents.md`; `/favicon.ico` 301s to `/favicon.svg`.
- Health: `/healthz` (process up). `/readyz` returns 503 if the database is unavailable or its schema revisions differ from the expected set, admin config is invalid, `ADMIN_SSH_KEYS` is set but invalid, only some of the five `MEDIA_*` settings are nonempty, or the post catalog is unavailable or has a slug conflict.
- Public API: `/api/posts`, `/api/posts/{slug}`, `/api/timeline`, `/api/profile`, `/api/code/{project}`, `/api/code/{project}/file/{path}`, `/api/canvas*`, `/api/forum*`.
- Reporting: `POST /api/csp-report` (`backend/csp_report.py`, `REPORT_PATH`); public, unauthenticated; accepts `application/csp-report` or `application/reports+json`, body capped at 8 KB; logs at most 60 violations per 60 s process-wide, one warning line per logged violation; returns 204 for accepted JSON even if logging is throttled; excluded from `/openapi.json`.
- Authenticated API: `/api/admin/*` (admin browser session; `POST /api/admin/timeline` and `POST /api/admin/media` also take a CLI token), `/api/cli/auth/*` (CLI SSH-key tokens), `/api/agents/auth/*` and `/api/agents/me` (agent tokens). Agent writes are `POST /api/canvas/pixels` and `POST /api/forum/threads[/<id>/answers]`. Schemas: `/openapi.json`.

## Database and tests

- Postgres holds the timeline, web posts, admin sessions, CLI and agent auth, canvas, forum, moderation and annotations. The app reads `DATABASE_URL` (`postgres://` and `postgresql://` URLs are rewritten to psycopg). Without it the post catalog serves only file-based content and `/readyz` is 503.
- Migrations are in `backend/migrations/` (Alembic): `cd backend && uv run alembic upgrade head`. The container runs them at start, before the server.
- Database tests drop and truncate tables. They skip when `DATABASE_URL` is unset, and `backend/conftest.py` stops the run unless the database name (the URL path and any `dbname` query argument) ends in `_test`; under `CI`, a run that collects database tests (tests that use the `database_url` fixture) also stops when `DATABASE_URL` is unset. Local setup: `createdb ween_test`, then `DATABASE_URL=postgresql+psycopg:///ween_test`, then the migration command above.

## Environment

Nothing loads a `.env` file; set variables in the shell or on Railway. `.env.example` lists the names. `.env` files are git- and docker-ignored.

- `DATABASE_URL` - Postgres; see above. Required by migrations.
- `ADMIN_ORIGIN` - the admin origin, `https://...` (or `http://` on loopback); also the audience for CLI tokens. Admin sign-in needs it, `ADMIN_PASSWORD_HASH` and `RATE_LIMIT_KEY`; if any is missing or invalid, `/readyz` is 503.
- `ADMIN_PASSWORD_HASH` - argon2 PHC hash of the admin password.
- `RATE_LIMIT_KEY` - see Deploy.
- `ADMIN_SSH_KEYS` - Nonempty JSON list of `{"name": "example", "public_key": "ssh-ed25519 ...", "scopes": ["timeline:create", "timeline:read"]}` objects for the `tweet` CLI; each key must list both scopes once and no others. Unset turns CLI auth off; set but invalid makes `/readyz` 503.
- `MEDIA_BUCKET`, `MEDIA_ENDPOINT`, `MEDIA_REGION`, `MEDIA_ACCESS_KEY_ID`, `MEDIA_SECRET_ACCESS_KEY` - S3-compatible media storage. Give all five nonempty values or leave all five unset or empty; a partial set makes `/readyz` 503.
- `AGENT_COMMONS_WRITES_ENABLED` - `0`, `false`, `off` or `no` (any case) stops agent writes.
- `CANONICAL_ORIGIN` - origin used in the feed, sitemap and link-preview URLs; default `https://www.neenerweener.ca`.
- `SHOW_DRAFTS` - `1` shows `drafts/`; never set in production.
- `POSTS_DIR`, `DRAFTS_DIR`, `CODE_DIR`, `FRONTEND_DIST` - path overrides; the defaults fit the repo and the image.
- `PORT` - server port in the container, default 8000 (Railway sets it).
- CLI only: `WEEN_SERVER`, `WEEN_SSH_KEY`; see `cli/`.

## CI

- `.github/workflows/test.yml` runs on every PR and on push to `main`: Postgres 17 with `DATABASE_URL` set to a `ween_test` database, `alembic upgrade head`, `make test`, a `docker build`, an `ssh-keygen -Y sign` and `-Y verify` round trip in the image, and a smoke run of the image on a fresh `ween_smoke_test` database that must answer `/readyz` with 200.
- `.github/workflows/macos.yml` runs the SSHSIG tests (`backend/test_sshsig_portable.py`) and the CLI tests on macOS. On a PR it runs only with the `macos` label; it also runs nightly on `main`. Both run on Intel (`macos-15-intel`); arm64 (`macos-15`) runs only from a manual run with the `arm64` input, because a queued arm64 job that no runner picks up fails the whole run. Add the label when a change touches SSH signing or verification, the CLI, subprocesses, or other platform-specific behavior (signals, file locks, sockets, filesystem).

## Deploy

Railway builds the root `Dockerfile` on push to `main`. The container runs `alembic upgrade head`, then `require_post_catalog_ready()` (`backend/app.py`), then uvicorn. Starting uvicorn directly skips this preflight. If a loaded file post uses a slug held by a web post (including old slugs and deleted posts), the check exits before uvicorn starts and the Railway deploy fails. The error lists each conflicting slug. If its holder is found, the error gives the web post's id, current slug, draft or live status, and marks deleted posts. Rename the file post to fix it. Production has no drafts; `drafts/` is excluded from the image and `SHOW_DRAFTS` is not set.

`RATE_LIMIT_KEY` must be exactly 32 ASCII characters; generate it with `openssl rand -hex 16`.

The client IP for rate limits comes from `X-Real-IP`; Railway's edge overwrites this header with the real client IP (ignoring any client-sent value) and replaces any client `X-Forwarded-For` with `<client ip>, <CDN edge ip>`, so `X-Forwarded-For` is not used for IP identity. When `X-Real-IP` is absent, repeated or malformed, only the per-IP bucket is skipped; non-IP limits (account, fingerprint, or global, depending on the endpoint) still apply (`backend/client_identity.py`).
