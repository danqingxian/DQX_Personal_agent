"use strict";
// Adapted from Nuphos apps/desktop/electron/main/local-runtime/browser-page.ts
// d16817bc8bb157e5e05a4611a2251be6555cfbf5. Copyright 2026 Zeabur Inc.
// Apache-2.0, see Nuphos-LICENSE and Nuphos-NOTICE in this directory.
// Changed Electron WebContents to Playwright Page. Losing the document ends
// this isolated desk. A click whose response was lost is never sent again.
function onPage(page, work, ms = 7500) {
  return new Promise((resolve, reject) => {
    const fail = (message) => {
      stop();
      reject(new Error(message));
    };
    const onNavigation = () => fail("The document changed during the call.");
    const onGone = () => fail("The tab closed or crashed during the call.");
    const timer = setTimeout(() => fail("The browser call timed out."), ms);
    const stop = () => {
      clearTimeout(timer);
      page.off("framenavigated", onNavigation);
      page.off("close", onGone);
      page.off("crash", onGone);
    };
    page.on("framenavigated", onNavigation);
    page.on("close", onGone);
    page.on("crash", onGone);
    work.finally(stop).then(resolve, reject);
  });
}
module.exports = { onPage };
