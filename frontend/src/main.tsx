import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { openInMusicApp } from "./musicApp";
import { ThemeProvider } from "./theme";
import "@radix-ui/themes/styles.css";
import "@fontsource-variable/dm-sans";
import "./index.css";

const root = document.getElementById("root");
if (!root) {
  throw new Error("Missing #root");
}

openInMusicApp();
createRoot(root).render(
  <StrictMode>
    <ThemeProvider>
      <App />
    </ThemeProvider>
  </StrictMode>,
);
