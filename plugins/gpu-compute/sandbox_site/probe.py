"""Container-side GPU, CUDA, and OpenGL/WebGL2 graphics probe (read-only helper).

Outputs a single JSON line with GPU hardware metrics (excluding hardware UUID),
PyTorch CUDA availability, and Mesa D3D12 / virtual display / Playwright status.
Never reports host OS, host paths, or usernames.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys


def probe_graphics() -> dict:
    gfx = {
        "virtual_display_available": bool(shutil.which("xvfb-run")),
        "playwright_available": importlib.util.find_spec("playwright") is not None,
    }
    glxinfo = shutil.which("glxinfo")
    xvfb_run = shutil.which("xvfb-run")
    if glxinfo and xvfb_run:
        try:
            proc = subprocess.run(
                [xvfb_run, "-a", "-s", "-screen 0 640x480x24 +extension GLX +render -noreset", glxinfo, "-B"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("OpenGL renderer string:"):
                        gfx["gl_renderer"] = stripped.split(":", 1)[1].strip()
                    elif stripped.startswith("OpenGL version string:"):
                        gfx["gl_version"] = stripped.split(":", 1)[1].strip()
                    elif stripped.startswith("Accelerated:"):
                        gfx["accelerated"] = stripped.split(":", 1)[1].strip().lower() == "yes"
            else:
                gfx["gl_error"] = (proc.stderr or proc.stdout).strip()[:400]
        except Exception as exc:
            gfx["gl_error"] = f"{type(exc).__name__}: {exc}"
    return gfx


def main() -> None:
    out = {}
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            proc = subprocess.run(
                [
                    smi,
                    "--query-gpu=index,name,driver_version,memory.total,memory.used,memory.free,"
                    "utilization.gpu,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0:
                keys = (
                    "index", "name", "driver_version",
                    "memory_total_mib", "memory_used_mib", "memory_free_mib",
                    "utilization_gpu_pct", "temperature_c",
                )
                rows = [[c.strip() for c in line.split(",")] for line in proc.stdout.splitlines() if line.strip()]
                out["gpus"] = [dict(zip(keys, r)) for r in rows if len(r) >= len(keys)]
            else:
                out["gpu_error"] = (proc.stderr or proc.stdout).strip()[:1000]
        except (subprocess.TimeoutExpired, OSError) as exc:
            out["gpu_error"] = f"{type(exc).__name__}: {exc}"[:1000]
    else:
        out["gpu_error"] = "nvidia-smi not found inside GPU container"

    py = {
        "python_version": sys.version.split()[0],
        "vram_hook_available": os.path.isfile("/opt/gpu-sandbox/sitecustomize.py"),
    }
    try:
        import torch  # type: ignore

        py["torch_version"] = torch.__version__
        py["cuda_available"] = bool(torch.cuda.is_available())
        py["cuda_version"] = getattr(torch.version, "cuda", None)
        py["hip_version"] = getattr(torch.version, "hip", None)
        py["cudnn_version"] = torch.backends.cudnn.version() if py["cuda_available"] else None
        count = torch.cuda.device_count() if py["cuda_available"] else 0
        py["devices"] = [torch.cuda.get_device_name(i) for i in range(count)]
    except Exception as exc:
        py["torch_error"] = f"{type(exc).__name__}: {exc}"
    out["python"] = py
    out["graphics"] = probe_graphics()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
