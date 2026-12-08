// node render.cjs stills <outdir> <t1,t2,...>   -> PNG stills at those times
// node render.cjs cues <out.json>                -> SFX cue list from the timeline
// node render.cjs video <out.mp4> [fps] [dur]    -> silent H.264, frames piped to ffmpeg
const path = require("node:path");
const fs = require("node:fs");
const { spawn } = require("node:child_process");
const { chromium } = require("playwright");

const HTML = "file://" + path.resolve(__dirname, "video.html");
const [mode, out, arg3, arg4] = process.argv.slice(2);

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1080, height: 1920 }, deviceScaleFactor: 1 });
  page.on("console", (m) => { if (m.type() === "error") console.error("page:", m.text()); });
  page.on("pageerror", (e) => console.error("pageerror:", e.message));
  await page.goto(HTML);
  await page.evaluate(() => window.ready);
  await page.waitForTimeout(300);
  try {
    if (mode === "stills") {
      fs.mkdirSync(out, { recursive: true });
      for (const t of arg3.split(",").map(Number)) {
        await page.evaluate((t) => window.render(t), t);
        await page.screenshot({ path: path.join(out, `t${t.toFixed(2).padStart(5, "0")}.png`) });
      }
    } else if (mode === "cues") {
      fs.writeFileSync(out, JSON.stringify(await page.evaluate(() => window.collectCues()), null, 1));
    } else if (mode === "video") {
      const fps = +(arg3 || 30), dur = +(arg4 || 50);
      const n = Math.round(fps * dur);
      const ff = spawn("ffmpeg", ["-loglevel", "error", "-y", "-f", "image2pipe", "-framerate", String(fps), "-c:v", "mjpeg", "-i", "-",
        "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-pix_fmt", "yuv420p", "-r", String(fps), out], { stdio: ["pipe", "inherit", "inherit"] });
      const t0 = Date.now();
      for (let i = 0; i < n; i++) {
        const t = i / fps;
        await page.evaluate((t) => window.render(t), t);
        const buf = await page.screenshot({ type: "jpeg", quality: 95 });
        if (!ff.stdin.write(buf)) await new Promise((r) => ff.stdin.once("drain", r));
        if (i % 150 === 0) console.log(`frame ${i}/${n}  ${((Date.now() - t0) / 1000).toFixed(0)}s`);
      }
      ff.stdin.end();
      await new Promise((r) => ff.on("close", r));
      console.log(`done in ${((Date.now() - t0) / 1000).toFixed(0)}s`);
    }
  } finally { await browser.close(); }
})().catch((e) => { console.error(e); process.exit(1); });
