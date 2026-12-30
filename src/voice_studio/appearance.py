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
    'light': dict(ink='#202720', muted='#626D62', accent='#536A14', on_accent='#FFFFFF',
                  action='#D8F36A', on_action='#17200D', surface='#FFFEF9',
                  input='#F0F0E8', line='#D6DBCE', teal='#4E6D39', backdrop='#F5F4EE',
                  sidebar='#EEEFE7', hero='#E8EDDB', disabled='#929A8D',
                  success='#2D6C49', warning='#875D15'),
    'dark': dict(ink='#F1F4ED', muted='#A4ADA6', accent='#D8F36A', on_accent='#17200D',
                 action='#D8F36A', on_action='#17200D', surface='#191E1D',
                 input='#121716', line='#323C37', teal='#C7E975', backdrop='#101313',
                 sidebar='#131816', hero='#222B23', disabled='#778178',
                 success='#B4D783', warning='#E5BF70'),
}


def colors(widget):
    mode = widget.window().property('appearance')
    return PALETTES.get(mode, PALETTES['dark'])


def motion_enabled(widget):
    return not bool(widget.window().property('reducedMotion'))
