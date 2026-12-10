"""Heavy file jobs for GitHub Actions: OCR, office->PDF, PDF compress, background removal.
Source is an app upload (fid:) or a public URL. Results are posted back to the app.
The log is public: print no secrets and no full source URLs."""
import json, os, re, subprocess, sys, time, urllib.request

APP = os.environ["APP_URL"].rstrip("/")
SECRET = os.environ["JOB_SECRET"]
ACTION = os.environ["ACTION"].strip().lower()
MID = re.sub(r"[^0-9a-z-]", "", os.environ["MID"].lower())[:24]
SRC = os.environ.get("SRC", "").strip()
PARAMS = json.loads(os.environ.get("PARAMS") or "{}")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
WORK = "/tmp/heavy"


def run(cmd, timeout=1800, check=True, cwd=None):
    print("+", cmd[0], os.path.basename(str(cmd[-1])), flush=True)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
    if check and p.returncode != 0:
        msg = ((p.stderr or "")[-600:] + " | out: " + (p.stdout or "")[-300:]).strip()
        raise RuntimeError(cmd[0] + " failed: " + msg)
    return p


def post_file(path, mid=None, name=None):
    data = open(path, "rb").read()
    if len(data) > 62914560:
        raise ValueError("result too large for chat (%d bytes, cap 60MB)" % len(data))
    h = dict(UA)
    h["Authorization"] = "Bearer " + SECRET
    h["X-Name"] = name or os.path.basename(path)
    last = None
    for attempt in range(4):
        req = urllib.request.Request(APP + "/media/%s/file" % (mid or MID), data=data, headers=h, method="POST")
        try:
            urllib.request.urlopen(req, timeout=300).read()
            print("posted", h["X-Name"], len(data), "bytes", flush=True)
            return
        except Exception as e:
            last = e
            print("post attempt %d failed: %s" % (attempt + 1, str(e)[:80]), flush=True)
            time.sleep(8 + attempt * 12)
    raise last


def fetch_source():
    os.makedirs(WORK, exist_ok=True)
    if SRC.startswith("fid:"):
        fid = re.sub(r"[^0-9a-z]", "", SRC[4:].lower())[:16]
        req = urllib.request.Request(APP + "/filesrc/" + fid,
                                     headers=dict(UA, **{"Authorization": "Bearer " + SECRET}))
        with urllib.request.urlopen(req, timeout=300) as r:
            ext = (r.headers.get("X-Ext") or ".bin").lower()
            name = r.headers.get("X-Name") or (fid + ext)
            data = r.read()
        p = os.path.join(WORK, "src" + ext)
        open(p, "wb").write(data)
        print("fetched upload", len(data), "bytes", "as", name)
        return p, name
    if SRC.startswith("http"):
        ext = os.path.splitext(SRC.split("?")[0])[1].lower() or ".bin"
        p = os.path.join(WORK, "src" + ext[:8])
        req = urllib.request.Request(SRC, headers=UA)
        open(p, "wb").write(urllib.request.urlopen(req, timeout=300).read())
        return p, os.path.basename(SRC.split("?")[0])[:60] or ("src" + ext)
    raise ValueError("no source")


def ocr(src):
    lang = (PARAMS.get("lang") or "eng+hin").replace(" ", "")
    if src.lower().endswith(".pdf"):
        run(["pdftoppm", "-r", "200", "-png", "-f", "1", "-l", "12", src, os.path.join(WORK, "page")])
        pages = sorted(f for f in os.listdir(WORK) if f.startswith("page") and f.endswith(".png"))
        if not pages:
            raise ValueError("PDF ke pages render nahi hue")
        texts = []
        for i, pg in enumerate(pages, 1):
            base = os.path.join(WORK, "ocr%d" % i)
            run(["tesseract", os.path.join(WORK, pg), base, "-l", lang, "--psm", "3"], check=False)
            try:
                texts.append("--- page %d ---\n" % i + open(base + ".txt").read().strip())
            except Exception:
                texts.append("--- page %d --- (text nahi mila)" % i)
        return "\n\n".join(texts)
    base = os.path.join(WORK, "ocr")
    run(["tesseract", src, base, "-l", lang, "--psm", "3"])
    return open(base + ".txt").read().strip()


