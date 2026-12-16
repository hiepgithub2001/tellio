#!/bin/bash
# Runs whisper_subtitles.py until every video of the playlist has a subtitle file.
# Out of GPU memory (exit 3): restart with half the batch (8 -> 4 -> 2 -> 1).
# Usage (GPU PC): src/whisper_until_done.sh <slug> "<playlist url>"
cd "$(dirname "$0")"
export PATH=$HOME/whisper-venv/bin:$PATH
batch=8
for attempt in 1 2 3 4 5 6; do
  ~/whisper-venv/bin/python -u whisper_subtitles.py "$1" "$2" --batch $batch 2>&1 | grep --line-buffered -v Warning
  code=${PIPESTATUS[0]}
  [ $code -eq 0 ] && exit 0
  [ $code -eq 3 ] && [ $batch -gt 1 ] && batch=$((batch / 2))
  echo "exit $code: restarting with batch $batch"
done
exit 1
