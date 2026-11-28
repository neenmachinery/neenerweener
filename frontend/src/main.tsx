import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import "./index.css";

const root = document.getElementById("root")!;
const serverMarkup = root.innerHTML;
const serverUrl = location.pathname + location.search;

// createRoot replaces the server markup, and an uncaught render error empties the root. Put the server page back
// instead of a blank page; after a client-side navigation that markup is another page's, so load the new URL instead.
createRoot(root, {
  onUncaughtError(error) {
    console.error(error);
    if (location.pathname + location.search === serverUrl) {
      root.innerHTML = serverMarkup;
      // The restored markup is the no-JS page; drop the "js" class from index.html so its no-JS fallbacks show.
      document.documentElement.classList.remove("js");
    } else {
      location.reload();
    }
  },
}).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
