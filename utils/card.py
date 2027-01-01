"""
utils/card.py: the group card. Everyone writes the next few words by replying to the Butler,
and whatever comes out goes on the card. Pure and unit-tested; cogs/card.py runs it.

A card is a dict kept as JSON in index_posts: {to, title, words, channel, msgs, parts}, where
each part is [message id, user id, name, text, time].
"""
import re
import unicodedata

from utils.gazette import _NO_PRINT
from utils.parsing import _EMOJI_RUN

MAX_CHARS = 650         # what still reads at the size Discord shows
SAME_PERSON_WAIT = 120  # seconds before someone may follow themselves


def clean(text, words):
    """The first `words` words of a message as they go on the card; '' if nothing is left."""
    t = re.sub(r'<a?:(\w+):\d+>', r':\1:', text or '')
    t = re.sub(r'https?://\S+', ' ', t)
    t = unicodedata.normalize('NFKC', t)
    t = ''.join(c for c in t if unicodedata.category(c) not in ('Mn', 'Me', 'Cc', 'Cf', 'Co') or c in '\n\t')
    t = re.sub(r'[*_`~|\\]', '', _EMOJI_RUN.sub(' ', t))
    return ' '.join(w[:30] for w in t.split()[:words])


def body(card):
    """The letter so far."""
    return ' '.join(p[3] for p in card['parts'])


def add(card, msg_id, user_id, name, text, now):
    """Put a reply on the card. Returns 'added', 'wait' (they wrote the last bit), 'no' (not
    going on a card), 'empty' or 'full'. Changes the card only for 'added'."""
    parts = card['parts']
    if any(p[0] == msg_id for p in parts):
        return 'empty'
    t = clean(text, card['words'])
    if not t:
        return 'empty'
    if full(card):
        return 'full'
    # Checked with the words before it too, so two people can't build one between them.
    if _NO_PRINT.search((' '.join(p[3] for p in parts[-3:]) + ' ' + t)):
        return 'no'
    if parts and parts[-1][1] == user_id and now - parts[-1][4] < SAME_PERSON_WAIT:
        return 'wait'
    parts.append([msg_id, user_id, clean(name, 4) or 'Someone', t, int(now)])
    return 'added'


def remove(card, msg_id):
    """Take a deleted message's words off. True if it had any."""
    kept = [p for p in card['parts'] if p[0] != msg_id]
    gone = len(kept) != len(card['parts'])
    card['parts'] = kept
    return gone


def full(card):
    return len(body(card)) >= MAX_CHARS


def for_butler(card):
    """A card addressed to him: he keeps it."""
    return bool(re.search(r'\bbutler\b', card['to'], re.I))


_HIS_CARD = re.compile(r"\b(?:your|ur)\s+(?:\S+\s+){0,2}card\b|\bnew\s*year'?s?'?\s+card\b|"
                       r"\bcard\s+(?:that\s+)?we\s+(?:all\s+)?(?:wrote|made|gave|signed|got)\b", re.I)


def asks_for_his(text):
    """Someone asking him about the card he was given (a registry card is "my card")."""
    return bool(_HIS_CARD.search((text or '').replace('\u2019', "'")))


def signatures(card):
    """Everyone who wrote on it, in the order they first did."""
    return list({p[1]: p[2] for p in reversed(card['parts'])}.values())[::-1]
