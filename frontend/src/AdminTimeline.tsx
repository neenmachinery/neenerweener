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

// Merges a fresh first page into the shown entries. New entries go on top, shown ones take the fresh copy (an open
// edit form keeps its own text), and older pages already loaded stay. Entries removed elsewhere stay until an action
// on them says "entry not found". If the fresh page is all newer than everything shown, entries may be missing
// between them, so the fresh page replaces the list, as on a first load.
export function mergeFirstPage(feed: Feed, page: Timeline): Feed {
  const top = Math.max(...feed.entries.map((e) => e.id));
  if (page.next_cursor !== null && page.entries.every((e) => e.id > top)) return { entries: page.entries, cursor: page.next_cursor };
  const fresh = new Map(page.entries.map((e) => [e.id, e]));
  const shown = new Set(feed.entries.map((e) => e.id));
  return {
    entries: [
      ...page.entries.filter((e) => e.id > top),
      ...feed.entries.map((e) => fresh.get(e.id) ?? e),
      ...page.entries.filter((e) => e.id < top && !shown.has(e.id)),
    ],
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

  // Appends one older page.
  const page = async (before: number, signal?: AbortSignal) => {
    const r = await send<Timeline>("GET", `/api/timeline?before=${before}`, undefined, signal);
    if (!r.ok) return r;
    setFeed((f) => ({
      entries: [...f.entries, ...r.data.entries.filter((e) => !f.entries.some((p) => p.id === e.id))],
      cursor: r.data.next_cursor,
    }));
    return r;
  };

  // The first page. quiet: once a first page has loaded, a refresh keeps the shown entries until the new page
  // arrives and then merges it in (mergeFirstPage), so no loading flash and no lost edit, draft or older page.
  const first = async () => {
    const quiet = now !== null;
    if (!quiet) setList("loading");
    const [r, p] = await loadRun((signal) =>
      Promise.all([send<Timeline>("GET", "/api/timeline", undefined, signal), loadProfile()]),
    );
    if (r.ok) {
      const data = r.data;
      setNow(data.now);
      setFeed((f) =>
        quiet
          ? mergeFirstPage(f, data)
          : // Entries posted while the first page loaded stay on top.
            { entries: [...f.entries, ...data.entries.filter((e) => !f.entries.some((p) => p.id === e.id))], cursor: data.next_cursor },
      );
    }
    const failed = [r, p].find((x) => !x.ok);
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
        {list === "failed" && (
          <div className="admin-state admin-row">
            <p className="error" role="alert">
              {listError}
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
