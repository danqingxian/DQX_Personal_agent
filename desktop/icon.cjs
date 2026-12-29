"use strict";
// Draws the app icon from dqx's portrait, the same face the page uses.
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("../web/node_modules/playwright-core");

async function render(folder) {
  fs.mkdirSync(folder, { recursive: true });
  const face = fs.readFileSync(path.join(__dirname, "../web/src/assets/crew/dqx.jpg")).toString("base64");
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ offline: true });
    await page.setContent(`<style>body{margin:0;display:grid;place-content:center;height:100vh}img{width:81vw;height:81vw;border-radius:22.5%;object-fit:cover}</style><img src="data:image/jpeg;base64,${face}">`);
    await page.locator("img").evaluate((img) => img.decode());
    for (const side of [16, 32, 128, 256, 512]) {
      for (const scale of [1, 2]) {
        const pixels = side * scale;
        await page.setViewportSize({ width: pixels, height: pixels });
        await page.screenshot({ path: path.join(folder, `icon_${side}x${side}${scale === 2 ? "@2x" : ""}.png`), omitBackground: true });
      }
    }
  } finally {
    await browser.close();
  }
}
render(process.argv[2]).catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