def sfx_job():
    """earshot renders a sound effect from a plain-words brief, CPU only, no model download."""
    brief = (PARAMS.get("brief") or SRC or "").strip()[:300]
    if not brief:
        raise ValueError("sound ka description chahiye")
    os.makedirs(WORK, exist_ok=True)
    out = os.path.join(WORK, "sfx.wav")
    p = run(["earshot", "make", brief, "-o", out], timeout=900, check=False)
    print((p.stdout or "")[-1200:], flush=True)
    if p.returncode != 0 or not os.path.exists(out):
        raise RuntimeError("earshot fail: " + ((p.stderr or "")[-400:] or "no output"))
    print("sfx bytes:", os.path.getsize(out))
    post_file(out, name="sfx.wav")
    if p.stdout:
        post_note(p.stdout.strip()[:600])


EV_REPO = "https://github.com/kaomei/explainer-video"


def explainer_job():
    """Render a code-driven 1080p explainer/launch video with kaomei/explainer-video (MIT, Three.js)."""
    target = (PARAMS.get("target") or SRC or "").strip()[:200] or "."
    style = (PARAMS.get("style") or "skyline").strip()[:40]
    aspect = (PARAMS.get("aspect") or "16:9").strip()
    aspect = aspect if aspect in ("16:9", "9:16", "both") else "16:9"
    root = os.path.join(WORK, "explainer")
    os.makedirs(WORK, exist_ok=True)
    if not os.path.isdir(os.path.join(root, ".git")):
        run(["git", "clone", "--depth", "1", EV_REPO, root], timeout=600)
    run(["npm", "install", "--no-audit", "--no-fund"], timeout=1800, cwd=root)
    run(["npx", "playwright", "install", "--with-deps", "chromium"], timeout=1200, cwd=root)
    outdir = os.path.join(WORK, "out")
    os.makedirs(outdir, exist_ok=True)
    started = time.time() - 5
    final = os.path.join(outdir, "explainer.mp4")
    cmd = ["node", "bin/cli.mjs", target, "--style", style, "--aspect", aspect, "--out", final]
    p = run(cmd, timeout=2400, check=False, cwd=root)
    print((p.stdout or "")[-1500:], flush=True)
    print((p.stderr or "")[-3000:], flush=True)
    # only files this run created: the repo ships its own trailer mp4s, never post those as ours
    mp4s = []
    for base, dirs, files in os.walk(WORK):
        dirs[:] = [d for d in dirs if d not in ("node_modules", "docs", "assets", ".git")]
        for f in files:
            if f.lower().endswith(".mp4"):
                fp = os.path.join(base, f)
                if os.path.getmtime(fp) >= started:
                    mp4s.append((os.path.getsize(fp), fp))
    if not mp4s:
        # the engine writes <name>.silent.mp4 first and muxes audio on top; salvage the picture
        silent = []
        for base, dirs, files in os.walk(WORK):
            dirs[:] = [d for d in dirs if d not in ("node_modules", "docs", "assets", ".git")]
            for f in files:
                if f.lower().endswith(".silent.mp4"):
                    fp = os.path.join(base, f)
                    if os.path.getmtime(fp) >= started:
                        silent.append((os.path.getsize(fp), fp))
        if not silent:
            raise RuntimeError("render fail (exit %s): %s" % (p.returncode, ((p.stderr or p.stdout or "")[-700:])))
        size, path = max(silent)
        fixed = os.path.join(WORK, "out", "explainer-nosound.mp4")
        run(["ffmpeg", "-y", "-i", path, "-c", "copy", fixed], timeout=600, check=False)
        if not os.path.exists(fixed):
            raise RuntimeError("silent render ko finalize nahi kar paya")
        print("audio mux fail hua, silent video bhej raha hoon", size, flush=True)
        post_file(fixed, name="explainer.mp4")
        post_note("explainer video ready (bina audio: renderer ka audio mux fail hua): "
                  + str(round(size / 1048576.0, 1)) + " MB, style " + style)
        return
    size, path = max(mp4s)
    print("video", os.path.basename(path), size, "bytes", flush=True)
    post_file(path, name="explainer.mp4")
    post_note("explainer video ready: " + os.path.basename(path) + " (" + str(round(size / 1048576.0, 1)) + " MB, style " + style + ", " + aspect + ")")


