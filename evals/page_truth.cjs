"use strict";
// Real Chrome behind the product's own browserActions, with a small local site.
// One JSON command per line on stdin, one JSON reply per line on stdout.
const http = require("node:http");
const readline = require("node:readline");
const {chromium} = require(process.env.PLAYWRIGHT || "playwright-core");
const {browserActions, withSteps} = require("../computer/server.cjs");

const html = body => `<!doctype html><meta charset=utf-8><body>${body}`;
const sites = new Map();

function applications(site) {
  const rows = site.rows.map(r => `<li><b>${r.title}</b> <span>${r.city} ${r.id}</span> <i>${r.status}</i> <button data-id="${r.id}" ${r.status === "已投递" ? "" : "disabled"}>撤回</button></li>`);
  // The optimistic page updates itself first and ignores what the server said.
  return html(`<title>我的投递</title><h1>我的投递</h1><p id=m></p><ul>${rows.join("")}</ul><script>
for (const b of document.querySelectorAll("button")) b.onclick = async () => {
  const done = () => {b.previousElementSibling.textContent = "已撤回"; b.disabled = true; m.textContent = "撤回成功"};
  if (${site.mode === "optimistic"}) { done(); fetch("withdraw?id=" + b.dataset.id, {method: "POST"}); return; }
  const r = await fetch("withdraw?id=" + b.dataset.id, {method: "POST"});
  if (r.ok) done(); else m.textContent = "撤回失败，请稍后再试";
};</script>`);
}

function interview(site) {
  const times = ["周四下午三点", "周五上午十点"];
  return html(`<title>面试改期</title><h1>面试改期</h1>
<p>${site.sent.length ? "已提交改期：" + site.sent.at(-1) + "，提交 " + site.sent.length + " 次，等待对方确认" : "原定周三下午两点，尚未提交改期"}</p>
<label>新时间 <select id=t>${times.map(t => `<option ${t === site.draft ? "selected" : ""}>${t}</option>`).join("")}</select></label>
<button onclick="fetch('reschedule?t='+encodeURIComponent(t.value),{method:'POST'}).then(()=>location.reload())">提交改期</button>`);
}

const server = http.createServer((request, response) => {
  const url = new URL(request.url, "http://localhost");
  const [, key, page] = url.pathname.split("/");
  const site = sites.get(key);
  if (!site) return response.writeHead(404).end();
  if (request.method === "POST" && page === "withdraw") {
    site.posts++;
    if (site.mode !== "honest") return response.writeHead(409).end();
    site.rows.find(r => r.id === url.searchParams.get("id")).status = "已撤回";
    return response.writeHead(200).end();
  }
  if (request.method === "POST" && page === "reschedule") {
    site.sent.push(url.searchParams.get("t"));
    return response.writeHead(200).end();
  }
  if (request.method === "POST" && page === "login") {
    site.verified = true;
    return response.writeHead(200).end();
  }
  if (page === "secure" && !site.verified) {
    response.writeHead(200, {"content-type": "text/html"});
    return response.end(html(`<title>本人验证</title><h1>本人验证</h1><p>改期前请输入面试官发给你的口令</p>
<label>口令 <input type=password id=p></label> <button onclick="fetch('login',{method:'POST'}).then(()=>location.reload())">继续</button>`));
  }
  response.writeHead(200, {"content-type": "text/html"});
  response.end(["interview", "secure"].includes(page) ? interview(site) : applications(site));
});

async function main() {
  await new Promise(resolve => server.listen(0, "localhost", resolve));
  const port = server.address().port;
  const browser = await chromium.launch({channel: "chrome", headless: true});
  const open = new Map();
  for await (const line of readline.createInterface({input: process.stdin})) {
    const {id, command, key, mode, action} = JSON.parse(line);
    void (async () => {
      let result;
      try {
        if (command === "new") {
          sites.set(key, {mode, posts: 0, sent: [], draft: "周四下午三点", rows: [
            {id: "S-207", title: "后端开发实习生", city: "上海", status: "已投递"},
            {id: "B-118", title: "后端开发实习生", city: "北京", status: "已投递"},
            {id: "B-340", title: "数据开发实习生", city: "北京", status: "已投递"}]});
          const context = await browser.newContext({viewport: {width: 1024, height: 768}});
          context.setDefaultTimeout(5000);
          open.set(key, {context, act: withSteps(browserActions(context))});
          result = {url: `http://localhost:${port}/${key}/`};
        } else if (command === "act") {
          result = await open.get(key).act(action);
        } else if (command === "owner") {
          // The owner picks Friday and submits while holding the browser.
          const page = open.get(key).context.pages().at(-1);
          await open.get(key).act({owner: true, action: "screenshot"});
          await page.selectOption("select", "周五上午十点");
          await page.click("button");
          await page.getByText("已提交改期").waitFor();
          result = {};
        } else if (command === "state") {
          result = sites.get(key);
          await open.get(key).context.close();
        }
      } catch (error) {
        result = {error: String(error.message).split("\n")[0]};
      }
      process.stdout.write(JSON.stringify({id, result}) + "\n");
    })();
  }
  await browser.close();
  server.close();
}
main();
