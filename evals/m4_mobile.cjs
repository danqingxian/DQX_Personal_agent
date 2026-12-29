// Smoke test for a private dqx-next instance. Creates persistent sessions and,
// on first use, two tool-free bots. Uses the configured model.
const { chromium, devices } = require("playwright-core");
const { DQX_URL, DQX_TOKEN, CHROMIUM_PATH } = process.env;

async function exercise(mobile) {
  const pause = () => new Promise(resolve => setTimeout(resolve, 500));
  const id = () => crypto.randomUUID();
  const key = "m4-" + id().slice(0, 8);
  const base = "/api/sessions/" + key;
  async function api(path, body) {
    const options = body ? {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({request_id: id(), ...body})
    } : {};
    const res = await fetch(path, {...options, redirect: "error"});
    if (!res.ok) throw Object.assign(new Error(path.split("/")[2] + " HTTP " + res.status), {status: res.status});
    return res.json();
  }
  const {bots, main} = await api("/api/bots");
  const lead = bots.find(bot => bot.name === main);
  if (!mobile) {
    const members = [main, "writer", "coach"];
    if (new Set(members).size !== 3) throw Error("main name conflicts with a worker");
    for (const [name, persona] of [
      ["writer", "你是简历编辑，简明回复，不转发。"],
      ["coach", "你是面试教练，简明回复，不转发。"]
    ]) {
      const worker = bots.find(bot => bot.name === name);
      if (worker) {
        if (worker.tools.length || worker.persona !== persona) throw Error("unrelated worker");
        continue;
      }
      await api("/api/bots", {bot: {name, model: lead.model, persona, tools: [], memory: name, hosts: []}});
    }
    await api(base + "/group", {members, default: main});
    const sent = await api(base + "/group/messages", {
      input: members.map(n => "@" + n).join(" ") + " 请各自只说自己的角色名，勿使用 @ 或工具。"
    });
    if (sent.turns.length !== members.length) throw Error("member count");
    for (let i = 0; i < 120; i++) {
      const snap = await api(base + "/snapshot");
      if (!snap.turns.length) {
        const speakers = snap.timeline.filter(t => t.speaker !== "owner" && t.text).map(t => t.speaker);
        const {threads} = await api(base + "/threads");
        if (speakers.length !== 3 || !members.every(name => speakers.includes(name) &&
            threads.some(t => t.kind === "member" && t.bot === name))) throw Error("incomplete group");
        return {session: key, group: true, threads: threads.length, speakers};
      }
      await pause();
    }
    throw Error("group timeout " + key);
  }
  if (!lead.tools.includes("hand_over")) throw Error("missing hand_over");
  await api(base + "/threads/main/turns", {
    input: "只做接管接口测试。请立即调用 hand_over，reason 写测试接管。主人点完成后只回复 TAKEOVER_OK，不用访问网站，也不要调用其他工具。"
  });
  let accepted = false, retries = 0;
  for (let i = 0; i < 120; i++) {
    const snap = await api(base + "/snapshot");
    if (snap.interactions.length && !accepted) {
      const card = snap.interactions[0];
      if (card.kind !== "handoff" || !card.prompt.url.startsWith("/api/browser/"))
        throw Error("unexpected wait " + card.kind);
      const url = card.prompt.url;
      // A cold first frame can return 503. Never retry owner input.
      let screen;
      try {
        screen = await api(url);
      } catch (error) {
        if (error.status !== 503) throw error;
        retries++;
        await pause();
        screen = await api(url);
      }
      const bitmap = new Image();
      bitmap.src = "data:image/png;base64," + screen.image;
      await bitmap.decode();
      if (bitmap.naturalWidth !== screen.width || bitmap.naturalHeight !== screen.height ||
          !navigator.maxTouchPoints || !/Android/.test(navigator.userAgent)) throw Error("invalid mobile view");
      const clicked = await api(url, {action: "click", x: 20, y: 20});
      if (!clicked.accepted) throw Error("click declined");
      await api("/api/interactions/" + card.id + "/respond", {answer: {decision: "done"}});
      accepted = true;
    }
    if (!snap.turns.length) {
      const done = snap.messages.some(m => m.role === "assistant" &&
        m.content.some(b => b.type === "text" && b.text.includes("TAKEOVER_OK")));
      if (!accepted || !done) throw Error("handoff incomplete " + key);
      return {session: key, emulated: "Pixel 7", retries, accepted, done};
    }
    await pause();
  }
  throw Error("handoff timeout " + key);
}

async function main() {
  if (!DQX_TOKEN || !/^http:\/\/127\.0\.0\.1:\d+$/.test(DQX_URL))
    throw Error("set DQX_TOKEN and DQX_URL for the local SSH tunnel");
  const browser = await chromium.launch({
    executablePath: CHROMIUM_PATH, env: {HOME: process.env.HOME, PATH: process.env.PATH}
  });
  try {
    for (const mobile of [false, true]) {
      const page = await browser.newPage(mobile ? devices["Pixel 7"] : {});
      await page.route("**/*", route => {
        const url = new URL(route.request().url());
        if (url.origin !== DQX_URL || !url.pathname.startsWith("/api/")) return route.abort();
        return route.continue({headers: {...route.request().headers(), authorization: "Bearer " + DQX_TOKEN}});
      });
      await page.goto(DQX_URL + "/api/bots");
      console.log(JSON.stringify(await page.evaluate(exercise, mobile)));
      await page.close();
    }
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error.name, String(error.message).slice(0, 125));
  process.exitCode = 1;
});
