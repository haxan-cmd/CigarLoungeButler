import os
import random
import asyncio
from datetime import datetime, timezone

import config


def is_mod(interaction):
    """True if the user may run mod commands: holds the configured mod role, OR is a
    guild administrator, OR is the configured manager. The role-only checks scattered
    across the cogs were locking the owner (admin but no mod role) out of their own
    tooling — route every inline mod check through this so admin always works."""
    u = getattr(interaction, 'user', None)
    if u is None:
        return False
    if any(getattr(r, 'id', 0) == config.MOD_ROLE_ID for r in (getattr(u, 'roles', []) or [])):
        return True
    _p = getattr(u, 'guild_permissions', None)
    if _p is not None and getattr(_p, 'administrator', False):
        return True
    return u.id == getattr(config, 'MANAGER_ID', 0)


def swallow(exc, context=""):
    """Log a caught-and-continued exception instead of silently dropping it.

    The `except Exception: pass` pattern is how the two worst bugs this codebase
    has shipped stayed invisible for months (a wrong-arity unpack that blanked
    Warlord/Kill Share, and a dropped column that blanked TUFF). This turns those
    silent swallows into one greppable line that names WHERE the error was raised,
    so 'the bot is quietly dumber than it should be' becomes a log search.

    Use in place of `pass` in a handler whose failure shouldn't crash the caller
    but also shouldn't vanish: `except Exception as e: swallow(e, "context")`."""
    loc = ""
    tb = getattr(exc, "__traceback__", None)
    if tb is not None:
        last = tb
        while last.tb_next:  # walk to the frame where it was actually raised
            last = last.tb_next
        fname = last.tb_frame.f_code.co_filename.replace("\\", "/").split("/")[-1]
        loc = f"{fname}:{last.tb_lineno} "
    tag = f"[{context}] " if context else ""
    print(f"[SWALLOW] {tag}{loc}{type(exc).__name__}: {exc}")

# Shared OpenAI client - initialised once, used by any cog that needs a Butler line.
# The Butler's conversational voice runs on GPT-5.6 Luna (the cheap, high-volume
# tier). Vision stays on Gemini, below — these are separate concerns.
_openai_client = None
try:
    import openai as _openai
    _openai_client = _openai.AsyncOpenAI(api_key=os.environ['OPENAI_API_KEY'])
except Exception:
    pass

BUTLER_MODEL = 'gpt-5.6-luna'

# ── AI usage accounting ───────────────────────────────────────────────────────
# Per-call token usage is buffered in-process (thread-safe: vision runs in a worker
# thread) and flushed to Postgres in batches by the personality events loop, so
# logging never adds DB latency to a Butler reply or a vision read. Feeds /dev.
import threading as _threading
_AI_USAGE_BUFFER = []
_AI_USAGE_LOCK = _threading.Lock()


def log_ai_usage(provider, model, purpose, prompt_tokens, completion_tokens, reasoning_tokens=0):
    """Buffer one AI call's usage. completion_tokens should be VISIBLE output only
    (reasoning/thinking passed separately). Never raises into the caller."""
    try:
        with _AI_USAGE_LOCK:
            _AI_USAGE_BUFFER.append((
                str(provider), str(model), str(purpose or '?'),
                int(prompt_tokens or 0), int(completion_tokens or 0), int(reasoning_tokens or 0)))
    except Exception:
        pass


async def flush_ai_usage():
    """Drain the usage buffer into ai_usage. Called on a timer from the events loop."""
    with _AI_USAGE_LOCK:
        if not _AI_USAGE_BUFFER:
            return
        batch = _AI_USAGE_BUFFER[:]
        _AI_USAGE_BUFFER.clear()
    try:
        from utils import db as _db
        await _db.record_ai_usage(batch)
    except Exception as e:
        print(f"[AI_USAGE] flush failed (dropped {len(batch)} rows): {e}")


def _log_gemini_usage(response, purpose='vision', model='gemini-2.5-flash'):
    """Record a Gemini response's usage_metadata. Thinking tokens map to reasoning;
    visible output = candidates. `model` lets an escalated pro read log separately on
    /dev instead of masquerading as flash. Best-effort."""
    try:
        u = getattr(response, 'usage_metadata', None)
        if not u:
            return
        log_ai_usage(
            'gemini', model, purpose,
            getattr(u, 'prompt_token_count', 0) or 0,
            getattr(u, 'candidates_token_count', 0) or 0,
            getattr(u, 'thoughts_token_count', 0) or 0)
    except Exception:
        pass

# Bot reference so low-level helpers (which have no interaction/cog) can raise
# nerve-centre alerts. Set once from bot.py on_ready.
_bot_ref = None


def get_bot_ref():
    return _bot_ref


def set_bot_ref(bot):
    global _bot_ref
    _bot_ref = bot


async def butler_complete(system: str, prompt: str, max_tokens: int,
                          reasoning_effort: str = 'none', purpose: str = 'butler',
                          temperature: float = None, presence_penalty: float = None,
                          frequency_penalty: float = None) -> str:
    """One Butler completion. Returns '' on any failure — callers supply their
    own fallback line.

    reasoning_effort defaults to 'none': GPT-5.6 is a reasoning model, and with
    the tiny budgets most callers use (50-70), reasoning tokens would consume the
    whole allowance and return empty content. The main chat path opts UP to 'low'
    AND passes a much larger max_tokens (reasoning tokens are drawn from the same
    budget BEFORE the visible answer, so the ceiling must cover both). Never raise
    reasoning without also raising max_tokens, or replies come back blank.

    temperature / presence_penalty / frequency_penalty are OPTIONAL variety knobs:
    sent only when a caller sets them (the flavour/chat paths do, to stop the Butler
    recycling the same phrasings). Some reasoning endpoints reject non-default
    sampling params with a 400, so if a call fails WITH them set, the retry drops
    them and runs vanilla — variety can never cost us a reply."""
    if not _openai_client:
        return ''
    # One retry: a transient refusal (or a blip) otherwise costs the player a
    # silent non-answer, which reads as the Butler ignoring them.
    last_err = None
    _sampling = {}
    if temperature is not None:
        _sampling['temperature'] = temperature
    if presence_penalty is not None:
        _sampling['presence_penalty'] = presence_penalty
    if frequency_penalty is not None:
        _sampling['frequency_penalty'] = frequency_penalty
    for _attempt in range(2):
        try:
            r = await _openai_client.chat.completions.create(
                model=BUTLER_MODEL,
                max_completion_tokens=max_tokens,
                reasoning_effort=reasoning_effort,
                messages=[
                    {'role': 'system', 'content': system},
                    {'role': 'user', 'content': prompt},
                ],
                **_sampling,
            )
            # Record token usage (best-effort). completion_tokens from OpenAI INCLUDES
            # reasoning, so subtract it back out to store VISIBLE output separately.
            try:
                _u = getattr(r, 'usage', None)
                if _u:
                    _rt = 0
                    _ctd = getattr(_u, 'completion_tokens_details', None)
                    if _ctd is not None:
                        _rt = getattr(_ctd, 'reasoning_tokens', 0) or 0
                    _ct = (getattr(_u, 'completion_tokens', 0) or 0)
                    log_ai_usage('openai', BUTLER_MODEL, purpose,
                                 getattr(_u, 'prompt_tokens', 0) or 0,
                                 max(0, _ct - _rt), _rt)
            except Exception:
                pass
            return (r.choices[0].message.content or '').strip()
        except Exception as e:
            last_err = e
            # If variety params were set, the failure may be the endpoint rejecting them
            # (some reasoning models 400 on non-default temperature/penalties). Drop them
            # for the retry so the Butler still answers, just without the extra variety.
            if _sampling:
                print(f"[BUTLER] completion failed with sampling params {list(_sampling)}; "
                      f"retrying vanilla ({e})")
                _sampling = {}
            if _attempt == 0:
                await asyncio.sleep(1.5)
    print(f"[BUTLER] completion failed after retry (model={BUTLER_MODEL}): {last_err}")
    if _bot_ref is not None:
        try:
            await nerve_alert(_bot_ref, f"Butler AI completion ({BUTLER_MODEL})", last_err)
        except Exception:
            pass
    return ''

