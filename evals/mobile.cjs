// API check in a mobile browser profile, independent of the frontend build.
const { chromium, devices } = require("playwright-core");
const { randomUUID } = require("node:crypto");

async function check() {
  const { DQX_URL, DQX_TOKEN, CHROMIUM_PATH } = process.env;
  const browser = await chromium.launch({
    executablePath: CHROMIUM_PATH,
    env: { HOME: process.env.HOME, PATH: process.env.PATH },
  });
  try {
    const page = await browser.newPage({
      ...devices["Pixel 7"],
      extraHTTPHeaders: { Authorization: "Bearer " + DQX_TOKEN },
    });
    const url = DQX_URL + "/api/sessions/mobile-" + randomUUID();
    const visit = await page.goto(url + "/snapshot");
    if (visit.status() !== 200) throw Error("snapshot");
    const ok = await page.evaluate(async (url) => {
      const signal = AbortSignal.timeout(60000);
      const result = await fetch(url + "/threads/main/turns", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ input: "Reply only DQX_OK", request_id: crypto.randomUUID() }),
        signal,
      });
      if (result.status !== 201) return false;
      const { turn } = await result.json();
      const stream = await fetch(url + "/events", { signal });
      const reader = stream.body.pipeThrough(new TextDecoderStream()).getReader();
      let buffer = "";
      while (!buffer.includes('"turn.succeeded"')) {
        const part = await reader.read();
        if (part.done || buffer.includes('"turn.failed"')) return false;
        buffer += part.value;
      }
      await reader.cancel();
      const snap = await (await fetch(url + "/snapshot", { signal })).json();
      return navigator.maxTouchPoints > 0 && /Android/.test(navigator.userAgent) &&
        !snap.turns.length && snap.messages.length === 2 &&
        snap.messages[1].turn === turn.id && snap.messages[1].content[0].text.trim() === "DQX_OK";
    }, url);
    if (!ok) throw Error("mobile");
    console.log("Pixel 7 emulation PASS: authenticated fetch, 201, SSE, DQX_OK, snapshot");
  } finally {
    await browser.close();
  }
}

check().catch((error) => {
  console.error("mobile FAIL", error.name);
  process.exitCode = 1;
});
