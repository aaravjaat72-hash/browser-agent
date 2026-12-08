"""Story render job for GitHub Actions: downloads the scene images from the app, makes Hindi
TTS audio per scene (edge-tts), renders a 9:16 MP4 (Ken Burns motion + burned captions + voice)
with ffmpeg, and uploads the scene mp3s and final MP4 back to the app. Secrets come from env only.
The log is public: print no secrets."""
import json, os, re, subprocess, sys, time, urllib.request, urllib.error

APP = os.environ["APP_URL"].rstrip("/")
SID = os.environ["SID"]
JOB_SECRET = os.environ["JOB_SECRET"]
PAYLOAD = json.loads(os.environ["PAYLOAD"])
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
W, H, FPS = 720, 1280, 30


def dl(url, path):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r:
        open(path, "wb").write(r.read())


def up(name, path):
    data = open(path, "rb").read()
    req = urllib.request.Request(APP + "/story/%s/file/%s" % (SID, name), data=data,
                                 headers=dict(UA, **{"Authorization": "Bearer " + JOB_SECRET,
                                                     "Content-Type": "application/octet-stream"}),
                                 method="POST")
    with urllib.request.urlopen(req, timeout=300) as r:
        r.read()
    print("uploaded", name, len(data), "bytes", flush=True)


def run(cmd):
    print("+", cmd[0], cmd[-1], flush=True)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError(cmd[0] + " failed: " + (p.stderr or "")[-400:])


def dur_of(path):
    out = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                          "-of", "csv=p=0", path], capture_output=True, text=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def ts(t):
    h = int(t // 3600); m = int((t % 3600) // 60); s = t % 60
    return "%d:%02d:%05.2f" % (h, m, s)


def main():
    os.makedirs("/tmp/story/img", exist_ok=True)
    os.makedirs("/tmp/story/aud", exist_ok=True)
    os.makedirs("/tmp/story/seg", exist_ok=True)
    os.chdir("/tmp/story")
    scenes = PAYLOAD["scenes"][:12]
    lang = PAYLOAD.get("lang") or "hi"
    voice = "hi-IN-SwaraNeural" if lang != "en" else "en-IN-NeerjaNeural"

    seconds = []
    for i, s in enumerate(scenes):
        img, aud = "img/%02d.jpg" % i, "aud/%02d.mp3" % i
        dl(s["img"], img)
        try:
            run(["edge-tts", "--voice", voice, "--text", str(s["caption"]), "--write-media", aud])
        except Exception as e:
            print("tts failed scene", i, str(e)[:150], flush=True)
        if not os.path.isfile(aud) or os.path.getsize(aud) < 2000:
            d = float(s.get("seconds") or 4)
            run(["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                 "-t", str(d), "-q:a", "9", "-acodec", "libmp3lame", aud])
        d = max(float(s.get("seconds") or 4), min(12.0, dur_of(aud) + 1.2))
        seconds.append(d)
        try:
            up("%02d.mp3" % i, aud)
        except Exception as e:
            print("mp3 upload failed scene", i, str(e)[:120], flush=True)

    ass = ["[Script Info]", "ScriptType: v4.00+", "PlayResX: 720", "PlayResY: 1280", "",
           "[V4+ Styles]",
           "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
           "Style: Cap,Noto Sans Devanagari,30,&H00FFFFFF,&H000000FF,&H80000000,&H80000000,-1,0,0,0,100,100,0,0,3,14,6,2,40,40,90,1", "",
           "[Events]",
           "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    t = 0.0
    for i, s in enumerate(scenes):
        cap = re.sub(r"[{}\r\n]", " ", str(s["caption"])).strip()
        ass.append("Dialogue: 0,%s,%s,Cap,,0,0,0,,%s" % (ts(t), ts(t + seconds[i]), cap))
        t += seconds[i]
    open("story.ass", "w").write("\n".join(ass))

    for i in range(len(scenes)):
        T = max(1, int(seconds[i] * FPS))
        zoom = "1.10+0.18*on/%d" % T if i % 2 == 0 else "1.28-0.18*on/%d" % T
        pan = "60*on/%d-30" % T if i % 2 == 0 else "-60*on/%d+30" % T
        vf = ("scale=1440:2560:force_original_aspect_ratio=increase,crop=1440:2560,"
              "zoompan=z='%s':d=%d:x='iw/2-(iw/zoom/2)+%s':y='ih/2-(ih/zoom/2)':s=%dx%d:fps=%d"
              % (zoom, T, pan, W, H, FPS))
        run(["ffmpeg", "-y", "-i", "img/%02d.jpg" % i, "-i", "aud/%02d.mp3" % i,
             "-vf", vf, "-af", "apad", "-map", "0:v", "-map", "1:a", "-t", str(seconds[i]),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "96k", "seg/%02d.mp4" % i])

    open("list.txt", "w").write("".join("file 'seg/%02d.mp4'\n" % i for i in range(len(scenes))))
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", "joined.mp4"])
    run(["ffmpeg", "-y", "-i", "joined.mp4", "-vf", "ass=story.ass",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
         "-c:a", "copy", "final.mp4"])

    up("story.mp4", "final.mp4")
    req = urllib.request.Request(APP + "/story/%s/render_done" % SID,
                                 data=json.dumps({"seconds": seconds}).encode(),
                                 headers=dict(UA, **{"Authorization": "Bearer " + JOB_SECRET,
                                                     "Content-Type": "application/json"}),
                                 method="POST")
    urllib.request.urlopen(req, timeout=60).read()
    print("DONE final.mp4", os.path.getsize("final.mp4"), "bytes,", sum(seconds), "seconds", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("RENDER FAILED:", str(e)[:300], flush=True)
        sys.exit(1)
