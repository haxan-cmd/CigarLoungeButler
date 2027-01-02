# CLAUDE.md: orientation for AI assistants (and new humans)

The Butler is a Discord bot for a competitive Chivalry 2 community. Players post
scorecard screenshots; the bot reads them with vision AI, logs runs to Postgres,
and maintains leaderboards, per-player registry cards, monthly bounties, seasonal
titles, and a sardonic AI personality. Hosted on Railway, auto-deploys from
`main` on GitHub.

## File map

| File | Owns |
|---|---|
| `bot.py` | Startup, healthcheck HTTP server (+ `/kofi` webhook and `/export/submissions` routes), command sync, graceful shutdown, global error handlers. Runs as `__main__`. |
| `config.py` | ALL constants: channel/role IDs, weapon/class/map tables, alias maps, emoji tokens, rank thresholds. No imports from project modules. |
| `utils/db.py` | The only file that talks to Postgres. Pool, TTL cache, targeted queries, schema/index bootstrap (`_ensure_schema` / `_ensure_indexes`). |
| `utils/helpers.py` | AI clients (OpenAI chat + Gemini vision), `butler_complete` (the single Butler chat call path), vision scorecard parser, nerve-centre logging/alerts, milestone detection, shared shutdown state. |
| `utils/parsing.py` | Pure caption to (weapon, subclass) parser, plus `md_safe()` — strips `[`/`]` from a user-controlled name before it goes into a markdown `[text](url)` link, so a crafted display name can't inject its own hyperlink into a board/card/blurb. Unit-tested. |
| `utils/intent.py` | Pure: what kind of message the Butler is looking at (rules question, seasonal question, attempt to change his voice, unprompted request) and `split_flag` for feedback. Whole-word matching: never go back to `word in text` ("drank" matched "rank"). A rules answer gets NO stats, so when unsure prefer data. Unit-tested. |
| `utils/gazette.py` | Pure: the daily Gazette. Which runs make it (milestones before everything else), the wording, the main chat summary's instructions and `parse_talk`, which drops items about people who didn't speak and quotes nobody typed. `number_ones` lists the boards whose current #1 is one of the day's runs, by player. `charts.render_gazette` draws up to three landscape pages (scores, number ones, chat) at three times 550 x 350, the most Discord shows in chat: anything taller is shrunk until it can't be read. Posted by `personality.run_of_the_day` at 8:30 PM community time (last issue's time in `index_posts['job:gazette']`). Unit-tested. |
| `utils/ranged.py`, `cogs/ranged.py` | The Ranged Enjoyer (3+ ranged runs, kept) and Ranged Connoisseur (most) roles, plus the profile's purist rating. The cog compares roles with the runs every 5 minutes when something changed; it creates the roles if missing and keeps ids + who's been announced in `index_posts['ranged_roles']`. Unit-tested. |
| `utils/champions.py`, `cogs/champions.py` | "{Weapon} Champion" roles: #1 on both the takedown and the kill board of a weapon. Checked against the boards every 5 minutes, read under `_board_lock` so a half-written run can't cost anyone a role. Roles are made when first earned; ids and holders are in `index_posts['champion_roles']`. An empty board (after a reset) is left as it is. Unit-tested. |
| `cogs/ladder.py` | Rank roles: a new bounty completion adds the role for the player's total (`config.PLAYER_TITLES`: Regular at 1, Insider at 2, up to Legend at 6). Only adds, never removes or lowers; completions already dealt with are in `index_posts['rank_roles']`. Guest to Lounger is separate, on the first submission. |
| `utils/grounding.py` | Pure anti-fabrication check: `ungrounded_numbers(reply, context)` flags material numbers the Butler cites that aren't in the context it was given (year-shaped values excluded). Log-only — never rewrites a reply; feeds the fabrication signal in the event log + weekly rollup. Unit-tested. |
| `utils/ranks.py` | Pure rank/title/Hundred-Handed math. Unit-tested. |
| `utils/tilt.py` | Pure lobby-difficulty ladder: raw kill gap to band to tiered valor marks. Single source for the difficulty label and the mark payout, so they cannot drift. Unit-tested. |
| `utils/sides.py` | Pure: which side of the scoreboard the submitter is on. When the reader picked someone else's row (aliases), corrected numbers locate the real one and turn teammates, enemies, totals and difficulty round. Used by finalise (`fix_vision`) and edits (`fix_saved`). Unit-tested. |
| `utils/challenges.py` | Pure parser for bounty special-challenge strings. Unit-tested. |
| `utils/feats.py` | Pure feat/mark derivation (triple, stat feats, tilt valor mark). Shared by the finalise and edit paths. Unit-tested. |
| `utils/boards.py` | Pure board classification — THE single source of truth for which boards are feat/weapon/map/kills, which count toward the board titles (`non_weapon_feat_boards()`), and each board's score unit (`board_unit()`). Route new board-name checks through here, not hand-typed sets. Unit-tested. |
| `utils/goals.py` | Pure "what's next" goal picker across next weapon rank / mastery / Hundred-Handed. Feeds `/next` and the Butler's in-passing goal nudge. Unit-tested. |
| `utils/aggregates.py` | Pure server-wide RANKING engine — THE home for any Butler "who has the most / highest / best X" question. One canonical-identity resolver (`Identity`: IGN variants collapse to one player, displayed under the registry name) + a registry of `AggSpec` records (metric over submissions/players/boards → grouped → ranked → formatted line). Adding a new answerable ranking = ONE `AggSpec` entry; its keywords are exported by `gate_keywords()` and auto-unlock the Butler's data-question gate, so a metric can never be answerable-but-gated (the bug that made "most 100 kill games" deflect). `personality._build_player_stats_ctx` calls `context_block()` once — do NOT add new per-metric injection blocks there; add a spec here. Unit-tested. |
| `utils/butler_tools.py` | The Butler's read-only STATS TOOLSET for function-calling — the Butler CALLS these to fetch exact numbers per question (like the website querying the DB) instead of leaning on the pre-stuffed `player_stats_ctx` blob. Ten tools, each a thin wrapper over already-vetted logic: `query_runs` (the Stats Lab engine `stats_engine`, any metric filtered/grouped/sorted), `rank_leaders` (`aggregates` career/feat leaderboards), `get_player_card` / `get_board` / `list_boards` / `server_overview` (`personality._server_aggregates`), `get_rivalries` / `head_to_head` (`rivalry_service`), `whats_next` (`goals`), `map_participation` (unique-player count + per-weapon breakdown for a map, canonical-identity collapse — answers "how many unique players submitted a <map> run"). `dispatch(name, args)` NEVER raises (returns `{'error':...}`); results are bounded (`_RESULT_CAP=25`, tool payloads truncated). Because every tool calls the existing modules, all domain rules (VIP/resubmit/unlisted exclusion, canonical `Identity`, Score=points, archer/kills-companion board rules) are inherited — do NOT re-implement them here, and do NOT add raw SQL. Imports ONLY utils/config at module top; cog imports are function-local (no circular import). Adding a capability = one tool fn + one `TOOL_SCHEMAS` entry. |
| `utils/archetype.py` | Pure descriptive-playstyle labels from a player's marks distribution: `derive_archetype` (class/weapon → "Knight Main", "Generalist", "Messer Specialist") and `derive_damage_style` (damage type via `config.WEAPON_DAMAGE_TYPES` → "Blunt specialist", "Chop-leaning", "Mixed damage"). Neutral tone. Shown on the registry card (`registry.archetype_label` / `damage_style_label`) and injected into the Butler on data questions (`registry.get_player_descriptors`). Unit-tested. |
| `utils/rivalries.py` | Pure shared-lobby aggregation via a time-window FINGERPRINT (same map + tight time + matching banner totals). NOW THE FALLBACK for legacy rows with no stored roster; the roster engine below is preferred. nemesis/ally, `head_to_head`, pair awards. NO per-game win/loss. Unit-tested. |
| `utils/roster.py` | Pure ROSTER-based rivalry engine — the accurate successor. Every scoreboard lists everyone in the lobby; the vision parser now keeps those NAMES per side. Matches them to registered players (`normalize_name` + OCR-confusable-fold + fuzzy, unregistered = anonymous), then derives nemesis (enemy side) / ally (team side) / `head_to_head` / pair awards from ground-truth membership — one screenshot, no time window, and a rival shows up even if they never submit. Unit-tested. |
| `utils/rivalry_service.py` | Async orchestration: prefers `utils.roster` when ANY submission has a stored roster (`has_roster_coverage`), else falls back to `utils.rivalries`. Fetches submissions + rosters + name→id map, runs the pure engines off the event loop. All rivalry callers (wrapped, statscape, `/versus`, Butler, superlatives) go through here — do NOT call the pure engines directly. |
| `utils/profile.py` | Pure aggregations for the web player profile (`GET /lab/profile?p=`): career averages, lounge percentiles (canonical `Identity`, min 5 runs), per-weapon usage, per-map records, recent form, activity calendar + streak, chivgamis minted. Resubmit/Unlisted excluded. The async assembly is `registry.build_profile_payload`, which reuses the card's own helpers (`_feats_of_legend_items`, `get_legendary_games_items`, placements, PBs, bounties, titles) so the web profile and Discord card can't drift. No raw discord ids in the payload. Unit-tested. |
| `utils/board_reset.py` | Pure rules for `/reset_boards`: which boards empty (`resets()`), which runs compete since the last reset, and the merged all-time set. Unit-tested; the whole flow is tested on Postgres in `tests/postgres/test_reset_boards_db.py`. |
| `utils/wrapped.py` | Pure season-recap + superlatives aggregation (`/wrapped`, `/superlatives`). Unit-tested. |
| `utils/validation.py` | Pure impossible-submission guard — rejects contradictory data (e.g. Agatha on Askandir) while passing incomplete data. Unit-tested. |
| `utils/charts.py` | Themed matplotlib charts, rendered off the event loop via `render_async`: tilt ladder, weapon-lethality charge, `/explore` breakdown and trend lines, macro season graphs. |
| `cogs/submissions.py` | The submission pipeline: on_message trigger, vision, confirm UI views, finalise worker, reactions/blurb (incl. the lethality percentile and lobby-difficulty marker), background updates. Also the edit flow and the isolated Peasant Run flow. |
| `cogs/recovery.py` | Restart-proofing for submissions: buttons that outlive a restart, prompts for scorecards posted while down, and the repair loop for half-finished runs. |
| `cogs/leaderboards.py` | Board rendering/updating, ledger entrance, forum indexes, monthly/all-time boards, ratings, the Peasant board, the **Score** board (highest match points, one row/player, top-50, `/setup_score_board`), `/top`, `/refresh*`, `/rebuild_boards`, `/remove_board_score`. Imports `_FEAT_BOARD_NAMES` from `utils/boards`. |
| `cogs/registry.py` | Registry cards (per-player forum threads), mark calculation (incl. difficulty valor + High Score + Score marks), `/playerstats`, `/refreshcard`, `/versus` (head-to-head), `/next` (goal nudge), legacy imports. |
| `cogs/bounty.py` | Monthly bounty: progress tracking, forum cards, completion, `/bounty_*` commands. |
| `cogs/favourites.py` | Season board (`calculate_butler_stats`), title roles (Most Dominant / Warlord), seasons + Hall of Fame (GP champion or per-category winners, per `config.SEASON_GP_CHAMPION`), the combined All-Time Titles board (`/setup_titles_board`, `refresh_all_time_titles_board`), `/report`, `/standings`, `/season`, `/titles`. |
| `cogs/personality.py` | Butler AI chat (on_message, with lore injection), task loops (polls, digest, dry-spell, daily cycle), `/explore`, `/tilt_stats`, `/serverstats`, `/help`, bounty channel placeholders. |
| `cogs/admin.py` | Mod tooling: `/remove_submission`, `/unlist_submission`, backups, rules posts, `/award_marks`, `/set_feat_count`. |
| `cogs/kofi.py` | Ko-fi donations: webhook handler (route lives in bot.py), dashboard embed. |
| `schema.sql` | Canonical table definitions. Post-launch columns/tables are added by `_ensure_schema` in db.py. |
| `tests/` | Pure-logic tests (`pytest -q`): parsing, ranks, tilt, feats, challenges, config integrity, boards, goals, rivalries, wrapped, validation, archetype, aggregates, plus `test_regressions.py` (bugs that shipped — Score-as-TD, kills-companion, feat/archer classification), `test_grounding.py` (anti-fabrication) and `test_md_safe.py` (link-injection). Tests import only `utils/*` + `config` (never cogs — CI installs just pytest+dotenv). Eval methodology + the LLM-behavioural layer live in `docs/EVALS.md`. |
| `tests/integration/` | Cog-level tests (19) that drive real cog logic against an in-memory `FakeDB` (`conftest.py` monkeypatches `utils.db` reads; `make_sub` builds legacy submission rows; sync tests via `asyncio.run`). These reach the mark/board/context logic the pure tests can't. The whole package `importorskip`s discord + asyncpg, so the pure-unit CI skips it and `pytest -q` stays green there; a full env runs all 124. `test_marks_integration` locks mark calc (base/feat-stack/Score-vs-High-Score/valor/canonical/pacifist/VIP); `test_titles_integration` locks the title/board-count math (`_calculate_butler_stats_uncached`) — Kills companions not double-counted (the "81 boards" regression), map vs weapon vs feat bucketing, Weapons Master min-9 threshold; `test_butler_ctx_integration` locks the Butler context bound (`_build_player_stats_ctx`) — standings pinned at 20 entries however many boards a player holds, so the ~8k-char balloon that made the model deflect cannot return. |

