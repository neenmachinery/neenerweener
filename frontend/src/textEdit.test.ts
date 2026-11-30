// @vitest-environment jsdom
import { afterEach, expect, test, vi } from "vitest";
import { changedRange, replaceText } from "./textEdit";

test.each([
  // [case, before, after, expected range]
  ["same text", "abc", "abc", { start: 3, end: 3, insert: "" }],
  ["insert in the middle", "ab", "aXb", { start: 1, end: 1, insert: "X" }],
  ["delete", "aXYb", "ab", { start: 1, end: 3, insert: "" }],
  ["replace", "a 640 b", "a 320 b", { start: 2, end: 4, insert: "32" }],
  ["move a block", "P\n\nI\n\nQ", "P\n\nQ\n\nI", { start: 3, end: 7, insert: "Q\n\nI" }],
  ["from empty", "", "ab", { start: 0, end: 0, insert: "ab" }],
  ["repeated letters", "aaa", "aaaa", { start: 3, end: 3, insert: "a" }],
  ["never half an emoji", "x\u{1F600}y", "x\u{1F601}y", { start: 1, end: 3, insert: "\u{1F601}" }],
] as const)("changedRange %s", (_, before, after, range) => {
  const r = changedRange(before, after);
  expect(r).toEqual(range);
  expect(before.slice(0, r.start) + r.insert + before.slice(r.end)).toBe(after);
});

// A browser's insertText goes into whatever element has focus, at its selection.
function stubExecCommand() {
  const calls: string[] = [];
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    writable: true,
    value: (command: string, _ui: boolean, value: string) => {
      calls.push(command);
      const target = document.activeElement;
      if (!(target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement)) return false;
      target.setRangeText(command === "insertText" ? value : "", target.selectionStart!, target.selectionEnd!, "end");
      return true;
    },
  });
  return calls;
}

afterEach(() => {
  delete (document as { execCommand?: unknown }).execCommand;
  document.body.replaceChildren();
});

function setup(hidden: boolean) {
  const page = document.createElement("div");
  page.hidden = hidden;
  const el = document.createElement("textarea");
  el.value = "body";
  page.append(el);
  const other = document.createElement("input");
  other.value = "secret";
  document.body.append(page, other);
  other.focus();
  return { el, other };
}

test("replaceText inserts as an edit and gives focus back", () => {
  const calls = stubExecCommand();
  const { el, other } = setup(false);
  replaceText(el, "body ![](/media/1/lg.webp)");
  expect(calls).toEqual(["insertText"]);
  expect(el.value).toBe("body ![](/media/1/lg.webp)");
  expect(other.value).toBe("secret");
  expect(document.activeElement).toBe(other);
});

test("replaceText on a textarea that takes no focus leaves the focused input alone", () => {
  const calls = stubExecCommand();
  const { el, other } = setup(true);
  // Under a display:none ancestor a browser ignores focus(); jsdom does no layout, so refuse it here.
  vi.spyOn(el, "focus").mockImplementation(() => {});
  replaceText(el, "body ![](/media/1/lg.webp)");
  expect(calls).toEqual([]);
  expect(el.value).toBe("body ![](/media/1/lg.webp)");
  expect(other.value).toBe("secret");
  expect(document.activeElement).toBe(other);
});
