"""Browser agent job. Runs on a GitHub Actions runner and reports to the web app (APP_URL).
The text model drives Playwright, a vision model can look at screenshots. When a captcha, login code or
risky step shows up the job hands control to the human, who clicks/types on the live preview.
This code never solves captchas. Secrets come from env only. The log is public: print no page content."""
import json, os, re, sys, time, base64, urllib.request, urllib.error
from playwright.sync_api import sync_playwright

NV = "https://integrate.api.nvidia.com/v1/chat/completions"
KEY = os.environ["NVIDIA_API_KEY"]
TEXT_MODEL = os.environ.get("TEXT_MODEL") or "nvidia/nemotron-3-ultra-550b-a55b"
VISION_MODEL = os.environ.get("VISION_MODEL") or "nvidia/nemotron-3.5-super-vl-120b-a12b"
APP = os.environ["APP_URL"].rstrip("/")
JOB_ID = os.environ["JOB_ID"]
JOB_SECRET = os.environ["JOB_SECRET"]
MAX_STEPS = int(os.environ.get("MAX_STEPS", "80"))
HUMAN_TIMEOUT = int(os.environ.get("HUMAN_TIMEOUT_MIN", "30")) * 60
SECRETS = {}  # filled from the app after the browser starts; the model only sees key names


UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}


def http(url, data=None, headers=None, timeout=120):
    h = dict(UA); h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        b = r.read()
        return json.loads(b) if b else {}