## What happens on a submission (the hot path)

1. `SubmissionsCog.on_message`: image in the submissions channel produces a "Scorecard detected" prompt with a Submit button.
2. Button click: Gemini vision reads the screenshot (`vision_parse_scorecard` in helpers, run in a thread). Caption keywords fill gaps. Player confirms/fixes via select views.
3. `finalise_submission` puts the run on a per-guild asyncio queue; `_do_finalise_submission` then does:
   instant reactions (cigar first), stickers, dedup check, DB insert (`log_submission`),
   the summary blurb reply with an Edit button,
   then a detached `_bg_tasks` (120s cap): board updates (under `_BOARD_LOCK`), Hundred-Handed tracking, bounty progress, butler personality hooks, registry card refresh, archive row, milestones, season board + title roles.
4. Edits (`_apply_edit`) rewrite the DB row, wipe and rebuild the affected boards, refresh the card, and rebuild the blurb.

## Startup reconcile (self-heal after an interrupted deploy)

The DB insert (`log_submission`) happens BEFORE the blurb posts, and the derived
work (bounty credit, board placement) runs AFTER it in detached tasks. A restart, or the
120s cap on `_bg_tasks`, can leave the run ROW saved but its credit missing. The healers:

- `submissions.finished` is FALSE from the insert until boards, card and post are done (set in
  `_bg_tasks` once everything belonging to THAT run is finished; also FALSE while an edit runs).
  `RecoveryCog._repair_loop` (every 2 min) finishes any run left FALSE for 4+ minutes by
  running it through `_apply_edit` with `ev.repair = True`. If you add a per-run step to
  `_bg_tasks`, put it before the `set_submission_finished` call and make `_apply_edit_inner`
  redo it. `_inflight_rows` keeps repair off runs this process is still working on.
