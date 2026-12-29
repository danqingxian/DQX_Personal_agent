import "@fontsource/jetbrains-mono/400.css";
import "./styles/tokens.css";
import "./styles/base.css";
import "./styles/app.css";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { HttpBackend, type Backend } from "./api/client";
import { App } from "./App";
import { localLogin } from "./host";

async function main(): Promise<void> {
  let connect: (token: string) => Backend = (token) => new HttpBackend(token);
  // Written as a bare env check so the build drops the mock and its recordings.
  const mock = import.meta.env.VITE_MOCK === "1";
  if (import.meta.env.VITE_MOCK === "1") {
    const { MockBackend, loadRecordings } = await import("./mock/backend");
    const backend = new MockBackend(loadRecordings());
    window.dqxMock = backend;
    connect = () => backend;
  }
  const root = document.getElementById("root");
  if (!root) throw new Error("index.html has no #root");
  // Use the native session in memory only. Never pass its token in a URL.
  const nativeToken = mock ? null : await localLogin().catch(() => null);
  createRoot(root).render(
    <StrictMode>
      <App connect={connect} needsToken={!mock} nativeToken={nativeToken} />
    </StrictMode>,
  );
}

void main();
