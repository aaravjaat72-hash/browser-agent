// Motion Canvas headless capture: builds window.__STORY from story assets,
// drives the <motion-canvas-player> frame by frame, screenshots each frame.
import {execSync} from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import puppeteer from 'puppeteer';

const FPS = 30;
const STORY_DIR = path.resolve('agent/mc_sample/story');
const DIST = path.resolve('agent/mc_sample/dist');
const FRAMES = '/tmp/mc/frames';

const probe = (f, entries) =>
  execSync(`ffprobe -v quiet -show_entries ${entries} -of csv=p=0 "${f}"`).toString().trim();

const st = JSON.parse(fs.readFileSync(path.join(STORY_DIR, 'story.json'), 'utf8'));
const scenes = st.scenes.slice(0, 12);

const segs = scenes.map((s, i) => {
  const n = String(i).padStart(2, '0');
  const img = path.join(STORY_DIR, `${n}.jpg`);
  const aud = path.join(STORY_DIR, `${n}.mp3`);
  const ad = fs.existsSync(aud) ? parseFloat(probe(aud, 'format=duration')) || 0 : 0;
  const d = Math.max(parseFloat(s.seconds) || 4, Math.min(12, ad + 1.2));
  const [iw, ih] = probe(img, 'stream=width,height').split(',').map(Number);
  const k = Math.max(720 / iw, 1280 / ih) * 1.28;
  return {img: `/assets/${n}.jpg`, cap: String(s.caption), dur: d, w: Math.round(iw * k), h: Math.round(ih * k)};
});
const total = segs.reduce((a, s) => a + s.dur, 0);
const storyMeta = {title: st.title, segments: segs, total};

// assets next to the built bundle
fs.mkdirSync(path.join(DIST, 'assets'), {recursive: true});
for (const f of fs.readdirSync(STORY_DIR)) if (f.endsWith('.jpg')) fs.copyFileSync(path.join(STORY_DIR, f), path.join(DIST, 'assets', f));

// find the built project bundle
const candidates = [];
const walk = d => { for (const f of fs.readdirSync(d, {withFileTypes: true})) { const p = path.join(d, f.name); if (f.isDirectory()) walk(p); else if (f.name.endsWith('.js')) candidates.push(p); } };
walk(DIST);
const bundle = candidates.map(p => '/' + path.relative(DIST, p)).find(u => /project/.test(u)) ||
               candidates.map(p => '/' + path.relative(DIST, p)).find(u => /index/.test(u));
if (!bundle) throw new Error('no built js bundle found in dist: ' + candidates.join(','));
console.log('bundle:', bundle);

fs.writeFileSync(path.join(DIST, 'capture.html'), `<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>html,body{margin:0;width:720px;height:1280px;overflow:hidden;background:#0b0e17}motion-canvas-player{width:720px;height:1280px;display:block}</style>
<script>window.__STORY=${JSON.stringify(storyMeta)};</script>
<script type="module" src="/player-bundle.js"></script>
</head><body><motion-canvas-player src="${bundle}"></motion-canvas-player></body></html>`);

// tiny static server
const MIME = {'.html': 'text/html', '.js': 'text/javascript', '.jpg': 'image/jpeg', '.png': 'image/png'};
const server = http.createServer((req, res) => {
  const p = path.join(DIST, decodeURIComponent(req.url.split('?')[0]));
  fs.readFile(p, (e, data) => {
    if (e) { res.writeHead(404); res.end('nf'); return; }
    res.writeHead(200, {'Content-Type': MIME[path.extname(p)] || 'application/octet-stream'});
    res.end(data);
  });
});
await new Promise(r => server.listen(0, '127.0.0.1', r));
const port = server.address().port;

fs.mkdirSync(FRAMES, {recursive: true});
const browser = await puppeteer.launch({headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage']});
const page = await browser.newPage();
await page.setViewport({width: 720, height: 1280, deviceScaleFactor: 1});
page.on('console', m => { const t = m.text(); if (/error|fail/i.test(t)) console.log('[page]', t.slice(0, 200)); });
page.on('pageerror', e => console.log('[pageerror]', String(e).slice(0, 300)));
await page.goto(`http://127.0.0.1:${port}/capture.html`, {waitUntil: 'networkidle0', timeout: 180000});

await page.waitForFunction(() => {
  const el = document.querySelector('motion-canvas-player');
  return el && el.player && el.player.playback && el.player.playback.duration > 0;
}, {timeout: 180000, polling: 500});

const info = await page.evaluate(() => {
  const el = document.querySelector('motion-canvas-player');
  const p = el.player;
  return {durationFrames: p.playback.duration, fps: p.playback.fps, canvasCount: el.querySelectorAll('canvas').length};
});
console.log('PLAYER', JSON.stringify(info));

// prefetch every segment image so seeks never wait on network
await page.evaluate(async urls => {
  await Promise.all(urls.map(u => fetch(u).then(r => r.blob())));
}, segs.map(s2 => s2.img));
console.log('images prefetched');

const frames = Math.ceil(total * FPS);
console.log('capturing', frames, 'frames,', total.toFixed(2), 's');
// pull pixels straight from the player's canvas (shadow DOM) so the paused-overlay
// UI (play button, dim, progress bar) never reaches the frames
for (let f = 0; f <= frames; f++) {
  const dataUrl = await page.evaluate(f => new Promise((done, rej) => {
    const el = document.querySelector('motion-canvas-player');
    const p = el.player;
    p.requestSeek(f);
    p.requestRender();
    setTimeout(() => {
      p.requestRender();
      requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(() => {
        try {
          const c = (el.shadowRoot && el.shadowRoot.querySelector('canvas')) || el.querySelector('canvas');
          done(c ? c.toDataURL('image/png') : null);
        } catch (e) { done(null); }
      })));
    }, 250);
  }), f);
  if (!dataUrl) throw new Error('no capturable canvas in player at frame ' + f);
  fs.writeFileSync(path.join(FRAMES, `f${String(f).padStart(6, '0')}.png`), Buffer.from(dataUrl.split(',')[1], 'base64'));
  if (f % 150 === 0) console.log('frame', f, '/', frames);
}
await browser.close();
server.close();

// timings for the audio mix
let t0 = 0;
const mix = segs.map((s, i) => { const m = {i, t0, dur: s.dur}; t0 += s.dur; return m; });
fs.writeFileSync('/tmp/mc/mix.json', JSON.stringify({total, mix, fps: FPS}));
console.log('DONE capture', total.toFixed(2), 's');