- Submit / Dismiss / Edit buttons have fixed custom_ids (`run:*`). The live view answers while
  it exists; after a restart `recovery.RunButtons` rebuilds the state. Don't change the ids.
- During a deploy the old and new copies are BOTH connected and both get every event. Once
  shutting down, the old one drops new messages and commands (`ButlerBot.dispatch`).
- `index_posts['submit_watermark']` = last scorecard prompted; on_ready prompts newer ones.
- `BountyCog._credit_heal` (every 5 min) calls `bounty.heal_missed_credits`: first pass after
  boot looks back 48h, later ones 2h. TOP-UP ONLY to the recount from submissions, then runs
  `finalize_bounty_completion`, so a healed player gets the completion, GP and ping. It ignores
  runs under `HEAL_SETTLE_MINUTES` old and skips a pass while `_bg_task_refs` is non-empty, or
  a run still being credited would count twice. A mod's negative `/bounty_credit` on a real
  recent run is topped back up: use `/remove_submission` instead.
- Discord caps edits to older messages. `max_ratelimit_timeout=60` (bot.py) makes a long wait
  raise `discord.RateLimited` instead of sleeping while holding `_BOARD_LOCK`; refused boards
  are redrawn later (`leaderboards.repaint_rate_limited`). `tasks.loop(hours=24)` also fires on
  every boot, so gate heavy daily jobs with `helpers.daily_job_due`.
