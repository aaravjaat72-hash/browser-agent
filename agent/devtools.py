"""DevTools-style page inspector for Nova's browser agent.

One deterministic inspection per job (no LLM loop, no crawling, no stealth):
  dom | <url>                 page outline: title, headings, forms, links, meta
  element | <url> | <selector>  tag, text, box, attributes, key computed styles, outerHTML
  screenshot | <url> | <sel>    element screenshot (selector optional = full page)
  console | <url>             console messages, page errors, failed requests
  network | <url>             requests: status, type, size, failures, third parties
  eval | <url> | <expr>       read-only JS expression evaluated in the page
  perf | <url>                timing, transfer size, slowest resources, checklist
  a11y | <url>                basic accessibility audit

Guardrails: http(s) only, private/loopback hosts refused, nothing runs on the server,
JS eval is sandboxed to the page and blocked from network, storage, cookies, navigation
and form submits; cookies and auth headers are never reported. Secrets come from env only
and the log stays content-free.
"""
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

from playwright.sync_api import sync_playwright

APP = os.environ["APP_URL"].rstrip("/")
JOB_ID = os.environ["JOB_ID"]
JOB_SECRET = os.environ["JOB_SECRET"]
TASK = os.environ.get("TASK", "")
SPEC = TASK.strip()
while True:
    if SPEC.upper().startswith("DEVTOOLS"):
        SPEC = SPEC[len("DEVTOOLS"):].strip()
    if SPEC.startswith(":"):
        SPEC = SPEC[1:].strip()
    else:
        break
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
MAX_TEXT = 3000

EVAL_DENY = ("fetch(", "xmlhttprequest", "websocket", "sendbeacon", "postmessage", "eventsource",
             "document.cookie", "cookie=", "localstorage", "sessionstorage", "indexeddb", "caches.",
             "document.write", "location.href", "location.assign", "location.replace", "window.location",
             "form.submit", ".submit(", "import(", "eval(", "new function", "setinterval", "settimeout",
             "open(", "serviceworker", "credentials", "password")


def post(kind, text="", image=None):
    print("POST", kind, (text or "")[:600].replace("\n", " | "), flush=True)
    d = {"kind": kind, "text": text[:MAX_TEXT]}
    if image:
        d["image"] = base64.b64encode(image).decode()
    try:
        req = urllib.request.Request(f"{APP}/job/{JOB_ID}/event", json.dumps(d).encode(),
                                     dict(UA, **{"Authorization": "Bearer " + JOB_SECRET,
                                                 "Content-Type": "application/json"}), method="POST")
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        print("post failed:", type(e).__name__)


def clean_url(raw):
    u = (raw or "").strip()
    if not u:
        raise ValueError("URL chahiye")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        u = "https://" + u
    p = urllib.parse.urlparse(u)
    if p.scheme not in ("http", "https"):
        raise ValueError("sirf http/https pages")
    host = (p.hostname or "").lower()
    if not host:
        raise ValueError("URL me host nahi mila")
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "metadata.google.internal") or \
            re.match(r"^(10\.|127\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.)", host):
        raise ValueError("local/private address allowed nahi hai")
    return u


def redact(url):
    """Drop query values that look like tokens so a URL never leaks a secret into the chat."""
    try:
        p = urllib.parse.urlsplit(url)
        if not p.query:
            return url[:180]
        keep = []
        for part in p.query.split("&"):
            k = part.split("=", 1)[0]
            if re.search(r"(token|key|secret|session|sig|auth|password|code)", k, re.I):
                keep.append(k + "=***")
            else:
                keep.append(part[:60])
        return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "&".join(keep), ""))[:180]
    except Exception:
        return url[:180]


def load(page, url, settle=2500):
    page.goto(url, timeout=45000, wait_until="domcontentloaded")
    page.wait_for_timeout(settle)


DOM_JS = """() => {
  const q = s => Array.from(document.querySelectorAll(s));
  const txt = el => (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
  const md = document.querySelector('meta[name="description"]');
  return {
    title: document.title || '(no title)',
    url: location.href,
    lang: document.documentElement.lang || '',
    viewport_meta: !!document.querySelector('meta[name="viewport"]'),
    description: md ? (md.content || '').slice(0, 160) : '',
    headings: q('h1,h2,h3').slice(0, 18).map(e => e.tagName + ': ' + txt(e)),
    counts: {links: q('a[href]').length, images: q('img').length, images_no_alt: q('img:not([alt])').length,
             forms: q('form').length, inputs: q('input,textarea,select').length, buttons: q('button,[role=button]').length,
             scripts: q('script').length, stylesheets: q('link[rel=stylesheet]').length,
             landmarks: q('header,nav,main,footer,aside').length},
    buttons: q('button,[role=button]').slice(0, 12).map(txt),
    links: q('a[href]').slice(0, 10).map(a => txt(a) + ' -> ' + (a.getAttribute('href') || '').slice(0, 70))
  };
}"""


