import { useEffect, useRef, useState } from "react";
import { Avatar } from "./App";
import { createTimeline, hasText } from "./adminApi";
import type { AdminPageProps } from "./adminPages";
import { Attachments, useAttachments } from "./attachments";
import { Button, Editor, EntryRow } from "./EntryEditor";
import type { Entry, Timeline } from "./timelineTypes";
import { useRequest } from "./useRequest";

// The shown entries and the cursor of the page after them, kept together so a refresh can merge into both at once.
type Feed = { entries: Entry[]; cursor: number | null };

// The later of two copies of one entry: a save here after the refresh was sent beats the refresh's older copy.
const edited = (e: Entry) => (e.edited_at ? Date.parse(e.edited_at) : 0);

// Every entry of a fetched page and the shown ones once, newest first, without the ones deleted in this tab (removed).
// Shown entries are never dropped, so an open edit keeps its text. On equal edit times the fetched copy wins.
function union(fetched: Entry[], shown: Entry[], removed: ReadonlySet<number>) {
  const byId = new Map<number, Entry>();
  for (const e of [...fetched, ...shown]) {
    const had = byId.get(e.id);
    if (!had || edited(e) > edited(had)) byId.set(e.id, e);
  }
  return [...byId.values()].filter((e) => !removed.has(e.id)).sort((x, y) => y.id - x.id);
}

// Merges a fresh first page into the feed. top is the newest id of the first page fetched before (-Infinity before
// any): everything from there down to the cursor is loaded. If the fresh page is all newer than top and has more after
// it, entries may be missing between them, so the cursor moves to the fresh page's end and "load more" fills the hole,
// passing through the entries already shown. Otherwise the fresh page joins the loaded range and the cursor stays,
// or clears if the fresh page reaches the end.
export function mergeFirstPage(feed: Feed, page: Timeline, top: number, removed: ReadonlySet<number>): Feed {
  const entries = union(page.entries, feed.entries, removed);
  const gap = page.next_cursor !== null && page.entries.every((e) => e.id > top);
  if (gap) return { entries, cursor: page.next_cursor };
  // feed.cursor null: everything older was loaded already.
  if (page.next_cursor === null || feed.cursor === null) return { entries, cursor: null };
  return { entries, cursor: Math.min(feed.cursor, page.next_cursor) };
}

