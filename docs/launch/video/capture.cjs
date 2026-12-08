// Screenshots of the real Orca setup, "You're set up" and panel pages from a running demo engine.
//   node capture.cjs setup|done|spend|alert <base> <app key> <outdir>
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const [phase, base, key, dir] = process.argv.slice(2);

(async () => {
  const browser = await chromium.launch();
  try {
    if (phase === "setup") {
      const page = await browser.newPage({ viewport: { width: 600, height: 900 }, deviceScaleFactor: 3, colorScheme: "light" });
      await page.goto(`${base}/desktop/setup.html#key=${key}`);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(1500);
      await page.screenshot({ path: path.join(dir, "setup-full.png"), fullPage: true });
      // Element boxes so the video can zoom to the right places.
      const boxes = await page.evaluate(() => {
        const r = (sel) => { const e = document.querySelector(sel); if (!e) return null; const b = e.getBoundingClientRect(); return { x: b.x + scrollX, y: b.y + scrollY, w: b.width, h: b.height }; };
        return { agents: r("#agents"), s2: r("#s2"), hosted: r('[data-route="hosted"]'), s3: r("#s3"), go: r("#go"), doc: { w: document.documentElement.scrollWidth, h: document.documentElement.scrollHeight } };
      });
      fs.writeFileSync(path.join(dir, "setup-boxes.json"), JSON.stringify(boxes, null, 2));
    } else if (phase === "done") {
      // The setup page's "You're set up" view, built the way setup.js's showDone() builds it
      // after every agent connects (connecting for real would need live provider keys).
      const page = await browser.newPage({ viewport: { width: 600, height: 760 }, deviceScaleFactor: 3, colorScheme: "light" });
      await page.goto(`${base}/desktop/setup.html#key=${key}`);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(1200);
      await page.evaluate(async () => {
        const { BADGE_MARKDOWN } = await import("/desktop/setup-lib.js");
        const $ = (id) => document.getElementById(id);
        const names = ["Claude Code", "Codex", "Gemini CLI", "OpenCode", "OpenClaw", "Kimi Code", "Goose"];
        $("setup-form").hidden = true;
        $("setup-header").hidden = true;
        $("results").replaceChildren(...names.map((n) => {
          const li = document.createElement("li");
          const b = document.createElement("b");
          const s = document.createElement("span");
          b.textContent = n;
          s.textContent = "Connected";
          li.append(b, s);
          return li;
        }));
        $("results").hidden = false;
        $("badge-md").textContent = BADGE_MARKDOWN;
        $("done").hidden = false;
        if (document.activeElement) document.activeElement.blur();
      });
      await page.waitForTimeout(400);
      await page.screenshot({ path: path.join(dir, "setup-done.png"), fullPage: true });
    } else {
      const page = await browser.newPage({ viewport: { width: 360, height: 680 }, deviceScaleFactor: 3, colorScheme: "light" });
      await page.goto(`${base}/desktop/panel.html#key=${key}`);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(1500);
      await page.screenshot({ path: path.join(dir, `panel-${phase}.png`), fullPage: true });
      const r = await fetch(`${base}/v1/app/summary`, { headers: { Authorization: `Bearer ${key}` } });
      fs.writeFileSync(path.join(dir, `summary-${phase}.json`), JSON.stringify(await r.json(), null, 2));
    }
  } finally { await browser.close(); }
})().catch((e) => { console.error(e); process.exit(1); });
