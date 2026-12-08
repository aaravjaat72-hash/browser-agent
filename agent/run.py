"""Small browser agent. Text model drives Playwright; a vision model looks at screenshots.
Secrets come from env only and are never printed. Captchas and OTP-by-phone steps go to the human
through Telegram: the agent sends a screenshot and waits for a reply. It never solves captchas."""
import json, os, re, sys, time, base64, urllib.request, urllib.parse
from playwright.sync_api import sync_playwright

NV = "https://integrate.api.nvidia.com/v1/chat/completions"
KEY = os.environ["NVIDIA_API_KEY"]
TEXT_MODEL = os.environ.get("TEXT_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
VISION_MODEL = os.environ.get("VISION_MODEL", "meta/llama-3.2-11b-vision-instruct")
TG = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
GH_TOKEN = os.environ.get("GH_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
MAX_STEPS = int(os.environ.get("MAX_STEPS", "30"))
ASK_TIMEOUT = int(os.environ.get("ASK_TIMEOUT_MIN", "20")) * 60
# SITE_SECRETS: JSON like {"mysite_user":"...","mysite_pass":"..."}; the model only sees the key names.
SECRETS = json.loads(os.environ.get("SITE_SECRETS", "{}") or "{}")


def http(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read() or b"{}")


def llm(messages, model):
    body = json.dumps({"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 1024}).encode()
    out = http(NV, body, {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
    return out["choices"][0]["message"]["content"]


def tg(method, **kw):
    if not TG:
        return {}
    return http(f"https://api.telegram.org/bot{TG}/{method}", json.dumps(kw).encode(), {"Content-Type": "application/json"})


def tg_photo(png, caption):
    if not TG:
        return
    b = "----b" + str(int(time.time()))
    parts = []
    for k, v in (("chat_id", CHAT), ("caption", caption[:900])):
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="s.png"\r\nContent-Type: image/png\r\n\r\n'.encode() + png + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    http(f"https://api.telegram.org/bot{TG}/sendPhoto", b"".join(parts), {"Content-Type": "multipart/form-data; boundary=" + b})


def gh(path, data=None, method=None):
    return http("https://api.github.com/repos/" + REPO + path, json.dumps(data).encode() if data is not None else None,
                {"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/vnd.github+json"}, method)


def ask_human(page, question):
    """Send a screenshot + question to Telegram, wait for the bot to store the reply in repo variable REPLY_<run>."""
    tg_photo(page.screenshot(), f"[run {RUN_ID}] {question}\nReply to this chat in one message.")
    name = "REPLY_" + RUN_ID
    end = time.time() + ASK_TIMEOUT
    while time.time() < end:
        time.sleep(10)
        try:
            v = gh("/actions/variables/" + name)
            try:
                gh("/actions/variables/" + name, method="DELETE")
            except Exception:
                pass
            return v.get("value", "")
        except Exception:
            continue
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
{"a":"secret","id":N,"key":"NAME"} (types a stored secret, you never see it; available keys: %s)
{"a":"press","key":"Enter"} {"a":"look","q":"what to check in the screenshot"} (vision model answers)
{"a":"ask","q":"question for the human"} (use for captchas, SMS/phone codes, anything you must not do alone)
{"a":"done","result":"final answer for the user"}
Never try to solve captchas: use ask. Never invent data. Keep the final result short."""


def main(task):
    hist = [{"role": "system", "content": SYSTEM % list(SECRETS.keys())}, {"role": "user", "content": "TASK: " + task}]
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_context(viewport={"width": 1280, "height": 800}).new_page()
        for step in range(MAX_STEPS):
            hist2 = hist + [{"role": "user", "content": snapshot(page)}]
            raw = llm(hist2, TEXT_MODEL)
            m = re.search(r"\{.*\}", raw, re.S)
            try:
                act = json.loads(m.group(0))
            except Exception:
                hist.append({"role": "user", "content": "Invalid JSON. Reply with one JSON action."}); continue
            hist.append({"role": "assistant", "content": json.dumps(act)})
            a = act.get("a"); note = ""
            try:
                if a == "goto": page.goto(act["url"], timeout=45000)
                elif a == "click": page.click(f'[data-ag="{act["id"]}"]', timeout=10000)
                elif a == "type": page.fill(f'[data-ag="{act["id"]}"]', act["text"], timeout=10000)
                elif a == "secret": page.fill(f'[data-ag="{act["id"]}"]', SECRETS[act["key"]], timeout=10000)
                elif a == "press": page.keyboard.press(act["key"])
                elif a == "look":
                    img = base64.b64encode(page.screenshot()).decode()
                    note = llm([{"role": "user", "content": [{"type": "text", "text": act["q"]},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + img}}]}], VISION_MODEL)
                    hist.append({"role": "user", "content": "VISION: " + note})
                elif a == "ask":
                    hist.append({"role": "user", "content": "HUMAN: " + ask_human(page, act["q"])})
                elif a == "done":
                    res = act.get("result", "")
                    tg("sendMessage", chat_id=CHAT, text=f"[run {RUN_ID}] {res}"[:4000]); print("done"); return
            except Exception as e:
                hist.append({"role": "user", "content": "ACTION ERROR: " + str(e)[:200]})
            page.wait_for_timeout(1200)
            print("step", step, a)  # never print page content or secrets: this log is public
        tg("sendMessage", chat_id=CHAT, text=f"[run {RUN_ID}] stopped after {MAX_STEPS} steps without finishing.")


if __name__ == "__main__":
    main(" ".join(sys.argv[1:]) or open("tasks/daily_vacancies.txt").read())
