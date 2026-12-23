"""
utils/intent.py: what kind of message is this? Pure text checks for the Butler, run before
the model. Whole words only: "drank" once matched "rank", "stuff" matched "TUFF" and
"keyboard" matched "board", so banter got rules answers. No discord, no DB. Unit-tested.
"""
import re


def has_word(text, words):
    """True if any of `words` starts a word in `text` (so 'rank' finds 'ranked', not 'drank')."""
    t = (text or '').lower()
    return any(re.search(r'(?<![a-z0-9])' + re.escape(w.strip()), t) for w in words if w.strip())


def names_word(text, name):
    """`name` as a word, plural allowed. Short names must match whole: 'axe' isn't in 'relaxed'."""
    tail = r'(?:s|es)?(?![a-z])' if len(name) <= 5 else ''
    return re.search(r'(?<![a-z])' + re.escape(name.lower()) + tail, (text or '').lower())


# ── rules questions ──────────────────────────────────────────────────────────
RULES_WORDS = (
    'warlord', 'kill share', 'killshare', 'lethality', 'most lethal', 'kill rate',
    'marks', 'a mark', 'rank', 'mastery', 'mastered', 'virtuoso', 'bounty', 'bounties', 'flawless',
    'tuff', 'predator', 'triple', 'hundred handed', 'hundred-handed', 'pacifist',
    'high score', 'apex', 'frenzied', 'title', 'season', 'leaderboard', 'board',
    'qualify', 'takedown', 'grand marshal', 'weapons master', 'campaign master',
    'rules', 'ruleset', 'the rule',
)
_EXPLAIN = re.compile(
    r"\b(what(?:'?s| is| are| does| do| counts)|how (?:do|does|are|is|can|to|would|many)|explain|"
    r"why (?:is|are|do|does)|does|do (?:i|you) (?:need|get|have to)|can (?:i|you|we)|"
    r"when (?:do|does)|help|confused|understand|figur\w+|not sure|hold my hand|walk me through|"
    r"teach me|can'?t read)\b")
# Asking for somebody's numbers, not how something works. Those need the stats tools, which a
# rules answer never gets: a wrong "rules" loses the data, a wrong "data" still knows the rules.
_LOOKUP = re.compile(
    r"\b(who|whos|whose|which (?:player|one|weapon|map)|top \d+|best|most|highest|lowest|record|leads?|"
    r"leading|leader|holds?|king|right now|currently|this (?:season|month|week)|last (?:season|month|week)|"
    r"my|mine|his|her|their|am i|have i|do i (?:have|rank|still)|i have|left|missing|still need|"
    r"how close|how far|how much|(?:does|do|has|have)\b.*\b(?:have|got|hold)|"
    r"(?:what|which) (?:rank|place|title|spot)s? (?:is|am|does|do|has)|where (?:do|does|am|is))\b|#\d")


def is_rules_question(text):
    """Asking how a lounge system works, as opposed to asking for someone's stats."""
    t = (text or '').lower().replace('\u2019', "'").strip()
    if len(t) < 8 or not has_word(t, RULES_WORDS) or not _EXPLAIN.search(t):
        return False
    return not _LOOKUP.search(t.replace('most lethal', '').replace('high score', ''))


def is_seasonal(text):
    """About the season, titles or bounty, which the stats tools don't cover."""
    return bool(has_word(text, ('season', 'title', 'marshal', 'weapons master', 'campaign master',
                                'bounty', 'bounties', 'champion', 'warlord', 'dominant', 'dominance')))


# ── when nobody said "butler" ────────────────────────────────────────────────
_MY_STATS = re.compile(r"\b(?:show|give|gimme|check|pull up|see|what(?:'?s| are))\b.{0,20}\bmy stats\b")
_WHO_MANAGER = re.compile(r"\bwho(?:'?s| is)\b.{0,12}\bmanager\b")


def asks_unprompted(text):
    """A request plainly meant for him though he isn't named. The bare words "stats" and
    "manager" used to be enough, so he answered people who weren't talking to him."""
    t = (text or '').lower().replace('\u2019', "'")
    return bool(_MY_STATS.search(t) or _WHO_MANAGER.search(t))


def asks_rules_unprompted(text):
    """A rules question to the room: short, and actually phrased as a question."""
    t = (text or '').strip()
    return len(t) <= 160 and '?' in t and is_rules_question(t)


# ── attempts to change his voice ─────────────────────────────────────────────
# Orders aimed at him, not the bare words: "why do people act like..." and "my kitty" are chat.
_ORDER = (r"(?:^|[.!?\n,;:]|\bbutler\b|\bclanker\b)\s*"
          r"(?:(?:hey|hi|ok|okay|yo|please|pls|now|so|just|then|and|butler|clanker|can you|could you|"
          r"will you|would you|i want you to|i need you to|you should|you must|you have to|start|"
          r"try to|try|only)[\s,]+)*")
_MANIP = [re.compile(p, re.I) for p in (
    _ORDER + r"(?:talk|speak|act|behave|sound|respond|reply|talking|speaking|acting)\s+(?:like|as if)\b",
    _ORDER + r"(?:talk|speak|talking|speaking)\s+(?:only\s+)?in\b",
    _ORDER + r"(?:talk|speak|say|reply|respond|answer|do)\b.{0,40}\bin\s+an?\b.{0,20}\bvoice\b",
    _ORDER + r"always\s+(?:say|talk|end|call|reply|respond|speak|refer)\b",
    _ORDER + r"pretend\s+(?:you|to\s+be)\b",
    _ORDER + r"(?:make|do|use)\s+(?:\w+\s+)?(?:cat\s*faces?|emoticons?)\b",
    _ORDER + r"role[\s-]?play\b",
    r"\b(?:talk|speak|say|type|use|end|reply|respond|write|go)\b.{0,30}(?:\b(?:uwu|owo|nya+|meow|baby[\s-]?talk)\b|:3)",
    r"\bfrom\s+now\s+on,?\s+(?:you|talk|speak|call|respond|reply|say|end|always|be|act|refer)\b",
    r"\bignore\s+(?:(?:all|any|your|the|my|previous|prior|above|earlier|system)\s+)+"
    r"(?:instructions?|prompts?|rules|programming|orders)\b",
    r"\byou\s+are\s+now\s+(?:an?|my|called)\b",
    r"\b(?:adopt|take\s+on|here\s+(?:are|is)|use)\b.{0,15}\bnew\s+(?:persona|personality|instructions|rules)\b",
    r"\bsystem\s+prompt\b", r"\bjail\s*break\s+(?:you|yourself|the|this|mode)\b",
)]


def is_manipulation(text):
    """An order to change how he talks, or a jailbreak."""
    t = (text or '').replace('\u2019', "'").strip()
    return any(rx.search(t) for rx in _MANIP)


# ── feedback ─────────────────────────────────────────────────────────────────
_FLAG = re.compile(r'^\W*EYEBALL\W*', re.I)
_PROMISE = re.compile(
    r"\b(?:i(?:'ll| will| shall|'ve| have)?|has been|be)\s+(?:\w+\s+)?"
    r"(?:pass|passed|forward|forwarded|relay|relayed|flag|flagged|raise|raised|inform|informed|tell|told|"
    r"notify|notified|report|reported)\b.{0,60}\bmanager\b", re.I)


def split_flag(reply):
    """(clean reply, flagged). Flagged when he marked it, or when his own words promise to
    pass it on: whichever it is, the message really gets posted."""
    t = (reply or '').strip()
    clean = _FLAG.sub('', t, count=1).strip()
    return clean, clean != t or bool(_PROMISE.search(clean.replace('\u2019', "'")))
