#!/bin/bash
# On the GPU PC: render (voice, join, video) every chapter in a range whose .mp4 is missing.
#   src/render_missing.sh <slug> <first> <last> [voice]
#   e.g. tmux new -d -s hvd "src/render_missing.sh hau-ve-dong-quan-truong-but-ky 5 18 cdwhy 2>&1 | tee -a logs/hvd-render.txt"
slug=$1; first=$2; last=$3; voice=${4:+--voice $4}
cd "$(dirname "$0")/.."
for n in $(seq "$first" "$last"); do
  mp4=$(printf "stories/$slug/chapters/%04d/out/chuong-%04d.mp4" $n $n)
  if [ -f "$mp4" ]; then echo "[$n] already rendered"; continue; fi
  ~/tellio/.venv/bin/python -u src/run.py "$slug" --chapters $n --video-only $voice 2>&1 \
    | grep --line-buffered -vE "blocks done|transformers|HF_TOKEN"
done
echo "ALL RENDERED"
