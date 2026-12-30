"""Optional reusable CUDA readback, synchronized before CPU sample access."""


class HostReadback:
    def __init__(self):
        self.buffer = self.event = None
        self.key = None
        self.reuses = 0

    def copy(self, tensor, *, enabled=False):
        if not enabled or tensor.device.type != 'cuda':
            return tensor.cpu()
        import torch
        key = (tuple(tensor.shape), tensor.dtype, str(tensor.device))
        if key != self.key:
            self.buffer = torch.empty(tensor.shape, dtype=tensor.dtype, device='cpu', pin_memory=True)
            self.event = torch.cuda.Event()
            self.key = key
        else:
            self.reuses += 1
        # Use the producing/current stream: no hidden dependency on a second
        # copy stream. The returned buffer is borrowed until the next copy.
        with torch.cuda.device(tensor.device):
            self.buffer.copy_(tensor.detach(), non_blocking=True)
            self.event.record(torch.cuda.current_stream(tensor.device))
            self.event.synchronize()
        return self.buffer
