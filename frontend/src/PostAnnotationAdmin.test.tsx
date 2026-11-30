// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  list: vi.fn(), create: vi.fn(), update: vi.fn(), repair: vi.fn(), remove: vi.fn(),
}));
vi.mock("./adminApi", async (original) => ({
  ...await original<typeof import("./adminApi")>(),
  listAnnotations: api.list, createAnnotation: api.create, updateAnnotation: api.update,
  repairAnnotation: api.repair, deleteAnnotation: api.remove,
}));
import { PostAnnotationAdmin, selectedAnchor } from "./PostAnnotationAdmin";
import type { Annotation } from "./adminApi";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const ok = <T,>(data: T) => Promise.resolve({ ok: true as const, data });
const fail = (message: string, status = 422) => Promise.resolve({ ok: false as const, status, message });
const row = (overrides: Partial<Annotation> = {}): Annotation => ({ id: 7, post_slug: "harness", selector: { block_kind: "paragraph", block_index: 0, exact: "selected" }, note_text: "note text", status: "resolved", reason: null, created_at: "2026-01-01", updated_at: "2026-01-02", ...overrides });
let reactRoot: Root | undefined;
const flush = () => act(async () => await new Promise((resolve) => setTimeout(resolve, 0)));
const settle = async () => { for (let i = 0; i < 4; i++) await flush(); };
const type = (element: HTMLTextAreaElement, value: string) => act(() => { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(element, value); element.dispatchEvent(new Event("input", { bubbles: true })); });
const button = (name: string) => [...document.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent?.startsWith(name))!;
const click = (name: string) => act(() => button(name).click());

beforeEach(() => {
  api.list.mockReset().mockImplementation(() => ok([])); api.create.mockReset().mockImplementation(() => ok(row())); api.update.mockReset().mockImplementation(() => ok(row())); api.repair.mockReset().mockImplementation(() => ok(row())); api.remove.mockReset().mockImplementation(() => ok(undefined));
  history.replaceState(null, "", "/posts/harness");
});
afterEach(() => { act(() => reactRoot?.unmount()); reactRoot = undefined; document.body.innerHTML = ""; getSelection()?.removeAllRanges(); vi.restoreAllMocks(); });

function article(markup = "<p data-annotation-block=\"block-a\">before <em>selected</em> after</p>") { const root = document.createElement("div"); root.innerHTML = markup; document.body.append(root); return root; }
function select(start: Node, startOffset: number, end: Node, endOffset: number) { const range = document.createRange(); range.setStart(start, startOffset); range.setEnd(end, endOffset); const selection = getSelection()!; selection.removeAllRanges(); selection.addRange(range); document.dispatchEvent(new Event("selectionchange")); }
async function render(root = article(), props: { slug?: string; expire?: () => void; onChanged?: () => Promise<unknown> } = {}) {
  const host = document.createElement("div"); document.body.append(host); reactRoot = createRoot(host);
  await act(async () => reactRoot!.render(<PostAnnotationAdmin root={root} slug={props.slug ?? "harness"} expire={props.expire ?? vi.fn()} onChanged={props.onChanged ?? (() => Promise.resolve())} />)); await settle();
  return root;
}
function selectWord(root: HTMLElement) { const text = root.querySelector("em")!.firstChild!; act(() => select(text, 0, text, text.textContent!.length)); }

it.each([
  ["emphasis", "<p data-annotation-block=\"block-a\">before <em>selected</em> after</p>", "em", "selected", "paragraph"],
  ["link", '<p data-annotation-block="block-a">before <a href="/x">selected</a> after</p>', "a", "selected", "paragraph"],
  ["inline code", "<p data-annotation-block=\"block-a\">before <code>selected</code> after</p>", "code", "selected", "paragraph"],
  ["list item", "<ul><li data-annotation-block=\"block-a\">before <em>selected</em> after</li></ul>", "em", "selected", "list_item"],
])("computes dom range anchor across %s", (_name, markup, selector, exact, kind) => {
  const root = article(markup); const target = root.querySelector(selector)!.firstChild!; select(target, 0, target, target.textContent!.length);
  const anchor = selectedAnchor(root)!;
  expect(anchor).toMatchObject({ block_text: `before ${exact} after`, start: 7, end: 15, block_kind: kind, block_id: "block-a" });
});