def videobreakdown_job():
    """rea-video: shot-by-shot breakdown of a reference video into VIDEO.md (tools only, no model, no key)."""
    src, name = fetch_source()
    out = os.path.join(WORK, "breakdown")
    os.makedirs(out, exist_ok=True)
    run(["rea-video", "prefs", "lang", "en"], timeout=120, check=False)
    cmd = ["rea-video", "decompose", src, "-o", out, "--lang", "en", "--no-vlm", "--no-stems", "--no-asr"]
    if str(PARAMS.get("ocr") or "") not in ("1", "true", "yes"):
        cmd.append("--no-ocr")
    p = run(cmd, timeout=3000, check=False)
    print((p.stdout or "")[-1500:], flush=True)
    print((p.stderr or "")[-1500:], flush=True)
    md = None
    for base, dirs, files in os.walk(out):
        for f in files:
            if f == "VIDEO.md":
                md = os.path.join(base, f)
    if not md:
        raise RuntimeError("VIDEO.md nahi bana (exit %s): %s" % (p.returncode, ((p.stderr or p.stdout or "")[-500:])))
    post_file(md, name="VIDEO.md")
    print("breakdown ready", os.path.getsize(md), "bytes", flush=True)
    post_note("VIDEO.md ready: shots, pacing, production-method calls and a remake plan. Learning structure only, not reusing the footage.")


def filmassemble_job():
    """Join approved clips into a film: normalise, cut or crossfade, duck music under narration, export."""
    clips = PARAMS.get("clips") or []
    if isinstance(clips, str):
        clips = [clips]
    if not clips and SRC.startswith("http"):
        clips = [SRC]
    if not clips:
        raise ValueError("kam se kam ek clip chahiye (public URL)")
    os.makedirs(WORK, exist_ok=True)
    local = []
    for i, u in enumerate(clips[:12]):
        u = str(u).strip()
        if not u.startswith("http"):
            raise ValueError("clip public http(s) URL hona chahiye")
        path = os.path.join(WORK, "clip%02d.mp4" % i)
        open(path, "wb").write(urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=300).read())
        local.append(path)
    for k in ("narration", "music"):
        v = str(PARAMS.get(k) or "").strip()
        if v.startswith("http"):
            ext = os.path.splitext(v.split("?")[0])[1] or ".wav"
            path = os.path.join(WORK, k + ext)
            open(path, "wb").write(urllib.request.urlopen(urllib.request.Request(v, headers=UA), timeout=300).read())
            PARAMS[k] = path
    out = os.path.join(WORK, "film.mp4")
    cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "film_assemble.py"),
           "--clips", *local, "--aspect", str(PARAMS.get("aspect") or "16:9"),
           "--fps", str(PARAMS.get("fps") or 24), "--xfade", str(PARAMS.get("xfade") or 0),
           "--out", out, "--run"]
    if PARAMS.get("narration"):
        cmd += ["--narration", PARAMS["narration"]]
    if PARAMS.get("music"):
        cmd += ["--music", PARAMS["music"]]
    p = run(cmd, timeout=1800, check=False)
    print((p.stdout or "")[-1200:], flush=True)
    print((p.stderr or "")[-1200:], flush=True)
    if not os.path.exists(out) or os.path.getsize(out) < 10000:
        raise RuntimeError("film assemble fail (exit %s): %s" % (p.returncode, ((p.stderr or p.stdout or "")[-400:])))
    print("film", os.path.getsize(out), "bytes", flush=True)
    post_file(out, name="film.mp4")
    post_note("film ready: " + str(len(local)) + " clips, " + str(PARAMS.get("aspect") or "16:9") +
              ", crossfade " + str(PARAMS.get("xfade") or 0) + "s, music ducked under narration.")


