import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { createAnnotation, deleteAnnotation, listAnnotations, repairAnnotation, updateAnnotation, type Annotation, type AnnotationAnchor } from "./adminApi";
import { Button } from "./EntryEditor";
import { useRequest } from "./useRequest";

const candidates = "h1,h2,h3,h4,h5,h6,p,li";
const displayedBlockText = (contents: HTMLElement | DocumentFragment) => {
  const copy = contents.cloneNode(true) as ParentNode;
  copy.querySelectorAll(`${candidates},ol,ul,blockquote,pre,.ann-note,.ann-ref-wide,.ann-ref-narrow,.sidenote,.annotation-slot`).forEach((item) => item.remove());
  copy.querySelectorAll<HTMLElement>("[data-rendered-text]").forEach((item) => item.replaceChildren(item.dataset.renderedText ?? ""));
  return copy.textContent ?? "";
};
const displayedBlocks = (root: HTMLElement) => [...root.querySelectorAll<HTMLElement>(candidates)].filter((item) => {
  if (!displayedBlockText(item) || item.closest("pre,.ann-note,.annotation-slot")) return false;
  if (item.matches("li") && item.querySelector(":scope > p")) return false;
  return !item.matches("p") || !item.closest("li") || item.parentElement?.matches("li");
});
const kindOf = (block: HTMLElement) => block.matches("h1,h2,h3,h4,h5,h6") ? "heading" : block.closest("li") ? "list_item" : block.closest("blockquote") ? "blockquote_paragraph" : "paragraph";

export const selectedAnchor = (root: HTMLElement) => selected(root)?.anchor ?? null;
function selected(root: HTMLElement): { anchor: AnnotationAnchor; block: HTMLElement } | null {
  const selection = getSelection();
  if (!selection || selection.isCollapsed || !root.contains(selection.anchorNode) || !root.contains(selection.focusNode)) return null;
  const range = selection.getRangeAt(0);
  const startElement = range.startContainer.nodeType === Node.ELEMENT_NODE ? range.startContainer as Element : range.startContainer.parentElement;
  const endElement = range.endContainer.nodeType === Node.ELEMENT_NODE ? range.endContainer as Element : range.endContainer.parentElement;
  // A boundary inside replaced DOM has no corresponding server-rendered offset.
  if (startElement?.closest("[data-rendered-text]") || endElement?.closest("[data-rendered-text]")) return null;
  const startBlock = startElement?.closest(candidates) as HTMLElement | null;
  const endBlock = endElement?.closest(candidates) as HTMLElement | null;
  if (!startBlock || startBlock !== endBlock || !root.contains(startBlock) || startBlock.closest("pre,.ann-note,.annotation-slot") || !startBlock.textContent) return null;
  const block = startBlock.matches("p") || !startBlock.closest("li") ? startBlock : (startBlock.querySelector(":scope > p") as HTMLElement | null) ?? startBlock;
  const startRange = document.createRange(); startRange.selectNodeContents(block); startRange.setEnd(range.startContainer, range.startOffset);
  const endRange = document.createRange(); endRange.selectNodeContents(block); endRange.setEnd(range.endContainer, range.endOffset);
  const start = displayedBlockText(startRange.cloneContents()).length, end = displayedBlockText(endRange.cloneContents()).length;
  if (start >= end) return null;
  const blocks = displayedBlocks(root);
  return { anchor: { block_text: displayedBlockText(block), start, end, block_kind: kindOf(block), block_index_hint: blocks.indexOf(block) }, block };
}

