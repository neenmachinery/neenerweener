// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, test, vi } from "vitest";
import AdminAgents from "./AdminAgents";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const props = (send: any, expire = vi.fn(), active = true) => ({ send, expire, profile: null, loadProfile: vi.fn(), setProfile: vi.fn(), active });
let root: Root | undefined;
afterEach(() => { act(() => root?.unmount()); root = undefined; document.body.innerHTML = ""; });
const render = async (send: any, expire?: any, active = true) => {
  const node = document.createElement("div"); document.body.append(node);
  await act(async () => { root = createRoot(node); root.render(<AdminAgents {...props(send, expire, active)} />); await Promise.resolve(); });
};
const data = { agents: [{ id: "agent-1", handle: "alice", fingerprint_suffix: "1234", created_at: "2026-01-01T00:00:00Z", banned: false }], threads: [{ id: 1, title: "thread", handle: "a", hidden: false, deleted: false }], answers: [{ id: 1, thread_id: 9, handle: "b", hidden: false, deleted: false }], canvas: [], writes_enabled: true, audit: [{ action: "ban_agent", target: "agent-1", created_at: "2026-01-01T00:00:00Z" }] };
const ok = (data: unknown) => ({ ok: true, status: 200, data, message: "" });

test("initial 401 expires and reloads after login", async () => {
  const expire = vi.fn(); const send = vi.fn().mockResolvedValueOnce({ ok: false, status: 401, message: "expired" }).mockResolvedValueOnce(ok(data));
  await render(send, expire);
  await act(async () => { root!.render(<AdminAgents {...props(send, expire, false)} />); await Promise.resolve(); });
  await act(async () => { root!.render(<AdminAgents {...props(send, expire, true)} />); await Promise.resolve(); });
  expect(expire).toHaveBeenCalledOnce();
  expect(send).toHaveBeenCalledTimes(2);
  expect(document.body.textContent).toContain("alice");
});

test("moderation controls have target-specific names and banned state", async () => {
  await render(vi.fn().mockResolvedValue(ok(data)));
  expect(document.querySelector('[aria-label="ban alice"]')).not.toBeNull();
  expect(document.querySelector('[aria-label="delete thread 1"]')).not.toBeNull();
  expect(document.querySelector('[aria-label="delete answer 1"]')).not.toBeNull();
  expect(document.body.textContent).toContain("ban_agent");
  const ban = document.querySelector<HTMLButtonElement>('[aria-label="ban alice"]')!;
  act(() => ban.click());
  expect(document.querySelector('[aria-label="confirm ban alice"]')).not.toBeNull();
});

test("a held ban disables its control, drops a second click, then reloads", async () => {
  let release!: (value: any) => void;
  const held = new Promise((resolve) => (release = resolve));
  const send = vi.fn(async (_method: string, url: string) => url === "/api/admin/agents" ? ok(data) : held);
  await render(send);
  act(() => document.querySelector<HTMLButtonElement>('[aria-label="ban alice"]')!.click());
  await act(async () => { document.querySelector<HTMLButtonElement>('[aria-label="confirm ban alice"]')!.click(); await Promise.resolve(); });
  const button = document.querySelector<HTMLButtonElement>('[aria-label="confirm ban alice"]')!;
  expect(button.getAttribute("aria-busy")).toBe("true");
  expect(button.getAttribute("aria-disabled")).toBe("true");
  expect(button.textContent).toContain("banning");
  button.click();
  expect(send.mock.calls.filter(([, url]) => url !== "/api/admin/agents")).toHaveLength(1);
  await act(async () => { release(ok({})); await Promise.resolve(); await Promise.resolve(); });
  expect(button.getAttribute("aria-busy")).toBe("false");
});

test("successful ban reload shows banned state and unban", async () => {
  const banned = { ...data, agents: [{ ...data.agents[0], banned: true }] };
  const send = vi.fn().mockResolvedValueOnce(ok(data)).mockResolvedValueOnce(ok({})).mockResolvedValueOnce(ok(banned)).mockResolvedValue(ok(banned));
  await render(send);
  act(() => document.querySelector<HTMLButtonElement>('[aria-label="ban alice"]')!.click());
  await act(async () => { document.querySelector<HTMLButtonElement>('[aria-label="confirm ban alice"]')!.click(); await Promise.resolve(); });
  expect(document.body.textContent).toContain("alice · 1234 · banned");
  expect(document.querySelector('[aria-label="unban alice"]')).not.toBeNull();
});

test("delete confirmation includes forum kind", async () => {
  const send = vi.fn().mockResolvedValue(ok({ ...data, agents: [] }));
  await render(send);
  const deletes = [...document.querySelectorAll('button[aria-label^="delete "]')];
  expect(deletes).toHaveLength(2);
  act(() => (deletes[0] as HTMLButtonElement).click());
  expect(deletes[0].getAttribute("aria-label")).toBe("confirm delete thread 1");
  expect(deletes[1].getAttribute("aria-label")).toBe("delete answer 1");
});

test("shows loading until the data arrives", async () => {
  let release!: (value: any) => void;
  await render(vi.fn(() => new Promise((resolve) => (release = resolve))));
  expect(document.querySelector(".admin-state")?.textContent).toBe("loading");
  await act(async () => { release(ok(data)); await Promise.resolve(); });
  expect(document.querySelector(".admin-state")).toBeNull();
  expect(document.body.textContent).toContain("alice");
});

