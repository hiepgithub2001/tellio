"""Probes read free amounts once per tick. An error means unknown, and unknown means wait."""

import os
import shutil

from tellio.adapters.config import ROOT


class Probe:
    def read(self) -> dict[str, float]:
        raise NotImplementedError


class Disk(Probe):
    def __init__(self, path):
        self.path = path

    def read(self):
        return {"disk_gb": shutil.disk_usage(self.path).free / 1e9}


class Cpu(Probe):
    """Share of the NAS CPU left, from the 1-minute load average: 0.0 to 1.0."""
    def read(self):
        return {"cpu": max(0.0, 1 - os.getloadavg()[0] / os.cpu_count())}


class GpuSsh(Probe):
    """Free VRAM and available RAM on the GPU PC, over SSH."""
    def read(self):
        from tellio.adapters import gpu
        found = gpu.resources()
        if found is None:
            raise ConnectionError("GPU PC unreachable")
        vram, ram = found
        return {"vram_gb": vram, "gpu_ram_gb": ram}


class FlowBrowser(Probe):
    """1 when the one Google Flow browser is free, 0 while a job holds it."""
    def read(self):
        from tellio.adapters import flow_browser
        return {"flow_browser": 1.0 if flow_browser.idle() else 0.0}


def from_config(names) -> list[Probe]:
    """"gpu_ssh", "cpu", "flow_browser", "disk" or "disk:/path" -> probes."""
    probes = []
    for name in names:
        kind, _, arg = name.partition(":")
        if kind == "disk":
            probes.append(Disk(arg or ROOT))
        elif kind == "cpu":
            probes.append(Cpu())
        elif kind == "gpu_ssh":
            probes.append(GpuSsh())
        elif kind == "flow_browser":
            probes.append(FlowBrowser())
        else:
            raise ValueError(f"Unknown probe {name!r} in config/jobs.json")
    return probes


def read_all(probes) -> tuple[dict[str, float], list[str]]:
    free, unknown = {}, []
    for probe in probes:
        try:
            free.update(probe.read())
        except Exception as e:
            unknown.append(f"{type(probe).__name__}: {e}")
    return free, unknown