def model3d_job():
    """Prompt-to-3D: build a model from a Sculta-Pipe script with the npm CLI (sculta-3d, GPL-3.0-or-later, not vendored)."""
    pipe = str(PARAMS.get("pipe") or "").strip()
    if not pipe:
        raise ValueError("pipe script chahiye")
    os.makedirs(WORK, exist_ok=True)
    script = os.path.join(WORK, "model.pipe")
    open(script, "w").write(pipe[:8000] + "\n")
    view = str(PARAMS.get("view") or "iso").lower()
    if view not in ("quad", "front", "back", "right", "left", "top", "iso"):
        view = "iso"
    unit = re.sub(r"[^a-z]", "", str(PARAMS.get("unit") or "mm").lower()) or "mm"
    if unit not in ("m", "cm", "mm", "um", "in", "ft"):
        unit = "mm"
    fmts = ["glb"]
    for f in str(PARAMS.get("format") or "").replace(" ", ",").split(","):
        f = re.sub(r"[^a-z0-9]", "", f.lower())
        if f in ("stl", "obj", "step", "3mf", "glb") and f not in fmts:
            fmts.append(f)
    png = os.path.join(WORK, "model.png")
    svg = os.path.join(WORK, "model.svg")
    outs = []
    for i, f in enumerate(fmts):
        out = os.path.join(WORK, "model." + f)
        cmd = ["npx", "-y", "sculta-3d@0.4.6", "eval", "--strict", "--scene", "--unit", unit, "--view", view,
               "--size", "900", "--out", out, "--critique", script]
        if i == 0:
            cmd += ["--render", png, "--draw", svg]
        p = run(cmd, timeout=900, check=False)
        print((p.stdout or "")[-1200:], flush=True)
        print((p.stderr or "")[-600:], flush=True)
        if p.returncode != 0 or not os.path.exists(out):
            raise RuntimeError("sculta fail on %s (exit %s): %s" % (f, p.returncode, ((p.stderr or p.stdout or "")[-400:])))
        print(f, os.path.getsize(out), "bytes", flush=True)
        outs.append(out)
    post_file(png, name="model-preview.png")
    for out in outs:
        post_file(out, name=os.path.basename(out))
    if os.path.exists(svg):
        post_file(svg, name="model-blueprint.svg")
    post_note("3D model ready: " + ", ".join(os.path.basename(o).upper() for o in outs) +
              " + preview PNG + blueprint SVG. Sculta code se bana, koi GPU nahi.")


def post_note(text):
    h = dict(UA)
    h["Authorization"] = "Bearer " + SECRET
    body = json.dumps({"kind": "answer", "text": text[:2000]}).encode()
    h["Content-Type"] = "application/json"
    req = urllib.request.Request(APP + "/job/%s/event" % MID, body, headers=h, method="POST")
    try:
        urllib.request.urlopen(req, timeout=60).read()
    except Exception as e:
        print("note post failed:", type(e).__name__, flush=True)


