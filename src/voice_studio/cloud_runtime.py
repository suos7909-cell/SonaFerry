"""UI compatibility for a thin client: no GPU discovery or neural runtime."""
import sys
from pathlib import Path
from types import SimpleNamespace
from .domain import app_root


class CloudRuntimeRegistry:
    def __init__(self, *_, **__):
        self.assets = Path()
        self.components = []

    def select(self, *_):
        return SimpleNamespace(id='cloud', name='加密云端推理', root=app_root(),
                               python=Path(sys.executable), backend='cloud', available=True)

    def save_root(self, *_):
        raise ValueError('云端版本无需定位显卡组件')

    def save_assets(self, *_):
        raise ValueError('云端版本不加载或下载模型')
