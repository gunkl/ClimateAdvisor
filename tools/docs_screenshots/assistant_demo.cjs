// The README's assistant demo (docs/screenshots/assistant.gif): a generic dark chat panel where someone types two
// questions to Home Assistant's assistant and the answers appear. The questions, the tools used and the replies come
// from OUT_DIR/assistant_demo.json, which assistant_demo.py writes from the real Climate Advisor tools on the made-up
// house. Each frame is rendered with Playwright and ffmpeg joins them into a looping GIF; two runs give the same file.
//
// Usage (from the repository root):
//   python tools/docs_screenshots/assistant_demo.py OUT_DIR
//   node tools/docs_screenshots/assistant_demo.cjs OUT_DIR docs/screenshots
//
// Needs ffmpeg on PATH (or CA_FFMPEG). Locally the preinstalled `playwright`; in CI `playwright-core` with the
// runner's Chrome (CA_CHROME), as shoot.cjs.
let chromium;
try { ({ chromium } = require('playwright')); } catch (e) { ({ chromium } = require('playwright-core')); }
const STEADY = ['--disable-gpu', '--disable-partial-raster', '--disable-skia-runtime-opts', '--force-color-profile=srgb'];
const LAUNCH = process.env.CA_CHROME ? { executablePath: process.env.CA_CHROME, args: ['--no-sandbox', ...STEADY] } : { args: STEADY };
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');

const [DATA_ARG, OUT_ARG] = process.argv.slice(2);
if (!DATA_ARG || !OUT_ARG) {
  console.error('usage: node assistant_demo.cjs PAYLOAD_DIR SCREENSHOTS_DIR');
  process.exit(2);
}
const DEMO = JSON.parse(fs.readFileSync(path.join(path.resolve(DATA_ARG), 'assistant_demo.json'), 'utf8'));
const OUT = path.join(path.resolve(OUT_ARG), 'assistant.gif');
const FFMPEG = process.env.CA_FFMPEG || 'ffmpeg';
const W = 900, H = 790;

// Tool names as the chat shows them: "climate_advisor__describe_zone" -> "describe zone".
const toolLabel = calls => 'Climate Advisor · ' + [...new Set(calls.map(c => c.tool.split('__').pop().replace(/_/g, ' ')))].join(', ');

const PAGE = `<!doctype html><html><head><meta charset="utf-8"><style>
:root { --bg:#0f1216; --card:#1b1f25; --line:#2a3038; --text:#e6e8eb; --muted:#9aa3ad; --user:#1e88e5; --bot:#262b33; }
* { box-sizing:border-box; }
html,body { margin:0; height:100%; background:var(--bg); color:var(--text);
  font:15px/1.5 "DejaVu Sans","Segoe UI",Roboto,Helvetica,Arial,sans-serif; }
.panel { position:absolute; inset:18px 40px; background:var(--card); border:1px solid var(--line); border-radius:16px;
  display:flex; flex-direction:column; overflow:hidden; }
.head { display:flex; align-items:center; gap:10px; padding:14px 18px; border-bottom:1px solid var(--line); font-weight:600; }
.dot { width:26px; height:26px; border-radius:50%; background:var(--user); display:grid; place-items:center; }
.dot svg { width:15px; height:15px; }
.head small { margin-left:auto; color:var(--muted); font-weight:400; }
.chat { flex:1; display:flex; flex-direction:column; justify-content:flex-end; gap:10px; padding:16px 18px; overflow:hidden; }
.msg { max-width:80%; padding:9px 14px; border-radius:14px; white-space:pre-wrap; }
.user { align-self:flex-end; background:var(--user); color:#fff; border-bottom-right-radius:4px; }
.bot { align-self:flex-start; background:var(--bot); border-bottom-left-radius:4px; }
.bot p { margin:0 0 4px; } .bot p:last-child { margin:0; }
.tool { align-self:flex-start; color:var(--muted); font-size:12px; margin:-4px 0 0 6px; }
.think span { display:inline-block; width:8px; height:8px; margin:0 3px; border-radius:50%; background:#5b636e; }
.think span.on { background:var(--text); }
.input { display:flex; align-items:center; margin:0 14px 14px; padding:10px 14px; border:1px solid var(--line);
  border-radius:12px; min-height:46px; color:var(--text); }
.input .ph { color:var(--muted); }
.caret { display:inline-block; width:2px; height:18px; background:var(--text); vertical-align:-3px; margin-left:1px; }
</style></head><body><div class="panel">
<div class="head"><div class="dot"><svg viewBox="0 0 24 24"><path fill="#fff" d="M4 4h16v11H8l-4 4z"/></svg></div>
Assist<small>Home Assistant · Main floor</small></div>
<div class="chat" id="chat"></div>
<div class="input" id="input"></div></div></body></html>`;