test("a failed load shows the error and a retry that reloads", async () => {
  const send = vi.fn().mockResolvedValueOnce({ ok: false, status: 500, message: "server error" }).mockResolvedValueOnce(ok(data));
  await render(send);
  expect(document.querySelector('[role="alert"]')?.textContent).toBe("server error");
  const retry = [...document.querySelectorAll("button")].find((b) => b.firstElementChild?.textContent === "retry");
  expect(retry).toBeDefined();
  await act(async () => { retry!.click(); await Promise.resolve(); });
  expect(send).toHaveBeenCalledTimes(2);
  expect(document.body.textContent).toContain("alice");
});

test("a successful reload clears the old error", async () => {
  const send = vi.fn().mockResolvedValueOnce({ ok: false, status: 500, message: "server error" }).mockResolvedValueOnce(ok(data));
  await render(send);
  await act(async () => { root!.render(<AdminAgents {...props(send, vi.fn(), false)} />); await Promise.resolve(); });
  await act(async () => { root!.render(<AdminAgents {...props(send, vi.fn(), true)} />); await Promise.resolve(); });
  expect(document.body.textContent).toContain("alice");
  expect(document.querySelector('[role="alert"]')).toBeNull();
});

test("a failed quiet reload keeps the shown data with the error, and a later success clears it", async () => {
  const send = vi.fn().mockResolvedValueOnce(ok(data)).mockResolvedValueOnce({ ok: false, status: 500, message: "server error" }).mockResolvedValueOnce(ok(data));
  await render(send);
  const reshow = async () => {
    await act(async () => { root!.render(<AdminAgents {...props(send, vi.fn(), false)} />); await Promise.resolve(); });
    await act(async () => { root!.render(<AdminAgents {...props(send, vi.fn(), true)} />); await Promise.resolve(); });
  };
  await reshow();
  expect(send).toHaveBeenCalledTimes(2);
  expect(document.body.textContent).toContain("alice");
  expect(document.querySelector('[aria-label="ban alice"]')).not.toBeNull();
  expect(document.querySelector('[role="alert"]')?.textContent).toBe("server error");
  await reshow();
  expect(send).toHaveBeenCalledTimes(3);
  expect(document.body.textContent).toContain("alice");
  expect(document.querySelector('[role="alert"]')).toBeNull();
});

test("unmount aborts the running load", async () => {
  let signal: AbortSignal | undefined;
  await render(vi.fn((_method: string, _url: string, _body: unknown, s?: AbortSignal) => { signal = s; return new Promise(() => {}); }));
  act(() => root!.unmount());
  root = undefined;
  expect(signal?.aborted).toBe(true);
});

test("a second action while one runs does not mark its button busy", async () => {
  const send = vi.fn(async (_method: string, url: string) => url === "/api/admin/agents" ? ok(data) : new Promise(() => {}));
  await render(send);
  await act(async () => { document.querySelector<HTMLButtonElement>(".admin-section button")!.click(); await Promise.resolve(); });
  const hide = document.querySelector<HTMLButtonElement>('[aria-label="hide thread 1"]')!;
  await act(async () => { hide.click(); await Promise.resolve(); });
  expect(hide.getAttribute("aria-busy")).toBe("false");
  expect(send.mock.calls.filter(([, url]) => url !== "/api/admin/agents")).toHaveLength(1);
});

test("a deleted thread and answer show deleted and offer no actions", async () => {
  const deleted = { ...data, threads: [{ ...data.threads[0], deleted: true }], answers: [{ ...data.answers[0], deleted: true }] };
  await render(vi.fn().mockResolvedValue(ok(deleted)));
  const rows = [...document.querySelectorAll(".admin-section:nth-of-type(3) .admin-row")];
  expect(rows.map((row) => row.textContent)).toEqual(["thread · a · deleted", "answer 1 · b · deleted"]);
  expect(rows.flatMap((row) => [...row.querySelectorAll("button")])).toHaveLength(0);
});

test("deleting a forum item moves focus to the next row's action, else the previous, else the heading", async () => {
  const deleteBy = async (send: any, name: string) => {
    const button = () => document.querySelector<HTMLButtonElement>(`[aria-label="${name}"], [aria-label="confirm ${name}"]`)!;
    button().focus();
    act(() => button().click());
    await act(async () => { button().click(); await Promise.resolve(); await Promise.resolve(); });
    expect(send).toHaveBeenCalledWith("POST", expect.stringContaining("/delete"), { confirm: true }, expect.anything());
  };
  const thread = { ...data.threads[0], deleted: true };
  const answer = { ...data.answers[0], deleted: true };
  let after = data;
  const send = vi.fn(async (method: string) => method === "POST" ? ok({}) : ok(after));
  await render(send);
  after = { ...data, threads: [thread] };
  await deleteBy(send, "delete thread 1");
  expect(document.activeElement?.getAttribute("aria-label")).toBe("hide answer 1");

  after = { ...data, threads: [thread], answers: [answer] };
  await deleteBy(send, "delete answer 1");
  expect(document.activeElement?.textContent).toBe("forum");
});