async def butler_answer_with_tools(system: str, prompt: str, max_tokens: int,
                                   reasoning_effort: str = 'low',
                                   purpose: str = 'butler_tools', max_rounds: int = 5,
                                   return_trace: bool = False):
    """Answer a stats question by letting the model CALL read-only data tools
    (utils.butler_tools) to fetch exactly what it needs — the way the website queries
    the DB — instead of relying on a pre-stuffed context blob. Returns '' on failure so
    the caller can fall back to the classic context path.

    The loop: send the question + tool schemas -> if the model asks for tool calls,
    run them and feed the JSON results back -> repeat until it produces a final answer
    or max_rounds is hit. Tools are read-only and bounded; results are truncated. Usage
    is logged per round (purpose distinguishes it from plain butler calls on /dev)."""
    # When return_trace=True the function returns (answer, tool_results_text). The trace is
    # every tool's JSON output concatenated — the caller feeds it to the grounding check so
    # numbers the model FETCHED aren't misflagged as fabrications (they weren't in the
    # pre-stuffed context, only in the tool results).
    _trace_parts = []
    def _ret(_t):
        return (_t, "\n".join(_trace_parts)) if return_trace else _t
    if not _openai_client:
        return _ret('')
    import json as _json
    try:
        from utils import butler_tools as _bt
    except Exception as _ie:
        print(f"[BUTLER] tools import failed: {_ie}")
        return _ret('')
    messages = [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': prompt},
    ]

    def _log_usage(r):
        try:
            _u = getattr(r, 'usage', None)
            if not _u:
                return
            _rt = 0
            _ctd = getattr(_u, 'completion_tokens_details', None)
            if _ctd is not None:
                _rt = getattr(_ctd, 'reasoning_tokens', 0) or 0
            _ct = getattr(_u, 'completion_tokens', 0) or 0
            log_ai_usage('openai', BUTLER_MODEL, purpose,
                         getattr(_u, 'prompt_tokens', 0) or 0, max(0, _ct - _rt), _rt)
        except Exception:
            pass

    last_err = None
    for _round in range(max_rounds):
        # FORCE a tool call on the first round: a stats question must FETCH before it may
        # answer, so the model can't just deflect ("I don't have that ranking") without
        # trying. After round 0 it's 'auto' so it can finalise once it has the data.
        _tc = 'required' if _round == 0 else 'auto'
        try:
            r = await _openai_client.chat.completions.create(
                model=BUTLER_MODEL,
                max_completion_tokens=max_tokens,
                # gpt-5.6-luna on /v1/chat/completions REJECTS function tools unless
                # reasoning_effort is 'none' (400 otherwise). Tool calling doesn't need
                # reasoning anyway — tool_choice='required' forces the fetch on round 0 —
                # so pin it to 'none' regardless of the caller's requested effort.
                reasoning_effort='none',
                tools=_bt.TOOL_SCHEMAS,
                tool_choice=_tc,
                messages=messages,
            )
        except Exception as e:
            last_err = e
            if _round == 0:
                await asyncio.sleep(1.5)
                continue
            break
        _log_usage(r)
        msg = r.choices[0].message
        tool_calls = getattr(msg, 'tool_calls', None)
        if not tool_calls:
            return _ret((msg.content or '').strip())
        # Cap tool calls per round (each re-fetches the DB); truncate BEFORE building the
        # assistant turn so every listed call gets a matching tool result (the API requires
        # one response per tool_call, so we can't list more than we answer).
        tool_calls = list(tool_calls)[:getattr(_bt, '_MAX_TOOL_CALLS', 6)]
        # Record the assistant turn that requested the tools, then run each one.
        messages.append({
            'role': 'assistant', 'content': msg.content,
            'tool_calls': [
                {'id': tc.id, 'type': 'function',
                 'function': {'name': tc.function.name, 'arguments': tc.function.arguments}}
                for tc in tool_calls],
        })
        for tc in tool_calls:
            try:
                _args = _json.loads(tc.function.arguments or '{}')
            except Exception:
                _args = {}
            result = await _bt.dispatch(tc.function.name, _args)
            # Diagnostic: log what the model called and roughly what came back, so a
            # deflection or empty answer can be traced (visible in Railway logs).
            try:
                if isinstance(result, dict) and result.get('error'):
                    _rs = 'ERROR: ' + str(result.get('error'))[:120]
                elif isinstance(result, dict):
                    _rows = result.get('results') or result.get('entries') or result.get('leaders')
                    _rs = (f"{len(_rows)} rows" if isinstance(_rows, list) else 'ok')
                    if isinstance(result.get('note'), str):
                        _rs += ' | note'
                else:
                    _rs = 'ok'
                print(f"[BUTLER-TOOL] {tc.function.name}({_json.dumps(_args, default=str)[:200]}) -> {_rs}")
            except Exception:
                pass
            _payload = _json.dumps(result, default=str)[:6000]
            messages.append({
                'role': 'tool', 'tool_call_id': tc.id,
                'content': _payload,
            })
            _trace_parts.append(_payload)
    if last_err is not None:
        # The tool API itself failed. Return '' so the caller falls back to the classic
        # context path (a real answer) rather than a data-less deflection.
        print(f"[BUTLER] tools loop error (model={BUTLER_MODEL}): {last_err}")
        return _ret('')
    # Ran out of rounds while still calling tools: force a final answer from the results
    # already gathered (messages hold the tool outputs).
    try:
        r2 = await _openai_client.chat.completions.create(
            model=BUTLER_MODEL, max_completion_tokens=max_tokens, reasoning_effort='none',
            messages=messages + [{'role': 'user',
                'content': 'Answer now from the tool results above. If they lacked the data, say so briefly and in character.'}],
        )
        _log_usage(r2)
        return _ret((r2.choices[0].message.content or '').strip())
    except Exception as e:
        print(f"[BUTLER] tools final completion failed: {e}")
        return _ret('')


# Gemini client for vision (scorecard parsing)
_gemini_client = None
try:
    from google import genai as _genai
    # api_version MUST be pinned to 'v1beta': JSON mode (response_mime_type='application/json',
    # which every vision call uses) is NOT supported on the SDK's newer default 'v1' endpoint,
    # which 400s with "JSON mode is not enabled for api version v1. Use api version v1beta
    # instead." A google-genai upgrade flipped the default and broke ALL scorecard parsing.
    # Request timeout so a hung generate_content (seen on dense 64-player boards, which
    # never returned a response and left the submit UI stuck on "Reading your scorecard")
    # RAISES instead of blocking the worker thread forever. Timeout is in MILLISECONDS.
    # Wrapped in its own try so an SDK version without the timeout kwarg still constructs.
    try:
        from google.genai import types as _genai_types_init
        try:
            _http_opts = _genai_types_init.HttpOptions(api_version='v1beta', timeout=90_000)
        except Exception:
            _http_opts = _genai_types_init.HttpOptions(api_version='v1beta')
        _gemini_client = _genai.Client(
            api_key=os.environ['GOOGLE_AI_API_KEY'], http_options=_http_opts)
    except Exception:
        _gemini_client = _genai.Client(api_key=os.environ['GOOGLE_AI_API_KEY'])
except Exception:
    pass


_BUTLER_SYSTEM_BRIEF = (
    "You are the Butler - dry, sardonic, one or two sentences max. "
    "Never say 'great', 'awesome', or use exclamation marks. Never break character."
)

async def butler_quip(prompt: str, fallback: str = '') -> str:
    """Short Butler line. Returns fallback if unavailable."""
    try:
        return (await butler_complete(_BUTLER_SYSTEM_BRIEF, prompt, 60, purpose='quip')) or fallback
    except Exception:
        return fallback


