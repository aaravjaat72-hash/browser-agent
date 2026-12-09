"""Media job for GitHub Actions: fetch a source (app upload / public URL / yt-dlp),
process with ffmpeg or whisper (CPU small), post results back to the app.
yt-dlp only for ordinary public sites the user is entitled to download - a domain
blocklist keeps out paid-course/DRM platforms. Secrets come from env only; the log
is public: print no secrets and no source URLs beyond the domain."""
import json, os, re, subprocess, sys, time, urllib.request

APP = os.environ["APP_URL"].rstrip("/")
SECRET = os.environ["JOB_SECRET"]
ACTION = os.environ["ACTION"].strip().lower()
MID = re.sub(r"[^0-9a-z-]", "", os.environ["MID"].lower())[:24]
SRC = os.environ.get("SRC", "").strip()
PARAMS = json.loads(os.environ.get("PARAMS") or "{}")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
WORK = "/tmp/media"

BLOCKED = ["netflix", "hotstar", "primevideo", "udemy", "coursera", "skillshare", "hulu",
           "zee5", "sonyliv", "erosnow", "onlyfans", "disneyplus", "jiocinema", "aha.video",
           "sunnxt", "manoramamax", "voot", "mxplayer", "appletv", "peacocktv", "crunchyroll",
           "wikipedia.org"]  # last one just guards mistakes; harmless


def run(cmd, timeout=1200):
    print("+", cmd[0], os.path.basename(str(cmd[-1])), flush=True)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(cmd[0] + " failed: " + (p.stderr or "")[-300:])


def dur_of(path):
    out = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                          "-of", "csv=p=0", path], capture_output=True, text=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def post_file(path, mid=None):
    data = open(path, "rb").read()
    if len(data) > 62914560:
        raise ValueError("result too large for chat (%d bytes, cap 60MB)" % len(data))
    # the app restarts on deploy: retry so a blip does not throw away a finished job
    last = None
    for attempt in range(4):
        req = urllib.request.Request(APP + "/media/%s/file" % (mid or MID), data=data,
                                     headers=dict(UA, **{"Authorization": "Bearer " + SECRET,
                                                         "X-Name": os.path.basename(path)}),
                                     method="POST")
        try:
            urllib.request.urlopen(req, timeout=300).read()
            print("posted", os.path.basename(path), len(data), "bytes", flush=True)
            return
        except Exception as e:
            last = e
            print("post attempt %d failed: %s" % (attempt + 1, str(e)[:80]), flush=True)
            time.sleep(8 + attempt * 12)
    raise last


def fetch_source():
    os.makedirs(WORK, exist_ok=True)
    if SRC.startswith("fid:"):
        req = urllib.request.Request(APP + "/mediasrc/" + SRC[4:], headers=dict(UA, **{"Authorization": "Bearer " + SECRET}))
        with urllib.request.urlopen(req, timeout=300) as r:
            ext = r.headers.get("X-Ext") or ".mp4"
            data = r.read()
        p = os.path.join(WORK, "src" + ext)
        open(p, "wb").write(data)
        print("fetched upload", len(data), "bytes")
        return p
    if SRC.startswith("http"):
        host = re.sub(r"^https?://", "", SRC).split("/")[0].lower()
        if any(b in host for b in BLOCKED):
            raise ValueError("ye platform allowed nahi hai (paid/DRM). Sirf ordinary public sites.")
        if re.search(r"\.(mp4|webm|mkv|mov|mp3|m4a|wav)(\?|$)", SRC):
            p = os.path.join(WORK, "src" + re.search(r"\.(mp4|webm|mkv|mov|mp3|m4a|wav)", SRC).group(0)[:5])
            req = urllib.request.Request(SRC, headers=UA)
            open(p, "wb").write(urllib.request.urlopen(req, timeout=300).read())
            return p
        run(["yt-dlp", "--no-playlist", "--max-filesize", "55m", "-f",
             "b[ext=mp4][filesize<55M]/b[filesize<55M]/b[ext=mp4]/b",
             "-o", os.path.join(WORK, "src.%(ext)s"), SRC], timeout=600)
        for f in os.listdir(WORK):
            if f.startswith("src."):
                return os.path.join(WORK, f)
        raise RuntimeError("yt-dlp produced no file")
    raise ValueError("no source")


