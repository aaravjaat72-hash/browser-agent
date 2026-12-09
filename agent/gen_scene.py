"""Generate a Blender bpy scene script from a user prompt via Max's free NVIDIA LLM.
Writes /tmp/scene.py; falls back to the bundled procedural sample on bad output.
Runs on the GHA runner. Prints no secrets."""
import json, os, py_compile, re, urllib.request

NV = "https://integrate.api.nvidia.com/v1/chat/completions"
KEY = os.environ["NVIDIA_API_KEY"]
MODEL = os.environ.get("TEXT_MODEL") or "nvidia/nemotron-3-ultra-550b-a55b"
PROMPT = os.environ.get("VIDEO_PROMPT", "a spinning cube")

RULES = """Write ONE Blender 4.2 Python scene script (bpy) for a short animated 3D video.
Hard rules:
- Start with bpy.ops.wm.read_factory_settings(use_empty=True).
- Read env: SECONDS (default 5), RESX (default 960), RESY (default 540); 24 fps; frames 1..SECONDS*24.
- Engine: sc.render.engine = os.environ.get("ENGINE", "CYCLES"); for CYCLES set sc.cycles.samples = int(os.environ.get("SAMPLES","8")), use_denoising True, device CPU.
- Output: sc.render.filepath = os.path.join(os.environ.get("OUT_DIR","/tmp/frames"), "f"); PNG; os.makedirs(OUT, exist_ok=True).
- End with bpy.ops.render.render(animation=True).
- Simple low-poly scene only (a few primitives, 1-2 lights, one camera, world background). Procedural materials only, no downloads, no network, no file reads, no os.system/subprocess.
- Smooth camera or object animation via keyframes with LINEAR interpolation: obj.keyframe_insert("rotation_euler"/"location", frame=n) only. Never use drivers, driver_add, fcurves, or animation_data.
- The script MUST read SECONDS from the environment and set frame_end = SECONDS*24 exactly (5 seconds = 120 frames). Never hardcode longer ranges.
- Output ONLY the python script, no markdown fences, no explanation."""

def llm(prompt):
    body = json.dumps({"model": MODEL, "messages": [
        {"role": "system", "content": RULES},
        {"role": "user", "content": "Scene request: " + prompt}],
        "temperature": 0.4, "max_tokens": 6000}).encode()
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
    ok = False
    if "bpy" in out and "render.render" in out and "read_factory_settings" in out:
        banned = ("os.system", "subprocess", "urllib", "requests", "socket", "open(", "__import__")
        if not any(b in out for b in banned):
            try:
                py_compile.compile("/dev/stdin", doraise=True) if False else None
                compile(out, "scene.py", "exec")
                ok = True
            except SyntaxError as e:
                print("syntax:", str(e)[:120])
    if not ok:
        print("fallback: using bundled procedural scene")
        out = open(os.path.join(os.path.dirname(__file__), "blender_scene.py")).read()
    open("/tmp/scene.py", "w").write(out)
    print("scene written, bytes:", len(out))

if __name__ == "__main__":
    main()
