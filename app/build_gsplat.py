import importlib.util
import os
import time
from pathlib import Path

import torch
from torch.utils.cpp_extension import load

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("TORCH_EXTENSIONS_DIR", str(ROOT / "build" / "torch_ext"))
if "TORCH_CUDA_ARCH_LIST" not in os.environ and torch.cuda.is_available():
    os.environ["TORCH_CUDA_ARCH_LIST"] = "%d.%d" % torch.cuda.get_device_capability()
cuda = Path(importlib.util.find_spec("gsplat").origin).parent / "cuda"
sources = [str(p) for p in (*sorted(cuda.glob("csrc/*.cu")), *sorted(cuda.glob("csrc/*.cpp")), cuda / "ext.cpp")]
build = Path(os.environ["TORCH_EXTENSIONS_DIR"]) / "gsplat_cuda"
build.mkdir(parents=True, exist_ok=True)
(build / "lock").unlink(missing_ok=True)
t = time.time()
mod = load(name="gsplat_cuda", sources=sources, extra_cflags=["/O2"], extra_cuda_cflags=["-O3", "-use_fast_math"],
           extra_include_paths=[str(cuda / "include"), str(cuda / "csrc" / "third_party" / "glm")],
           build_directory=str(build), verbose=True)
print(mod.__file__, round(time.time() - t), "s")