def main():
    if ACTION == "sfx":
        sfx_job()
        return
    if ACTION == "explainervideo":
        explainer_job()
        return
    if ACTION == "videobreakdown":
        videobreakdown_job()
        return
    if ACTION == "filmassemble":
        filmassemble_job()
        return
    if ACTION == "model3d":
        model3d_job()
        return
    src, name = fetch_source()
    stem = os.path.splitext(os.path.basename(src))[0]

    if ACTION == "ocr":
        txt = ocr(src).strip()
        if not txt:
            raise ValueError("is file me koi readable text nahi mila")
        out = os.path.join(WORK, "ocr.txt")
        open(out, "w").write(txt[:40000])
        post_file(out, MID + "-txt", name="ocr.txt")
        print("OCR chars:", len(txt))

    elif ACTION == "office2pdf":
        before = set(os.listdir(WORK))
        run(["libreoffice", "--headless", "--norestore", "--convert-to", "pdf", "--outdir", WORK, src], timeout=600)
        outs = [f for f in os.listdir(WORK) if f.lower().endswith(".pdf") and f not in before]
        if not outs:
            outs = [f for f in os.listdir(WORK) if f.lower().endswith(".pdf")]
        if not outs:
            raise ValueError("PDF convert nahi hua")
        post_file(os.path.join(WORK, outs[0]), name=os.path.splitext(name)[0] + ".pdf")

    elif ACTION == "pdfcompress":
        out = os.path.join(WORK, "small.pdf")
        run(["gs", "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.5", "-dPDFSETTINGS=/ebook",
             "-dNOPAUSE", "-dQUIET", "-dBATCH", "-sOutputFile=" + out, src], timeout=900)
        a, b = os.path.getsize(src), os.path.getsize(out)
        print("pdf size %d -> %d bytes" % (a, b))
        if b >= a:
            raise ValueError("PDF pehle se hi chhota hai (%d bytes) - compress se fayda nahi hua" % a)
        post_file(out, name=os.path.splitext(name)[0] + "-small.pdf")

    elif ACTION == "bgremove":
        out = os.path.join(WORK, "nobg.png")
        os.environ.setdefault("U2NET_HOME", os.path.join(WORK, "u2net"))
        # the rembg CLI changes shape between versions; the Python API is stable
        try:
            from rembg import remove, new_session
            from PIL import Image
            sess = new_session("u2net")
            res = remove(Image.open(src).convert("RGBA"), session=sess)
            res.save(out)
        except Exception:
            import traceback
            print("BGREMOVE TRACE:", traceback.format_exc()[-1200:], flush=True)
            raise
        post_file(out, name=os.path.splitext(name)[0] + "-nobg.png")

    elif ACTION == "pdfsplit":
        from pypdf import PdfReader, PdfWriter
        spec = str(PARAMS.get("pages") or "1-3")
        r = PdfReader(src)
        w = PdfWriter()
        n = len(r.pages)
        for rng in spec.split(","):
            rng = rng.strip()
            if "-" in rng:
                a, b = rng.split("-", 1)
                idx = range(max(1, int(a)), min(n, int(b)) + 1)
            else:
                idx = [int(rng)]
            for i in idx:
                if 1 <= i <= n:
                    w.add_page(r.pages[i - 1])
        if len(w.pages) == 0:
            raise ValueError("pages nahi mile (PDF me %d pages hain)" % n)
        out = os.path.join(WORK, "split.pdf")
        with open(out, "wb") as f:
            w.write(f)
        print("split %d of %d pages" % (len(w.pages), n))
        post_file(out, name=os.path.splitext(name)[0] + "-pages.pdf")

    elif ACTION == "imageresize":
        from PIL import Image
        im = Image.open(src)
        fmt = re.sub(r"[^a-z]", "", str(PARAMS.get("format") or os.path.splitext(name)[1].lstrip(".") or "jpg").lower()) or "jpg"
        if fmt == "jpeg":
            fmt = "jpg"
        w = int(PARAMS.get("width") or 0)
        h = int(PARAMS.get("height") or 0)
        if not w and not h:
            w = 1080
        if w and not h:
            h = max(1, round(im.height * w / float(im.width)))
        if h and not w:
            w = max(1, round(im.width * h / float(im.height)))
        q = max(30, min(95, int(PARAMS.get("quality") or 82)))
        if fmt in ("jpg", "bmp"):
            im = im.convert("RGB")
        out = os.path.join(WORK, "resized." + fmt)
        im.resize((w, h), Image.LANCZOS).save(out, quality=q, optimize=True)
        a, b = os.path.getsize(src), os.path.getsize(out)
        print("image %dx%d -> %dx%d, %d -> %d bytes" % (im.width, im.height, w, h, a, b))
        post_file(out, name=os.path.splitext(name)[0] + "-%dx%d.%s" % (w, h, fmt))

    else:
        raise ValueError("unknown action: " + ACTION)
    print("HEAVY JOB DONE", ACTION)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("HEAVY JOB FAILED:", str(e)[:300])
        try:
            req = urllib.request.Request(APP + "/media/%s/failed" % MID, data=str(e)[:300].encode(),
                                         headers=dict(UA, **{"Authorization": "Bearer " + SECRET}), method="POST")
            urllib.request.urlopen(req, timeout=60).read()
        except Exception:
            pass
        sys.exit(1)