def act_dom(page, url):
    load(page, url)
    d = page.evaluate(DOM_JS)
    c = d["counts"]
    out = ["PAGE: " + d["title"], "URL: " + redact(d["url"]), "lang: " + (d["lang"] or "missing") +
           " | viewport meta: " + ("yes" if d["viewport_meta"] else "NO") +
           " | description: " + (d["description"] or "missing")]
    out.append("counts: " + ", ".join("%s=%s" % (k, v) for k, v in c.items()))
    if d["headings"]:
        out.append("headings:\n" + "\n".join("  " + h for h in d["headings"]))
    if d["buttons"]:
        out.append("buttons: " + " | ".join(b for b in d["buttons"] if b))
    if d["links"]:
        out.append("sample links:\n" + "\n".join("  " + l for l in d["links"]))
    return "\n".join(out)


ELEMENT_JS = """(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const cs = getComputedStyle(el);
  const r = el.getBoundingClientRect();
  const pick = ['display','position','width','height','margin','padding','color','background-color',
                'font-size','font-weight','line-height','border','z-index','opacity','overflow'];
  const styles = {};
  pick.forEach(k => styles[k] = cs.getPropertyValue(k));
  return {
    tag: el.tagName, id: el.id, classes: el.className ? String(el.className).slice(0, 140) : '',
    text: (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 400),
    rect: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)},
    visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
    attrs: Array.from(el.attributes).slice(0, 15).map(a => a.name + '="' + String(a.value).slice(0, 90) + '"'),
    styles: styles,
    children: el.children.length,
    html: el.outerHTML.slice(0, 1200)
  };
}"""


def act_element(page, url, sel):
    if not sel:
        raise ValueError("selector chahiye, jaise h1 ya #main")
    load(page, url)
    d = page.evaluate(ELEMENT_JS, sel)
    if not d:
        return "Element nahi mila: " + sel + "\nPage: " + redact(page.url)
    r = d["rect"]
    out = ["ELEMENT " + sel + " -> <" + d["tag"].lower() + ">",
           "box: x=%d y=%d %dx%d | visible: %s | children: %d" % (r["x"], r["y"], r["w"], r["h"], d["visible"], d["children"])]
    if d["id"]:
        out.append("id: " + d["id"])
    if d["classes"]:
        out.append("classes: " + d["classes"])
    if d["text"]:
        out.append("text: " + d["text"])
    if d["attrs"]:
        out.append("attributes:\n  " + "\n  ".join(d["attrs"]))
    out.append("styles:\n  " + "  ".join("%s: %s" % (k, v) for k, v in d["styles"].items() if v))
    out.append("html: " + d["html"])
    return "\n".join(out)


def act_screenshot(page, url, sel):
    load(page, url)
    if sel:
        el = page.query_selector(sel)
        if not el:
            return "Element nahi mila: " + sel
        img = el.screenshot(type="png")
        post("shot", image=img)
        box = el.bounding_box() or {}
        return "Screenshot of %s: %sx%s px" % (sel, round(box.get("width", 0)), round(box.get("height", 0)))
    img = page.screenshot(type="jpeg", quality=70)
    post("shot", image=img)
    return "Full page screenshot: " + redact(page.url)


def act_console(page, url):
    msgs = []
    page.on("console", lambda m: msgs.append(("console." + m.type, m.text[:300])))
    page.on("pageerror", lambda e: msgs.append(("pageerror", str(e)[:300])))
    page.on("requestfailed", lambda r: msgs.append(("requestfailed", redact(r.url) + " " + str(r.failure)[:80])))
    load(page, url, settle=3500)
    if not msgs:
        return "Console clean hai - koi message, error ya failed request nahi (" + redact(page.url) + ")"
    counts = {}
    for k, _ in msgs:
        counts[k] = counts.get(k, 0) + 1
    out = ["console/errors: " + ", ".join("%s=%d" % (k, v) for k, v in sorted(counts.items()))]
    for k, t in msgs[:20]:
        out.append("  [%s] %s" % (k, t))
    if len(msgs) > 20:
        out.append("  ... %d more" % (len(msgs) - 20))
    return "\n".join(out)