- Use `helpers.run_capped` over `asyncio.wait_for` for long jobs: its error says where it stuck.
- All bounty writers hold `_BOUNTY_LOCK` (not re-entrant; `_..._unlocked` = caller holds it).
- `update_bounty` starts at the TOP of `_bg_tasks` as its own task. Don't move it behind the
  board work: waiting on `_BOARD_LOCK` is what used to eat the cap and lose the credit.
- `_graceful_shutdown` waits up to 30s for `_bg_task_refs`. Railway kills at 0s by default,
  so `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` must be set (45) for that to work.
- `_startup_board_reconcile` — one-shot on boot, last ~20 minutes: reruns the additive `rebuild_boards_locked`
  (the `/rebuild_boards` engine, keep-higher merge so legacy entries survive and correct
  boards are skipped) on ONLY the boards recent runs touched, then `reseed_feat_boards_for_run`
  (dedup by message link) for the unlimited feat boards. Takes `_board_lock()` in short turns, never for the whole job. Covers
  weapon / map / weapon-kills + 100 Kills / 200 Takedowns / Triple / Flawless. Does NOT
  cover the niche boards (Score, TUFF, Hybrid, Pacifist, Mallet, Knife, Healing) — a
  resubmit or manual `/rebuild_boards` still heals those.

All are idempotent: re-running over already-correct data is a
no-op, so they can never overwrite or double-count. Real heals log a `reconcile` event
(visible in `/logs`) and print `[RECONCILE] ...` lines. Recent-row fetches:
`db.get_recent_submitter_ids` / `db.get_recent_submissions`.

## Row shapes (legacy Sheets format, lists of strings)

`utils/db.py` returns rows as lists of strings (a holdover from the Google
Sheets era). Cogs index into them positionally. Key maps:

