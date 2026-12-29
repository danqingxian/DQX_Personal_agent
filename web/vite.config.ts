import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// Set DQX_API to use a different backend during development.
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      // The small apps' frames are served by DQX too.
      "/spaces": process.env.DQX_API ?? "http://localhost:8787",
      "/api": {
        target: process.env.DQX_API ?? "http://localhost:8787",
        configure: (proxy) => {
          // The proxy keeps the page's response open when DQX dies mid-stream, so the page
          // would wait out its 40 s silence timeout. Pass the cut on, as a direct connection would.
          proxy.on("proxyRes", (upstream, _request, response) => {
            upstream.on("close", () => {
              if (!upstream.complete) response.destroy();
            });
          });
        },
      },
    },
  },
  // The colour test reads tokens.css as text.
  test: { environment: "node", css: { include: [/tokens\.css/] } },
});