it("measures parent list-item text without its nested list", () => {
  // Rendered Markdown: - outer selected\n  - inner text
  const root = article("<ul>\n<li data-annotation-block=\"block-a\">outer selected\n<ul>\n<li data-annotation-block=\"block-b\">inner text</li>\n</ul>\n</li>\n</ul>\n");
  const outer = root.querySelector("li")!.firstChild!;
  select(outer, 6, outer, 14);
  expect(selectedAnchor(root)).toEqual({ block_text: "outer selected\n\n", start: 6, end: 14, block_kind: "list_item", block_id: "block-a" });
  const inner = root.querySelector("li li")!.firstChild!;
  select(inner, 0, inner, 5);
  expect(selectedAnchor(root)).toEqual({ block_text: "inner text", start: 0, end: 5, block_kind: "list_item", block_id: "block-b" });
});

it("measures server-rendered text beside a replaced inline subtree", () => {
  const root = article('<p data-annotation-block="block-a">before <span data-rendered-text="x &amp; y"><span>KaTeX output</span></span> after</p>');
  const tail = root.querySelector("p")!.lastChild!;
  select(tail, 1, tail, 6);
  expect(selectedAnchor(root)).toMatchObject({ block_text: "before x & y after", start: 13, end: 18 });
  const replaced = root.querySelector("[data-rendered-text] span")!.firstChild!;
  select(replaced, 0, tail, 6);
  expect(selectedAnchor(root)).toBeNull();
});

it("uses range offsets for the second repeated phrase", () => {
  const root = article("<p data-annotation-block=\"block-a\">same x same y</p>"); const text = root.querySelector("p")!.firstChild!; select(text, 7, text, 11);
  expect(selectedAnchor(root)).toMatchObject({ block_text: "same x same y", start: 7, end: 11 });
});

it("excludes rendered annotation controls from the dom payload", () => {
  const root = article('<p data-annotation-block="block-a"><span class="ann"><mark>before</mark><sup class="ann-ref-wide">1</sup><span class="sidenote">note text</span></span> selected after</p>');
  const text = root.querySelector("p")!.lastChild!; select(text, 1, text, 9);
  expect(selectedAnchor(root)).toMatchObject({ block_text: "before selected after", start: 7, end: 15 });
});

it("refuses a selection across two blocks", () => {
  const root = article("<p data-annotation-block=\"block-a\">first</p><p data-annotation-block=\"block-b\">second</p>"); select(root.firstElementChild!.firstChild!, 0, root.lastElementChild!.firstChild!, 6);
  expect(selectedAnchor(root)).toBeNull();
});

it("does not climb from an unmarked block to a marked list item", () => {
  const root = article('<ul><li data-annotation-block="outer">outer<ul><li><i>unmarked</i></li></ul></li></ul>');
  const text = root.querySelector("i")!.firstChild!;
  select(text, 0, text, 8);
  expect(selectedAnchor(root)).toBeNull();
});

it("drops a double submit", async () => {
  let answer!: (value: Awaited<ReturnType<typeof ok<Annotation>>>) => void;
  api.create.mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
  const root = await render(); selectWord(root); click("annotate selection"); type(document.querySelector("textarea")!, "note text");
  act(() => { button("save").click(); button("save").click(); }); await flush();
  expect(api.create).toHaveBeenCalledExactlyOnceWith("harness", { block_id: "block-a", block_kind: "paragraph", block_text: "before selected after", start: 7, end: 15 }, "note text", expect.any(AbortSignal)); await act(async () => answer(await ok(row())));
});

it("a newer load supersedes the old load", async () => {
  const replies: ((value: Awaited<ReturnType<typeof ok<Annotation[]>>>) => void)[] = []; const signals: AbortSignal[] = [];
  api.list.mockImplementation((_slug, signal) => new Promise((resolve) => { replies.push(resolve); signals.push(signal); }));
  const root = article('<p><span class="ann" data-annotation-id="9"><span class="sidenote"></span></span></p>'); const host = document.createElement("div"); document.body.append(host); reactRoot = createRoot(host);
  await act(async () => reactRoot!.render(<PostAnnotationAdmin root={root} slug="first" expire={vi.fn()} onChanged={() => Promise.resolve()} />));
  await act(async () => reactRoot!.render(<PostAnnotationAdmin root={root} slug="second" expire={vi.fn()} onChanged={() => Promise.resolve()} />));
  expect(signals[0].aborted).toBe(true); await act(async () => replies[1](await ok([row({ id: 9 })]))); expect([...document.querySelectorAll("button")].filter((item) => item.textContent?.startsWith("edit"))).toHaveLength(1);
  await act(async () => replies[0](await ok([row({ id: 8 })]))); expect([...document.querySelectorAll("button")].filter((item) => item.textContent?.startsWith("edit"))).toHaveLength(1);
});