_SCORECARD_PROMPT = """You are reading a Chivalry 2 end-of-round scoreboard screenshot.

The scoreboard columns are: RANK | NAME | SCORE | T | K | D | PING
- RANK: leftmost column, a rank number (e.g. 1,000 or 74) - do NOT use this as score or takedowns
- NAME: player name
- SCORE: large point value (often 1,000–20,000) - do NOT use this as takedowns
- T: Takedowns - the number of kills+assists, typically the largest combat stat (50–400 for top players)
- K: Kills - always less than or equal to T
- D: Deaths - typically 0–50
- PING: last column, network latency in ms - ignore this

DIGIT ACCURACY (CRITICAL): T/K/D digits are small and easily misread. Read each digit precisely and re-check before answering. Watch especially for 3 vs 8, 8 vs 6, 5 vs 6, 0 vs 8, and 1 vs 7. Shape check for the frequent 8-vs-3 error: an 8 is a closed figure-eight whose LEFT side is closed by two curves, while a 3 is OPEN on the left (two rightward bumps with a gap down the left edge). If the left edge of the glyph is closed, it is an 8, not a 3. If a digit is ambiguous, prefer the shape that best matches the pixels rather than guessing.

CRITICAL: The submitting player's row is visually highlighted - it has a noticeably brighter background (often gold/yellow/tan), different colour tint, or a star/crown/icon marker next to their name. The highlighted row can be ANYWHERE - top, middle, or bottom of the scoreboard. NOTE: more than one row may look highlighted — the submitter's OWN row is GOLD/YELLOW/TAN, while a GREEN tint or green person-icon marks a friend/party member (NOT the submitter). When a player name hint is provided, the row whose NAME matches the hint wins over any highlight colour.

LARGE LOBBIES: The scoreboard may have up to 32 players per team (64 total). In large lobbies the text is small - read carefully. Do not skip rows.

STEAM DECK / CONTROLLER UI: Some screenshots show "PRESS A TO INTERACT", "PRESS B", "PRESS X", or similar controller button prompts at the bottom of the screen. These are UI overlays - ignore them completely, they are not part of the scoreboard.

SCREEN OVERLAYS TO IGNORE - these are NOT scoreboard rows:
- Discord/streaming voice overlays on the left or right edges (small cards showing player names with icons like arrows, diamonds, or letters like "E")
- A "SPECTATORS" panel that may appear on the right side listing players who are spectating
- Any name that appears outside the main two-column scoreboard table
Only read names and stats from inside the RANK | NAME | SCORE | T | K | D | PING table columns.

FINDING THE PLAYER:
Method 1 (PRIMARY) — the submitter's OWN row is highlighted GOLD/YELLOW/TAN (brighter background, sometimes a crown/marker icon). This is the MOST reliable signal: the submitter is always their own gold-highlighted row. A GREEN tint or green person-icon marks a FRIEND / party member — that is NOT the submitter; never read the green row.
Method 2 (DISAMBIGUATE + CONFIRM) — a name hint may be provided. Use it ONLY to (a) pick the correct row when more than one row looks highlighted (gold vs green), and (b) sanity-check the gold row. Match loosely: case-insensitive, ignore clan tags/decorators.
CRITICAL: a player's in-game name OFTEN does NOT match the hint. If no row's name matches the hint, DO NOT force it onto another row — just use the GOLD/YELLOW/TAN self-highlighted row. Never invent, bend, or combine names to fit the hint; read the name EXACTLY as printed on the chosen row.

Step 1: Using both methods above, identify the submitting player's row.
Step 2: Read the T, K, D values ONLY from that exact row - do not read from any row above or below it.
Step 3: That same player must NOT appear in team_takedowns or team_kills - those arrays are for all OTHER teammates only.

Extract ONLY from that highlighted row:
- weapon (exact weapon name if shown - may appear as an icon tooltip or text; null if not visible)
- subclass (class name e.g. Ambusher, Officer, Devastator, Poleman, Man-at-Arms, Longbowman; null if not visible)
- map (full map name shown at the TOP of the screen above the scoreboard, e.g. "The Siege of Rudhelm", "The Battle of Darkforest" — NOT from the leaderboard rows)
NOTE: The two large numbers at the TOP of the screen, one on each side (one per faction, e.g. "AGATHA 531" on the left and "MASON 678" on the right), are each team's TOTAL KILL count for the whole match. Read them into team_total_kills (the submitting player's OWN faction) and enemy_total_kills (the OTHER faction). These are team totals, NOT individual stats — never use them for the highlighted player's kills or takedowns. ALSO read faction_kills: an object mapping EACH faction's banner LABEL to its total kill number exactly as printed, e.g. {"Agatha": 531, "Mason": 678}. Read BOTH banner labels and BOTH numbers; the bot uses the highlighted player's faction to decide team vs enemy, so left/right can't be gotten wrong.
- faction: the highlighted player's team. Determine it from the large faction banner at the TOP of the screen (the same "AGATHA .../ MASON ..." labels noted above — one faction name on the LEFT side, the other on the RIGHT side). The scoreboard is split into two side-by-side halves; work out which half (left or right) the highlighted row sits in, then read the faction from the banner label directly ABOVE that half. That banner name is the source of truth — do NOT guess the faction from row colours or icons. (Agatha, Mason, or Tenosia.)
- takedowns (integer from T column of highlighted row)
- kills (integer from K column of highlighted row)
- deaths (integer from D column of highlighted row)
- score: the number under the column header literally reading "SCORE" for the highlighted row. It is a 4-5 digit points total, almost always shown WITH a comma (e.g. "9,260", "11,653") -- strip the comma and return it as an integer (9260, 11653). SCORE is the THIRD column (RANK | NAME | SCORE | T | K | D | PING) and is far LARGER than the T/K/D numbers to its right. This column is ALWAYS present and legible for every listed player, so you MUST read the highlighted row's SCORE value; only return null if that row is entirely unreadable. Never confuse SCORE with T (takedowns).

The scoreboard shows TWO teams side by side. For ALL other rows (excluding the highlighted player), split by team:
- team_takedowns: T column integers for players on the SAME team as the highlighted player
- team_kills: K column integers for players on the SAME team as the highlighted player
- enemy_takedowns: T column integers for players on the ENEMY team
- enemy_kills: K column integers for players on the ENEMY team
- team_names: the NAME column text for players on the SAME team, in the SAME ROW ORDER as team_takedowns/team_kills
- enemy_names: the NAME column text for players on the ENEMY team, in the SAME ROW ORDER as enemy_takedowns/enemy_kills
Read each name EXACTLY as printed (keep clan tags and symbols); do not translate or invent. These identify who was in the lobby.

- best_teammate_takedown: the SINGLE HIGHEST value in the T (takedowns) column among players on the SAME team as the highlighted player, EXCLUDING the highlighted player themselves. Find it in TWO passes and return the LARGER result. Pass 1: scan EVERY teammate row on the highlighted player's side and note the largest T. Pass 2 (do this carefully): identify the FIVE highest-SCORE teammates and read each of their T values one by one — takedowns and score track together, so the top-takedown teammate is almost always among these five, and reading just five specific rows is far more reliable than eyeballing a long column. Return the maximum T seen across BOTH passes. This ONE number decides the TUFF metric, so read those top-five teammates' T values precisely even if faint. Do NOT blindly assume it is the second row from the top — the board is sorted by SCORE, not takedowns, which is why Pass 1 still scans everyone in case a lower-scoring teammate tops the T column. Return an integer, or null only if no teammate T is readable.

CRITICAL — these four arrays take T and K ONLY, never SCORE. T values are small
(typically 0-200). SCORE values are thousands (e.g. 9,260). If any number you are
about to put in these arrays is above 600, you are reading the wrong column: go
back one column to the right of NAME and use T instead.

COLUMN READING EXAMPLES - study these carefully before reading the image:

Example 1 (highlighted row is rank 2, not rank 1):
  Row data visible: RANK=1,000  NAME=mlowy  SCORE=11,653  T=124  K=54  D=6  PING=8
  Correct output: takedowns=124, kills=54, deaths=6
  WRONG output would be: takedowns=11653 (that is SCORE, not T), or takedowns=1000 (that is RANK)

Example 2 (highlighted row is mid-table):
  Row data visible: RANK=266  NAME=SauceCode  SCORE=9,029  T=79  K=29  D=21  PING=12
  Correct output: takedowns=79, kills=29, deaths=21
  WRONG output would be: takedowns=266 (RANK) or takedowns=9029 (SCORE)

Example 3 (highlighted row is near bottom):
  Row data visible: RANK=88  NAME=ColdestQmurray  SCORE=2,947  T=31  K=9  D=14  PING=60
  Correct output: takedowns=31, kills=9, deaths=14

The T column (takedowns) is always a small integer, typically 10–400. The SCORE column is always a large number (thousands). Never confuse them.

FINAL VERIFICATION (do this silently before you output — it catches most misreads):
Re-read the highlighted player's T, K and D one more time, digit by digit, against the actual pixels. Then apply these HARD checks, each of which exposes a misread:
1. KILLS ≤ TAKEDOWNS, ALWAYS. A takedown is a kill or an assist, so kills can never exceed takedowns. If your kills came out higher than your takedowns, you misread a digit in one of them — re-read both and correct until K ≤ T. (This single rule catches the common 3↔8 / 5↔6 slip.)
2. RANGE: for a listed player takedowns are almost always 0–400 and deaths 0–60. A value far outside that means you grabbed the wrong column (SCORE or RANK) or flipped a digit — go back to that exact row and re-read it.
3. ORDER: within the row, SCORE (thousands) > T ≥ K, and D is its own small number. If that ordering is broken, you crossed a column boundary — fix it.
If a check fails, re-read that value and correct it, then continue. ALWAYS output the JSON object with your single best reading for every field you can see — never withhold the JSON, never blank out a field just because a check is hard to satisfy. A best-effort number is far better than null.

Your response must be ONLY the JSON object below - no explanation, no preamble, no markdown fences. Start your response with `{` and end with `}`. Use null for any field you cannot confidently read.

Also read match_result: the huge VICTORY or DEFEAT text in the center of the screen (often faint behind the scoreboard). This is the SUBMITTER's result. "victory", "defeat", or null if not visible.

{"weapon":null,"subclass":null,"map":null,"faction":null,"name":null,"takedowns":null,"kills":null,"deaths":null,"score":null,"team_takedowns":[],"team_kills":[],"team_names":[],"enemy_takedowns":[],"enemy_kills":[],"enemy_names":[],"best_teammate_takedown":null,"faction_kills":{},"team_total_kills":null,"enemy_total_kills":null,"match_result":null}"""