- submissions: 0 submitted_at · 1 player_name · 2 discord_id · 3 weapon · 4 subclass · 5 map · 6 faction · 7 takedowns · 8 kills · 9 deaths · 10 vip("Yes"/"No") · 11 feats · 12 message_link · 13 lobby_rank · 14 lobby_size · 15 kills_rank · 16 team_rank · 17 team_size · 18 total_lobby_kills · 19 team_td_ratio · 20 team_kill_share · 21 team_td_share · 22 second_place_td · 23 id · 24 score · 25 team_total_kills · 26 enemy_total_kills
- leaderboard_data: 0 board_name · 1 player_name · 2 discord_id · 3 score · 4 message_link · 5 weapon
- players: 0 discord_id · 1 player_name · 2 forum_thread_id · 3 total_marks · 4 submission_count · 5 last_submission · 6 weapon_marks · 7 class_marks · 8-10 manual feat-count overrides (None = auto)
- peasant_runs (own table, not leaderboard_data): player_name, discord_id, map, faction, score, takedowns, kills, deaths, message_link. One highscore row per player per map.
- peasant_board (pointer, single row id=1): channel_id, message_id for the posted board message.
- titles_board (pointer, single row id=1): channel_id, message_id for the combined All-Time Titles board (Grand Marshal / Weapons Master / Campaign Master rankings). Refreshed on `/refresh_report` or `/refresh_titles_board`; no longer shown in the monthly report.

## Conventions and gotchas

- Never `import bot` from a cog. bot.py runs as `__main__`; importing it
  re-executes the file under a second module name (second Bot instance, separate
  globals). Shared state lives in `utils/helpers.py`. Web routes must be
  registered in bot.py before the aiohttp site starts (the router freezes).
- Timestamps are naive UTC. DB columns are `TIMESTAMP` (no tz); asyncpg
  rejects tz-aware datetimes. Use `datetime.now(timezone.utc).replace(tzinfo=None)`.
- The `feats` column is also a tag bag. Besides real feats (100 Kills,
  200 Takedowns, Triple, Flawless, Predator, High Score, etc.) it can carry:
  - `Resubmit`: an old run re-uploaded. Excluded from weekly stats, bounty, ratings.
  - `Unlisted`: mod-toggled via `/unlist_submission`. Excluded from ALL boards,
    records, rebuilds, backfills, and ratings, but still counts for marks + bounty.
- Board classification is single-sourced in `utils/boards.py` (feat set, weapon vs
  map vs kills, which count toward titles, score units). NEVER re-type a feat-board
  set inline — a stale copy is exactly how the Score board nearly got wiped on season
  reset and inflated the Weapons Master title. Route new checks through `utils/boards`.
- A weapon's Highest-Kills companion board (`"{Weapon} Kills"`) DOES count as its own
  weapon board for the titles (policy change; Weapons Master now needs 18 boards, Grand
  Marshal 30). MAP kills boards and archer Kills boards still don't. The rule lives in
  `favourites._calculate_butler_stats_uncached` and is locked by `test_titles_integration`.
- Archer/ranged weapons (Bow, War Bow, Crossbow, Siege Crossbow, Javelin, Throwing Axe)
  are excluded BY POLICY from the melee titles (Weapons Master / Grand Marshal) —
  `utils.boards.is_archer_weapon()` (derived from `REGISTRY_CLASS_MAP['Archer']`), gated
  in `favourites._calculate_butler_stats_uncached`. The ranged boards still rank on their
  own; they just don't count toward those titles or their board denominators.
- Map kills are NOT a separate board — they render as a section INSIDE the map embed,
  right under the takedowns list and before Kill Share/Warlord. `_map_kills_ranking`
  computes top-10 by best kills per player for that `"{Map} - {Faction}"` live from
  submissions (VIP included, unlisted excluded), threaded through `_rated_embeds` →
  `format_leaderboard_embeds` → `_append_rating_fields` as `kills_rows`. Because those
  sections are LIVE-computed on render, but `update_leaderboards`'s per-board loop only
  re-renders the map board when a run's TAKEDOWNS move the TD ranking, a kills-only record
  used to leave the Kills/Kill Share/Warlord sections stale ("map kill record didn't
  update", recurring). Fixed by a forced `_render_board(map_lb_name)` after the loop
  whenever the loop didn't already render it (`_map_rendered` flag) — do NOT remove it. (An earlier
  separate-board approach was reverted; `/remove_map_kills_boards` cleans up any stray
  `map_kills` boards a prior `/setup_map_kills_boards` run created. `_classify_board`
  still recognises `map_kills` so those strays are found and stay out of the Campaign
  Master count.)
- The **Score** board (`Score`) ranks the highest scoreboard POINTS in a single match,
  one row per player, capped at top-50, +1 mark on board movement (like High Score).
  It is a feat board; its value is POINTS, never takedowns.
