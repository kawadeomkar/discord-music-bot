# Archive: leaderboard and analytics

`-leaderboard` and `-analytics` read this server's long-term play archive in Postgres.
With the archive off (the default, and a plain `vmb up`) each answers with one orange line
saying the host has not enabled it. With it on (`vmb up --archive`), `-leaderboard` posts a
gold "🏆 Leaderboard" embed of the top 10 listeners and top 10 songs by time listened, all
time or the last N days. `-analytics` posts a "📊 Analytics" card with totals, top lists
and a chart image, over the last 7, 30, 90 or 365 complete UTC days, so today never
counts. A song is archived when it ends: naturally, by `-skip`, `-jump` or `-stop`.

## Sub-features

- `archive-off`: both commands refuse with the disabled notice, whatever `--days` says.
- `lb-board`: top listeners and top songs, ranked by time listened, with play counts.
- `lb-window`: `--days N` from 1 to 3650; omitted or 0 means all time; the title names the
  period.
- `lb-refuse-range`: `--days` outside 0..3650 gets a red refusal.
- `lb-empty`: nothing archived in the window.
- `an-window`: `--days 7|30|90|365`, default 30; 365 is bucketed by week.
- `an-refuse-days`: any other `--days` gets a red refusal.
- `an-empty`: no plays in the complete days before today.
- `an-card`: totals, top lists and the chart attached as `analytics.png`.
- `an-cooldown`: one `-analytics` per 30s per server.
- `flag-error`: a `--days` that is not a number gets "Invalid flags: …".

## How to get to it (user POV)

- Type `-leaderboard`, `-lb` or `-top`, optionally with `--days N`. No voice needed.
- Type `-analytics` or `-an`, optionally with `--days 7|30|90|365`. No voice needed.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`. The user is in voice only for "Make three plays".
- Archive-off steps: a plain `$V up`. `$V logs 200` shows "History archive disabled".
- Archive-on steps: `$V up --archive`, with `vmb-pg-<run id>` listed in `docker ps` and
  `$V doctor` passing its archive checks. Within ~10s `$V logs 200` shows "History archive
  probe: Postgres answered, the archive is live", and `$V pg 'select count(*) from
  play_history'` prints `0`.
- The dev bot has Attach Files in the text channel; the chart needs it.
- `$V snap archive-before`.

- **Leaderboard, archive off.** Type `-leaderboard`. An orange embed reads "This server's
  host has not enabled the long-term play archive, so there is no leaderboard data." Type
  `-lb --days 9999`. The same line comes back: the archive check runs first.
- **Analytics, archive off.** Type `-analytics`. An orange embed reads "This server's host
  has not enabled the long-term play archive, so there is nothing to chart." Type
  `-an --days 14` at once. The same line comes back and there is no cooldown reply.
  `$V redis EXISTS history:outbox` prints `0`.
- **Bad flag.** Type `-lb --days soon`. A red embed reads "Invalid flags: Could not convert
  to 'int' for flag 'days'". Then `$V down` and `$V up --archive`.
- **Empty archive, leaderboard.** Before any play, type `-lb --days 7`: orange "Nothing has
  been archived in the last 7 days — play something first!" Type `-lb --days 4000`: red
  "--days must be between 1 and 3650. Omit it, or pass 0, for all-time." Do not type a bare
  `-lb` yet: its empty answer is cached for 60s.
- **Empty window, analytics.** Type `-an --days 7`. An orange embed reads "Nothing has been
  archived in the 7 complete days before today — play something first! …". Type `-an`
  again within 30s: "`analytics` is on cooldown — try again in Ns." Wait 30s, then type
  `-an --days 14`. A red embed reads "--days must be one of: 7, 30, 90, 365. Omit it for the
  default of 30."
- **Make three plays.** With the user in voice, type `-play never gonna give you up`, then
  `-p take on me`, then `-p darude sandstorm`. About 15s after the first Now Playing card,
  type `-skip`; about 15s later `-skip` again; about 15s after that `-stop`. Each ends a
  song, which records it.
- **Wait for the drainer.** Poll the archive row count every 1s, up to 35s, until it
  reaches 3: `$V pg 'select count(*) from play_history'`. Then `$V redis XLEN
  history:outbox` prints `0`.
- **Leaderboard filled.** Type `-lb`.
  - A gold embed is titled "Leaderboard — all time".
  - "Top listeners" reads "1. @<user> — M:SS listened · 3 songs".
  - "Top songs" has three rows, each "<n>. <title> <source> — M:SS listened · 1 play ·
    track M:SS · via search", where `<source>` is "youtube.com". Square brackets in a title
    show as parentheses.
  - The footer reads "Totals cover songs saved to this server's long-term archive."
  - Cross-check with `$V pg 'select requester_id, count(*), sum(played_secs) from
    play_history group by 1'`.
  - `-lb --days 1` is titled "Leaderboard — last 1 day" with the same rows.
- **Analytics stays empty today.** Type `-an --days 7` (at least 30s after the last
  `-an`). The "7 complete days before today" notice comes back: the plays are today's,
  which the window leaves out.
- **Analytics card.** Reachable only when the plays ended before 00:00 UTC and it is now
  later; otherwise report `an-card` as not reachable in a same-day run. Do not seed
  Postgres to fake it.
- **Proof.** Screenshots of each reply. `$V snap archive-after`. The `$V pg` count and
  group-by output, plus `$V logs 200 | grep 'archive is live'`, saved in the evidence dir.

## Gotchas

- `-analytics` never counts today: its window ends at today's UTC midnight.
- Leaderboard answers are cached for 60s, empty ones included (`leaderboard:v2:<G>:<days>:10`).
  Empty analytics answers are cached until UTC midnight. A query run too early pins the
  empty reply.
- `-an` with an unparsable `--days` burns the 30s cooldown, so do the bad-flag step with
  `-lb`.
- `--days=7` (with an `=`) is silently ignored: `-lb` shows all time and `-an` shows 30
  days. Read the period in the title.
- A song is archived only when it ends. A song still playing is not in Postgres yet.
- If a song is playing, the Now Playing block rides above the reply. Assert on the last
  `article`.
- If the database is unmigrated or unreachable, the reply is red "Leaderboard unavailable"
  or "Analytics unavailable" with a trace footer, and about a minute after start the log
  has "HISTORY_ARCHIVE_ENABLED is true but Postgres has not answered in Ns (…)".