it("does not call a setter callback after unmount", async () => {
  let answer!: (value: Awaited<ReturnType<typeof fail>>) => void; const expire = vi.fn(); api.list.mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
  await render(article(), { expire }); act(() => reactRoot!.unmount()); reactRoot = undefined; await act(async () => answer(await fail("", 401))); expect(expire).not.toHaveBeenCalled();
});

it.each(["selection is not annotatable", "selection is ambiguous", "annotation overlaps another annotation"])("shows %s inline and keeps the typed note", async (message) => {
  api.create.mockImplementation(() => fail(message)); const root = await render(); selectWord(root); click("annotate selection"); const note = document.querySelector("textarea")!; type(note, "note text"); click("save"); await settle();
  expect(document.querySelector('[role="alert"]')!.textContent).toBe(message); expect(note.value).toBe("note text");
});

it("uses two-step delete", async () => {
  api.list.mockImplementation(() => ok([row()])); await render(article('<p><span class="ann" data-annotation-id="7"><span class="sidenote"></span></span></p>')); expect(button("delete").textContent).toBe("delete"); click("delete"); expect(api.remove).not.toHaveBeenCalled(); click("confirm delete"); await settle(); expect(api.remove).toHaveBeenCalledTimes(1);
});

it("repairs with put semantics, keeps the note, and never creates", async () => {
  history.replaceState(null, "", "/posts/harness?repair=7"); api.list.mockImplementation(() => ok([row({ status: "orphaned", reason: "not-found" })])); const root = await render();
  expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toBe("note text"); selectWord(root); click("save"); await settle();
  expect(api.repair).toHaveBeenCalledWith(7, "harness", expect.objectContaining({ block_text: "before selected after", start: 7, end: 15 }), expect.any(AbortSignal)); expect(api.create).not.toHaveBeenCalled(); expect(api.update).not.toHaveBeenCalled();
});

it("puts the control and editor right after the selected block and returns focus on cancel and Escape", async () => {
  const root = await render(article("<p data-annotation-block=\"block-a\">before <em>selected</em> after</p><p>later</p>")); selectWord(root);
  expect(root.querySelector("p")!.nextElementSibling!.querySelector("button")!.textContent).toBe("annotate selection");
  act(() => button("annotate selection").focus()); click("annotate selection");
  expect(document.activeElement).toBe(root.querySelector("p + .annotation-slot textarea"));
  click("cancel"); expect(document.activeElement).toBe(button("annotate selection"));
  click("annotate selection"); act(() => { document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
  expect(document.querySelector("textarea")).toBeNull(); expect(document.activeElement).toBe(button("annotate selection"));
});

it("focuses the saved note's displayed marker, or the note after a failed save", async () => {
  vi.spyOn(Element.prototype, "getClientRects").mockImplementation(function (this: Element) { return (this.matches("summary") ? [{}] : []) as unknown as DOMRectList; });
  api.create.mockImplementationOnce(() => fail("selection is ambiguous")).mockImplementationOnce(() => ok(row({ id: 3 })));
  const changed = '<p data-annotation-block="block-a"><span class="ann" data-annotation-id="3"><mark>selected</mark><sup class="ann-ref-wide"><a href="#note-1-narrow">1</a></sup></span></p><details class="ann-note" data-annotation-id="3"><summary>note 1</summary></details>';
  const root = await render(article(), { onChanged: async () => { root.innerHTML = changed; } }); selectWord(root); click("annotate selection");
  type(document.querySelector("textarea")!, "note text"); act(() => button("save").focus()); click("save"); await settle();
  expect(document.activeElement).toBe(document.querySelector("textarea"));
  click("save"); await settle();
  expect(document.activeElement).toBe(root.querySelector("summary"));
});
