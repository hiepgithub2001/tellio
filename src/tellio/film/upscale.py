"""Videos are kept at 1080p: Flow's free "1080p Upscaled" download, otherwise its 720p original upscaled by
Real-ESRGAN x2 on the GPU PC (ComfyUI). The gpu_fallback switch covers generation only, not this."""

from tellio.adapters import comfyui, flow_browser
from tellio.adapters.ffmpeg import duration, info

MODE = "upscale-video.api.json"


def output_size(cfg):
    """Export width at the generated aspect (1280×704 → 1920×1056); previews and the export pad it to 1080."""
    width = cfg["export_width"]
    return width, round(width * cfg["height"] / cfg["width"] / 2) * 2


def download_1080(client, asset, target, cfg, prefix, original=None):
    """Save Flow's 1080p of a generated video to target. Returns "flow", or "gpu" after upscaling the 720p
    original (downloaded to `original`, or target's sibling) when Flow charges credits for 1080p."""
    try:
        client.download(asset, target, "1080p", upscaled=True)
        return "flow"
    except flow_browser.CostsCredits:
        source = original or target.with_name(target.stem + "-720p" + target.suffix)
        client.download(asset, source, cfg["flow_video_resolution"])
        gpu_upscale(source, target, cfg, prefix)
        return "gpu"


def gpu_upscale(source, target, cfg, prefix):
    from tellio.film.generation import workflow   # generation imports this module
    width, height = output_size(cfg)
    with comfyui.connection(cfg["comfy_port"]) as client:
        video = client.upload(source, prefix)
        graph = workflow(MODE, {"video": video, "width": width, "height": height, "prefix": f"{prefix}/upscale"})
        prompt_id = client.post("prompt", {"prompt": graph})["prompt_id"]
        client.download(client.wait(prompt_id, cfg["comfy_timeout_seconds"]), target)
        client.post("free", {"unload_models": True, "free_memory": True})
    if not duration(target) or "Video:" not in info(target) or duration(target) < duration(source) - 0.25:
        raise RuntimeError("GPU upscale returned an incomplete video")