- Season display is switched by `config.SEASON_GP_CHAMPION` (default True), read everywhere
  via `getattr(config, 'SEASON_GP_CHAMPION', True)`. ON = the aggregate Grand-Prix points
  champion + standings show across `/standings`, `/season` (with the rendered card), the
  monthly report, the Hall of Fame season embed + index, the registry card season line, and
  the Butler's season context; GP = top-5 per category (5/4/3/2/1) + featured picks (3/1) +
  bounty race, summed in `favourites.season_total` / `compute_season_standings`. OFF = no
  overall champion; each of the five categories (Kill Share, Warlord, Total Tally, Most
  Kills, Highest Takedowns) stands alone and the Hall of Fame records the category champions
  (`/standings` = category leaders, `/season` = your per-category placements). Every season
  display site carries BOTH branches — keep them both working when you touch season display,
  and never delete the GP engine, it feeds the ON path. The **Most Dominant** / **Warlord**
  ROLES are separate season titles (Dominance = harmonic mean of Kill Share + Warlord;
  Warlord = TD ÷ team kills) and exist in either mode.
- Board names: weapon boards are the weapon name; map boards are
  `"{Map} - {Faction}"`; feat boards are `100 Kills`, `200 Takedowns`, `Triple`,
  `TUFF`, `Flawless`, `Mallet`, `Knife`, `Healing Horn`, `Healing Banner`, `Pacifist`,
  `Hybrid`, `Score`.
  Feat boards are per-run ("unlimited") except Mallet/Knife/Healing Horn/Healing Banner
  (personal-best). Flawless is unlimited (every no-death run stacks, ranked by TD); the
  player card counts it ×N like 100 Kills. Healing Horn and Healing Banner also accept manual submissions:
  a HEALING-popup screenshot captioned "horn"/"banner" opens a score modal
  (submissions.py HealingScoreView, leaderboards.py submit_manual_pb_score).
  Weapon/map boards are top-10. VIP runs are excluded from weapon boards.
- Hot paths use targeted queries (`get_leaderboard_by_board`,
  `get_submissions_by_player`, SQL MAX/COUNT). Don't "simplify" them into
  `get_all_*` scans. The TTL cache in db.py (5s) collapses bursts; cached lists
  are shared references, treat them as read-only.
- `_BOARD_LOCK` (submissions.py) serialises all board read-modify-writes. It guards DATA only.
  Never draw while holding it: `_render_board` just queues the board, and workers draw it later
  from the saved rows (`_draw_board`, one draw per thread at a time via `_draw_lock`). Drawing
  under the lock is what made submissions time out and lose bounty lines. Don't call
  `_draw_board` directly, and never take `_BOARD_LOCK` while holding a draw lock.
- New DB writers on a cached table: decorate with `@_invalidates('table')` (db.py) so the
  cache and `data_version` are bumped AFTER the write too, not just before it.
- Backups: `tools/restore_backup.py <file>` checks one; `--into <url>` restores it into a
  new, empty database.
- All DDL lives in `_ensure_schema`/`_ensure_indexes` (db.py), run once at
  startup. Never put ALTER/CREATE in per-call functions.
- Command sync happens once, on the first `on_ready` (guild-scoped).
  New/changed slash commands appear after deploy; clients may need Ctrl+R.
- Pacifist runs (0 kills, 10 or fewer TD) earn no weapon marks and only land on
  the Pacifist board (ranked by scoreboard score, one row per player).
- Vision name hints: stored IGNs (players.igns) plus the Discord display name are
  passed to Gemini; new IGNs are auto-learned unless they belong to another player.
- Registry cards are edited in place, never recreated. Thread IDs are
  referenced from blurbs and indexes.
