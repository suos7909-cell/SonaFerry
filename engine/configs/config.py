"""Device policy without argument parsing or probes at module import time."""
import re
import torch


def get_device_dtype_sm(index):
    cpu = torch.device("cpu")
    if not torch.cuda.is_available() or index < 0 or index >= torch.cuda.device_count():
        return cpu, torch.float32, 0.0, 0.0
    major, minor = torch.cuda.get_device_capability(index)
    sm = major + minor / 10
    memory = torch.cuda.get_device_properties(index).total_memory / 1024**3
    name = torch.cuda.get_device_name(index)
    if memory < 4 or sm < 6.1:
        return cpu, torch.float32, 0.0, 0.0
    dtype = torch.float32 if sm == 6.1 or (sm == 7.5 and re.search(r"16\d{2}", name)) else torch.float16
    return torch.device(f"cuda:{index}"), dtype, sm, memory
