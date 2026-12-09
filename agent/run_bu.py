"""Browser Use engine job. Runs on a GitHub Actions runner and reports to the web app (APP_URL).
Drives a local Chromium through the open-source browser-use agent (MIT), with Max's free
NVIDIA key as the LLM (OpenAI-compatible endpoint). No stealth plugins, no captcha solving:
if the task hits a captcha or login wall the agent is told to stop and report back.
This engine has no live preview and no human handoff; it runs to completion and reports.
The log is public: print no page content."""
import json, os, urllib.request

NV_BASE = "https://integrate.api.nvidia.com/v1"
KEY = os.environ["NVIDIA_API_KEY"]
TEXT_MODEL = os.environ.get("TEXT_MODEL") or "nvidia/nemotron-3-ultra-550b-a55b"
APP = os.environ["APP_URL"].rstrip("/")
JOB_ID = os.environ["JOB_ID"]
JOB_SECRET = os.environ["JOB_SECRET"]

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}


def http(url, data=None, headers=None, timeout=120):
    h = dict(UA); h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        b = r.read()
        return json.loads(b) if b else {}


def post(kind, text=""):
    d = {"kind": kind, "text": text[:3000]}
    try:
        http(f"{APP}/job/{JOB_ID}/event", json.dumps(d).encode(),
             {"Authorization": "Bearer " + JOB_SECRET, "Content-Type": "application/json"}, 30)
    except Exception:
        pass


GUARD = (" Rules: never solve or bypass captchas, human-verification or bot checks; if one appears, stop and say so. "
         "Never create accounts, post, purchase or delete anything; stop and report if the task seems to need that. "
         "Do not enter passwords, codes or personal data anywhere.")


def main():
    task = os.environ["TASK"] + GUARD
    post("status", "Starting browser-use engine (model " + TEXT_MODEL.split("/")[-1] + ")")
    from browser_use import Agent, Browser, ChatOpenAI
    llm = ChatOpenAI(TEXT_MODEL, base_url=NV_BASE, api_key=KEY)
    agent = Agent(task, llm=llm, browser=Browser("chromium"))
    try:
        result = agent.run_sync()
        final = result.final_result()
        post("status", "Done: " + (str(final)[:1500] if final else "(no final answer)"))
    except Exception as e:
        post("status", "browser-use engine error: " + str(e)[:500])


if __name__ == "__main__":
    main()