_HALF_ROSTER_PROMPT = """This image is ONE team's half of a Chivalry 2 end-of-round
scoreboard (the columns RANK | NAME | SCORE | T | K | D | PING). Read EVERY row, top to
bottom, skipping none. For each row return its NAME (the NAME column text), its T
(takedowns) and its K (kills). T is the takedowns column (typically 10-400), K is kills
(<= T), both far smaller than the SCORE column. Read the NAME EXACTLY as printed (keep
clan tags and symbols); do not translate or invent. Ignore RANK, SCORE, D, PING, and any
Discord/voice overlay cards on the screen edges. Return ONLY this JSON:
{"names":[NAME,...],"scores":[T,...],"kills":[K,...]} with one entry per row, the three
arrays in the SAME top-to-bottom order and the SAME length. Start with { and end with }."""


def _read_half_roster(pil_img, gtypes, gemini_client):
    """Read one cropped team-column's NAME/T/K per row. Returns (names, scores, kills),
    the three lists ROW-ALIGNED (one entry per readable row). Cropping to a single team
    doubles the effective text size and removes the other half, which is what lets vision
    read every row — names included — on a dense 60-player board that it skips whole."""
    import io as _io, json as _json
    buf = _io.BytesIO()
    pil_img.save(buf, format='JPEG', quality=95)
    part = gtypes.Part.from_bytes(data=buf.getvalue(), mime_type='image/jpeg')
    r = gemini_client.models.generate_content(
        model='gemini-2.5-flash',
        contents=[_HALF_ROSTER_PROMPT, part],
        config=gtypes.GenerateContentConfig(
            temperature=0, response_mime_type='application/json',
            max_output_tokens=2048,
            thinking_config=gtypes.ThinkingConfig(thinking_budget=256)))
    _log_gemini_usage(r, 'vision_roster')
    raw = (r.text or '').strip()
    if raw.startswith('```'):
        raw = raw.split('```')[1]
        if raw.startswith('json'):
            raw = raw[4:].strip()
    s = raw.find('{')
    if s == -1:
        return [], [], []
    d, _ = _json.JSONDecoder().raw_decode(raw[s:])
    _names = d.get('names') or []
    _scores = d.get('scores') or []
    _kills = d.get('kills') or []
    # Keep rows ROW-ALIGNED: one output entry per row that has a valid takedown score, so
    # names line up with scores/kills (needed to attribute the roster to the right player).
    out_n, out_s, out_k = [], [], []
    for _i in range(max(len(_scores), len(_kills), len(_names))):
        _sc = _scores[_i] if _i < len(_scores) and isinstance(_scores[_i], int) and 0 < _scores[_i] <= 600 else None
        if _sc is None:
            continue
        _kl = _kills[_i] if _i < len(_kills) and isinstance(_kills[_i], int) and 0 <= _kills[_i] <= 600 else 0
        _nm = str(_names[_i]).strip() if _i < len(_names) and _names[_i] is not None else ''
        out_n.append(_nm); out_s.append(_sc); out_k.append(_kl)
    return out_n, out_s, out_k


def _salvage_scalars(raw, empty):
    """Regex-extract the SCALAR scorecard fields from a raw JSON string when json.loads
    fails. Dense 64-player boards with exotic names sometimes truncate mid-`\\uXXXX`
    escape, producing invalid JSON — but the fields we most need (player stats, map,
    faction) come FIRST in the response, well before the huge roster arrays where the
    break happens, so a regex pull recovers them. The roster is left empty and refilled
    by the half-crop recovery pass. Returns a dict seeded from `empty`."""
    import re as _re
    out = dict(empty)
    for _f, _pat in (('takedowns', r'"takedowns"\s*:\s*(\d+)'),
                     ('kills', r'"kills"\s*:\s*(\d+)'),
                     ('deaths', r'"deaths"\s*:\s*(\d+)'),
                     ('score', r'"score"\s*:\s*(\d+)'),
                     ('team_total_kills', r'"team_total_kills"\s*:\s*(\d+)'),
                     ('enemy_total_kills', r'"enemy_total_kills"\s*:\s*(\d+)'),
                     ('best_teammate_takedown', r'"best_teammate_takedown"\s*:\s*(\d+)')):
        _m = _re.search(_pat, raw)
        if _m:
            out[_f] = int(_m.group(1))
    for _f, _pat in (('map', r'"map"\s*:\s*"([^"]*)"'),
                     ('faction', r'"faction"\s*:\s*"([^"]*)"'),
                     ('name', r'"name"\s*:\s*"([^"]*)"'),
                     ('weapon', r'"weapon"\s*:\s*"([^"]*)"'),
                     ('subclass', r'"subclass"\s*:\s*"([^"]*)"'),
                     ('match_result', r'"match_result"\s*:\s*"([^"]*)"')):
        _m = _re.search(_pat, raw)
        if _m and _m.group(1) and _m.group(1).lower() != 'null':
            out[_f] = _m.group(1)
    return out


_MAX_IMAGE_BYTES = 30 * 1024 * 1024   # a 4K PNG scorecard is ~10-15 MB


