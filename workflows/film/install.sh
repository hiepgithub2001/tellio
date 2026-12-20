#!/usr/bin/env bash
set -euo pipefail
manifest="$(realpath "${1:-$(dirname "$0")/models.json}")"
root="${FILM_GPU_HOME:-$HOME/ai-film}"
mkdir -p "$root"
cd "$root"
exec 9>install.lock
flock -n 9
revision=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["comfyui_revision"])' "$manifest")
if [[ ! -d ComfyUI/.git ]]; then
    git clone --filter=blob:none https://github.com/comfyanonymous/ComfyUI.git ComfyUI
fi
cd ComfyUI
git fetch origin "$revision"
git checkout --detach "$revision"
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
mapfile -t torch_settings < <(python3 -c 'import json,sys; m=json.load(open(sys.argv[1])); print(m["torch_index"],*m["torch"],sep="\n")' "$manifest")
.venv/bin/python -m pip install --index-url "${torch_settings[0]}" "${torch_settings[@]:1}"
.venv/bin/python -m pip install -r requirements.txt
python3 - "$manifest" <<'PY'
import hashlib,json,pathlib,subprocess,sys
for model in json.load(open(sys.argv[1]))['models']:
    path=pathlib.Path('models')/model['path']
    path.parent.mkdir(parents=True,exist_ok=True)
    def valid(p):
        if not p.is_file() or p.stat().st_size != model['bytes']:
            return False
        with p.open('rb') as f:
            return hashlib.file_digest(f,'sha256').hexdigest()==model['sha256']
    if valid(path):
        print('verified',path,flush=True)
        continue
    tmp=path.with_suffix('.part')
    subprocess.run(['curl','--fail','--location','--retry','5','--continue-at','-','--output',str(tmp),model['url']],check=True)
    if not valid(tmp):
        raise RuntimeError(f'Invalid checksum: {tmp}')
    tmp.replace(path)
    print('verified',path,flush=True)
PY
.venv/bin/python -c 'import torch; assert torch.cuda.is_available(); print(torch.cuda.get_device_name())'
touch "$root/install.complete"