// One frame: the finished turns, then the current turn at its step.
function render(s) {
  const esc = t => t.replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' })[c]);
  let html = '';
  for (const t of s.turns) {
    html += `<div class="msg user">${esc(t.question)}</div>`;
    if (t.thinking !== undefined) {
      html += `<div class="msg bot think">${[0, 1, 2].map(i => `<span class="${i === t.thinking ? 'on' : ''}"></span>`).join('')}</div>`;
      html += `<div class="tool">${esc(t.tool)}</div>`;
    } else if (t.lines) {
      html += `<div class="msg bot">${t.lines.map(l => `<p>${esc(l)}</p>`).join('')}</div><div class="tool">${esc(t.tool)}</div>`;
    }
  }
  document.getElementById('chat').innerHTML = html;
  document.getElementById('input').innerHTML = s.typing === null
    ? '<span class="ph">Ask Assist</span>'
    : `<span>${esc(s.typing)}</span><span class="caret"></span>`;
}

// The storyboard: [state, milliseconds] per frame.
function storyboard() {
  const frames = [];
  const done = [];
  const add = (state, ms) => frames.push([JSON.parse(JSON.stringify(state)), ms]);
  add({ turns: [], typing: null }, 900);
  DEMO.turns.forEach((turn, n) => {
    const tool = toolLabel(turn.calls);
    const lines = turn.reply.map(l => l.text);
    const q = turn.question;
    for (let i = 2; i < q.length + 2; i += 2) add({ turns: done, typing: q.slice(0, Math.min(i, q.length)) }, 70);
    add({ turns: done, typing: q }, 500);
    for (let k = 0; k < 6; k++) add({ turns: [...done, { question: q, tool, thinking: k % 3 }], typing: null }, 260);
    for (let k = 1; k <= lines.length; k++) {
      add({ turns: [...done, { question: q, tool, lines: lines.slice(0, k) }], typing: null }, k < lines.length ? 380 : (n === DEMO.turns.length - 1 ? 3500 : 2200));
    }
    done.push({ question: q, tool, lines });
  });
  return frames;
}

(async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'ca-assist-'));
  let browser;
  try {
    browser = await chromium.launch(LAUNCH);
    const page = await (await browser.newContext({ viewport: { width: W, height: H }, deviceScaleFactor: 1, colorScheme: 'dark' })).newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.setContent(PAGE);
    const frames = storyboard();
    let list = '';
    for (let i = 0; i < frames.length; i++) {
      const [state, ms] = frames[i];
      await page.evaluate(render, state);
      const f = path.join(tmp, `f${String(i).padStart(4, '0')}.png`);
      await page.screenshot({ path: f, animations: 'disabled', caret: 'hide' });
      list += `file '${f}'\nduration ${(ms / 1000).toFixed(3)}\n`;
    }
    list += `file '${path.join(tmp, `f${String(frames.length - 1).padStart(4, '0')}.png`)}'\n`;  // concat needs the last again
    if (errors.length) throw new Error('page error: ' + errors.join('; '));
    fs.writeFileSync(path.join(tmp, 'list.txt'), list);
    fs.mkdirSync(path.dirname(OUT), { recursive: true });
    execFileSync(FFMPEG, ['-v', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', path.join(tmp, 'list.txt'),
      '-filter_complex', '[0:v]split[a][b];[a]palettegen=max_colors=64:stats_mode=full[p];[b][p]paletteuse=dither=none:diff_mode=rectangle',
      '-fps_mode', 'vfr', '-loop', '0', '-flags', '+bitexact', '-fflags', '+bitexact', OUT], { stdio: 'inherit' });
    console.log(`assistant.gif: ${frames.length} frames, ${fs.statSync(OUT).size} bytes`);
  } catch (e) {
    console.error('assistant_demo: ' + (e && e.message ? e.message : e));
    process.exitCode = 1;
  } finally {
    if (browser) await browser.close();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
})();