def vision_parse_scorecard(image_url: str, player_name: str = None, other_names=None,
                           model: str = 'gemini-2.5-flash') -> dict:
    """
    Pass a Discord image URL to Gemini vision and extract scorecard fields.
    player_name: Discord display name of the submitting player - used as a hint to find their row.
    model: the Gemini model for the PRIMARY read (roster-recovery passes stay on flash);
    `vision_parse_scorecard_smart` escalates a weak flash read to gemini-2.5-pro.
    Returns a dict with keys: weapon, subclass, map, faction, takedowns, kills, deaths, other_scores.
    Any field that couldn't be read confidently is None.
    """
    empty = {
        'weapon': None, 'subclass': None, 'map': None, 'faction': None, 'name': None,
        'takedowns': None, 'kills': None, 'deaths': None, 'score': None,
        'team_scores': [], 'team_kills': [], 'enemy_scores': [], 'enemy_kills': [],
        'team_names': [], 'enemy_names': [],
        'faction_kills': {}, 'team_total_kills': None, 'enemy_total_kills': None, 'match_result': None,
        'best_teammate_takedown': None,
    }
    print(f"[VISION] Attempting parse for URL: {image_url[:80]}...")
    if not _gemini_client:
        print("[VISION] No Gemini client - skipping")
        return empty
    try:
        import json as _json
        import urllib.request
        import io

        # Fetch image bytes - Discord CDN URLs with expiry tokens must be fetched immediately
        try:
            req = urllib.request.Request(image_url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=15) as resp:
                # Bounded: a huge upload would otherwise be read whole into memory.
                image_bytes = resp.read(_MAX_IMAGE_BYTES + 1)
                if len(image_bytes) > _MAX_IMAGE_BYTES:
                    raise ValueError(f"image over {_MAX_IMAGE_BYTES // 1048576} MB")
                content_type = resp.headers.get('Content-Type', 'image/png').split(';')[0].strip()
            print(f"[VISION] Fetched {len(image_bytes)} bytes, type={content_type}")
        except Exception as fetch_err:
            print(f"[VISION] Image fetch failed: {fetch_err}")
            return empty

        # Pre-process image: upscale small images and sharpen for better OCR accuracy
        _iw = _ih = 0  # image dims, filled in below — referenced by the roster-retry log
        _pp_img = None  # the preprocessed PIL image, kept for the half-crop roster pass
        try:
            from PIL import Image as _PImage, ImageEnhance as _PIEnhance, ImageFilter as _PIFilter
            import io as _io
            img = _PImage.open(_io.BytesIO(image_bytes)).convert('RGB')
            w, h = img.size
            # Normalize by HEIGHT, not width. Scoreboard rows are horizontal, so the
            # readable size of each row's T/K/D digits scales with image HEIGHT. The
            # old width-normalization (fix width to 2560) crushed ultrawide monitors:
            # a 3440x1440 board became 2560x1071, dropping row height ~26% until a
            # dense 64-player roster was too small to read and the model skipped rows.
            # Height-normalizing keeps every aspect ratio's rows the same legible size
            # (a 16:9 board still lands at 2560x1440, unchanged). Width is capped only
            # for super-ultrawide so uploads stay sane; Gemini tiles the rest.
            TARGET_H = 1440
            MAX_W = 3840
            _upscaled = False
            if h > 0:
                scale = TARGET_H / h
                if w * scale > MAX_W:
                    scale = MAX_W / w
                new_w = max(1, int(w * scale))
                new_h = max(1, int(h * scale))
                if (new_w, new_h) != (w, h):
                    img = img.resize((new_w, new_h), _PImage.LANCZOS)
                _upscaled = scale > 1.05
            img = _PIEnhance.Contrast(img).enhance(1.3)
            # Sharpening recovers edges lost to UPSCALING a small/dense board, but
            # on an already-large native-res board a heavy pass erodes thin digit
            # strokes -- the classic symptom being an 8 whose left loops open up and
            # read as a 3. So keep the strong pass only when we enlarged the image;
            # go gentle when the board was already big.
            if _upscaled:
                img = img.filter(_PIFilter.SHARPEN)
                img = _PIEnhance.Sharpness(img).enhance(2.0)
            else:
                img = _PIEnhance.Sharpness(img).enhance(1.2)
            buf = _io.BytesIO()
            img.save(buf, format='JPEG', quality=95)
            image_bytes = buf.getvalue()
            content_type = 'image/jpeg'
            _iw, _ih = img.size
            _pp_img = img  # keep for the half-crop roster recovery pass
            print(f"[VISION] Pre-processed to {_iw}x{_ih} JPEG ({len(image_bytes)} bytes)")
        except Exception as pp_err:
            print(f"[VISION] Pre-process skipped: {pp_err}")

        from google.genai import types as _gtypes
        image_part = _gtypes.Part.from_bytes(data=image_bytes, mime_type=content_type)
        name_hint = (
            f"\n\nPLAYER NAME HINT: The submitting player may appear as one of these names: {player_name}. "
            f"Their in-game name OFTEN differs from these, so treat this as a SOFT hint, not a target to force. "
            f"PRIMARY: read every stat (SCORE, T, K, D, faction, weapon, subclass) from the submitter's OWN row — the one tinted GOLD/YELLOW/TAN (their self-highlight). "
            f"A GREEN tint or green person-icon is a FRIEND/party member, NOT the submitter — never read the green row. "
            f"Use the hint ONLY to disambiguate when more than one row looks highlighted (gold vs green). "
            f"If NO row's name matches the hint, do NOT force a match — the player's in-game name simply differs; use the GOLD/YELLOW/TAN self-highlighted row and read its REAL printed name. "
            f"Never invent, bend, or combine names to fit the hint. NEVER read stats from Discord voice-overlay cards on the screen edges. "
            f"Return the exact NAME text you read from the chosen row in the 'name' field."
        ) if player_name else ""
        prompt = _SCORECARD_PROMPT + name_hint

        import time as _time
        raw = None
        for _attempt in range(3):
            try:
                r = _gemini_client.models.generate_content(
                    model=model,
                    contents=[prompt, image_part],
                    config=_gtypes.GenerateContentConfig(
                        temperature=0,
                        response_mime_type='application/json',
                        # Cap output so a runaway response (a real 65k-char blob was
                        # seen) gets cut off fast instead of hanging ~100s. A full
                        # 64-player lobby's four roster arrays plus fields can approach
                        # ~1k tokens, and the 512-token thinking budget also draws from
                        # this pool — 2048 risked truncating the roster on big lobbies,
                        # so 4096 gives real headroom without inviting a runaway.
                        max_output_tokens=8192,
                        thinking_config=_gtypes.ThinkingConfig(thinking_budget=512),
                    )
                )
                _log_gemini_usage(r, 'vision', model=model)
                raw = r.text.strip()
                break
            except Exception as _e:
                _es = str(_e)
                if '503' in _es or 'UNAVAILABLE' in _es:
                    print(f"[VISION] 503 on attempt {_attempt+1}, retrying in {5 * (_attempt+1)}s...")
                    _time.sleep(5 * (_attempt + 1))
                else:
                    raise
        if raw is None:
            print("[VISION] All retries failed (503)")
            return empty
        raw = raw.strip()
        print(f"[VISION] Raw response ({len(raw)} chars): {raw[:200]}")
        if not raw:
            print("[VISION] Empty response from Gemini")
            return empty
        # Strip markdown fences if present
        if raw.startswith('```'):
            raw = raw.split('```')[1]
            if raw.startswith('json'):
                raw = raw[4:].strip()
        try:
            data = _json.loads(raw)
        except _json.JSONDecodeError:
            # Gemini sometimes trails/wraps the JSON with extra text, which plain json.loads
            # rejects ("Extra data"). Extract the first complete JSON object and ignore the rest.
            _start = raw.find('{')
            if _start == -1:
                print("[VISION] No JSON object found in response")
                return empty
            try:
                data, _ = _json.JSONDecoder().raw_decode(raw[_start:])
            except _json.JSONDecodeError as _je:
                # A dense 64-player roster with exotic names can truncate mid-\uXXXX escape,
                # breaking the JSON. Don't throw the whole read away — regex-salvage the
                # scalar fields (which come before the roster), and let the half-crop pass
                # rebuild the roster. Only give up if even the player stats are unreadable.
                print(f"[VISION] JSON parse failed ({_je}) — salvaging scalar fields via regex")
                data = _salvage_scalars(raw, empty)
                if data.get('takedowns') is None and data.get('kills') is None:
                    print("[VISION] Salvage found no player stats — giving up")
                    return empty
                print(f"[VISION] Salvaged: TD={data.get('takedowns')} K={data.get('kills')} "
                      f"map={data.get('map')} faction={data.get('faction')} name={data.get('name')}")
        # --- Safety net: make sure the model read the SUBMITTER's row, not a
        # party member's. Gemini sometimes locks onto a green-highlighted friend
        # row. If the name it returned doesn't match the submitter's known name(s),
        # re-read the correct row by name in one corrective pass.
        if player_name:
            import re as _rex
            def _n(s):
                return _rex.sub(r'[^a-z0-9]', '', (s or '').lower())
            _hints = [h.strip() for h in str(player_name).split(',') if h.strip()]
            def _match(got):
                g = _n(got)
                return bool(g) and any(_n(h) and (_n(h) == g or _n(h) in g or g in _n(h)) for h in _hints)
            # Only correct a GENUINE wrong-row: the read name matches a DIFFERENT registered
            # player. A name matching nobody is just an unregistered in-game name on the
            # (usually correct) gold self-highlighted row — leave it alone rather than risk
            # a hallucinated corrective re-read.
            _other_norm = {_n(o) for o in (other_names or []) if _n(o)}
            _nr = _n(data.get('name'))
            if (bool(_nr) and _nr in _other_norm) and not _match(data.get('name')):
                _corr = (
                    f"\n\nCORRECTION REQUIRED: You returned the row named '{data.get('name')}', which is NOT the "
                    f"submitting player. The submitter's row is named one of: {player_name} (match case-insensitively, "
                    f"ignore clan tags/decorators). Find THAT row and return its score, takedowns (T), kills (K), "
                    f"deaths (D), faction, weapon, subclass and name — ignore highlight colour entirely."
                )
                try:
                    _r2 = _gemini_client.models.generate_content(
                        model='gemini-2.5-flash',
                        contents=[prompt + _corr, image_part],
                        config=_gtypes.GenerateContentConfig(
                            temperature=0, response_mime_type='application/json',
                            max_output_tokens=2048,
                            thinking_config=_gtypes.ThinkingConfig(thinking_budget=512),
                        ),
                    )
                    _log_gemini_usage(_r2, 'vision_retry')
                    _raw2 = (_r2.text or '').strip()
                    if _raw2.startswith('```'):
                        _raw2 = _raw2.split('```')[1]
                        if _raw2.startswith('json'):
                            _raw2 = _raw2[4:].strip()
                    _s2 = _raw2.find('{')
                    if _s2 != -1:
                        _data2, _ = _json.JSONDecoder().raw_decode(_raw2[_s2:])
                        if _match(_data2.get('name')):
                            print(f"[VISION] Corrected wrong-row read: '{data.get('name')}' -> '{_data2.get('name')}'")
                            data = _data2
                        else:
                            print(f"[VISION] Correction pass still no name match (got '{_data2.get('name')}'); keeping original")
                except Exception as _ce:
                    print(f"[VISION] Correction pass error: {_ce}")

        # Roster-completeness retry: the highlighted player read fine, but the
        # team/enemy roster arrays came back empty or thin. That blanks TUFF, the
        # lobbymate fingerprint, team ratings AND cross-verification. If the faction
        # banner totals were read (proof a full scoreboard IS in the image, not a
        # crop), take ONE more pass that asks specifically for every roster row.
        def _roster_len(d):
            return sum(len(d.get(k) or []) for k in
                       ('team_scores', 'team_kills', 'enemy_scores', 'enemy_kills'))
        _has_totals = isinstance(data.get('team_total_kills'), int) or isinstance(data.get('enemy_total_kills'), int)

        def _is_score_column(d):
            """A full roster whose values are all in the thousands is the SCORE
            column, not T. Downstream filters it to nothing (0 < s <= 600) and TUFF
            silently blanks, which read as 'vision skipped the roster'. 6 of 7 such
            misses in one day's logs were this. Retry rather than drop it."""
            for _k in ('team_scores', 'enemy_scores'):
                _v = [x for x in (d.get(_k) or []) if isinstance(x, int)]
                if len(_v) >= 4 and min(_v) > 600:
                    return True
            return False

        _wrong_col = _is_score_column(data)
        if _wrong_col:
            print(f"[VISION] Roster looks like the SCORE column "
                  f"(min {min(x for x in (data.get('team_scores') or [1]) if isinstance(x, int))}) "
                  f"— retrying for the T column")
        if (_roster_len(data) < 4 or _wrong_col) and _has_totals:
            print(f"[VISION] Roster thin ({_roster_len(data)} cells) but totals present "
                  f"— retrying for full roster (img {_iw}x{_ih})")
            _roster_req = (
                "\n\nROSTER PASS: Your previous read captured the highlighted player but "
                "SKIPPED most or all of the other rows. Read EVERY OTHER row in the "
                "RANK|NAME|SCORE|T|K|D|PING table, both teams, top to bottom, skipping none. "
                "Fill team_takedowns/team_kills (same team as the highlighted player) and "
                "enemy_takedowns/enemy_kills (other team) completely. T and K columns "
                "ONLY, never SCORE. Keep the highlighted "
                "player's own stats exactly as before. Return the full JSON object.")
            try:
                _rr = _gemini_client.models.generate_content(
                    model='gemini-2.5-flash',
                    contents=[prompt + _roster_req, image_part],
                    config=_gtypes.GenerateContentConfig(
                        temperature=0, response_mime_type='application/json',
                        max_output_tokens=6144,
                        thinking_config=_gtypes.ThinkingConfig(thinking_budget=512)))
                _log_gemini_usage(_rr, 'vision_roster')
                _rraw = (_rr.text or '').strip()
                if _rraw.startswith('```'):
                    _rraw = _rraw.split('```')[1]
                    if _rraw.startswith('json'):
                        _rraw = _rraw[4:].strip()
                _rs = _rraw.find('{')
                if _rs != -1:
                    _rdata, _ = _json.JSONDecoder().raw_decode(_rraw[_rs:])
                    if _roster_len(_rdata) > _roster_len(data) or (
                            _wrong_col and not _is_score_column(_rdata)
                            and _roster_len(_rdata) >= 4):
                        print(f"[VISION] Roster pass recovered {_roster_len(_rdata)} cells "
                              f"(was {_roster_len(data)}"
                              f"{', wrong column' if _wrong_col else ''})")
                        # Keep the original player fields; adopt the fuller roster.
                        for _rk in ('team_scores', 'team_kills', 'enemy_scores', 'enemy_kills',
                                    'team_names', 'enemy_names'):
                            if _rdata.get(_rk):
                                data[_rk] = _rdata[_rk]
                    else:
                        print(f"[VISION] Roster pass no better ({_roster_len(_rdata)} cells) "
                              f"— trying half-crop")
            except Exception as _rre:
                print(f"[VISION] Roster pass error: {_rre}")

        # Half-crop roster recovery: dense boards (50-64 players) stay unreadable even
        # on the full-image retry — the rows are simply too small. Crop to each team
        # COLUMN (half the width) so the text roughly doubles and vision faces one team
        # at a time, then assign the half that contains the submitter's own T/K as their
        # team. This is what finally reads TUFF-eligible rosters on packed lobbies.
        # Gated on a valid PLAYER read (takedowns present), NOT on the banner totals: a
        # 64-player board that missed BOTH the totals and the roster (Farmer's Falmire
        # run) used to skip recovery entirely and lose Warlord/Kill Share/TUFF/lobbymates.
        # Recovering the roster also lets team_total_kills be derived from the roster sum,
        # so the ratings come back even when the banners themselves were unreadable.
        if _roster_len(data) < 4 and data.get('takedowns') is not None and _pp_img is not None:
            try:
                _pw, _ph = _pp_img.size
                _mid = _pw // 2
                _ov = int(_pw * 0.04)  # slight overlap so a centre gutter can't clip edge digits
                _left = _pp_img.crop((0, 0, _mid + _ov, _ph))
                _right = _pp_img.crop((max(0, _mid - _ov), 0, _pw, _ph))
                _ln, _ls, _lk = _read_half_roster(_left, _gtypes, _gemini_client)
                _rn, _rs, _rk = _read_half_roster(_right, _gtypes, _gemini_client)
                print(f"[VISION] Half-crop rosters: left {len(_ls)} rows, right {len(_rs)} rows")
                _std, _sk = data.get('takedowns'), data.get('kills')

                def _strip_self(names, scores, kills):
                    # drop one instance of the submitter's own row from their team half
                    if isinstance(_std, int) and _std in scores:
                        i = scores.index(_std)
                        names = names[:i] + names[i + 1:]
                        scores = scores[:i] + scores[i + 1:]
                        if i < len(kills):
                            kills = kills[:i] + kills[i + 1:]
                    return names, scores, kills

                _tn = _ts = _tk = _en = _es = _ek = None
                if isinstance(_std, int) and _std in _ls:
                    _tn, _ts, _tk = _strip_self(_ln, _ls, _lk); _en, _es, _ek = _rn, _rs, _rk
                elif isinstance(_std, int) and _std in _rs:
                    _tn, _ts, _tk = _strip_self(_rn, _rs, _rk); _en, _es, _ek = _ln, _ls, _lk
                else:
                    print("[VISION] Half-crop: submitter's own row not found in either half; skipping")

                _merged = {'team_scores': _ts or [], 'team_kills': _tk or [], 'team_names': _tn or [],
                           'enemy_scores': _es or [], 'enemy_kills': _ek or [], 'enemy_names': _en or []}
                if _ts and _roster_len(_merged) > _roster_len(data):
                    data.update(_merged)
                    print(f"[VISION] Half-crop recovered roster: team {len(_ts)} / enemy {len(_es or [])} "
                          f"(names: {sum(1 for n in (_tn or []) + (_en or []) if n)})")
            except Exception as _hce:
                print(f"[VISION] Half-crop pass error: {_hce}")

        # Coerce numeric fields to int, ignore bad values
        for field in ('takedowns', 'kills', 'deaths', 'team_total_kills', 'enemy_total_kills'):
            try:
                if data.get(field) is not None:
                    data[field] = int(data[field])
            except (ValueError, TypeError):
                data[field] = None
        try:
            if data.get('score') is not None:
                data['score'] = int(str(data['score']).replace(',', '').strip())
        except (ValueError, TypeError):
            data['score'] = None
        # The prompt now asks for team_takedowns/enemy_takedowns (the old *_scores
        # names invited the model to read the SCORE column). Map them back onto the
        # internal keys, accepting either so a stale response still parses.
        for _new, _old in (('team_takedowns', 'team_scores'),
                           ('enemy_takedowns', 'enemy_scores')):
            if isinstance(data.get(_new), list) and not data.get(_old):
                data[_old] = data.pop(_new)
            data.pop(_new, None)
        for list_field in ('team_scores', 'team_kills', 'enemy_scores', 'enemy_kills'):
            if not isinstance(data.get(list_field), list):
                data[list_field] = []
        # Dedicated TUFF input: the single highest teammate takedown. Keep only a sane
        # takedown-range integer (column bleed / a stray SCORE reads far higher).
        try:
            _btt = int(data.get('best_teammate_takedown'))
            data['best_teammate_takedown'] = _btt if 0 < _btt <= 600 else None
        except (ValueError, TypeError):
            data['best_teammate_takedown'] = None
        for _nf in ('team_names', 'enemy_names'):
            _v = data.get(_nf)
            data[_nf] = ([str(x).strip() for x in _v if str(x).strip()]
                         if isinstance(_v, list) else [])
        _fk = data.get('faction_kills')
        if isinstance(_fk, dict):
            _fkc = {}
            for _fkk, _fkv in _fk.items():
                try:
                    _fkc[str(_fkk).strip()] = int(_fkv)
                except (ValueError, TypeError):
                    pass
            data['faction_kills'] = _fkc
        else:
            data['faction_kills'] = {}
        return {**empty, **data}
    except Exception as e:
        err = str(e)
        if '429' in err or 'RESOURCE_EXHAUSTED' in err:
            print(f"[VISION] Gemini quota exhausted - user will need to enter stats manually")
        else:
            print(f"[VISION] Error: {e}")
        return empty