- Lobby difficulty: `utils/tilt.py` grades the raw kill gap (submissions
  columns 25/26, `team_total_kills` vs `enemy_total_kills`, signed from the
  player's OWN side, positive = your team outkilled them) into 7 bands. Graded
  the same for attack and defence, no role correction: Chiv is imbalanced by
  design, so we show the honest gap. The hard tail (your team outkilled) pays
  tiered valor marks, Slightly Uphill +1 / Outmatched +2 / Brutal +3, written as
  a tag (`Uphill`/`Outmatched`/`Brutal`) on the feats column so the mark math and
  edits see it. `adjusted()` is a 0-baseline pass-through kept for option value.
  `/tilt_stats` and `/explore` surface the distribution.
- Rivalries (nemesis/ally/`/versus`/pair awards) are ROSTER-based: the vision parser
  reads every scoreboard row and now returns `team_names`/`enemy_names` alongside the
  stat arrays it already extracted; the finalise path stores them in `submission_rosters`
  (side='team'=ally / 'enemy'=opponent). `utils.roster` matches names to registered
  players and derives exact rivalries; `utils.rivalry_service` picks it over the legacy
  time-window `utils.rivalries` whenever a roster exists. Route new rivalry reads through
  `rivalry_service`, never the pure engine, so the fallback stays automatic. Names are the
  ONE field where OCR noise matters, so the matcher folds look-alikes (1/l, 0/O, 5/S) and
  fuzzy-matches; an unregistered name stays anonymous and is skipped (never a false rival).
- Peasant board: an isolated highscore board for the Coxwell / Bridgetown Agatha
  peasant stage. It has its OWN tables (`peasant_runs` + the `peasant_board`
  pointer) and its own submit flow, and is deliberately NOT a `leaderboard_data`
  record, so generic board machinery never touches it. It bypasses weapon/class
  marks entirely. `/setup_peasant_board` posts it in the current thread.
- Weapon lethality: the blurb shows a green weapon-silhouette charge and a
  "top X% on {weapon}" percentile (`get_weapon_lethality_percentile`). The
  thumbnail PNG is uploaded to `LETHALITY_STASH_CHANNEL_ID` and referenced by its
  URL, because attachment:// thumbnails detach into standalone images on an
  edited blurb. Do NOT bulk-delete stash-channel images: it breaks old thumbnails.
- Public website (`web/*.html`, served by bot.py): `/` home, `/hof` (live season card has
  `id="current"`, the nav's "Current Season" target), `/players` directory (`/players/data`),
  `/player/<name>` profile (data from `/lab/profile`, rivals lazy from `/lab/profile/rivals`),
  `/lab`, `/chivgami`, `/join`. The nav markup is repeated in each page (Stats Lab is a
  dropdown holding Lab + Chivgami); its dropdown styles live in `assets/nav.css`, so a nav
  change means editing every page's `<nav class="clnav">`. Player names site-wide link to
  `/player/<name>` (in lab.html always through `plink()`; `profile.name_links` maps old board names to
  the registry name). The Lab's old player cards (`?card=`, `view=players`, `/lab/card`) are gone and
  redirect. The profile's stat tiles link to `/lab?view=ranking&stat=..&hl=<name>`, whose
  averages (`rkAverage` in lab.html) must keep the same formulas, rounding and min-run rule as
  `utils/profile.py`, or the tile and the ranking disagree. The heavy JSON routes are wrapped in `_swr` (bot.py): visitors get the
  last built copy at once and a rebuild runs behind them; `_warm_web` pre-builds the main
  four after boot. Browsers keep `/assets/*?v=N` for a week, so BUMP `v` when you edit
  `motion.css`, `motion.js` or `nav.css`.
- `/reset_boards` (about once a year) moves weapon / map / Kills / Score rows from
  `leaderboard_data` to `leaderboard_archive` and saves the web payload in `board_archives`.
  So: rank the CURRENT placement boards from `db.get_board_submissions()` (runs since the last
  reset), never `get_all_submissions()`, or old runs refill them. Career numbers (marks, PBs)
  read live + archived rows (`registry._career_board_rows` / `db.get_career_board_rows`).
  Feat boards never reset. Reset boards show their year at the top (`board_reset.board_year`) and
  the all-time record at the bottom (`leaderboards._add_year_and_record`), which links to
  `/lab?view=..&board=..&set=All-time`.
- Profile and Stats Lab averages/ranks leave VIP runs out; totals, records and run counts keep them.
- Lounge ranks need `profile.RANK_MIN_RUNS` non-VIP runs (20); `RK_MIN` in lab.html is the same number.
- Title holders (Grand Marshal / Weapons Master / Campaign Master) and board counts come
  ONLY from `favourites.calculate_butler_stats`. The card and `/playerstats` once re-derived
  them with their own rules and showed the titles on the wrong player.
- Parse submission timestamps with `utils.parsing.utc_ts` (cached), not `strptime`, in any
  loop over all runs.
- Butler lore: `lore/chiv2_lore.md` holds the Chiv 2 faction and world lore; it is
  injected into the Butler chat context on relevant keywords (`personality.py`
  `_lore_context`), not held permanently in the system prompt.
- Butler chat context (`player_stats_ctx`) must stay BOUNDED. The model runs at
  `reasoning_effort='none'` with a small budget; a heavy player's data (e.g. 77
  boards, 40 weapons) once ballooned the prompt to ~8k chars and the model deflected
  ("I don't have your data") even though everything was present. Any per-weapon or
  per-board list injected here must be CAPPED (standings top-20) and/or GATED to the
  relevant question (per-weapon TDs → TD questions; per-weapon ratings → rating
  questions). Match a player's board rows on EITHER discord_id OR name (a stale
  non-blank id or a name variant will otherwise miss their own boards).
