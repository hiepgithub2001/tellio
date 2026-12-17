#!/bin/bash
# On the GPU PC: render (voice, join, video) every chapter in a range whose .mp4 is missing.
#   src/render_missing.sh <slug> <first> <last> [voice]
#   e.g. tmux new -d -s hvd "src/render_missing.sh hau-ve-dong-quan-truong-but-ky 5 18 cdwhy 2>&1 | tee -a logs/hvd-render.txt"
slug=$1; first=$2; last=$3; voice=${4:+--voice $4}
cd "$(dirname "$0")/.."
for n in $(seq "$first" "$last"); do
  mp4=$(printf "stories/$slug/chapters/%04d/out/chuong-%04d.mp4" $n $n)
  if [ -f "$mp4" ]; then echo "[$n] already rendered"; continue; fi
  # voice, then join + video in a fresh process: the voice model's memory is freed before the join
  # (both in one process once used 13 GB and was killed for lack of memory)
  for step in "--from voice --to voice" "--from join"; do
    ~/tellio/.venv/bin/python -u src/run.py "$slug" --chapters $n --video-only $voice $step 2>&1 \
      | grep --line-buffered -vE "blocks done|transformers|HF_TOKEN"
  done
done
echo "ALL RENDERED"
