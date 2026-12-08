# 50-second launch video

A vertical video (1080×1920, 30 fps, 50 s) for TikTok, Instagram Reels, YouTube Shorts, LinkedIn and X,
in the app's own light style: the real setup, "You're set up" and menu-bar panel pages, Inter Display
type, the brand blue used sparingly, and a soft piano-and-mallet soundtrack.

```bash
docs/launch/video/make.sh        # → docs/launch/video/out/orcarouter-lite-50s.mp4 and cover.png
```

`make.sh` starts a demo engine in a throwaway `HOME` (seven agents "installed", Cursor manual),
screenshots the real setup page and its "You're set up" view, seeds a day of demo spend with
`desktop/scripts/seed_demo.py`, screenshots the panel at a $20.00 and a $5.00 budget, then renders
`video.html` frame by frame with Playwright. `music.py` synthesises the soundtrack (120 BPM, a cut on
every bar) and places each interface sound at the cue the timeline exports, so nothing needs
licensing. Copy lives in `video.html`; each element's entrance time is its `data-t` attribute.
The mix lands at about −14 LUFS, the level social apps play at, with true peaks under −1 dBTP.

Needs: `pip install -e .`, numpy and scipy, node with `playwright` and its Chromium, ffmpeg, and the
Inter, Inter Display and JetBrains Mono fonts.

## Caption (paste-ready)

> You run five coding agents. Which one is spending your money?
>
> OrcaRouter Lite is one free installer. It finds Claude Code, Codex, Gemini CLI and 16 more agents,
> connects them in one click, and shows what each one spends, right in your menu bar. One key for
> 160+ models, free models first, a daily budget that can pause your agents, and failover when a
> provider goes down.
>
> Free · open source · MIT · macOS, Windows, Linux
> continuum-ai-corp.github.io/OrcaRouter-Lite

**Hashtags:** #AI #ClaudeCode #Codex #GeminiCLI #CodingAgents #DevTools #OpenSource #LLM #AIcoding #Programming

**Short version (X / Threads):**
> You run five coding agents. Which one is spending your money?
> OrcaRouter Lite: one free installer, every agent, every model. Spend per agent in your menu bar,
> a daily budget, failover. MIT. → continuum-ai-corp.github.io/OrcaRouter-Lite

**Pinned comment:** `brew install --cask continuum-ai-corp/tap/orcarouter-lite` · `winget install OrcaRouter.Lite`

**Cover:** `out/cover.png` (the reveal at 0:06.9).

## Beat sheet

| Time | Scene | On screen |
|---|---|---|
| 0:00–0:04 | Hook | Five agent icons, "$ ?" under each · "You run five coding agents." → "Which one is spending *your money?*" |
| 0:04–0:08 | Reveal | App icon, **OrcaRouter LITE** · "One installer. Every agent. *Every model.*" · "The only gateway client your coding agents need." |
| 0:08–0:14 | Install | "Drag. Drop. *Done.*" · the icon dragged into Applications · macOS / Windows / Linux · "No server. No Docker. No database." → "*Just the app.*" |
| 0:14–0:26 | Setup (real page) | "Finds every agent." (7 found) · "One key. *160+ models.*" on the OrcaRouter gateway option · "Free models first." on the Free models pill · "One click." on Connect 7 agents · the real "You're set up" view · "*Under a minute.*" |
| 0:26–0:40 | Menu bar (real panel) | The panel drops from the menu-bar spend · "Split *by agent.*" · "Never down." (retried on another provider) · "A daily *budget.*" (bar to 81%) · the real notification "81% of today's $5.00 budget used" · "Or pause *at the limit.*" |
| 0:40–0:45 | Details | Bento: 19 coding agents · No telemetry · Local models · "Free. Open source. *MIT.*" |
| 0:45–0:50 | End card | "Put a budget on *every coding agent.*" · Download free · macOS · Windows · Linux · the landing page |

## Where every claim comes from

- Installers for every OS, brew and winget: the v0.1.1 release assets and `INSTALL.md`.
- No server, Docker or database; the app carries its own engine: `INSTALL.md`, `desktop/README.md`.
- Finds agents, connects them, backs up their settings: `desktop/ui/setup.html` and the README.
- One key, free models first, paid only when chosen: setup's "OrcaRouter gateway · Free models" option.
- 160+ models: `packages/litellm_adapter/hosted_catalog.py` lists 166 hosted models (generated 2026-11-25).
- Spend per agent, each agent with its own key, 80%/100% alerts, pausing at the limit: README, setup step 3.
- Notification wording: `desktop/src-tauri/src/logic.rs` (`Alert::BudgetWarn`).
- Failover: the panel's "retried on another provider" line; README "Never down".
- 19 agents: README "Works with". No telemetry: README and landing page. Local models:
  `packages/desktop/local_models.py` (Ollama, LM Studio, llama.cpp).
- Every amount is demo data from `seed_demo.py`, and the video says so. Music and sounds are synthesised.
