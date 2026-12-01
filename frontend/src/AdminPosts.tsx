import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { compact } from "./App";
import type { Result, Uploaded } from "./adminApi";
import type { AdminPageProps } from "./adminPages";
import { Button, type Send } from "./EntryEditor";
import { imageFiles, imageMarkdown, insertAt, type Spot } from "./postPaste";
import { type Preview as Rendered, previewHtml, previewShell } from "./postPreview";
import { replaceText } from "./textEdit";
import type { Control, FrameEdit, FrameImage, FrameReady, FrameRender } from "./previewFrame";
import { useRequest } from "./useRequest";

// Web posts (in the database, beside the read-only posts/ files): the list, then one post's editor with raw/preview,
// draft/live, delete and history. The server owns every rule; its errors show inline.

type Post = {
  id: number;
  title: string;
  slug: string;
  body_markdown: string;
  excerpt: string | null;
  status: "draft" | "live";
  published_on: string | null;
  version: number;
  deleted_at: string | null;
  tags: string[];
};
type Revision = { id: number; version: number; title: string; status: "draft" | "live"; recorded_at: string };

const DISCARD = "discard unsaved changes?";

export default function AdminPosts({ send, active }: AdminPageProps) {
  const [posts, setPosts] = useState<Post[]>([]);
  const [list, setList] = useState<"loading" | "ok" | "failed">("loading");
  const [error, setError] = useState("");
  const [open, setOpen] = useState<Post | "new" | null>(null);
  const { run } = useRequest("load");
  const heading = useRef<HTMLHeadingElement>(null);

  // quiet: a refresh keeps the shown list until the new one arrives.
  const load = async (quiet = false) => {
    if (!quiet) setList("loading");
    const r = await run((signal) => send<Post[]>("GET", "/api/admin/posts", undefined, signal));
    if (r.ok) setPosts(r.data);
    else if (r.status === 401) return;
    setError(r.ok ? "" : r.message);
    setList(r.ok ? "ok" : "failed");
  };
  // Each time the page is shown, since another tab may have changed the posts.
  useEffect(() => {
    if (active) load(list === "ok");
  }, [active]);

  const saved = (post: Post) => setPosts((prev) => [post, ...prev.filter((p) => p.id !== post.id)]);
  const close = () => {
    setOpen(null);
    heading.current?.focus();
  };

  return (
    <>
      <h1 tabIndex={-1} ref={heading}>
        posts
      </h1>
      {open !== null ? (
        <PostEditor key={open === "new" ? "new" : open.id} start={open === "new" ? null : open} send={send} onSaved={saved} onClose={close} />
      ) : (
        <section className="admin-section">
          <div className="admin-row">
            <Button onClick={() => setOpen("new")} label="new post" />
          </div>
          {list === "loading" && <p className="admin-state muted">loading</p>}
          {list === "failed" && (
            <div className="admin-state admin-row">
              <p className="error" role="alert">
                {error}
              </p>
              <Button onClick={() => load()} label="retry" />
            </div>
          )}
          {list === "ok" && posts.length === 0 && <p className="admin-state muted">nothing here yet</p>}
          {posts.length > 0 && (
            <ul className="admin-links">
              {posts.map((p) => (
                <li key={p.id}>
                  <button type="button" onClick={() => setOpen(p)}>
                    <span className="label">{p.title}</span>
                    <span className="muted">
                      {[stateOf(p), p.published_on, `/posts/${p.slug}`].filter(Boolean).join(" · ")}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>
      )}
    </>
  );
}

const dataUrl = (file: File) =>
  new Promise<string>((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => resolve("");
    reader.readAsDataURL(file);
  });

const stateOf = (p: Post) => (p.deleted_at ? "deleted" : p.status);

type Fields = { title: string; slug: string; published_on: string; excerpt: string; tags: string; body: string };
const fieldsOf = (p: Post | null): Fields => ({
  title: p?.title ?? "",
  slug: p?.slug ?? "",
  published_on: p?.published_on ?? "",
  excerpt: p?.excerpt ?? "",
  tags: p?.tags.join(", ") ?? "",
  body: p?.body_markdown ?? "",
});
const payload = (f: Fields) => ({
  title: f.title,
  slug: f.slug,
  body_markdown: f.body,
  excerpt: f.excerpt || null,
  tags: f.tags.split(","),
  published_on: f.published_on || null,
});

function PostEditor({ start, send, onSaved, onClose }: { start: Post | null; send: Send; onSaved: (p: Post) => void; onClose: () => void }) {
  const [post, setPost] = useState(start);
  const [fields, setFields] = useState(() => fieldsOf(start));
  const [mode, setMode] = useState<"raw" | "preview">("raw");
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [status, setStatus] = useState("");
  // Save, publish, unpublish, delete, restore and reload: one request at a time for this post.
  const { run, busy } = useRequest("submit");
  const confirmButton = useRef<HTMLButtonElement>(null);
  const deleteButton = useRef<HTMLButtonElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const markdown = useRef<HTMLTextAreaElement>(null);
  const [uploading, setUploading] = useState(0);
  const [uploadError, setUploadError] = useState("");
  // Uploads end with the editor: an image that answers after it closed never inserts anything.
  const life = useRef<AbortController>(null!);
  useEffect(() => {
    life.current = new AbortController();
    return () => life.current.abort();
  }, []);
  const caret = useRef<number | null>(null);
  // Pasted images by media id, as data: URLs for the preview until a saved post makes /media serve them.
  const local = useRef(new Map<string, string>());
  useLayoutEffect(() => {
    const el = markdown.current;
    if (caret.current === null || !el) return;
    // Back to the textarea after the images, unless Henry has moved on to another field meanwhile.
    if (!el.inert && (document.activeElement === el || document.activeElement === document.body)) {
      el.focus();
      el.setSelectionRange(caret.current, caret.current);
    }
    caret.current = null;
  }, [fields.body]);

  const dirty = JSON.stringify(fields) !== JSON.stringify(fieldsOf(post));
  const deleted = !!post?.deleted_at;
  // The browser asks before a reload or a closed tab drops unsaved text.
  useEffect(() => {
    if (!dirty) return;
    const ask = (e: BeforeUnloadEvent) => e.preventDefault();
    addEventListener("beforeunload", ask);
    return () => removeEventListener("beforeunload", ask);
  }, [dirty]);
  useEffect(() => {
    if (confirming) confirmButton.current?.focus();
  }, [confirming]);
  // A new or opened post: the list button that had focus is gone.
  useEffect(() => title.current?.focus(), []);
  const cancelDelete = () => {
    setConfirming(false);
    setTimeout(() => deleteButton.current?.focus()); // after the delete button is back
  };

  const set = (key: keyof Fields) => (e: { target: { value: string } }) => {
    setFields((f) => ({ ...f, [key]: e.target.value }));
    setStatus("");
    if (!conflict) setError(""); // a conflict's message stays beside its reload button
  };

  // The server owns every field rule ("invalid slug", "live post needs title and body", ...); its message shows inline.
  // Every request here answers with the post; a 409 (changed in another tab) keeps the fields as typed and offers reload.
  const call = async (request: (signal: AbortSignal) => Promise<Result<Post>>, message: string) => {
    const r = await run((signal) => {
      setError("");
      setConflict(false);
      setStatus("");
      return request(signal);
    });
    if (!r.ok) {
      if (r.status === 401) return; // the shell asks to log in again; the fields stay as they are
      setError(r.status === 404 ? "post not found" : r.message);
      setConflict(r.status === 409);
      return;
    }
    setPost(r.data);
    setFields(fieldsOf(r.data));
    onSaved(r.data);
    setStatus(message);
  };

  // A new post is created as a draft first; publishing it is then a second request.
  const save = (next: "draft" | "live", message: string) =>
    call(async (signal) => {
      let current = post;
      if (!current) {
        const created = await send<Post>("POST", "/api/admin/posts", payload(fields), signal);
        if (!created.ok || next === "draft") return created;
        current = created.data;
        if (!signal.aborted) {
          setPost(current);
          onSaved(current);
        }
      }
      return send<Post>("PATCH", `/api/admin/posts/${current.id}`, { ...payload(fields), status: next, version: current.version }, signal);
    }, message);

  const remove = async () => {
    await call((signal) => send<Post>("DELETE", `/api/admin/posts/${post!.id}`, { version: post!.version }, signal), "deleted");
    setConfirming(false);
    title.current?.focus(); // the delete buttons are gone
  };
  const restore = (revision: Revision) =>
    (!dirty || confirm(DISCARD)) &&
    call(
      (signal) => send<Post>("POST", `/api/admin/posts/${post!.id}/revisions/${revision.id}/restore`, { version: post!.version }, signal),
      "restored",
    );
  const reload = () =>
    (!dirty || confirm(DISCARD)) &&
    call((signal) => send<Post>("GET", `/api/admin/posts/${post!.id}`, undefined, signal), "");
  const back = () => (!dirty || confirm(DISCARD)) && onClose();

  // Pasted or dropped images: each uploads through the media pipeline, then all that succeeded go in, in order, where
  // the text was when they came. A failed one shows its error and the text stays as it is.
  const addImages = async (files: File[], el: HTMLTextAreaElement) => {
    const spot: Spot = { text: el.value, start: el.selectionStart, end: el.selectionEnd };
    const { signal } = life.current;
    setUploading((n) => n + 1);
    setUploadError("");
    // The count stays up until the markdown is in, so delete, restore and reload stay off for the whole upload.
    try {
      const results = await Promise.all(files.map((file) => send<Uploaded>("POST", "/api/admin/media", file, signal)));
      if (signal.aborted) return;
      const failed = results.find((r) => !r.ok);
      if (failed && !failed.ok && failed.status !== 401) setUploadError(failed.message);
      const ids = results.flatMap((r) => (r.ok ? [r.data.id] : []));
      const urls = await Promise.all(files.map((file, i) => (results[i].ok ? dataUrl(file) : "")));
      if (signal.aborted) return;
      results.forEach((r, i) => r.ok && local.current.set(r.data.id, urls[i]));
      if (!ids.length || !markdown.current) return;
      const done = insertAt(markdown.current.value, spot, ids.map(imageMarkdown).join("\n\n"));
      caret.current = done.caret;
      writeBody(done.text);
    } finally {
      if (!signal.aborted) setUploading((n) => n - 1);
    }
  };
  // Every text change the editor makes itself goes through here, so Cmd+Z undoes it like typing.
  const writeBody = (next: string) => {
    const el = markdown.current;
    if (!el) return;
    replaceText(el, next);
    setFields((f) => ({ ...f, body: el.value }));
    setStatus("");
  };
  const takeImages = (e: React.ClipboardEvent<HTMLTextAreaElement> | React.DragEvent<HTMLTextAreaElement>) => {
    const data = "clipboardData" in e ? e.clipboardData : e.dataTransfer;
    const files = imageFiles(data);
    // A dropped file that is not an image is refused too, so the browser does not open it in place of the editor.
    if (files.length || (e.type === "drop" && data?.types.includes("Files"))) e.preventDefault();
    if (files.length && !busy && !deleted) addImages(files, e.currentTarget);
  };

  // Not while an image uploads: the saved post would replace the text before its markdown goes in.
  const canSave = uploading === 0 && !deleted;
  // Delete, restore and reload replace the text too (a deleted post's is read-only): they also wait for the upload.
  const held = busy || uploading > 0;
  const live = post?.status === "live";
  const field = (key: keyof Fields, label: string, type = "text") => (
    <div className={`field-${key}`}>
      <label htmlFor={`post-${key}`}>{label}</label>
      <input id={`post-${key}`} type={type} value={fields[key]} onChange={set(key)} readOnly={busy || deleted} />
    </div>
  );

  return (
    <>
      {/* Enter in a field saves (never publishes): the submit button is save or save draft. */}
      <form
        className="admin-section post-editor"
        onSubmit={(e) => {
          e.preventDefault();
          if (canSave) save(live ? "live" : "draft", "saved");
        }}
      >
        <div className="admin-row">
          <Button onClick={back} label="back" />
          <h2 tabIndex={-1} ref={title}>
            {post ? post.title : "new post"}
          </h2>
          {post && <span className="muted">{stateOf(post)}</span>}
        </div>
        <div className="post-fields">
          {field("title", "title")}
          {field("slug", "slug")}
          {field("published_on", "date", "date")}
          {field("tags", "tags")}
          <div className="field-excerpt">
            <label htmlFor="post-excerpt">excerpt</label>
            <textarea id="post-excerpt" rows={2} value={fields.excerpt} onChange={set("excerpt")} readOnly={busy || deleted} />
          </div>
        </div>
        <div className="post-body">
          <div className="admin-row">
            <span className="label" id="post-markdown-label">
              markdown
            </span>
            <span className="mode-switch">
              <button type="button" className="button" aria-pressed={mode === "raw"} onClick={() => setMode("raw")}>
                raw
              </button>
              <button type="button" className="button" aria-pressed={mode === "preview"} onClick={() => setMode("preview")}>
                preview
              </button>
            </span>
            <span className="muted" role="status">
              {uploading > 0 ? "uploading" : ""}
            </span>
            {/* Beside the buttons, not below the tall textarea where it would be out of view. */}
            {uploadError && (
              <span className="error" role="alert">
                {uploadError}
              </span>
            )}
          </div>
          {/* The textarea stays rendered under the preview, so its text, selection and undo history stay. */}
          <div className="markdown-stack">
            <textarea
              className={mode === "raw" ? "markdown" : "markdown covered"}
              aria-labelledby="post-markdown-label"
              inert={mode !== "raw"}
              ref={markdown}
              value={fields.body}
              onChange={set("body")}
              onPaste={takeImages}
              onDragOver={(e) => e.dataTransfer.types.includes("Files") && e.preventDefault()}
              onDrop={takeImages}
              readOnly={busy || deleted}
            />
            <Preview body={fields.body} shown={mode === "preview"} locked={busy || deleted} send={send} onEdit={writeBody} local={local.current} />
          </div>
        </div>
        <div className="save-row">
          <div className="admin-row">
            {!deleted && !confirming && (
              <span className="admin-actions">
                {live ? (
                  <>
                    <Button type="submit" busy={busy} off={!canSave} label="save" busyLabel="saving" />
                    <Button onClick={() => save("draft", "unpublished")} busy={busy} off={!canSave} label="unpublish" busyLabel="saving" />
                  </>
                ) : (
                  <>
                    <Button type="submit" busy={busy} off={!canSave} label="save draft" busyLabel="saving" />
                    <Button onClick={() => save("live", "published")} busy={busy} off={!canSave} label="publish" busyLabel="saving" />
                  </>
                )}
                {post && <Button ref={deleteButton} onClick={() => setConfirming(true)} off={held} label="delete" />}
              </span>
            )}
            {confirming && (
              <span
                className="admin-actions"
                role="group"
                aria-label="delete post?"
                onKeyDown={(e) => e.key === "Escape" && !busy && cancelDelete()}
              >
                <Button ref={confirmButton} onClick={remove} busy={busy} off={held} label="confirm delete" busyLabel="deleting" danger />
                <Button onClick={cancelDelete} off={busy} label="cancel" />
              </span>
            )}
            {conflict && <Button onClick={reload} busy={busy} off={held} label="reload" busyLabel="loading" />}
            <span className="muted" role="status">
              {status}
            </span>
          </div>
          <p className="error" role="alert">
            {error}
          </p>
        </div>
      </form>
      {post && <History post={post} send={send} busy={held} onRestore={restore} />}
    </>
  );
}

// The rendered post, from the server's renderer, only in the sandboxed frame (see postPreview.ts). The frame loads
// once, when the editor opens: a frame load drops WebKit's undo history, the markdown textarea's too, so each
// rendering reaches the loaded frame by postMessage. Switching to preview renders at once; while it stays shown, a
// changed text renders after a pause, and a newer render cancels an older one. The frame may ask to move or resize one
// managed image; the server rewrites that image's source and answers with the new markdown and its rendering, which
// onEdit gives back to the editor.
function Preview({
  body,
  shown,
  locked,
  send,
  onEdit,
  local,
}: {
  body: string;
  shown: boolean;
  locked: boolean; // a save is in flight (its answer replaces the text) or the post is deleted: no edits
  send: Send;
  onEdit: (body: string) => void;
  local: ReadonlyMap<string, string>;
}) {
  const { run, busy } = useRequest("load");
  const [shell, setShell] = useState<{ doc: string; token: string } | null>(null);
  const [drawn, setDrawn] = useState(false);
  const [error, setError] = useState("");
  // A preview chunk failed to load (its file gone after a deploy): a retry asks for the same missing file, so only a page
  // reload recovers; the editor's beforeunload check still asks first when the text is unsaved.
  const [stale, setStale] = useState(false);
  const [status, setStatus] = useState("");
  const frame = useRef<HTMLIFrameElement>(null);
  // The frame takes renderings once its controller says it is ready, and only in the document it first loaded: after
  // a navigation away (which the frame tries to prevent) nothing more goes to it.
  const ready = useRef(false);
  const loads = useRef(0);
  const latest = useRef<Omit<FrameRender, "token"> | null>(null);
  const seq = useRef(0);
  const rendered = useRef<string | null>(null);
  // The rendering the frame shows: an edit must name it and one of its images. null once it has had its one edit.
  const current = useRef<{ seq: number; images: FrameImage[]; blocks: number } | null>(null);
  const text = useRef(body);
  text.current = body;
  const frozen = useRef(locked);
  frozen.current = locked;
  const wasShown = useRef(false);

  useEffect(() => {
    let live = true;
    previewShell().then(
      (s) => live && setShell(s),
      (e) => {
        console.error(e);
        if (live) setStale(true);
      },
    );
    return () => {
      live = false;
    };
  }, []);
  // An opaque origin has no name to address, so "*": the frame is checked by its window and load count instead.
  const deliver = () => ready.current && latest.current && frame.current?.contentWindow?.postMessage({ ...latest.current, token: shell!.token }, "*");

  type Edit = { media_id: string; move_to?: number; width?: number };
  const render = async (body: string, edit?: Edit, focus: FrameRender["focus"] = null) => {
    const r = await run(async (signal) => {
      setError("");
      setStatus("");
      const p = await send<Rendered & { body_markdown?: string }>("POST", "/api/admin/posts/preview", { body_markdown: body, ...edit }, signal);
      if (!p.ok) return p;
      // previewHtml can load the math chunk.
      const shown = await previewHtml(p.data, local).catch((e) => (console.error(e), setStale(true), null));
      return shown ? { ok: true as const, p: p.data, shown } : { ok: false as const, status: 0, message: "" };
    });
    if (!r.ok) return r.status !== 401 && setError(r.message);
    // The text changed while the edit was on its way (typing, a pasted image), or a save started: drop the edit and
    // show the text as it is now.
    if (edit && (text.current !== body || frozen.current)) return render(text.current);
    const next = r.p.body_markdown ?? body;
    rendered.current = next;
    seq.current += 1;
    current.current = { seq: seq.current, images: r.p.images, blocks: r.p.blocks };
    latest.current = { seq: seq.current, ...r.shown, focus };
    deliver();
    setDrawn(true);
    if (edit) {
      onEdit(next);
      const moved = r.p.images.find((i) => i.id === edit.media_id);
      if (moved) setStatus(edit.width !== undefined ? `width ${edit.width} px` : `position ${moved.block + 1} of ${r.p.blocks}`);
    }
  };
  useEffect(() => {
    const opening = !wasShown.current;
    wasShown.current = shown;
    if (!shown || rendered.current === body) return;
    const t = setTimeout(() => render(body), opening ? 0 : 400);
    return () => clearTimeout(t);
  }, [shown, body]);

  // A frame message is a request, never trusted: only from this frame's window and opaque origin, with this frame's
  // token; an edit only for the shown rendering, one of its images, one valid action, and only while the text is
  // still the one rendered.
  useEffect(() => {
    if (!shell) return;
    const listen = (e: MessageEvent) => {
      const m = e.data as Partial<FrameEdit & FrameReady> | null;
      if (e.source !== frame.current?.contentWindow || e.origin !== "null" || typeof m !== "object" || m === null || m.token !== shell.token) return;
      if (m.ready === true) {
        ready.current = loads.current <= 1;
        return deliver();
      }
      const c = current.current;
      if (frozen.current || !c || m.seq !== c.seq || !c.images.some((i) => i.id === m.id) || rendered.current !== text.current) return;
      const move = Number.isInteger(m.move_to) && m.move_to! >= 0 && m.move_to! <= c.blocks;
      const width = Number.isInteger(m.width) && m.width! >= 1;
      if (move === width) return;
      const control = CONTROLS.includes(m.control as Control) ? (m.control as Control) : null;
      current.current = null; // one edit per rendering
      render(text.current, move ? { media_id: m.id!, move_to: m.move_to } : { media_id: m.id!, width: m.width }, control && { id: m.id!, control });
    };
    addEventListener("message", listen);
    return () => removeEventListener("message", listen);
  }, [shell]);

  return (
    <div className="preview" hidden={!shown}>
      {busy && !drawn && <p className="admin-state muted">loading</p>}
      {stale ? (
        <div className="admin-state admin-row">
          <p className="error" role="alert">
            something went wrong
          </p>
          <Button onClick={() => location.reload()} label="reload" />
        </div>
      ) : (
        error && (
          <div className="admin-state admin-row">
            <p className="error" role="alert">
              {error}
            </p>
            <Button onClick={() => render(body)} label="retry" />
          </div>
        )
      )}
      {/* allow-scripts without allow-same-origin: an opaque origin; the document's own CSP lets only the controller run. */}
      {shell && (
        <iframe
          ref={frame}
          className="post-preview"
          sandbox="allow-scripts"
          srcDoc={shell.doc}
          title="preview"
          onLoad={() => {
            if (++loads.current > 1) ready.current = false;
          }}
        />
      )}
      <span className="sr-only" role="status">
        {status}
      </span>
    </div>
  );
}

const CONTROLS: Control[] = ["earlier", "later", "smaller", "larger", "width"];

// Each recorded version of the post, newest first, reloaded after every change; restore makes it the current draft.
function History({ post, send, busy, onRestore }: { post: Post; send: Send; busy: boolean; onRestore: (r: Revision) => void }) {
  const [revisions, setRevisions] = useState<Revision[] | null>(null);
  const [now, setNow] = useState("");
  const [error, setError] = useState("");
  const { run } = useRequest("load");
  const load = async () => {
    const r = await run((signal) => send<Revision[]>("GET", `/api/admin/posts/${post.id}/revisions`, undefined, signal));
    if (!r.ok) return r.status !== 401 && setError(r.message);
    setError("");
    setNow(new Date().toISOString());
    setRevisions(r.data);
  };
  useEffect(() => {
    load();
  }, [post.id, post.version]);

  return (
    <section className="admin-section history">
      <h2>history</h2>
      {revisions === null && !error && <p className="admin-state muted">loading</p>}
      {error && (
        <div className="admin-state admin-row">
          <p className="error" role="alert">
            {error}
          </p>
          <Button onClick={load} label="retry" />
        </div>
      )}
      {revisions?.length === 0 && <p className="admin-state muted">nothing here yet</p>}
      {revisions && revisions.length > 0 && (
        <ul className="revisions">
          {revisions.map((r) => (
            <li key={r.id} className="admin-row">
              <span className="muted">
                {compact(r.recorded_at, now)} · v{r.version} · {r.status}
              </span>
              <span className="title">{r.title}</span>
              <Button onClick={() => onRestore(r)} off={busy} label="restore" name={`restore revision ${r.id}`} />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
