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

// Every entry of both lists once, newest first, without the ones deleted here. On equal edit times the first list wins.
function union(fresh: Entry[], shown: Entry[], removed: ReadonlySet<number>) {
  const byId = new Map<number, Entry>();
  for (const e of [...fresh, ...shown]) {
    const had = byId.get(e.id);
    if (!had || edited(e) > edited(had)) byId.set(e.id, e);
  }
  return [...byId.values()].filter((e) => !removed.has(e.id)).sort((x, y) => y.id - x.id);
}

// Whether a fresh first page may leave a hole below it: it has more after it, and all of it is newer than top,
// the newest entry shown when the refresh was sent.
export const leavesGap = (page: Timeline, top: number) => page.next_cursor !== null && page.entries.every((e) => e.id > top);

// Merges a fresh first page into the shown entries (see leavesGap for top; removed: ids deleted in this tab).
// Normally every shown entry stays, including older pages from "load more" and entries removed elsewhere (an action
// on them says "entry not found"), and the cursor stays. On a gap, only shown entries newer than the page's end stay
// and the cursor moves to it, as on a first load, so "load more" skips nothing.
export function mergeFirstPage(feed: Feed, page: Timeline, top: number, removed: ReadonlySet<number>): Feed {
  if (leavesGap(page, top)) {
    const end = page.next_cursor!;
    return { entries: union(page.entries, feed.entries.filter((e) => e.id > end), removed), cursor: end };
  }
  return {
    entries: union(page.entries, feed.entries, removed),
    cursor: page.next_cursor === null || feed.cursor === null ? null : Math.min(feed.cursor, page.next_cursor),
  };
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
  // Bumped when a refresh moves the cursor, so a "load more" sent with the old cursor is dropped.
  const generation = useRef(0);

  // Appends one older page, unless a refresh moved the cursor while it loaded.
  const page = async (before: number, signal?: AbortSignal) => {
    const sent = generation.current;
    const r = await send<Timeline>("GET", `/api/timeline?before=${before}`, undefined, signal);
    if (generation.current !== sent) return "stale";
    if (!r.ok) return r;
    setFeed((f) => ({
      entries: [...f.entries, ...r.data.entries.filter((e) => !removed.current.has(e.id) && !f.entries.some((p) => p.id === e.id))],
      cursor: r.data.next_cursor,
    }));
    return r;
  };

  // The first page. quiet: once a first page has loaded, a refresh keeps the shown entries until the new page
  // arrives and then merges it in (mergeFirstPage), so no loading flash and no lost edit, draft or older page.
  const first = async () => {
    const quiet = now !== null;
    const top = Math.max(...entries.map((e) => e.id));
    if (!quiet) setList("loading");
    const [r, p] = await loadRun((signal) =>
      Promise.all([send<Timeline>("GET", "/api/timeline", undefined, signal), loadProfile()]),
    );
    if (r.ok) {
      const data = r.data;
      if (quiet && leavesGap(data, top)) generation.current++;
      setNow(data.now);
      setFeed((f) =>
        quiet
          ? mergeFirstPage(f, data, top, removed.current)
          : // Entries posted while the first page loaded stay on top.
            {
              entries: [...f.entries, ...data.entries.filter((e) => !removed.current.has(e.id) && !f.entries.some((p) => p.id === e.id))],
              cursor: data.next_cursor,
            },
      );
    }
    const failed = [r, p].find((x) => !x.ok);
    if (quiet) return setRefreshError(failed && !failed.ok ? failed.message : "");
    if (failed && !failed.ok) {
      setListError(failed.message);
      setList("failed");
      return;
    }
    setListError("");
    setList("ok");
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
    if (r === "stale") return setStatus("");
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
