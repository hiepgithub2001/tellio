"""ComfyUI's loopback API through an SSH tunnel with the existing GPU lock."""

import contextlib
import os
import shlex
import socket
import subprocess
import time

import requests

from tellio.adapters import gpu
from tellio.adapters.config import load_config


class RenderFailed(RuntimeError):
    pass


def available(port):
    command = shlex.join(["curl", "--fail", "--silent", "--max-time", "5", f"http://127.0.0.1:{port}/system_stats"])
    try:
        return subprocess.run(gpu._remote(command), timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@contextlib.contextmanager
def connection(port):
    config = load_config("gpu.json")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        local = sock.getsockname()[1]
    if config.get("ssh"):
        remote = shlex.join(["flock", "-n", gpu.RENDER_LOCK, "cat"])
        command = [*gpu.SSH_OPTIONS, "-o", "ExitOnForwardFailure=yes", "-L", f"127.0.0.1:{local}:127.0.0.1:{port}",
                   config["ssh"], remote]
    else:
        local = port
        command = ["flock", "-n", gpu.RENDER_LOCK, "cat"]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        client = Client(f"http://127.0.0.1:{local}")
        for _ in range(30):
            if process.poll() is not None:
                raise RuntimeError("GPU is busy or SSH tunnel failed")
            try:
                client.get("system_stats")
                break
            except requests.RequestException:
                time.sleep(1)
        else:
            raise RuntimeError("ComfyUI is unavailable on the GPU host")
        yield client
    finally:
        if process.stdin:
            process.stdin.close()
        if process.poll() is None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


class Client:
    def __init__(self, base):
        self.base = base

    def get(self, route):
        reply = requests.get(f"{self.base}/{route}", timeout=15)
        reply.raise_for_status()
        return reply.json()

    def post(self, route, data):
        reply = requests.post(f"{self.base}/{route}", json=data, timeout=30)
        if not reply.ok:
            raise RuntimeError(f"ComfyUI {route}: {reply.text[:2000]}")
        return reply.json() if reply.content else {}

    def upload(self, path, prefix):
        with path.open("rb") as image:
            reply = requests.post(f"{self.base}/upload/image", files={"image": (path.name, image)},
                                  data={"subfolder": prefix, "overwrite": "true"}, timeout=120)
        reply.raise_for_status()
        item = reply.json()
        return f"{item['subfolder']}/{item['name']}"

    def find(self, token):
        """Reconcile an interrupted submission using our stable client identifier."""
        queue = self.get("queue")
        for entry in queue["queue_running"] + queue["queue_pending"]:
            if entry[3].get("client_id") == token:
                return entry[1]
        for prompt_id, result in self.get("history").items():
            if result["prompt"][3].get("client_id") == token:
                return prompt_id
        return None

    def wait(self, prompt_id, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            history = self.get(f"history/{prompt_id}")
            if prompt_id in history:
                result = history[prompt_id]
                if result.get("status", {}).get("status_str") == "error":
                    raise RenderFailed(f"ComfyUI render failed: {result['status']}")
                for output in result.get("outputs", {}).values():
                    for files in output.values():
                        if isinstance(files, list):
                            for item in files:
                                if isinstance(item, dict) and item.get("filename") and item.get("type") == "output":
                                    return item
                raise RuntimeError("ComfyUI completed without an output file")
            queue = self.get("queue")
            if not any(entry[1] == prompt_id for entry in queue["queue_running"] + queue["queue_pending"]):
                # A prompt may have finished between the history and queue requests.
                if prompt_id not in self.get(f"history/{prompt_id}"):
                    raise LookupError("ComfyUI prompt is missing after server restart")
            time.sleep(5)
        raise TimeoutError("ComfyUI prompt is still unfinished")

    def download(self, item, target):
        params = {key: item[key] for key in ("filename", "subfolder", "type")}
        temporary = target.with_suffix(target.suffix + ".part")
        with requests.get(f"{self.base}/view", params=params, stream=True, timeout=120) as response:
            response.raise_for_status()
            with temporary.open("wb") as file:
                for chunk in response.iter_content(1024 * 1024):
                    file.write(chunk)
                file.flush()
                os.fsync(file.fileno())
        temporary.replace(target)
