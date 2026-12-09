"""Generate a HyperFrames composition (index.html) from a user prompt via Max's free
NVIDIA LLM. Writes /tmp/hf/index.html; falls back to the bundled sample on bad output.
Runs on the GHA runner. Prints no secrets."""
import json, os, re, sys, urllib.request

NV = "https://integrate.api.nvidia.com/v1/chat/completions"
KEY = os.environ["NVIDIA_API_KEY"]
MODEL = os.environ.get("TEXT_MODEL") or "nvidia/nemotron-3-ultra-550b-a55b"
PROMPT = os.environ.get("VIDEO_PROMPT", "a spinning 3D cube")
SECONDS = os.environ.get("SECONDS", "5")

RULES = """Write ONE self-contained index.html for the HyperFrames video renderer.
Hard rules:
- <body data-duration="{secs}">, 1080x1920 vertical stage, dark background.
- Every timed element: class="clip" with data-start and data-duration (seconds).
- All animation via one paused GSAP timeline registered as window.__timelines["root"]; everything visible must be a pure function of timeline time. No Date.now(), no Math.random() unless seeded, no network fetches, no timers, no repeat:-1.
- Scripts ONLY from local files: assets/gsap.min.js and (for 3D) assets/three.min.js. No CDNs.
- If 3D: draw(renderer, t) pattern - a draw(t) function called from the timeline's onUpdate and once at t=0.
- Output ONLY the HTML file, no markdown fences, no explanation."""

def llm(prompt):
    body = json.dumps({"model": MODEL, "messages": [
        {"role": "system", "content": RULES.replace("{secs}", SECONDS)},
        {"role": "user", "content": "Video request: " + PROMPT}],
        "temperature": 0.5, "max_tokens": 6000}).encode()
    req = urllib.request.Request(NV, data=body, headers={
        "Authorization": "Bearer " + KEY, "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())["choices"][0]["message"].get("content") or ""

def main():
    out = ""
    try:
        out = llm(PROMPT).strip()
        out = re.sub(r"^```[a-z]*\n?|```$", "", out, flags=re.M).strip()
    except Exception as e:
        print("llm failed:", str(e)[:150])
    ok = ("__timelines" in out and "data-duration" in out and "<html" in out.lower()
          and "http" not in re.sub(r"assets/", "", out))
    if not ok:
        print("fallback: using bundled sample composition")
        src = os.path.join(os.path.dirname(__file__), "hf_sample", "index.html")
        html = open(src).read()
        html = html.replace("Nova 3D video path", PROMPT[:60]).replace(
            "three.js, deterministic frames, free runners", "made by Nova")
        out = html
    os.makedirs("/tmp/hf/assets", exist_ok=True)
    open("/tmp/hf/index.html", "w").write(out)
    print("composition written, bytes:", len(out))

if __name__ == "__main__":
    main()