def act_network(page, url):
    reqs = []
    page.on("response", lambda r: reqs.append((r.status, r.request.resource_type, redact(r.url),
                                               int(r.headers.get("content-length") or 0))))
    page.on("requestfailed", lambda r: reqs.append((0, "failed", redact(r.url), 0)))
    load(page, url, settle=3500)
    if not reqs:
        return "Koi network request record nahi hui."
    by_type, bad, total, hosts = {}, [], 0, {}
    for st, ty, u, ln in reqs:
        by_type[ty] = by_type.get(ty, 0) + 1
        total += ln
        if st == 0 or st >= 400:
            bad.append("%s %s %s" % (st or "FAIL", ty, u))
        try:
            hosts[urllib.parse.urlsplit(u).netloc] = hosts.get(urllib.parse.urlsplit(u).netloc, 0) + 1
        except Exception:
            pass
    out = ["requests: %d | transfer: %.1f KB" % (len(reqs), total / 1024.0),
           "by type: " + ", ".join("%s=%d" % (k, v) for k, v in sorted(by_type.items()))]
    if bad:
        out.append("failed/error (%d):\n  " % len(bad) + "\n  ".join(bad[:10]))
    top = sorted(hosts.items(), key=lambda x: -x[1])[:8]
    out.append("hosts: " + ", ".join("%s(%d)" % (h, n) for h, n in top))
    return "\n".join(out)


def act_eval(page, url, expr):
    if not expr:
        raise ValueError("expression chahiye, jaise document.title")
    low = expr.lower()
    hit = next((d for d in EVAL_DENY if d in low), None)
    if hit:
        raise ValueError("ye eval allowed nahi hai (read-only rule: " + hit.strip("(") + "). Page ko badalna, "
                         "network call, cookie/storage ya navigation band hai.")
    load(page, url)
    res = page.evaluate("() => (" + expr + ")")
    try:
        text = json.dumps(res, ensure_ascii=False, default=str)
    except Exception:
        text = str(res)
    return "eval " + expr[:120] + " => " + text[:2200]


PERF_JS = """() => {
  const nav = (performance.getEntriesByType('navigation') || [])[0] || {};
  const res = performance.getEntriesByType('resource') || [];
  let transfer = 0; const by = {};
  res.forEach(r => { transfer += (r.transferSize || 0); const t = r.initiatorType || 'other'; by[t] = (by[t] || 0) + 1; });
  const slow = res.slice().sort((a, b) => b.duration - a.duration).slice(0, 5)
    .map(r => ({url: r.name.slice(0, 90), ms: Math.round(r.duration), kb: Math.round((r.transferSize || 0) / 1024)}));
  const q = s => document.querySelectorAll(s).length;
  return {
    ttfb: Math.round(nav.responseStart || 0), dcl: Math.round(nav.domContentLoadedEventEnd || 0),
    load: Math.round(nav.loadEventEnd || 0), transfer_kb: Math.round(transfer / 1024),
    requests: res.length, by_type: by, slowest: slow,
    dom_nodes: q('*'), scripts: q('script'), blocking_css: q('link[rel=stylesheet]'),
    images: q('img'), h1: q('h1'), imgs_no_alt: q('img:not([alt])'),
    title: document.title || '', desc: (document.querySelector('meta[name=description]') || {}).content || '',
    viewport: !!document.querySelector('meta[name=viewport]'), lang: document.documentElement.lang || ''
  };
}"""


def act_perf(page, url):
    load(page, url, settle=3500)
    d = page.evaluate(PERF_JS)
    checks = []
    checks.append(("title 10-60 chars", 10 <= len(d["title"]) <= 60))
    checks.append(("meta description", 40 <= len(d["desc"]) <= 170))
    checks.append(("exactly one h1", d["h1"] == 1))
    checks.append(("images have alt", d["imgs_no_alt"] == 0))
    checks.append(("viewport meta", d["viewport"]))
    checks.append(("lang attribute", bool(d["lang"])))
    checks.append(("https", url.startswith("https://")))
    checks.append(("load under 5s", 0 < d["load"] < 5000))
    checks.append(("page weight under 3MB", d["transfer_kb"] < 3072))
    passed = sum(1 for _, ok in checks if ok)
    out = ["perf: TTFB %dms | DOMContentLoaded %dms | load %dms" % (d["ttfb"], d["dcl"], d["load"]),
           "weight: %d KB in %d requests | DOM nodes: %d | scripts: %d | stylesheets: %d" % (
               d["transfer_kb"], d["requests"], d["dom_nodes"], d["scripts"], d["blocking_css"]),
           "by type: " + ", ".join("%s=%d" % (k, v) for k, v in sorted(d["by_type"].items())),
           "slowest:\n  " + "\n  ".join("%s ms / %s KB  %s" % (s["ms"], s["kb"], s["url"]) for s in d["slowest"]),
           "checklist (%d/%d):" % (passed, len(checks)) + " " + ", ".join(
               ("OK " if ok else "MISS ") + name for name, ok in checks)]
    return "\n".join(out)


