// The state behind one "copy" button, shared by post code blocks and the code file view.
//
// copy(text) puts text on the clipboard and calls show(true) only once the browser has taken it, then show(false)
// 1.5 s after the latest success (each success restarts the wait). It never claims a copy that did not happen:
// navigator.clipboard is missing on non-secure origins (plain http on a LAN), and writeText rejects when the browser
// refuses; both just leave (or put back) the "copy" label. stop() cancels the reset and ignores copies still in
// flight; the copier stays usable afterwards (StrictMode stops effects and runs them again).
export const COPIED_MS = 1500;

export function copier(show: (copied: boolean) => void) {
  let timer: number | undefined;
  let generation = 0;
  // async, so a missing clipboard (TypeError) or a synchronous throw becomes a rejection. The body up to the call
  // runs synchronously, so writeText still sees the click's user activation.
  const write = async (text: string) => navigator.clipboard.writeText(text);
  return {
    copy(text: string) {
      const mine = generation;
      write(text).then(
        () => {
          if (mine !== generation) return;
          clearTimeout(timer);
          show(true);
          timer = window.setTimeout(() => show(false), COPIED_MS);
        },
        () => {
          if (mine !== generation) return;
          clearTimeout(timer);
          show(false);
        },
      );
    },
    stop() {
      generation++;
      clearTimeout(timer);
    },
  };
}

export type Copier = ReturnType<typeof copier>;
