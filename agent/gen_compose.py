"""Generate a HyperFrames composition (index.html) from a user prompt via Max's free
NVIDIA LLM. Writes /tmp/hf/index.html; falls back to the bundled sample on bad output.
Runs on the GHA runner. Prints no secrets."""
import json, os, re, sys, urllib.request

NV = "https://integrate.api.nvidia.com/v1/chat/completions"
KEY = os.environ["NVIDIA_API_KEY"]
MODEL = os.environ.get("TEXT_MODEL") or "nvidia/nemotron-3-ultra-550b-a55b"
PROMPT = os.environ.get("VIDEO_PROMPT", "a spinning 3D cube")
SECONDS = os.environ.get("SECONDS", "5")

SAMPLE = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Nova 3D sample - Three.js in HyperFrames</title>
<style>
  html, body { margin: 0; width: 1280px; height: 720px; background: #04060f; overflow: hidden; }
  #scene { position: absolute; inset: 0; }
  .clip { position: absolute; }
  #title {
    left: 64px; bottom: 72px; color: #fff;
    font-family: sans-serif; font-size: 44px; font-weight: 700;
    text-shadow: 0 2px 24px rgba(0,0,0,.6);
  }
  #tag { left: 64px; bottom: 40px; color: #8ab4ff; font-family: sans-serif; font-size: 22px; }
</style>
</head>
<body data-duration="5">
<div id="scene"></div>
<div id="title" class="clip" data-start="0" data-duration="5">Nova 3D video path</div>
<div id="tag" class="clip" data-start="0" data-duration="5">three.js, deterministic frames, free runners</div>
<script src="assets/gsap.min.js"></script>
<script src="assets/three.min.js"></script>
<script>
  var renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setSize(1280, 720);
  document.getElementById("scene").appendChild(renderer.domElement);
  var scene = new THREE.Scene();
  scene.background = new THREE.Color(0x04060f);
  var cam = new THREE.PerspectiveCamera(45, 1280 / 720, 0.1, 100);
  var key = new THREE.DirectionalLight(0xffffff, 2.2); key.position.set(4, 6, 6); scene.add(key);
  scene.add(new THREE.AmbientLight(0x334466, 1.2));
  var cube = new THREE.Mesh(
    new THREE.BoxGeometry(2, 2, 2),
    new THREE.MeshStandardMaterial({ color: 0x3388ff, metalness: 0.6, roughness: 0.25 }));
  scene.add(cube);
  var ring = new THREE.Mesh(
    new THREE.TorusGeometry(2.6, 0.18, 16, 80),
    new THREE.MeshStandardMaterial({ color: 0xff7326, metalness: 0.9, roughness: 0.2 }));
  scene.add(ring);

  // every visible property is a pure function of timeline time
  function draw(t) {
    cube.rotation.set(t * 1.2, t * 0.7, t * 2.2);
    ring.rotation.set(Math.PI / 2 + t * 2.2, 0, t * 1.1);
    var d = 9 - (9 - 6.5) * (t / 5);
    cam.position.set(0, 1.2, d);
    cam.lookAt(0, 0, 0);
    renderer.render(scene, cam);
  }

  var tl = gsap.timeline({ paused: true });
  tl.fromTo("#title", { opacity: 0, y: 30 }, { opacity: 1, y: 0, duration: 1, ease: "power2.out" }, 0.2)
    .fromTo("#tag", { opacity: 0 }, { opacity: 1, duration: 1 }, 0.8)
    .to({}, { duration: 5 }, 0);
  tl.eventCallback("onUpdate", function () { draw(tl.time()); });
  draw(0);
  window.__timelines = window.__timelines || {};
  window.__timelines["root"] = tl;
</script>
</body>
</html>
"""

RULES = """Write ONE self-contained index.html for the HyperFrames video renderer.
Start from the WORKING TEMPLATE below and adapt the scene (geometry, colors, text) to the request. Keep its overall structure exactly: script tags, draw(t) pattern, timeline wiring, __timelines registration.
Hard rules:
- <body data-duration="{secs}">, stage 1080x1920 VERTICAL (html/body and renderer 1080x1920), dark background.
- Every timed element: class="clip" with data-start and data-duration (seconds).
- All animation via one paused GSAP timeline registered as window.__timelines["root"]; everything visible must be a pure function of timeline time. No Date.now(), no Math.random() unless seeded, no network fetches, no timers, no repeat:-1.
- Scripts ONLY from local files: assets/gsap.min.js and (for 3D) assets/three.min.js. No CDNs, no external images or fonts.
- If 3D: renderer + draw(t) pattern exactly like the template - draw(t) called from the timeline's onUpdate and once at t=0. Camera z ~6-9, add a DirectionalLight and an AmbientLight like the template.
- The 3D object must visibly rotate/move for the ENTIRE {secs} seconds. No static intros, no fade to black, no blank sections.
- Keep the composition COMPACT (aim under 500 lines): few objects, simple tweens. No long keyframe lists.
- Output ONLY the complete HTML file ending with </html>, no markdown fences, no explanation.

WORKING TEMPLATE (adapt, do not copy its look):
""" + SAMPLE

def llm(prompt):
    body = json.dumps({"model": MODEL, "messages": [
        {"role": "system", "content": RULES.replace("{secs}", SECONDS)},
        {"role": "user", "content": "Video request: " + PROMPT}],
        "temperature": 0.5, "max_tokens": 14000}).encode()
    req = urllib.request.Request(NV, data=body, headers={
        "Authorization": "Bearer " + KEY, "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())["choices"][0]["message"].get("content") or ""

def main():
    out = ""
    for attempt in range(2):
        try:
            out = llm(PROMPT).strip()
            out = re.sub(r"^```[a-z]*\n?|```$", "", out, flags=re.M).strip()
        except Exception as e:
            print("llm failed:", str(e)[:150])
        if out:
            break
        print("llm returned empty, retrying" if attempt == 0 else "llm empty again")
    cleaned = re.sub(r'xmlns(:\w+)?="[^"]*"', "", out)  # svg namespaces are identifiers, not fetches
    ok = ("__timelines" in out and "data-duration" in out and "</html>" in out.lower()
          and "http" not in re.sub(r"assets/", "", cleaned))
    if not ok and out:
        print("composition rejected: len=%d timelines=%s duration=%s closed=%s" % (
            len(out), "__timelines" in out, "data-duration" in out, "</html>" in out.lower()))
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
