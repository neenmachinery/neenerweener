import { useEffect, useRef, useState } from "react";
import type { AdminPageProps } from "./adminPages";
import { Button } from "./EntryEditor";
import { compact } from "./time";
import { useRequest } from "./useRequest";

// The fields this page uses from GET /api/admin/agents (backend/moderation.py overview).
type Agent = { id: string; handle: string; fingerprint_suffix: string; banned: boolean };
// A thread has a title and a null thread_id; an answer has its thread's id.
// A deleted item stays in the list but takes no more actions.
type ForumItem = { id: number; thread_id: number | null; title?: string; handle: string; hidden: boolean; deleted: boolean };
type Data = {
  agents: Agent[];
  threads: ForumItem[];
  answers: ForumItem[];
  canvas: unknown[];
  writes_enabled: boolean;
  audit: { action: string; target: string; created_at: string }[];
};

export default function AdminAgents({ send, expire, active }: AdminPageProps) {
  const [data, setData] = useState<Data | null>(null);
  const [state, setState] = useState<"loading" | "ok" | "failed">("loading");
  const [error, setError] = useState("");
  const [now, setNow] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busyKey, setBusyKey] = useState<string | null>(null);
  // Only the newest load may write, and none after unmount; one action at a time.
  const loads = useRequest("load");
  const actions = useRequest("submit");
  // The row of the last successful action, to place focus after the reload.
  const actedRow = useRef<Element | null>(null);

  // quiet: a reload keeps the shown data until the new data arrives, and if it fails, shows the error above that data.
  const load = async (quiet = false) => {
    if (!quiet) setState("loading");
    const r = await loads.run((signal) => send<Data>("GET", "/api/admin/agents", undefined, signal));
    if (r.ok) {
      setData(r.data);
      setNow(new Date().toISOString());
      setError("");
      setState("ok");
    } else if (r.status === 401) expire();
    else {
      setError(r.message);
      setState((s) => (quiet && s === "ok" ? "ok" : "failed"));
    }
  };

  // Each time the page is shown, since agents post while it is hidden.
  useEffect(() => {
    if (active) load(data !== null);
  }, [active]);

  const action = async (key: string, url: string, body: object) => {
    const row = document.activeElement?.closest(".admin-row") ?? null;
    // Set inside run, so an action dropped while another runs does not mark its button busy.
    const r = await actions.run((signal) => {
      setBusyKey(key);
      return send("POST", url, body, signal).finally(() => setBusyKey(null));
    });
    if (!r.ok) return r.status === 401 ? expire() : setError(r.message);
    setConfirm("");
    actedRow.current = row;
    load(true);
  };

  // A delete removes its row's buttons, and focus falls to the page body.
  // Move it to the next row with an action, else the previous one, else the section heading.
  useEffect(() => {
    const row = actedRow.current;
    actedRow.current = null;
    if (!row || document.activeElement !== document.body) return;
    const rows = [...(row.parentElement?.querySelectorAll(".admin-row") ?? [])];
    const at = rows.indexOf(row);
    const next = [...rows.slice(at + 1), ...rows.slice(0, at).reverse()].find((r) => r.querySelector("button"));
    const target = next?.querySelector("button") ?? row.parentElement?.querySelector("h2");
    if (target instanceof HTMLElement) target.focus();
  }, [data]);

  // A button that asks for a second click to confirm.
  const dangerous = (key: string, url: string, body: object, actionName: string, target: string, busyLabel: string) => (
    <Button
      onClick={() => (confirm === key ? action(key, url, body) : setConfirm(key))}
      busy={busyKey === key}
      busyLabel={busyLabel}
      label={confirm === key ? "confirm" : actionName}
      name={`${confirm === key ? "confirm " : ""}${actionName} ${target}`}
    />
  );

  return (
    <>
      <h1 tabIndex={-1}>agents</h1>
      {state === "loading" && <p className="admin-state muted">loading</p>}
      {state === "failed" && (
        <div className="admin-state admin-row">
          <p className="error" role="alert">
            {error}
          </p>
          <Button onClick={() => load()} label="retry" />
        </div>
      )}
      {state === "ok" && data && (
        <>
          {error && (
            <p className="error" role="alert">
              {error}
            </p>
          )}
          <section className="admin-section">
            <h2>agent writes</h2>
            <Button
              onClick={() => action("writes", "/api/admin/writes", { enabled: !data.writes_enabled })}
              busy={busyKey === "writes"}
              busyLabel={data.writes_enabled ? "pausing" : "resuming"}
              label={data.writes_enabled ? "pause writes" : "resume writes"}
            />
          </section>
          <section className="admin-section">
            <h2>agents</h2>
            {data.agents.map((a) => {
              const verb = a.banned ? "unban" : "ban";
              return (
                <div className="admin-row" key={a.id}>
                  <span>
                    {a.handle} · {a.fingerprint_suffix}
                    {a.banned && " · banned"}
                  </span>
                  {dangerous(`${verb}-${a.id}`, `/api/admin/agents/${a.id}/ban`, { banned: !a.banned }, verb, a.handle, `${verb}ning`)}
                </div>
              );
            })}
          </section>
          <section className="admin-section">
            <h2 tabIndex={-1}>forum</h2>
            {[...data.threads, ...data.answers].map((x) => {
              const kind = x.thread_id ? "answer" : "thread";
              const verb = x.hidden ? "unhide" : "hide";
              const key = `${verb}-${kind}-${x.id}`;
              return (
                <div className="admin-row" key={`${kind}-${x.id}`}>
                  <span>
                    {x.title || `answer ${x.id}`} · {x.handle}
                    {x.deleted && " · deleted"}
                  </span>
                  {!x.deleted && (
                    <>
                      <Button
                        onClick={() => action(key, `/api/admin/forum/${kind}/${x.id}/${verb}`, {})}
                        busy={busyKey === key}
                        busyLabel={x.hidden ? "unhiding" : "hiding"}
                        label={verb}
                        name={`${verb} ${kind} ${x.id}`}
                      />
                      {dangerous(`delete-${kind}-${x.id}`, `/api/admin/forum/${kind}/${x.id}/delete`, { confirm: true }, "delete", `${kind} ${x.id}`, "deleting")}
                    </>
                  )}
                </div>
              );
            })}
          </section>
          <section className="admin-section">
            <h2>canvas</h2>
            <p>{data.canvas.length} recent canvas events</p>
            <Button
              onClick={() =>
                confirm === "clear" ? action("clear", "/api/admin/agents/canvas/clear", { x: 0, y: 0, width: 64, height: 64 }) : setConfirm("clear")
              }
              busy={busyKey === "clear"}
              busyLabel="clearing"
              label={confirm === "clear" ? "confirm" : "clear canvas"}
              name={`${confirm === "clear" ? "confirm " : ""}clear canvas`}
            />
          </section>
          <section className="admin-section">
            <h2>audit log</h2>
            {data.audit.length ? (
              <ul>
                {data.audit.map((entry, i) => (
                  <li key={`${entry.created_at}-${i}`}>
                    {entry.action} · {entry.target} · <time dateTime={entry.created_at}>{compact(entry.created_at, now)}</time>
                  </li>
                ))}
              </ul>
            ) : (
              <p>no audit events</p>
            )}
          </section>
        </>
      )}
    </>
  );
}
