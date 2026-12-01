// @vitest-environment jsdom
// mergeFirstPage: how a refresh of the admin timeline's first page folds into the entries already shown.
import { expect, test } from "vitest";
import { mergeFirstPage } from "./AdminTimeline";
import type { Entry } from "./timelineTypes";

const entry = (id: number, body = `entry ${id}`, edited_at: string | null = null): Entry => ({ id, html: `<p>${body}</p>`, created_at: "2026-01-02T03:04:05Z", created_zone: "EST", edited_at, edited_zone: edited_at ? "EST" : null, media: [] });
const page = (entries: Entry[], next_cursor: number | null) => ({ entries, next_cursor, now: "2026-01-03T00:00:00Z" });
const ids = (entries: Entry[]) => entries.map((e) => e.id);
const none = new Set<number>();
// top: the newest id of the first pages fetched before; by default the newest shown.
const merge = (entries: Entry[], cursor: number | null, fresh: Entry[], next: number | null, removed = none, top = Math.max(...ids(entries))) =>
  mergeFirstPage({ entries, cursor }, page(fresh, next), top, removed);

test("new entries go on top and older pages already loaded stay, with their cursor", () => {
  const merged = merge([entry(5), entry(4), entry(3), entry(2)], 2, [entry(7), entry(6), entry(5), entry(4)], 4);
  expect(ids(merged.entries)).toEqual([7, 6, 5, 4, 3, 2]);
  expect(merged.cursor).toBe(2);
});

test("shown entries take the fresh copy; entries the fresh page lacks stay", () => {
  const merged = merge([entry(3), entry(2), entry(1)], null, [entry(3, "changed", "2026-01-02T05:00:00Z"), entry(1)], null);
  expect(merged.entries.map((e) => e.html)).toEqual(["<p>changed</p>", "<p>entry 2</p>", "<p>entry 1</p>"]);
  expect(merged.cursor).toBeNull();
});

test("a copy saved here after the refresh was sent beats the refresh's older copy", () => {
  const merged = merge([entry(2, "saved here", "2026-01-03T00:00:00Z"), entry(1)], null, [entry(2), entry(1)], null);
  expect(merged.entries[0].html).toBe("<p>saved here</p>");
});

test("entries deleted here stay deleted", () => {
  const merged = merge([entry(3), entry(1)], null, [entry(3), entry(2), entry(1)], null, new Set([2]));
  expect(ids(merged.entries)).toEqual([3, 1]);
});

test("an entry posted here during the refresh keeps the order newest first", () => {
  // Shown [3, 2] when sent; 9 was posted here before the answer, which lacks it.
  const merged = merge([entry(9), entry(3), entry(2)], 2, [entry(4), entry(3), entry(2)], 2, none, 3);
  expect(ids(merged.entries)).toEqual([9, 4, 3, 2]);
  expect(merged.cursor).toBe(2);
});

test("a fresh page that reaches the end clears the cursor", () => {
  const merged = merge([entry(2)], 2, [entry(2), entry(1)], null);
  expect(ids(merged.entries)).toEqual([2, 1]);
  expect(merged.cursor).toBeNull();
});

test("everything loaded stays loaded", () => {
  const merged = merge([entry(3), entry(2), entry(1)], null, [entry(4), entry(3)], 3);
  expect(ids(merged.entries)).toEqual([4, 3, 2, 1]);
  expect(merged.cursor).toBeNull();
});

test("a fresh page all newer than top, with more after it, keeps what is shown and moves the cursor to its end", () => {
  const merged = merge([entry(2), entry(1)], null, [entry(9), entry(8)], 8);
  expect(ids(merged.entries)).toEqual([9, 8, 2, 1]);
  expect(merged.cursor).toBe(8);
});

test("the gap check uses the last first page, not entries posted here", () => {
  // The last first page started at 5; 31 was posted here; the answer is [31, 15..10] with more after it.
  const fresh = [31, 15, 14, 13, 12, 11, 10].map((id) => entry(id));
  const merged = merge([entry(31), entry(5), entry(4), entry(3)], 3, fresh, 10, none, 5);
  expect(ids(merged.entries)).toEqual([31, 15, 14, 13, 12, 11, 10, 5, 4, 3]);
  expect(merged.cursor).toBe(10);
});

test("an empty list takes the fresh page and its cursor", () => {
  expect(merge([], null, [entry(2), entry(1)], 1)).toEqual({ entries: [entry(2), entry(1)], cursor: 1 });
  expect(merge([], null, [entry(1)], null)).toEqual({ entries: [entry(1)], cursor: null });
});
