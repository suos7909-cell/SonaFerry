"""Private voice bookmarks, kept apart from signed catalogs and audio settings."""
import json
from pathlib import Path

from .domain import atomic_json, user_root


class LibraryPreferences:
    MAX_NOTE = 160

    def __init__(self, root: Path | None = None):
        self.path = (root or user_root()) / 'library-preferences.json'
        self.voices = {}
        try:
            if self.path.stat().st_size > 2_000_000:
                return
            raw = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(raw, dict) or raw.get('schema') != 1 or not isinstance(raw.get('voices'), dict):
                return
            for identity, entry in raw['voices'].items():
                if isinstance(identity, str) and 0 < len(identity) <= 256 and isinstance(entry, dict):
                    self.voices[identity] = {
                        'favorite': entry.get('favorite') is True,
                        'note': entry.get('note', '')[:self.MAX_NOTE] if isinstance(entry.get('note'), str) else '',
                    }
        except (OSError, ValueError):
            pass

    def favorite(self, identity):
        return self.voices.get(identity, {}).get('favorite', False)

    def note(self, identity):
        return self.voices.get(identity, {}).get('note', '')

    def update(self, identity, *, favorite=None, note=None):
        if not isinstance(identity, str) or not 0 < len(identity) <= 256:
            raise ValueError('音色标识无效')
        entry = dict(self.voices.get(identity, {'favorite': False, 'note': ''}))
        if favorite is not None:
            if not isinstance(favorite, bool):
                raise ValueError('收藏状态无效')
            entry['favorite'] = favorite
        if note is not None:
            if not isinstance(note, str) or len(note) > self.MAX_NOTE:
                raise ValueError(f'备注最多 {self.MAX_NOTE} 字')
            entry['note'] = note.strip()
        updated = dict(self.voices)
        if entry['favorite'] or entry['note']:
            updated[identity] = entry
        else:
            updated.pop(identity, None)
        # Only publish in-memory changes after the atomic write succeeds.
        atomic_json(self.path, {'schema': 1, 'voices': updated})
        self.voices = updated
