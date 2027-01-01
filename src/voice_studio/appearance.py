"""Local appearance preferences; never mix them with routing or audio settings."""
import json
from pathlib import Path

from .domain import atomic_json, user_root


class AppearanceStore:
    def __init__(self, root: Path | None = None):
        self.path = (root or user_root()) / 'appearance.json'
        self.mode, self.reduced_motion, self.reduced_transparency = 'dark', False, False
        try:
            if self.path.stat().st_size > 4096:
                return
            value = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(value, dict) or value.get('schema') != 1:
                return
            if value.get('mode') in ('light', 'dark'):
                self.mode = value['mode']
            self.reduced_motion = value.get('reduced_motion') is True
            self.reduced_transparency = value.get('reduced_transparency') is True
        except (OSError, ValueError):
            pass

    def save(self, *, mode=None, reduced_motion=None, reduced_transparency=None):
        mode = self.mode if mode is None else mode
        if mode not in ('light', 'dark'):
            raise ValueError('Unknown appearance')
        motion = self.reduced_motion if reduced_motion is None else reduced_motion
        transparency = self.reduced_transparency if reduced_transparency is None else reduced_transparency
        if type(motion) is not bool or type(transparency) is not bool:
            raise ValueError('Boolean accessibility preferences required')
        atomic_json(self.path, dict(schema=1, mode=mode, reduced_motion=motion,
                                   reduced_transparency=transparency))
        self.mode, self.reduced_motion, self.reduced_transparency = mode, motion, transparency


PALETTES = {
    'light': dict(ink='#22252D', muted='#5B606B', accent='#984713', on_accent='#FFFFFF',
                  action='#FFA369', on_action='#2B180C', surface='#FFFFFF',
                  input='#F5F6F8', line='#D7DAE0', teal='#985023', backdrop='#F4F5F7',
                  sidebar='#EDEFF2', hero='#FFEBDD', disabled='#8B919F',
                  success='#90451E', warning='#875D15'),
    'dark': dict(ink='#F4F3F1', muted='#B6BAC6', accent='#FFA369', on_accent='#2B180C',
                 action='#FFA369', on_action='#2B180C', surface='#1B1D23',
                 input='#14161C', line='#32353F', teal='#FFBC8C', backdrop='#101115',
                 sidebar='#15161B', hero='#3C2C24', disabled='#949BA9',
                 success='#FFBC8C', warning='#E5BF70'),
}


def colors(widget):
    mode = widget.window().property('appearance')
    return PALETTES.get(mode, PALETTES['dark'])


def motion_enabled(widget):
    return not bool(widget.window().property('reducedMotion'))
