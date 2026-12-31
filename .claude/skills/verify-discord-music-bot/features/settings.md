# Settings

`-settings` shows this server's settings as a card: each value, where it comes from, what
it does and the command that changes it. `-settings <setting>` shows one in full,
`-settings <setting> <value>` changes it, and `-settings <setting> reset` puts it back.
Changing needs Manage Server. `-settings bot` does the same for bot-wide settings, for the
bot's operator only. Every reply is an embed. There are no buttons.

## Sub-features

- `settings-card` / `settings-detail`: the server card and one setting in full.
- `settings-set` / `settings-reset`: a server value stored in `guild:<id>:config`, then
  deleted.
- `settings-refuse`: unknown name (including the retired `timezone`), bad shape, out of
  range, too much, reset without a name, wrong scope.
- `settings-bot`: the operator's card, a write stored in `bot:<app_id>:config` and its
  reset, and `debug-default`, which is never stored.
- `settings-bot-refuse`: a non-operator asking for bot scope.

## How to get to it (user POV)

- Type `-settings`; `-config`, `-cfg` and `-prefs` are the same command.
- `-settings [set] <setting> <value>` (also `<setting>=<value>`), `-settings <setting>
  reset` or `-settings reset <setting>`.
- Put `bot` first for bot scope: `-settings bot ping-deadline 10`.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`. Voice is not needed.
- The user owns the test guild, so Manage Server holds. The operator is the dev
  application's owner, or an Admin/Developer of the team that owns it.
- `$V snap settings-before`. On a fresh `vmb up` it has no `guild:<guild>:config` lines,
  and `$V redis --scan --pattern 'bot:*'` prints nothing.

- **Card.** Type `-settings`. An embed titled "Server settings · <guild name>" opens with
  "Anyone can view these. Changing one needs Manage Server; …". It has fields "Playback",
  "Leaving voice", "Messages" and "Diagnostics", with rows such as "Volume · 100% ·
  default". If the user is the operator, the description ends "`-settings bot` shows
  bot-wide settings." Redis is unchanged.
- **Alias and detail.** Type `-cfg leave-when-idle`. The reply reads "Leave when idle
  (`idle-timeout`; also `idle`, `leave-when-idle`) — How long to stay in voice with nothing
  queued. Current 5:00 (default) · Default 5:00 · Allowed 5:00–30:00 · Applies the next
  time the queue runs empty."
- **Retired timezone.** Type `-settings timezone`. A red embed reads "There's no setting by
  that name. Run `-settings` for the list." Type `-settings volum 80`. It reads "There's no
  setting by that name — did you mean `volume`? Run `-settings` for the list."
- **Refusals that change nothing.** Each reply is red, and `$V state <guild>` shows the
  config unchanged.
  - `-settings volume 150` gets "Volume has to be between 0% and 100%."
  - `-settings leave-when-idle 10` gets "Leave when idle has to be between 5:00 and 30:00.
    … `10` is read as seconds; `10m` is 10 minutes."
  - `-settings debug maybe` gets "Debug footer takes `on` or `off`."
  - `-settings reset` gets "Say which setting to reset, like `-settings volume reset`."
  - `-settings volume 80 please` gets "That's more than `-settings` understands. …"
- **Set a switch.** Type `-settings debug on`. The reply reads "Debug footer is now on for
  this server (was off, the default). …" and ends "Changed by @<you>." The reply carries a
  debug footer. `$V state <guild>`: the config holds `debug_mode 1` and `writer_app_id`.
- **Set a duration.** Type `-settings leave-when-idle 10m`. The reply reads "Leave when idle
  is now 10:00 for this server (was 5:00, the default). …". The config adds
  `idle_timeout_secs 600.0`.
- **Set a percent.** Type `-settings set volume 80`. The reply reads "Volume is now 80% for
  this server (was 100%, the default). It applies two songs from now, since the next one is
  already built. …". The config adds `volume 0.8`, and `guild:<guild>:state` gets `volume
  0.8` too.
- **Card shows them.** Type `-settings`. The rows read "Debug footer · on · set here",
  "Leave when idle · 10:00 · set here" and "Volume · 80% · set here".
- **Reset each.**
  - `-settings debug reset` gets "Debug footer here is back to the bot's default, which is
    off right now. …". That reply has no debug footer.
  - `-settings reset leave-when-idle` gets "Leave when idle is back to the default, 5:00. …"
  - `-settings volume reset` gets "Volume is back to the default, 100%. …"
  - `$V state <guild>`: the config holds only `writer_app_id`, and `:state` has no
    `volume`.
- **Wrong scope.** Type `-settings bot volume`. The reply reads "`volume` is set per server.
  Use `-settings volume` in that server." Type `-settings heartbeat`. An operator gets
  "`heartbeat` is bot-wide. Use `-settings bot heartbeat` to see or change it."
- **Operator gate.** Type `-settings bot`. An operator gets an embed titled "Bot settings"
  with rows such as "Ping deadline · 3s · default" and "Inflight max · 16 · default".
  Anyone else gets a red "Bot-wide settings can only be changed by the bot's operator. Run
  `-settings` for this server's." In that case stop here and report the bot steps
  unverified.
- **Bot seconds.** Type `-settings bot ping-deadline 10`. The reply reads "Ping deadline is
  now 10s for every server (was 3s, the default). It applies from the next -ping. …".
  `$V redis HGETALL bot:<app_id>:config` shows `ping_deadline_secs 10.0`.
- **Bot count.** Type `-settings bot play-inflight-max 8`. The reply reads "Inflight max is
  now 8 for every server (was 16, the default). …". The hash adds `play_inflight_max 8`.
  Type `-settings bot`. The rows read "Ping deadline · 10s · bot owner; default 3s" and
  "Inflight max · 8 · bot owner; default 16".
- **Bot switch, session only.** Type `-settings bot debug-default on`. The reply reads
  "Debug footer is now on by default, for the N server(s) … It lasts until the bot
  restarts, …". The reply carries the debug footer. The bot hash gains no field.
- **Bot resets.** `-settings bot debug-default reset`, `-settings bot ping-deadline reset`
  ("Ping deadline is back to the default, 3s. …") and `-settings bot play-inflight-max
  reset`. Then `$V redis --scan --pattern 'bot:*'` prints nothing.
- **Proof.** Screenshots of each command with its embed. `$V snap settings-after` shows
  `guild:<guild>:config` holding only `writer_app_id`, plus the empty `bot:*` scan.

## Gotchas

- `vmb state` and `vmb snap` read only `guild:<id>:*`. Read bot scope with
  `$V redis HGETALL bot:<app_id>:config`; `$V redis --scan --pattern 'bot:*'` finds the key.
- `writer_app_id` stays after every reset, and no chat command removes it. "Back to start"
  is the starting fields plus that stamp.
- Type `-settings` with no space. `- settings …` is bullet-shaped, and its refusals get no
  reply.
- `just run` loads `.env`. A `DEBUG_MODE` or knob variable set there changes "default" to
  "env" and "(was …, the default)" to "(was …, from `VAR`)". With
  `BOT_SETTINGS_OVERRIDES=ignore`, bot writes are refused.
- The Manage Server refusal cannot be reached from the guild owner's account. It needs a
  second account; report it unverified.
- Overrides survive `vmb restart` because Redis is kept. Reset them before restarting.