def _vision_read_weak(d) -> bool:
    """True when a scorecard read looks unreliable and is worth a stronger second look:
    a core STAT missing (takedowns / kills), the submitter's row name unread, or an
    impossible map/faction pair. IMPORTANT: weapon & subclass are NOT printed on the
    scoreboard — they come from the caption later — so their absence is NORMAL and must
    never count as weak. (Checking weapon here made EVERY read look weak, forcing the
    fallback/merge path on every submission and intermittently dropping stat lines.)"""
    if not d:
        return True
    if d.get('takedowns') is None or d.get('kills') is None:
        return True
    if not (str(d.get('name') or '').strip()):
        return True
    try:
        import config as _cfg
        from utils.validation import impossible_submission_reason
        if impossible_submission_reason(d.get('map'), d.get('faction'),
                                        getattr(_cfg, 'MAP_FACTIONS', {})):
            return True
    except Exception:
        pass
    return False


# The stronger model used ONLY to re-read a weak scorecard. gemini-2.5-pro returned 404
# ("no longer available to new users"); this is the replacement Google points to. Only
# ever called on a weak read, and always covered by the flash result if it fails — so a
# bad/unavailable value here degrades to plain flash, never a broken submission.
_VISION_ESCALATION_MODEL = 'gemini-3.1-pro-preview'


