#!/bin/bash
# builds the Kokoro audio track aligned to MC segment timings from /tmp/mc/mix.json
set -e
cd /tmp/mc
python3 - <<'PY'
import json
m = json.load(open("/tmp/mc/mix.json"))
parts, labels = [], []
for e in m["mix"]:
    parts.append("-i agent/mc_sample/story/%02d.mp3" % e["i"])
    ms = int(round(e["t0"] * 1000))
    labels.append("[%d:a]adelay=%d|%d[a%d]" % (e["i"], ms, ms, e["i"]))
amix = "".join("[a%d]" % e["i"] for e in m["mix"]) + "amix=inputs=%d:normalize=0[aout]" % len(m["mix"])
open("/tmp/mc/mixargs.txt", "w").write(" ".join(parts) + "|" + ";".join(labels) + ";" + amix)
PY
ARGS=$(cut -d'|' -f1 /tmp/mc/mixargs.txt)
FILTER=$(cut -d'|' -f2- /tmp/mc/mixargs.txt)
ffmpeg -y $ARGS -filter_complex "$FILTER" -map "[aout]" -t "$(python3 -c "import json;print(json.load(open('/tmp/mc/mix.json'))['total'])")" -c:a aac -b:a 128k /tmp/mc/audio.m4a
