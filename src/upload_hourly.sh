#!/bin/bash
# One job per story: every hour, the next chapter not yet on YouTube is rendered on the GPU PC
# (when its .mp4 is missing) and uploaded. A failed render or upload is tried again next hour.
#   src/upload_hourly.sh <slug> <first> <last> [voice]
#   e.g. tmux new -d -s upload-hvd "src/upload_hourly.sh hau-ve-dong-quan-truong-but-ky 2 18 cdwhy 2>&1 | tee logs/upload-hvd.txt"
slug=$1; first=$2; last=$3; voice=${4:+--voice $4}
GPU=lehiep@100.69.57.57            # the GPU PC (WSL), NAS mounted there at /mnt/nas-ssd/tellio
cd "$(dirname "$0")"
uploaded() { ../.venv/bin/python -c "import json,sys; sys.exit(0 if json.load(open('../stories/$slug/book.json'))['chapters'][$1-1].get('status') == 'uploaded' else 1)"; }
for n in $(seq "$first" "$last"); do
  until uploaded $n; do
    start=$(date +%s); date -u
    mp4=$(printf "../stories/$slug/chapters/%04d/out/chuong-%04d.mp4" $n $n)
    while ssh -o BatchMode=yes $GPU "pgrep -f 'run[.]py $slug'" >/dev/null; do sleep 60; done  # a render already running
    if [ ! -f "$mp4" ]; then
      echo "[$n] rendering on the GPU PC"
      ssh -o BatchMode=yes $GPU "cd /mnt/nas-ssd/tellio && ~/tellio/.venv/bin/python -u src/run.py $slug --chapters $n --video-only $voice" 2>&1 \
        | grep --line-buffered -E "real time|min$|Error|error" | tail -5
    fi
    if [ -f "$mp4" ]; then
      echo "[$n] uploading"
      ../.venv/bin/python -u upload.py "$slug" --chapters $n 2>&1 | tr '\r' '\n' | grep -v "uploading\|^ *$" | tail -4
    fi
    uploaded $n && [ $n -eq "$last" ] && break
    sleep $(( 3600 - ($(date +%s) - start) > 60 ? 3600 - ($(date +%s) - start) : 60 ))
  done
done
echo "ALL UPLOADED"
