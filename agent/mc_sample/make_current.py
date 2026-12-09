"""Offline replica of the current story renderer (agent/render.py recipe) for
comparison: same zoompan Ken Burns + ASS burned captions, but reads local
story assets (FLUX images + Kokoro mp3s) instead of downloading / re-TTSing.
Writes /tmp/mc/current.mp4. No secrets, no network."""
import json, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
STORY = os.path.join(HERE, "story")
OUT = "/tmp/mc"
W, H, FPS = 720, 1280, 30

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
    os.makedirs(os.path.join(OUT, "seg"), exist_ok=True)
    st = json.load(open(os.path.join(STORY, "story.json")))
    scenes = st["scenes"][:12]
    seconds = []
    for i, s in enumerate(scenes):
        aud = os.path.join(STORY, "%02d.mp3" % i)
        d = max(float(s.get("seconds") or 4), min(12.0, dur_of(aud) + 1.2))
        seconds.append(d)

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
    open(os.path.join(OUT, "story.ass"), "w").write("\n".join(ass))

    for i in range(len(scenes)):
        T = max(1, int(seconds[i] * FPS))
        zoom = "1.10+0.18*on/%d" % T if i % 2 == 0 else "1.28-0.18*on/%d" % T
        pan = "60*on/%d-30" % T if i % 2 == 0 else "-60*on/%d+30" % T
        vf = ("scale=1440:2560:force_original_aspect_ratio=increase,crop=1440:2560,"
              "zoompan=z='%s':d=%d:x='iw/2-(iw/zoom/2)+%s':y='ih/2-(ih/zoom/2)':s=%dx%d:fps=%d"
              % (zoom, T, pan, W, H, FPS))
        run(["ffmpeg", "-y", "-i", os.path.join(STORY, "%02d.jpg" % i),
             "-i", os.path.join(STORY, "%02d.mp3" % i),
             "-vf", vf, "-af", "apad", "-map", "0:v", "-map", "1:a", "-t", str(seconds[i]),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "96k", os.path.join(OUT, "seg", "%02d.mp4" % i)])

    open(os.path.join(OUT, "list.txt"), "w").write(
        "".join("file 'seg/%02d.mp4'\n" % i for i in range(len(scenes))))
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", os.path.join(OUT, "list.txt"),
         "-c", "copy", os.path.join(OUT, "joined.mp4")])
    run(["ffmpeg", "-y", "-i", os.path.join(OUT, "joined.mp4"), "-vf", "ass=%s" % os.path.join(OUT, "story.ass"),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
         "-c:a", "copy", os.path.join(OUT, "current.mp4")])
    print("DONE current.mp4", os.path.getsize(os.path.join(OUT, "current.mp4")), "bytes,", sum(seconds), "seconds")

if __name__ == "__main__":
    main()
