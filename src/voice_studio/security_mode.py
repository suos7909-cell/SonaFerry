"""Distribution mode, never a substitute for server authorization."""
import json
import os
from .domain import app_root


def cloud_only():
    try:
        if json.loads((app_root() / 'data/security-v2.json').read_text(encoding='utf-8')).get('cloud_only') is True:
            return True
    except (OSError, ValueError):
        pass
    return os.environ.get('VOICE_STUDIO_CLOUD_ONLY') == '1'


def protected_local():
    try:
        return json.loads((app_root()/'data/local-runtime.json').read_text(encoding='utf-8')).get('enabled') is True
    except (OSError,ValueError):
        return False