- The Butler's instructions are `lore/butler_prompt.md`, plain text so they can be edited without
  touching code. Keep them short: the previous set (`butler_prompt_old.md`, used when the env var
  `BUTLER_PROMPT=old`) grew to 7,000 tokens of rules that contradicted each other. Don't add example
  replies, he copies them.
- Feedback: a reply marked EYEBALL, or one that promises to tell the Manager, posts the player's
  message to the feedback channel (`PersonalityCog._post_feedback`, one per player per 10 minutes).
- No stats tool covers the season, titles or bounty, so for `intent.is_seasonal` questions the tool
  prompt also carries the built context.
- Butler stats answers now run on TWO paths, tool-first with a context fallback.
  A data question (`_looks_like_data_question`) first tries `helpers.butler_answer_with_tools`,
  which hands the model the `utils/butler_tools.py` toolset and lets it CALL tools to
  fetch exact numbers (the fix for the endless "add another context block and hope the
  model reads it" churn — e.g. missing match-points, only-the-#1-map). If the tool path
  returns '' (import/API blip) it falls straight through to the classic
  `_build_player_stats_ctx` + `butler_complete` path, so it can never do worse than the
  old behaviour. To make a new kind of question answerable, ADD A TOOL in
  `utils/butler_tools.py` (fn + `TOOL_SCHEMAS` entry) — do NOT go back to hand-adding
  per-metric injection blocks in `_build_player_stats_ctx`. The tool path logs usage under
  `purpose='chat_data_tools'` on the `/dev` dashboard; the loop is bounded
  (`max_rounds`, `_RESULT_CAP`, truncated payloads) and every tool is read-only. The old
  context path is kept as the fallback for now; retire parts of it only once the tool path
  is proven in production.

## Environment variables

`DISCORD_TOKEN` (required) · `DATABASE_URL` (Postgres; bot runs without it but
most features need it) · `OPENAI_API_KEY` (Butler chat, GPT-5.6 Luna; optional,
quips fall back) · `GOOGLE_AI_API_KEY` (vision; optional, manual entry fallback) ·
`KOFI_TOKEN` (webhook verification; optional) · `EXPORT_TOKEN` (bearer token for
the read-only `GET /export/submissions` cursor export; endpoint off when unset) ·
`ANALYTICS_TOKEN` (URL token gating the private `/traffic` dashboard AND the consolidated
`/dev` developer dashboard — AI usage/cost, traffic, bot health — plus their `/data`
endpoints; all off when unset. The `_traffic_logger` middleware still counts page views
into `page_views` and AI calls are still logged into `ai_usage` regardless) · `ANALYTICS_SALT`
(optional; salts the daily-rotating visitor hash, falls back to `LAB_ID_SALT` then a constant) ·
`LETHALITY_STASH_CHANNEL_ID` (channel that hosts the blurb lethality thumbnails;
falls back to a hardcoded default) · `PORT` (healthcheck, default 8080) ·
`LAB_BASE_URL` (public base URL of the bot's web server, e.g. the Railway domain;
needed for the Stats Lab / Hall of Fame links — the `/correlate` "Open in Stats Lab"
button and `/setup_hall_of_fame` only build a link when this is set). `LAB_SECRET`
is retired from the serving path: the web pages (`/lab`, `/hof`) are PUBLIC now
(read-only community stats already visible on the boards), one model for both. The
signed-token module (`utils/lab_auth.py`) and its tests are kept in case a surface
ever needs re-gating, but nothing live verifies a token.

## Deploy & ops

- Railway auto-deploys `main`. Healthcheck `GET /` returns 503 once the gateway
  is dead (post-first-ready), so Railway restarts a zombied bot.
- SIGTERM: drain in-flight submissions (counter in utils/helpers), then close.
- Login 429: 15-minute backoff to avoid Cloudflare bans on crash-loops.
- Daily gzip DB backup to the nerve-centre channel (`/backup_now` to force).
- Errors surface to the nerve-centre channel via `nerve_alert` (10-min dedup).

## Where to look when something's wrong

See `docs/TROUBLESHOOTING.md` for the symptom-to-fix table, and
`ADMIN_COMMANDS.md` for the full mod command list.

## Writing style

House rule, straight from the Butler's own system prompt: no em dashes in the
Butler's own generated output (chat replies, blurbs, quips). Use a comma, colon,
or period. This rule is about the Butler's voice; existing code comments and
docs are not held to it, so do not churn the codebase to strip them.

Interface copy (panels, page intros, footers, captions) is not the Butler: plain and short,
say what the thing is and stop. No slogans or filler ("always up to date", "live from the
records", "the front door"), no decorative emoji or arrows.