def llm(messages, model):
    body = json.dumps({"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 4096}).encode()
    out = http(NV, body, {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
    return out["choices"][0]["message"].get("content") or ""


def post(kind, text="", image=None):
    d = {"kind": kind, "text": text[:3000]}
    if image:
        d["image"] = base64.b64encode(image).decode()
    try:
        http(f"{APP}/job/{JOB_ID}/event", json.dumps(d).encode(),
             {"Authorization": "Bearer " + JOB_SECRET, "Content-Type": "application/json"}, 30)
    except Exception:
        pass


def commands():
    try:
        return http(f"{APP}/job/{JOB_ID}/commands", headers={"Authorization": "Bearer " + JOB_SECRET}, timeout=20).get("commands", [])
    except Exception:
        return []


def shot(page):
    img = page.screenshot(type="jpeg", quality=55)
    post("shot", image=img)
    return img


def apply_manual(page, c):
    t = c.get("type")
    if t == "click": page.mouse.click(float(c["x"]), float(c["y"]))
    elif t == "type": page.keyboard.type(c.get("text", ""))
    elif t == "key": page.keyboard.press(c.get("key", "Enter"))
    elif t == "scroll": page.mouse.wheel(0, float(c.get("dy", 400)))
    elif t == "goto": page.goto(c["url"], timeout=45000)



CH_SELECTORS = ['#challenge-stage', '#challenge-form', '#challenge-running', '.cf-challenge',
                'div[class*="challenge-container"]', '#turnstile-wrapper']
CH_TEXT = ("verify you are human", "checking your browser", "are you a robot", "i'm not a robot",
           "review the security", "complete the security check", "attention required",
           "human verification", "prove you are human")


def detect_challenge(page):
    """DOM/title/url based challenge detection (recaptcha, hcaptcha, turnstile, generic). Never solves anything."""
    try:
        t = (page.title() or "").lower()
        if any(x in t for x in ("just a moment", "attention required", "one more step", "verify you", "security check")):
            return "title: " + t[:60]
        u = page.url
        if "/cdn-cgi/challenge" in u or "/__cf_chl" in u:
            return "url: " + u[:80]
        for sel in CH_SELECTORS:
            try:
                if page.locator(sel).first.is_visible():
                    return "element: " + sel
            except Exception:
                pass
        for sel in ('iframe[title="reCAPTCHA"]', 'iframe[src*="hcaptcha"]',
                    'iframe[src*="challenges.cloudflare.com"]', '.cf-turnstile'):
            try:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 8)):
                    try:
                        el = loc.nth(i)
                        if el.is_visible():
                            bb = el.bounding_box()
                            if bb and bb["width"] > 100 and bb["height"] > 50:
                                return "widget: " + sel
                    except Exception:
                        continue
            except Exception:
                pass
        body = (page.inner_text("body") or "")[:2500].lower()
        if len(body) < 1800 and any(x in body for x in CH_TEXT):
            return "page text: challenge message"
    except Exception:
        pass
    return ""


def captcha_mode(page, why):
    """Pause the job, hand the live view to the human, auto-resume when the challenge clears.
    The agent never interacts with the challenge itself."""
    post("captcha", page.url[:200])
    post("status", "Challenge detected (" + why + ") - human handoff, job paused")
    end = time.time() + HUMAN_TIMEOUT
    start = time.time()
    n = 0
    clear_streak = 0
    while time.time() < end:
        for c in commands():
            if c.get("type") == "resume":
                post("captcha_cleared", page.url[:200]); shot(page)
                return "human pressed Continue after the challenge"
            if c.get("type") == "stop":
                post("captcha_cancelled", page.url[:200]); raise SystemExit("stopped")
            try: apply_manual(page, c)
            except Exception: pass
        shot(page)
        n += 1
        if n % 4 == 0:
            still = detect_challenge(page)
            if n % 8 == 0: post("status", "captcha watch: " + (still or "clear")[:90])
            clear_streak = clear_streak + 1 if not still else 0
            if clear_streak >= 5 and time.time() - start >= 45:
                post("captcha_cleared", page.url[:200])
                return "challenge cleared - auto-resumed (stable)"
        time.sleep(1.2)
    post("captcha_timeout", page.url[:200])
    return "TIMEOUT: challenge not solved within the human window"


def human_mode(page, why):
    """Hand control to the human until they press Continue (or Stop). Returns their note."""
    post("ask", why)
    end = time.time() + HUMAN_TIMEOUT
    while time.time() < end:
        for c in commands():
            if c.get("type") == "resume":
                post("status", "Continuing"); shot(page); return c.get("text", "")
            if c.get("type") == "stop":
                raise SystemExit("stopped")
            try: apply_manual(page, c)
            except Exception: pass
        shot(page); time.sleep(1.2)
    return "TIMEOUT: human did not answer"


def snapshot(page):
    js = """() => { const out=[]; let i=0;
      document.querySelectorAll('a,button,input,select,textarea,[role=button]').forEach(e=>{
        const r=e.getBoundingClientRect(); if(r.width<2||r.height<2) return;
        e.setAttribute('data-ag', String(i));
        const t=(e.innerText||e.value||e.placeholder||e.getAttribute('aria-label')||e.name||'').trim().slice(0,80);
        out.push(i+' <'+e.tagName.toLowerCase()+(e.type?(' type='+e.type):'')+'> '+t+(e.href?(' -> '+e.href.slice(0,100)):'')); i++; });
      return out.slice(0,120).join('\\n'); }"""
    els = page.evaluate(js)
    text = page.inner_text("body")[:3500]
    return f"URL: {page.url}\nTITLE: {page.title()}\nELEMENTS:\n{els}\nTEXT:\n{text}"


SYSTEM = """You control a web browser to finish the user's task. Reply with ONE JSON object only, no prose.
Actions: {"a":"goto","url":"..."} {"a":"click","id":N} {"a":"type","id":N,"text":"..."}
{"a":"secret","id":N,"key":"NAME"} (types a stored secret; you never see it; keys: %s)
{"a":"press","key":"Enter"} {"a":"look","q":"what to check in the screenshot"} (a vision model answers)
{"a":"ask","q":"why you need the human"} (captchas, OTP/2FA codes, SMS/email codes you cannot read, anything blocked; the human types the answer in the chat and you get it back)
{"a":"confirm","q":"what you are about to do"} (REQUIRED before payments, posting, deleting, changing account settings, sending messages)
{"a":"api","service":"github|vercel|cloudflare","method":"GET","path":"/user/repos","body":{}} (calls that service's REST API with the saved token, if one is listed above as "<service> api token"; GET anytime, but you MUST use confirm and get a yes before any non-GET call: create, update, deploy, delete)
{"a":"done","result":"final answer for the user"}
Never try to solve captchas: use ask. Never invent data. Keep the final result short.
Language: the final result is ONE answer in the same language the user wrote in (Hinglish if they wrote Hinglish/Hindi, English if they wrote English). Never give the answer twice and never add a translation in a second language.
Logging in: use the secret action with the keys listed above (e.g. "<site> username", "<site> password"). Type with secret, never with type. If the site needs a login and there is no key for it, finish with done and tell the user to add that site in Settings (the gear button). Never show or repeat a secret value, and never ask for one in chat.
OTP/2FA: when a code is needed, use ask with a clear question ("Type the 6-digit code Instagram sent"); the human's reply comes back as your answer.
Work through the task steps IN ORDER and do not repeat a step that already succeeded (check URL and TEXT after each action). Fill a form field with one type action each, then click submit once. After submitting, read TEXT for the success or error message before moving on. When all sub-tasks are finished, use done and state clearly SUCCESS or FAIL for each sub-task with the evidence you saw (the exact message)."""


def main(task, history):
    hist = [{"role": "system", "content": SYSTEM % list(SECRETS.keys())}]
    if history:
        hist.append({"role": "user", "content": "Earlier chat (context only): " + history[-3000:]})
    hist.append({"role": "user", "content": "TASK: " + task})
    with sync_playwright() as p:
        if os.environ.get("OBSCURA_CDP"):
            post("status", "Connecting to Obscura engine")
            b = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
            ctx = b.contexts[0] if b.contexts else b.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
        else:
            eng = os.environ.get("ENGINE", "chromium")
            btype = {"firefox": p.firefox, "webkit": p.webkit}.get(eng, p.chromium)
            post("status", "Starting " + eng + " engine")
            b = btype.launch()
            ctx = b.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
        post("status", "Browser started")
        try:
            jar = http(f"{APP}/job/{JOB_ID}/cookies", headers={"Authorization": "Bearer " + JOB_SECRET}, timeout=20).get("cookies", [])
            if jar:
                ctx.add_cookies(jar)
                post("status", "Saved session restored (" + str(len(jar)) + " cookies)")
        except Exception:
            pass

        def save_cookies():
            try:
                ck = ctx.cookies()
                if ck:
                    http(f"{APP}/job/{JOB_ID}/cookies", json.dumps({"cookies": ck}).encode(),
                         {"Authorization": "Bearer " + JOB_SECRET, "Content-Type": "application/json"}, 30)
            except Exception:
                pass
        try:
            http(f"{APP}/healthz", timeout=15); print("app probe ok")
        except urllib.error.HTTPError as e:
            print("app probe HTTP", e.code)
        except Exception as e:
            print("app probe", type(e).__name__)
        try:
            SECRETS.update(http(f"{APP}/job/{JOB_ID}/secrets", headers={"Authorization": "Bearer " + JOB_SECRET}, timeout=20).get("secrets", {}))
        except Exception:
            pass
        hist[0] = {"role": "system", "content": SYSTEM % list(SECRETS.keys())}
        for step in range(MAX_STEPS):
            for c in commands():
                if c.get("type") == "stop":
                    save_cookies(); post("answer", "Stopped."); return
                if c.get("type") == "pause":
                    hist.append({"role": "user", "content": "HUMAN did something: " + human_mode(page, "You paused the task. Control the page, then press Continue.")})
            raw = llm(hist + [{"role": "user", "content": snapshot(page)}], TEXT_MODEL)
            m = re.search(r"\{.*\}", raw, re.S)
            try:
                act = json.loads(m.group(0))
            except Exception:
                hist.append({"role": "user", "content": "Invalid JSON. Reply with one JSON action."}); continue
            hist.append({"role": "assistant", "content": json.dumps(act)})
            a = act.get("a")
            post("status", f"Step {step + 1}: {a} " + str(act.get("url") or act.get("q") or act.get("key") or ("element " + str(act.get("id")) if "id" in act else "")) + " @ " + page.url[:80])
            try:
                if a == "goto": page.goto(act["url"], timeout=45000)
                elif a == "click": page.click(f'[data-ag="{act["id"]}"]', timeout=10000)
                elif a == "type": page.fill(f'[data-ag="{act["id"]}"]', act["text"], timeout=10000)
                elif a == "secret": page.fill(f'[data-ag="{act["id"]}"]', SECRETS[act["key"]], timeout=10000)
                elif a == "press": page.keyboard.press(act["key"])
                elif a == "look":
                    img = base64.b64encode(page.screenshot(type="jpeg", quality=60)).decode()
                    hist.append({"role": "user", "content": "VISION: " + llm([{"role": "user", "content": [
                        {"type": "text", "text": act["q"]},
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + img}}]}], VISION_MODEL)})
                elif a == "ask":
                    hist.append({"role": "user", "content": "HUMAN: " + human_mode(page, act.get("q", "Need your help"))})
                elif a == "confirm":
                    hist.append({"role": "user", "content": "HUMAN ANSWER (yes means proceed): " + human_mode(page, "CONFIRM: " + act.get("q", "") + "  Type yes or no in the note box, then press Continue.")})
                elif a == "api":
                    svc = str(act.get("service", "")).lower()
                    path = str(act.get("path", ""))
                    bases = {"github": "https://api.github.com", "vercel": "https://api.vercel.com", "cloudflare": "https://api.cloudflare.com/client/v4"}
                    tok = SECRETS.get(svc + " api token")
                    if svc not in bases or not path.startswith("/") or "://" in path or "@" in path:
                        raise ValueError("bad api action")
                    if not tok:
                        hist.append({"role": "user", "content": "No saved " + svc + " API token. Tell the user to add it in Settings (gear button)."})
                    else:
                        hdrs = {"Authorization": "Bearer " + tok, "Accept": "application/json", "Content-Type": "application/json", "User-Agent": "nova-agent"}
                        if svc == "github": hdrs["X-GitHub-Api-Version"] = "2022-11-28"
                        body = json.dumps(act.get("body")).encode() if act.get("body") is not None else None
                        req = urllib.request.Request(bases[svc] + path[:900], body, hdrs, method=str(act.get("method", "GET")).upper())
                        try:
                            r = urllib.request.urlopen(req, timeout=40)
                            res = "HTTP " + str(r.status) + ": " + r.read().decode("utf-8", "replace")[:2500]
                        except urllib.error.HTTPError as e:
                            res = "HTTP " + str(e.code) + ": " + e.read().decode("utf-8", "replace")[:1200]
                        hist.append({"role": "user", "content": "API RESULT: " + res})
                elif a == "done":
                    shot(page); save_cookies(); post("answer", act.get("result", "")); return
            except SystemExit:
                save_cookies(); post("answer", "Stopped."); return
            except Exception as e:
                hist.append({"role": "user", "content": "ACTION ERROR: " + str(e)[:200]})
            page.wait_for_timeout(1000)
            shot(page)
            why = detect_challenge(page)
            if why:
                hist.append({"role": "user", "content": "HUMAN: " + captcha_mode(page, why)})
            print("step", step, a)  # public log: nothing else
        save_cookies(); post("answer", f"Stopped after {MAX_STEPS} steps without finishing.")


if __name__ == "__main__":
    main(os.environ.get("TASK", ""), os.environ.get("HISTORY", ""))