def whisper(src):
    run([sys.executable, "-m", "whisper", src, "--model", "small", "--language", os.environ.get("WLANG") or "hi",
         "--output_dir", os.path.join(WORK, "wh"), "--output_format", "all", "--fp16", "False"], timeout=2400)
    d = os.path.join(WORK, "wh")
    return {f.rsplit(".", 1)[1]: os.path.join(d, f) for f in os.listdir(d)}


def main():
    src = fetch_source()
    base = os.path.splitext(os.path.basename(src))[0]
    ext = os.path.splitext(src)[1].lower()

    if ACTION == "ytdlp":
        out = os.path.join(WORK, "download.mp4")
        if ext != ".mp4":
            run(["ffmpeg", "-y", "-i", src, "-c:v", "libx264", "-crf", "23", "-c:a", "aac", out])
        else:
            out = src
        post_file(out)

    elif ACTION == "trim":
        start = float(PARAMS.get("start", 0)); end = float(PARAMS.get("end", 0))
        if end <= start: raise ValueError("end must be > start")
        out = os.path.join(WORK, "trim.mp4")
        run(["ffmpeg", "-y", "-ss", str(start), "-to", str(end), "-i", src,
             "-c:v", "libx264", "-crf", "22", "-c:a", "aac", out])
        post_file(out)

    elif ACTION == "convert":
        fmt = re.sub(r"[^a-z0-9]", "", str(PARAMS.get("format", "mp4")).lower()) or "mp4"
        out = os.path.join(WORK, "out." + fmt)
        if fmt == "mp3":
            run(["ffmpeg", "-y", "-i", src, "-vn", "-q:a", "4", out])
        elif fmt == "gif":
            run(["ffmpeg", "-y", "-i", src, "-vf", "fps=12,scale=480:-1:flags=lanczos", "-t", "15", out])
        else:
            run(["ffmpeg", "-y", "-i", src, "-c:v", "libx264", "-crf", "23", "-c:a", "aac", out])
        post_file(out)

    elif ACTION == "compress":
        crf = int(PARAMS.get("crf", 30))
        out = os.path.join(WORK, "small.mp4")
        run(["ffmpeg", "-y", "-i", src, "-c:v", "libx264", "-crf", str(crf), "-preset", "veryfast",
             "-c:a", "aac", "-b:a", "96k", out])
        post_file(out)

    elif ACTION == "transcribe":
        outs = whisper(src)
        if outs.get("txt"): post_file(outs["txt"], MID + "-txt")
        if outs.get("srt"): post_file(outs["srt"], MID + "-srt")

    elif ACTION == "subtitles":
        outs = whisper(src)
        srt = outs.get("srt")
        if not srt: raise RuntimeError("no srt produced")
        out = os.path.join(WORK, "subtitled.mp4")
        run(["ffmpeg", "-y", "-i", src, "-vf", "subtitles=%s:force_style='FontName=Noto Sans,FontSize=18'" % srt,
             "-c:v", "libx264", "-crf", "23", "-c:a", "copy", out], timeout=1800)
        post_file(out)

    elif ACTION == "shorts":
        total = dur_of(src)
        count = max(1, min(3, int(PARAMS.get("count", 3))))
        ln = max(10, min(90, int(PARAMS.get("length", 45))))
        if total < ln + 5: raise ValueError("video too short for shorts")
        step = (total - ln) / count
        for i in range(count):
            t = step * i + step / 2
            out = os.path.join(WORK, "short%d.mp4" % (i + 1))
            run(["ffmpeg", "-y", "-ss", "%.1f" % t, "-i", src, "-t", str(ln),
                 "-vf", "crop=ih*9/16:ih,scale=720:1280", "-c:v", "libx264", "-crf", "24",
                 "-c:a", "aac", "-b:a", "96k", out], timeout=900)
            post_file(out, "%s-%d" % (MID, i + 1))

    else:
        raise ValueError("unknown action: " + ACTION)
    print("MEDIA JOB DONE", ACTION)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("MEDIA JOB FAILED:", str(e)[:300])
        try:
            req = urllib.request.Request(APP + "/media/%s/failed" % MID,
                                         data=str(e)[:300].encode(),
                                         headers=dict(UA, **{"Authorization": "Bearer " + SECRET}), method="POST")
            urllib.request.urlopen(req, timeout=60).read()
        except Exception:
            pass
        sys.exit(1)