type Props = { root: HTMLElement; slug: string; onChanged: () => Promise<unknown>; expire: () => void };
// The controls sit right after the block they act on: after a paragraph or heading, inside a list item before its nested list.
const place = (slot: HTMLElement, block: HTMLElement) => {
  const nested = block.matches("li") ? block.querySelector(":scope > :is(ul,ol)") : null;
  if (nested) nested.before(slot); else if (block.matches("li")) block.append(slot); else block.after(slot);
};
export function PostAnnotationAdmin({ root, slug, onChanged, expire }: Props) {
  const [anchor, setAnchor] = useState<AnnotationAnchor | null>(null); const [block, setBlock] = useState<HTMLElement | null>(null); const [note, setNote] = useState(""); const [error, setError] = useState(""); const [editing, setEditing] = useState<Annotation | null>(null); const [rows, setRows] = useState<Annotation[]>([]); const [open, setOpen] = useState(false);
  const editor = useRef<HTMLTextAreaElement>(null); const annotate = useRef<HTMLButtonElement>(null); const opener = useRef<Element | null>(null);
  const returnFocus = useRef(false); // after cancel, focus goes back to the opener on the next render
  const [slot] = useState(() => Object.assign(document.createElement("div"), { className: "annotation-slot" }));
  const { run, busy } = useRequest("submit"); const { run: load } = useRequest("load");
  const repairId = Number(new URLSearchParams(location.search).get("repair"));
  const refresh = async () => { const r = await load((signal) => listAnnotations(repairId ? undefined : slug, signal)); if (r.ok) { setRows(r.data); const repair = repairId && r.data.find((item) => item.id === repairId); if (repair && repair.status !== "resolved") { setEditing(repair); setNote(repair.note_text); } } else if (r.status === 401) expire(); };
  useEffect(() => { void refresh(); }, [slug]);
  const editingNote = editing?.status === "resolved";
  useEffect(() => { if (editingNote) return; const handler = () => { const next = selected(root); if (next) { setAnchor(next.anchor); setBlock(next.block); setError(""); } }; document.addEventListener("selectionchange", handler); return () => document.removeEventListener("selectionchange", handler); }, [root, editingNote]);
  useLayoutEffect(() => { if (!block) return; place(slot, block); return () => slot.remove(); }, [block]);
  useEffect(() => { if (open) editor.current?.focus(); }, [open]);
  useEffect(() => {
    if (!returnFocus.current) return; returnFocus.current = false;
    (opener.current instanceof HTMLElement && opener.current.isConnected && opener.current !== document.body ? opener.current : annotate.current)?.focus();
  });
  const start = (from: Annotation | null, at: HTMLElement | null) => { opener.current = document.activeElement; if (from) { setEditing(from); setNote(from.note_text); setAnchor(null); setBlock(at); } setOpen(true); };
  const cancel = () => { setEditing(null); setOpen(false); setError(""); returnFocus.current = true; };
  const save = async () => {
    if (!note.trim() || (!editing?.status || editing.status !== "resolved") && !anchor) return;
    const r = await run((signal) => editing?.status === "resolved" ? updateAnnotation(editing.id, note, signal) : editing ? repairAnnotation(editing.id, slug, anchor!, signal) : createAnnotation(slug, anchor!, note, signal));
    if (r.ok) { setAnchor(null); setBlock(null); setEditing(null); setOpen(false); setError(""); setNote(""); await onChanged(); await refresh();
      // The reloaded post shows the note number link on desktop and the "note N" row on phones; focus the displayed one.
      [...root.querySelectorAll<HTMLElement>(`.ann[data-annotation-id="${r.data.id}"] .ann-ref-wide a,.ann-note[data-annotation-id="${r.data.id}"] > summary`)].find((item) => item.getClientRects().length)?.focus(); }
    else if (r.status === 401) expire(); else { setError(r.message); editor.current?.focus(); }
  };
  const controls = open || editing
    ? <div className="annotation-editor" role="group" aria-label="annotate" onKeyDown={(e) => { if (e.key === "Escape") cancel(); }}><textarea ref={editor} readOnly={!!editing && editing.status !== "resolved"} value={note} onChange={(e) => setNote(e.target.value)} aria-label="note" /><div><Button onClick={save} busy={busy} label="save" /><Button onClick={cancel} label="cancel" /></div>{error && <p className="error" role="alert">{error}</p>}</div>
    : anchor && <Button ref={annotate} onClick={() => start(null, null)} label="annotate selection" />;
  return <>{block ? createPortal(controls, slot) : controls}{rows.flatMap((a) => [...root.querySelectorAll<HTMLElement>(`.ann[data-annotation-id="${a.id}"] > .sidenote,.ann-note[data-annotation-id="${a.id}"]`)].map((target, index) => createPortal(<span className="annotation-admin"><Button onClick={() => start(a, (target.closest(candidates) as HTMLElement | null) ?? target)} label="edit" /><Delete annotation={a} expire={expire} onDeleted={async () => { await onChanged(); await refresh(); }} /></span>, target, `${a.id}-${index}`)))}</>;
}
function Delete({ annotation, expire, onDeleted }: { annotation: Annotation; expire: () => void; onDeleted: () => void }) { const [confirm, setConfirm] = useState(false); const { run, busy } = useRequest("submit"); const remove = async () => { const r = await run((s) => deleteAnnotation(annotation.id, s)); if (r.ok) onDeleted(); else if (r.status === 401) expire(); }; return confirm ? <><Button onClick={remove} busy={busy} label="confirm delete" /><Button onClick={() => setConfirm(false)} label="cancel" /></> : <Button onClick={() => setConfirm(true)} label="delete" />; }
