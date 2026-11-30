// @vitest-environment jsdom
// mergeFirstPage: how a refresh of the admin timeline's first page folds into the entries already shown.
import { expect, test } from "vitest";
import { mergeFirstPage } from "./AdminTimeline";
import type { Entry } from "./timelineTypes";

const entry = (id: number, body = `entry ${id}`): Entry => ({ id, html: `<p>${body}</p>`, created_at: "2026-01-02T03:04:05Z", created_zone: "EST", edited_at: null, edited_zone: null, media: [] });
const page = (entries: Entry[], next_cursor: number | null) => ({ entries, next_cursor, now: "2026-01-03T00:00:00Z" });
const ids = (entries: Entry[]) => entries.map((e) => e.id);

test("new entries go on top and older pages already loaded stay, with their cursor", () => {
  const shown = { entries: [entry(5), entry(4), entry(3), entry(2)], cursor: 2 };
  const merged = mergeFirstPage(shown, page([entry(7), entry(6), entry(5), entry(4)], 4));
  expect(ids(merged.entries)).toEqual([7, 6, 5, 4, 3, 2]);
  expect(merged.cursor).toBe(2);
});

test("shown entries take the fresh copy; entries the fresh page lacks stay", () => {
  const shown = { entries: [entry(3), entry(2), entry(1)], cursor: null };
  const merged = mergeFirstPage(shown, page([entry(3, "changed"), entry(1)], null));
  expect(merged.entries.map((e) => e.html)).toEqual(["<p>changed</p>", "<p>entry 2</p>", "<p>entry 1</p>"]);
  expect(merged.cursor).toBeNull();
});

test("a fresh page that reaches the end clears the cursor", () => {
  const merged = mergeFirstPage({ entries: [entry(2)], cursor: 2 }, page([entry(2), entry(1)], null));
  expect(ids(merged.entries)).toEqual([2, 1]);
  expect(merged.cursor).toBeNull();
});

test("everything loaded stays loaded", () => {
  const merged = mergeFirstPage({ entries: [entry(3), entry(2), entry(1)], cursor: null }, page([entry(4), entry(3)], 3));
  expect(ids(merged.entries)).toEqual([4, 3, 2, 1]);
  expect(merged.cursor).toBeNull();
});

test("a fresh page all newer than the shown entries, with more after it, replaces the list so none are skipped", () => {
  const merged = mergeFirstPage({ entries: [entry(2), entry(1)], cursor: null }, page([entry(9), entry(8)], 8));
  expect(ids(merged.entries)).toEqual([9, 8]);
  expect(merged.cursor).toBe(8);
});

test("an empty list takes the fresh page and its cursor", () => {
  expect(mergeFirstPage({ entries: [], cursor: null }, page([entry(2), entry(1)], 1))).toEqual({ entries: [entry(2), entry(1)], cursor: 1 });
  expect(mergeFirstPage({ entries: [], cursor: null }, page([entry(1)], null))).toEqual({ entries: [entry(1)], cursor: null });
});