def vision_parse_scorecard_smart(image_url: str, player_name: str = None, other_names=None) -> dict:
    """Single gemini-2.5-flash read — the known-good path from before the pro experiment.
    The pro escalation is DISABLED: gemini-2.5-pro returned 404 on this account and
    gemini-3.1-pro-preview is unverified, and the two-read/merge path was implicated in
    stat-drops, so we keep it to one clean flash read. This wrapper stays the caller's
    entry point so a verified pro model can be re-enabled in ONE place later."""
    return vision_parse_scorecard(image_url, player_name, other_names, model='gemini-2.5-flash')


def build_favourites_explainer_embed():
    """Explainer embed posted in the Butler's Favourites channel."""
    import discord as _discord

    embed = _discord.Embed(
        title="📋  The Butler's Favourites",
        description="The Butler's Report tracks server-wide performance stats across all submissions. Updated automatically after every submission.",
        colour=_discord.Colour.from_str("#8b6914"),
    )
    embed.add_field(
        name="📅 Weekly stats  *(resets Monday 12:00 UTC)*",
        value=(
            "`Most Lethal` — highest kills ÷ takedowns % across the week\n"
            "`Warlord` — highest takedown share of team % across the week\n"
            "`Apex` — highest average kills on 100+ kill runs this week\n"
            "`Frenzied` — highest average takedowns on 200+ takedown runs this week\n"
            "`Most Kills` — best single-game kill score this week\n"
            "`Highest Takedowns` — best single-game takedown score this week\n"
            "`Busiest` — most total submissions this week\n"
            "`Top Weapons` — most submitted weapons this week\n"
            "`Top Maps` — most played maps this week"
        ),
        inline=False,
    )
    embed.add_field(
        name="🏆 All-time titles  *(permanent leaderboard holders)*",
        value=(
            "`Grand Marshal` — #1 across the most leaderboards overall\n"
            "`Weapons Master` — #1 across the most weapon boards\n"
            "`Campaign Master` — #1 across the most map boards"
        ),
        inline=False,
    )
    embed.set_footer(text="Use /butlers_report to summon the latest report.")
    return embed


def build_manual_embed():
    """Build the butler's-manual embed listing all player-facing slash commands."""
    import discord as _discord

    embed = _discord.Embed(
        title="🎩  Butler's Manual",
        description="*Slash commands available to all players.*",
        colour=_discord.Colour.from_str("#2b2d31"),
    )

    embed.add_field(
        name="🧾 Start here",
        value=(
            "`/help` — Every command you can run, grouped by what it does.\n"
            "`/rules` — The Cigar Lounge challenge rules."
        ),
        inline=False,
    )
    embed.add_field(
        name="📊 Your stats",
        value=(
            "`/playerstats` — Your all-time profile: title, weapon ranks and marks. `/playerstats [name]` for anyone.\n"
            "`/season` — Your season GP: rank, where each point came from, and how far off the next place.\n"
            "`/next` — Your nearest goal on each track: next weapon rank, mastery, and Hundred-Handed.\n"
            "`/versus` — Your head-to-head with another player: shared lobbies, teammate/opponent split, comparative averages.\n"
            "`/refreshcard` — Refresh your registry card in Butler's Archive."
        ),
        inline=False,
    )
    embed.add_field(
        name="🏆 Rankings & the season",
        value=(
            "`/top` — Top 10 for any weapon or class board. e.g. `/top Messer`\n"
            "`/standings` — Live standings for the current season.\n"
            "`/titles` — Who leads each all-time title (Grand Marshal, Weapons Master, Campaign Master).\n"
            "`/report` — Current-standings snapshot: season champions, records, all-time titles.\n"
            "`/wrapped` — Your season recap: signature weapon, best game, streaks. `/superlatives` — the season's tongue-in-cheek awards."
        ),
        inline=False,
    )
    embed.add_field(
        name="📈 Explore the data (charts)",
        value=(
            "`/serverstats` — Server activity dashboard over 24h / 7d / 30d.\n"
            "`/explore` — Any metric (runs, lethality, kill share, warlord, totals, best run) grouped any "
            "way (weapon, player, map, subclass, feat), filtered by feat or season. e.g. 100 Kills by weapon.\n"
            "`/tilt_stats` — The lobby-difficulty ladder (kill gap between the teams) across every logged game.\n"
            "`/aliases` — Who has the most in-game names (the witness-protection board)."
        ),
        inline=False,
    )
    embed.add_field(
        name="🏹 Bounty",
        value="`/bounty status` — The active bounty card and your personal progress.",
        inline=False,
    )
    embed.set_footer(text="Run /help anywhere to see the commands available to you.")
    return embed


def build_manual_content():
    """Legacy plain-text fallback — use build_manual_embed() instead."""
    return "See pinned embed above."


# parse_submission_text extracted to utils/parsing.py (pure + unit-tested).
from utils.parsing import parse_submission_text  # noqa: F401


def format_weapon_marks(marks):
    # Formatting tiers map to rank thresholds - bold at Gold (12), italic+bold at
    # Crimson (60), plus prestige multiplier suffix past Iridescent (150).
    if marks >= 150:
        prestige = sum(1 for t in config.PRESTIGE_THRESHOLDS if marks >= t)
        prestige_str = f" ×**{prestige}**" if prestige > 0 else ""
        return f"***{marks}***{prestige_str}"
    elif marks >= 60:
        return f"***{marks}***"
    elif marks >= 12:
        return f"**{marks}**"
    else:
        return str(marks)


# Only these thresholds get milestone announcements - not every rank crossing,
# just the ones that actually mean something: first mark, Crimson, Prestige, Iridescent.
_MILESTONE_THRESHOLDS = {1, 60, 80, 150}

def detect_weapon_milestones(old_flat, new_flat):
    # old_flat / new_flat: dict of weapon_name -> int marks
    milestones = []
    for weapon in set(old_flat) | set(new_flat):
        old = old_flat.get(weapon, 0)
        new = new_flat.get(weapon, 0)
        if new <= old:
            continue
        for threshold, rank_name in config.WEAPON_RANK_THRESHOLDS:
            if threshold in _MILESTONE_THRESHOLDS and old < threshold <= new:
                milestones.append((weapon, threshold, rank_name))
        # Prestige multiplier - fire each time they cross another prestige threshold past 150
        if old >= 150:
            old_x = sum(1 for t in config.PRESTIGE_THRESHOLDS if old >= t)
            new_x = sum(1 for t in config.PRESTIGE_THRESHOLDS if new >= t)
            if new_x > old_x:
                milestones.append((weapon, new, f"Iridescent ×{new_x}"))
    return milestones


