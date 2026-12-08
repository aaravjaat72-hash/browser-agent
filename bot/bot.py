"""Telegram bot. Runs on an always-on host. Only answers ALLOWED_CHAT_ID.
/run <task>  -> starts the GitHub Actions workflow with that task
any other text -> stored as the reply for the run that is waiting for a human (repo variable REPLY_<run_id>)
Env: TELEGRAM_BOT_TOKEN, ALLOWED_CHAT_ID, GH_TOKEN, GH_REPO (owner/name)"""
import json, os, time, urllib.request

TG = os.environ["TELEGRAM_BOT_TOKEN"]; ALLOWED = str(os.environ["ALLOWED_CHAT_ID"])
GH_TOKEN = os.environ["GH_TOKEN"]; REPO = os.environ["GH_REPO"]


def http(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        b = r.read(); return json.loads(b) if b else {}


def tg(method, **kw):
    return http(f"https://api.telegram.org/bot{TG}/{method}", kw, {"Content-Type": "application/json"})


def gh(path, data=None, method=None):
    return http(f"https://api.github.com/repos/{REPO}{path}", data,
                {"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/vnd.github+json"}, method)


def waiting_run():
    runs = gh("/actions/runs?status=in_progress&per_page=5").get("workflow_runs", [])
    return str(runs[0]["id"]) if runs else None


def handle(text):
    if text.startswith("/run "):
        gh("/actions/workflows/task.yml/dispatches", {"ref": "main", "inputs": {"task": text[5:]}}, "POST")
        return "Task started. I will send the result here."
    if text.startswith("/start"):
        return "Use /run <task>. If I ask you something, just reply."
    rid = waiting_run()
    if not rid:
        return "No task is running. Use /run <task>."
    name = "REPLY_" + rid
    try:
        gh("/actions/variables", {"name": name, "value": text}, "POST")
    except Exception:
        gh("/actions/variables/" + name, {"name": name, "value": text}, "PATCH")
    return "Sent to the running task."


offset = 0
while True:
    try:
        for u in tg("getUpdates", offset=offset, timeout=30).get("result", []):
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            if str(m.get("chat", {}).get("id")) != ALLOWED or "text" not in m:
                continue
            try:
                r = handle(m["text"])
            except Exception as e:
                r = "Error: " + str(e)[:150]
            tg("sendMessage", chat_id=ALLOWED, text=r)
    except Exception:
        time.sleep(5)
