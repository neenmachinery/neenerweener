import { useEffect, useState } from "react";
import { Avatar } from "./App";
import type { AdminPageProps } from "./adminPages";
import { Button } from "./EntryEditor";
import { useRequest } from "./useRequest";

// A link row per page, with what that page holds: the entry count and the poster.
export default function AdminOverview({ send, profile, loadProfile, active }: AdminPageProps) {
  const [count, setCount] = useState<number | null>(null);
  const [state, setState] = useState<"loading" | "ok" | "failed">("loading");
  const [error, setError] = useState("");
  // Only the newest load may write, and none after unmount, so a slow older reply cannot overwrite a newer count.
  const { run } = useRequest("load");

  // quiet: a refresh keeps the shown count until the new one arrives, and if it fails, shows the error above that count.
  const load = async (quiet = false) => {
    if (!quiet) setState("loading");
    const [c, p] = await run((signal) =>
      Promise.all([send<{ entry_count: number }>("GET", "/api/admin/overview", undefined, signal), loadProfile()]),
    );
    const failed = !c.ok ? c : !p.ok ? p : null;
    if (c.ok) setCount(c.data.entry_count);
    setError(failed ? failed.message : "");
    setState((s) => (!failed || (quiet && s === "ok") ? "ok" : "failed"));
  };

  // Each time the page is shown, since posts and deletes on other pages change the count.
  useEffect(() => {
    if (active) load(count !== null);
  }, [active]);

  return (
    <>
      <h1 tabIndex={-1}>overview</h1>
      {state === "loading" && <p className="admin-state muted">loading</p>}
      {state === "failed" && (
        <div className="admin-state admin-row">
          <p className="error" role="alert">
            {error}
          </p>
          <Button onClick={() => load()} label="retry" />
        </div>
      )}
      {state === "ok" && error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {state === "ok" && profile && count !== null && (
        <ul className="admin-links">
          <li>
            <a href="/admin/timeline">
              <span className="label">timeline</span>
              <span className="muted">{count === 1 ? "1 entry" : `${count.toLocaleString("en")} entries`}</span>
            </a>
          </li>
          <li>
            <a href="/admin/profile">
              <span className="label">profile</span>
              <span className="identity">
                <Avatar profile={profile} size={24} />
                <span className="name">{profile.display_name}</span>
                {profile.handle && <span className="muted">@{profile.handle}</span>}
              </span>
            </a>
          </li>
        </ul>
      )}
    </>
  );
}