def build_milestone_message(player_name, weapon, threshold, rank_name):
    if rank_name.startswith("Iridescent ×"):
        n = int(rank_name.split("×")[1].strip())
        mark_count = (config.PRESTIGE_THRESHOLDS[n - 1]
                      if n <= len(config.PRESTIGE_THRESHOLDS)
                      else config.PRESTIGE_THRESHOLDS[-1])
        return f"**{player_name}** - **{weapon}** ×{n}. {mark_count} marks. The bald woman would be proud."
    messages = {
        1:   f"*Noted.* **{player_name}** has drawn first blood with the **{weapon}**.",
        60:  f"**{player_name}** has reached Crimson rank on the **{weapon}**. 60 marks. I approve. Quietly.",
        80:  f"**{player_name}** has entered Prestige with the **{weapon}**. 80 marks. I'll say nothing. That is the compliment.",
        150: f"**{player_name}** has gone Iridescent on the **{weapon}**. 150 marks. I'm pouring a drink.",
    }
    return messages.get(threshold)


# Shared mutable state between submissions and personality cogs.
# Using a dict so both modules mutate the same object after import.
submission_state = {'last_submission_time': None, 'dry_spell_posted': False}

# ── Graceful-shutdown shared state ───────────────────────────────────────────
# Lives here, not bot.py: bot.py runs as __main__, so a cog importing it gets
# a second module instance with its own copy of these counters.
_shutting_down = False
_active_submissions = 0

def set_shutting_down():
    global _shutting_down
    _shutting_down = True

def is_shutting_down() -> bool:
    return _shutting_down

def submission_start():
    global _active_submissions
    _active_submissions += 1

def submission_end():
    global _active_submissions
    _active_submissions = max(0, _active_submissions - 1)

def active_submissions() -> int:
    return _active_submissions

# In-memory log for the hourly digest posted to nerve center.
# Nothing persists across restarts - intentional, digest is ephemeral.
_nerve_events = {
    'submissions':         [],  # (timestamp, player, weapon)
    'butler_interactions': [],  # (trigger[:60], response[:60])
    'errors':              [],  # (timestamp, error_str)
    'milestones':          [],  # (player, weapon, rank)
    'fabrications':        [],  # (player, question[:80], [ungrounded numbers])
}


def nerve_log_submission(player, weapon):
    _nerve_events['submissions'].append((datetime.now(timezone.utc).strftime('%H:%M'), player, weapon))


def nerve_log_butler(trigger, response):
    _nerve_events['butler_interactions'].append((trigger[:60], response[:60]))


def nerve_log_error(context, error):
    _nerve_events['errors'].append((datetime.now(timezone.utc).strftime('%H:%M'), f"{context}: {str(error)[:80]}"))
    record_event('error', f"{context}: {str(error)[:400]}", 'err')


def nerve_log_milestone(player, weapon, rank):
    _nerve_events['milestones'].append((player, weapon, rank))


def nerve_log_fabrication(player, question, numbers):
    """Buffer a suspected Butler fabrication (an ungrounded stat in a data answer)
    for the hourly digest. Cap the buffer so a bad run can't balloon it."""
    if len(_nerve_events['fabrications']) < 50:
        _nerve_events['fabrications'].append((player, (question or '')[:80], list(numbers)))
    record_event('fabrication', f"{player}: {numbers} · {(question or '')[:120]}", 'warn')


# --- Persistent event log (utils.db.bot_events) -----------------------------------
# Buffered so we don't do a DB write per event; flushed in batches by the events task
# loop and on shutdown. Survives Railway's ~1000-line log truncation. Reviewed via /logs.
_event_buffer = []


def record_event(category, message, level='inf'):
    """Queue a curated, review-worthy event for the persistent log. Non-blocking and
    capped, so logging can never block or balloon memory."""
    if len(_event_buffer) < 500:
        _event_buffer.append((category, level, message))


async def flush_events():
    """Drain the event buffer into Postgres in one batch."""
    if not _event_buffer:
        return
    import utils.db as _dbmod
    batch = _event_buffer[:]
    _event_buffer.clear()
    try:
        await _dbmod.insert_bot_events(batch)
    except Exception as e:
        print(f"[EVENTS] flush failed: {e}")
        # keep the batch for the next attempt rather than losing it
        _event_buffer[:0] = batch[-500:]


_nerve_alert_sent = {}          # signature -> last-sent timestamp
_NERVE_ALERT_COOLDOWN = 600     # sec — same error won't re-post within 10 min


def where_stuck(task):
    """The chain of functions a task is waiting in, e.g. "_apply_edit:2310 > edit:1402"."""
    out, coro = [], task.get_coro()
    while coro is not None:
        frame = getattr(coro, 'cr_frame', None) or getattr(coro, 'gi_frame', None)
        if frame:
            out.append(f"{frame.f_code.co_name}:{frame.f_lineno}")
        coro = getattr(coro, 'cr_await', None) or getattr(coro, 'gi_yieldfrom', None)
    return " > ".join(out[-7:])


async def run_capped(coro, seconds):
    """asyncio.wait_for, except the TimeoutError says where the work was stuck."""
    import asyncio
    task = asyncio.ensure_future(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if done:
            return task.result()
        place = where_stuck(task)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    raise asyncio.TimeoutError(f"over {seconds}s, stuck in {place}")


async def daily_job_due(name, hours=20):
    """True if this job hasn't run in `hours`, and stamps it. Our 24h loops also fire on every
    boot, so on a day with many deploys the heavy ones ran over and over and used up
    Discord's edit allowance."""
    import time
    import utils.db as db
    key = f'job:{name}'
    last = next((p[1] for p in await db.get_all_index_posts() if p[0] == key), '')
    if last and time.time() - float(last) < hours * 3600:
        return False
    await db.upsert_index_post(key, str(int(time.time())), '')
    return True


async def nerve_alert(bot_instance, context, error):
    # Fire-and-forget critical error to nerve center - don't let this crash anything else
    try:
        import time as _t
        _lines = [l for l in str(error).splitlines() if l.strip()]
        _sig = f"{context}::{(_lines[-1] if _lines else '')[:120]}"
        _now = _t.time()
        if _now - _nerve_alert_sent.get(_sig, 0) < _NERVE_ALERT_COOLDOWN:
            return  # suppress duplicate spam — same error already reported recently
        _nerve_alert_sent[_sig] = _now
        if len(_nerve_alert_sent) > 200:
            for _k in sorted(_nerve_alert_sent, key=_nerve_alert_sent.get)[:100]:
                _nerve_alert_sent.pop(_k, None)
    except Exception:
        pass
    try:
        guild = bot_instance.get_guild(config.GUILD_ID)
        if not guild:
            return
        ch = (guild.get_channel(config.NERVE_CENTER_CHANNEL_ID)
              or await guild.fetch_channel(config.NERVE_CENTER_CHANNEL_ID))
        if ch:
            import discord as _discord
            if isinstance(ch, _discord.Thread) and ch.archived:
                await ch.edit(archived=False)
            await ch.send(f"⚠️ **Critical Error** - {context}\n```{str(error)[:300]}```")
    except Exception:
        pass


def nerve_flush():
    # Drain the buffer and return a formatted digest string.
    # Called by the hourly task loop in personality.py.
    subs       = _nerve_events['submissions']
    errors     = _nerve_events['errors']
    milestones = _nerve_events['milestones']

    parts = []

    if errors:
        parts.append(f"⚠️ **Errors — {len(errors)}**")
        for ts, err in errors:
            parts.append(f"  `{ts}` {err}")

    # Submissions are NOT reported from this buffer any more: it is in-memory and
    # every deploy wiped it, so a restart silently zeroed the hour. The digest
    # reads the submissions table directly instead. Still drained below so the
    # buffer can't grow unbounded between restarts.

    if milestones:
        parts.append(f"🏆 **Milestones — {len(milestones)}**")
        for player, weapon, rank in milestones:
            parts.append(f"  **{player}** — {weapon} → {rank}")

    fabrications = _nerve_events['fabrications']
    if fabrications:
        parts.append(f"🧮 **Possible fabrications — {len(fabrications)}** (Butler cited a stat not in its context)")
        for player, question, numbers in fabrications[:15]:
            parts.append(f"  **{player}** — {numbers} · `{question}`")

    _nerve_events['submissions'].clear()
    _nerve_events['butler_interactions'].clear()
    _nerve_events['errors'].clear()
    _nerve_events['milestones'].clear()
    _nerve_events['fabrications'].clear()

    return "\n".join(parts) if parts else ""