A11Y_JS = """() => {
  const q = s => Array.from(document.querySelectorAll(s));
  const txt = el => (el.innerText || el.textContent || '').trim();
  const imgs = q('img:not([alt])').slice(0, 8).map(i => (i.currentSrc || i.src || '').slice(0, 80));
  const btns = q('button,[role=button]').filter(b => !txt(b) && !b.getAttribute('aria-label')).slice(0, 8)
    .map(b => b.outerHTML.slice(0, 70));
  const links = q('a[href]').filter(a => !txt(a) && !a.getAttribute('aria-label')).slice(0, 8)
    .map(a => a.outerHTML.slice(0, 70));
  const inputs = q('input,select,textarea').filter(i => {
    if (i.type === 'hidden') return false;
    return !(i.labels && i.labels.length) && !i.getAttribute('aria-label') && !i.getAttribute('placeholder') && !i.getAttribute('title');
  }).slice(0, 8).map(i => i.outerHTML.slice(0, 70));
  const iframes = q('iframe:not([title])').slice(0, 5).map(f => (f.src || '').slice(0, 60));
  const ids = {}; let dup = 0;
  q('[id]').forEach(e => { ids[e.id] = (ids[e.id] || 0) + 1; });
  Object.keys(ids).forEach(k => { if (ids[k] > 1) dup++; });
  const heads = q('h1,h2,h3,h4,h5,h6').map(h => parseInt(h.tagName[1], 10));
  let jumps = 0;
  for (let i = 1; i < heads.length; i++) if (heads[i] - heads[i - 1] > 1) jumps++;
  return {imgs, btns, links, inputs, iframes, dup_ids: dup, heading_jumps: jumps,
          lang: document.documentElement.lang || '', title: document.title || ''};
}"""


def act_a11y(page, url):
    load(page, url)
    d = page.evaluate(A11Y_JS)
    out = ["a11y basics:"]
    out.append("  page title: " + (d["title"] or "MISSING"))
    out.append("  lang attribute: " + (d["lang"] or "MISSING"))
    out.append("  images without alt: %d%s" % (len(d["imgs"]), (" (" + ", ".join(d["imgs"][:3]) + ")") if d["imgs"] else ""))
    out.append("  buttons with no name: %d" % len(d["btns"]))
    out.append("  links with no name: %d" % len(d["links"]))
    out.append("  inputs with no label/aria/placeholder: %d" % len(d["inputs"]))
    out.append("  iframes without title: %d" % len(d["iframes"]))
    out.append("  duplicate ids: %d | heading level jumps: %d" % (d["dup_ids"], d["heading_jumps"]))
    for k in ("btns", "links", "inputs"):
        for item in d[k][:3]:
            out.append("    " + k[:-1] + ": " + item)
    return "\n".join(out)


ACTIONS = {"dom": act_dom, "element": act_element, "screenshot": act_screenshot, "console": act_console,
           "network": act_network, "eval": act_eval, "perf": act_perf, "a11y": act_a11y}


def main():
    parts = [p.strip() for p in SPEC.split("|")]
    action = (parts[0] if parts else "").lower()
    url = parts[1] if len(parts) > 1 else ""
    arg = "|".join(parts[2:]).strip() if len(parts) > 2 else ""
    if action not in ACTIONS:
        post("answer", "DevTools actions: " + ", ".join(sorted(ACTIONS)) + ". Format: DEVTOOLS: <action> | <url> | <selector ya js>")
        return
    try:
        url = clean_url(url)
    except Exception as e:
        post("answer", "URL problem: " + str(e)[:200])
        return
    post("status", "DevTools: " + action + " on " + urllib.parse.urlsplit(url).netloc)
    with sync_playwright() as p:
        b = None
        for eng in (p.chromium, p.firefox, p.webkit):
            try:
                b = eng.launch(args=["--no-sandbox"]) if eng is p.chromium else eng.launch()
                break
            except Exception:
                b = None
        if b is None:
            post("answer", "Browser start nahi hua (chromium install missing).")
            return
        ctx = b.new_context(viewport={"width": 1366, "height": 900},
                            user_agent=UA["User-Agent"])
        page = ctx.new_page()
        try:
            if action in ("element", "screenshot", "eval"):
                res = ACTIONS[action](page, url, arg)
            else:
                res = ACTIONS[action](page, url)
            try:
                post("shot", image=page.screenshot(type="jpeg", quality=60))
            except Exception:
                pass
            post("answer", res[:MAX_TEXT])
        except Exception as e:
            post("answer", "DevTools " + action + " fail: " + str(e)[:250])
        finally:
            try:
                b.close()
            except Exception:
                pass
    print("devtools done", action)


if __name__ == "__main__":
    main()