// The timeline page: compose, then every entry with edit and delete.
export default function AdminTimeline({ send, expire, profile, loadProfile, active }: AdminPageProps) {
  const [feed, setFeed] = useState<Feed>({ entries: [], cursor: null });
  const { entries, cursor } = feed;
  const setEntries = (update: (prev: Entry[]) => Entry[]) => setFeed((f) => ({ ...f, entries: update(f.entries) }));
  const [list, setList] = useState<"loading" | "ok" | "failed">("loading");
  const [listError, setListError] = useState("");
  // A failed quiet refresh: the entries and "load more" stay, with this error and a retry above them.
  const [refreshError, setRefreshError] = useState("");
  // The first page's clock, which every entry here is shown with.
  const [now, setNow] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  // Only the newest first-page load may write, and none after unmount.
  const { run: loadRun } = useRequest("load");
  const { run: postRun, busy: posting } = useRequest("submit");
  const { run: moreRun, busy: more } = useRequest("submit");
  const [postError, setPostError] = useState("");
  const [status, setStatus] = useState("");
  const images = useAttachments(expire);
  const listRef = useRef<HTMLDivElement>(null);
  const compose = useRef<HTMLTextAreaElement>(null);
  // Index of the entry whose edit button gets focus after a delete removes the focused one.
  const focusAt = useRef<number | null>(null);
  // Ids deleted in this tab, so a page fetched before the delete cannot bring one back.
  const removed = useRef(new Set<number>());
  // The newest id of the first pages fetched so far; -Infinity (Math.max of nothing) before any.
  const firstTop = useRef(-Infinity);

  // Merges one older page in. Its cursor is taken only if the feed's is still the one it was sent with: a refresh
  // that found a gap meanwhile moved the cursor up, and the hole above stays to be loaded.
  const page = async (before: number, signal?: AbortSignal) => {
    const r = await send<Timeline>("GET", `/api/timeline?before=${before}`, undefined, signal);
    if (!r.ok) return r;
    setFeed((f) => ({
      entries: union(r.data.entries, f.entries, removed.current),
      cursor: f.cursor === before ? r.data.next_cursor : f.cursor,
    }));
    return r;
  };

  // The first page, merged in (mergeFirstPage). quiet: once the list shows, a refresh keeps it, with no loading line,
  // until the new page arrives, and a failure leaves it and "load more" in place under the error.
  const first = async () => {
    const quiet = list === "ok";
    const top = firstTop.current;
    if (!quiet) setList("loading");
    const [r, p] = await loadRun((signal) =>
      Promise.all([send<Timeline>("GET", "/api/timeline", undefined, signal), loadProfile()]),
    );
    if (r.ok) {
      const data = r.data;
      firstTop.current = Math.max(top, ...data.entries.map((e) => e.id));
      setNow(data.now);
      setFeed((f) => mergeFirstPage(f, data, top, removed.current));
    }
    const failed = [r, p].find((x) => !x.ok);
    const message = failed && !failed.ok ? failed.message : "";
    if (quiet) return setRefreshError(message);
    setListError(message);
    setList(failed ? "failed" : "ok");
  };

  // Each time the page is shown, since the tweet CLI and other tabs add and change entries while it is hidden.
  useEffect(() => {
    if (active) first();
  }, [active]);

  useEffect(() => {
    if (focusAt.current === null) return;
    const buttons = listRef.current?.querySelectorAll<HTMLElement>("[data-action=edit]");
    (buttons?.[Math.min(focusAt.current, buttons.length - 1)] ?? compose.current)?.focus();
    focusAt.current = null;
  }, [entries]);

  const loadMore = async () => {
    if (cursor === null) return;
    const r = await moreRun((signal) => {
      setStatus("loading");
      return page(cursor, signal);
    });
    setListError(r.ok ? "" : r.message);
    setStatus(r.ok ? `${r.data.entries.length} more loaded` : r.message);
  };

  const post = async () => {
    if (images.uploading) return;
    const r = await postRun((signal) => {
      setPostError("");
      return createTimeline(draft, images.payload(), signal);
    });
    if (!r.ok) return r.status === 401 ? expire() : setPostError(r.message);
    setEntries((prev) => [r.data, ...prev]);
    setDraft("");
    images.clear();
    setStatus("posted");
    compose.current?.focus();
  };

  const remove = (id: number, message: string) => {
    const index = entries.findIndex((e) => e.id === id);
    if (listRef.current?.contains(document.activeElement)) focusAt.current = index;
    removed.current.add(id);
    setEntries((prev) => prev.filter((e) => e.id !== id));
    setStatus(message);
  };

  return (
    <>
      <h1 tabIndex={-1}>timeline</h1>
      <section className="admin-section">
        <h2>new entry</h2>
        <div className="composer">
          {profile ? <Avatar profile={profile} /> : <div className="avatar" aria-hidden="true" />}
          <Editor
            id="compose"
            name="new entry"
            text={draft}
            setText={setDraft}
            textarea={compose}
            busy={posting}
            error={postError}
            onSubmit={post}
            attachments={<Attachments state={images} busy={posting} id="compose" />}
          >
            <Button type="submit" busy={posting} off={!hasText(draft) || images.uploading} label="post" busyLabel="posting" />
          </Editor>
        </div>
      </section>
      <section className="admin-section entries">
        <h2>entries</h2>
        {list === "loading" && <p className="admin-state muted">loading</p>}
        {(list === "failed" || refreshError) && (
          <div className="admin-state admin-row">
            <p className="error" role="alert">
              {list === "failed" ? listError : refreshError}
            </p>
            <Button onClick={first} label="retry" />
          </div>
        )}
        {list === "ok" && entries.length === 0 && <p className="admin-state muted">nothing here yet</p>}
        <div className="timeline" ref={listRef}>
          {profile &&
            now &&
            entries.map((e) => (
              <EntryRow
                key={e.id}
                entry={e}
                profile={profile}
                now={now}
                send={send}
                onSaved={(saved, message) => {
                  setEntries((prev) => prev.map((p) => (p.id === saved.id ? saved : p)));
                  setStatus(message);
                }}
                onGone={remove}
                expire={expire}
              />
            ))}
        </div>
        {list === "ok" && cursor !== null && (
          <div className="admin-row load-more">
            <Button onClick={loadMore} busy={more} label="load more" busyLabel="loading" />
            {listError && (
              <span className="error" aria-hidden="true">
                {listError}
              </span>
            )}
          </div>
        )}
        <p className="sr-only" role="status">
          {status}
        </p>
      </section>
    </>
  );
}
