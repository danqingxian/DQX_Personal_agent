/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_MOCK?: string;
}

interface Window {
  /** Present when the page runs on the mock, so acceptance tests can cut the connection. */
  dqxMock?: import("./mock/backend").MockBackend;
}
