"""The Butler's instructions must agree with the code they describe."""
import re
from pathlib import Path

import config

ROOT = Path(__file__).resolve().parent.parent
TEXT = (ROOT / 'lore' / 'butler_prompt.md').read_text(encoding='utf-8')


def test_short_and_in_house_style():
    assert len(TEXT) < 9000
    assert '\u2014' not in TEXT and 'EYEBALL' in TEXT and 'SKIP' in TEXT
    assert (ROOT / 'lore' / 'butler_prompt_old.md').stat().st_size > 20000


def test_numbers_match_the_config():
    line = next(l for l in TEXT.splitlines() if l.startswith('**Weapon ranks'))
    assert [int(n) for n in re.findall(r'\d+', line)] == [t for t, _ in config.WEAPON_RANK_THRESHOLDS]
    assert f'{config.MASTERY_THRESHOLD} qualifying' in TEXT and f'{config.VIRTUOSO_THRESHOLD} is Virtuoso' in TEXT
    for i, title in enumerate(config.PLAYER_TITLES):
        assert f'{title} {i}' in TEXT
    for name in config.SUBCLASS_RANKS + config.CLASS_RANKS:
        assert name in TEXT


def test_every_command_he_mentions_exists():
    code = '\n'.join(p.read_text(encoding='utf-8') for p in (ROOT / 'cogs').glob('*.py'))
    for cmd in re.findall(r'(?<=\s)/([a-z_]+)', TEXT):
        assert re.search(r'name\s*=\s*[\'"]' + cmd + r'[\'"]', code), cmd
