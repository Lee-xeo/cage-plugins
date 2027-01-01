"""Container-side startup hook mounted read-only into /opt/gpu-sandbox.

When GPU_COMPUTE_VRAM_FRACTION is configured by the host plugin settings, lazily
caps each PyTorch CUDA process to that fraction of GPU memory on first CUDA
initialization (without initializing CUDA eagerly before DataLoader forks).
"""

import importlib.abc
import importlib.machinery
import os
import sys


def _parse_fraction() -> float:
    raw = os.environ.get("GPU_COMPUTE_VRAM_FRACTION", "").strip()
    if not raw:
        return 0.0
    try:
        val = float(raw)
    except ValueError:
        return 0.0
    if 0.05 <= val < 1.0:
        return val
    return 0.0


def _wrap_torch_cuda(torch_mod, fraction: float) -> None:
    cuda = getattr(torch_mod, "cuda", None)
    if cuda is None:
        return
    orig_lazy_init = getattr(cuda, "_lazy_init", None)
    if orig_lazy_init is None or getattr(orig_lazy_init, "_gpu_compute_wrapped", False):
        return

    applied = False

    def _wrapped_lazy_init(*args, **kwargs):
        nonlocal applied
        res = orig_lazy_init(*args, **kwargs)
        if not applied:
            applied = True
            try:
                count = cuda.device_count()
                for idx in range(count):
                    cuda.set_per_process_memory_fraction(fraction, idx)
            except Exception:
                pass
        return res

    _wrapped_lazy_init._gpu_compute_wrapped = True
    cuda._lazy_init = _wrapped_lazy_init


class _TorchVramFinder(importlib.abc.MetaPathFinder):
    def __init__(self, fraction: float):
        self._fraction = fraction
        self._in_hook = False

    def find_spec(self, fullname, path, target=None):
        if fullname != "torch" or self._in_hook:
            return None
        self._in_hook = True
        try:
            for finder in sys.meta_path:
                if finder is self:
                    continue
                find_spec = getattr(finder, "find_spec", None)
                if find_spec is None:
                    continue
                spec = find_spec(fullname, path, target)
                if spec is not None and spec.loader is not None:
                    spec.loader = _TorchVramLoader(spec.loader, self._fraction)
                    return spec
            return None
        finally:
            self._in_hook = False


class _TorchVramLoader(importlib.abc.Loader):
    def __init__(self, loader, fraction: float):
        self._loader = loader
        self._fraction = fraction

    def create_module(self, spec):
        create = getattr(self._loader, "create_module", None)
        return create(spec) if create is not None else None

    def exec_module(self, module):
        self._loader.exec_module(module)
        _wrap_torch_cuda(module, self._fraction)

    def __getattr__(self, name):
        return getattr(self._loader, name)


_FRACTION = _parse_fraction()
if _FRACTION > 0.0:
    sys.meta_path.insert(0, _TorchVramFinder(_FRACTION))

# Ensure ephemeral container directories exist under the writable /tmp tmpfs.
for _d in ("/tmp/home", "/tmp/runtime", "/tmp/torch", "/tmp/cache"):
    try:
        os.makedirs(_d, exist_ok=True)
    except OSError:
        pass
