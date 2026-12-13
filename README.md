# claude-watch

A terminal monitor for Claude Code: how long each session's prompt cache stays warm, how much of your plan you have used, and when each sign-in ends.

![claude-watch showing plan usage, sign-in and prompt cache boxes](docs/screenshot.png)

It reads session transcripts from every Claude home (`~/.claude` and each `~/.claude-*` directory), so it covers the desktop app, the CLI and T3 Code's Claude provider. It only reads. It does not change transcripts, settings or requests, and it does not keep the cache warm.

Try it without a Claude install: `claude-watch --demo --watch 30` shows made-up data.

## Install

Requires Python 3.14 or newer. There are no other dependencies.

Homebrew:

```bash
brew install aioue/tap/claude-watch
```

Linux or any other system, with uv or pipx:

```bash
uv tool install git+https://github.com/aioue/claude-watch@v1.1.5
pipx install git+https://github.com/aioue/claude-watch@v1.1.5
```

## Usage

```bash
claude-watch                  # sessions active in the last 2 hours
claude-watch --hours 6        # wider window
claude-watch --watch 30       # live full-screen view; a changed transcript shows within a second, full rescan every 30s
claude-watch --tmux           # one line for a tmux status bar
claude-watch --statusline     # Claude Code statusLine command: captures plan limits, no requests
claude-watch --usage-only     # just the plan usage block
claude-watch --no-auth        # hide the sign-in block
claude-watch --no-usage       # hide the plan usage block
claude-watch --no-mouse       # --watch: ignore clicks, keep the terminal's own drag-to-select
claude-watch --json           # the session tree as JSON
claude-watch --color always   # force colour (auto: terminals only; NO_COLOR disables)
claude-watch --file PATH      # one transcript
claude-watch --projects DIR   # other Claude homes (repeatable)
claude-watch --t3-db PATH     # T3 Code state database (see below)
claude-watch --demo           # made-up data; reads no files, makes no network or subprocess calls
```

### Watch mode

`--watch SECONDS` on a terminal is a live full-screen view (alternate screen, restored on exit, Ctrl-C, SIGTERM and SIGHUP). Every second it checks whether the frame changed and writes only the lines that differ, each erased before it is written (erasing after a full-width line wipes its last cell in xterm, Ghostty and Rex); when nothing differs it writes nothing, so an idle pane costs the terminal almost nothing. The clock and the countdowns show minutes (`5m`, `1h 02m`), and seconds only under a minute, so most seconds change nothing. It redraws in full on a resize, and a key press shows its effect at once. Every second it also stats the transcripts on screen (and each subagent's meta file) and re-reads at once when one changed, so a new turn shows within about a second. A transcript is read incrementally: only the lines added since the last read are parsed (the same holds for the cost calibration), and a file that was replaced or cut short is read again from the start, so a refresh costs milliseconds even for a session of tens of MB. `SECONDS` (at least 5) is the longest gap between full rescans, which also find new sessions and subagents and refresh the T3 titles. No `inotify` or `kqueue`: polling `stat` is cheap and works the same everywhere. Piped, `--watch` prints plain frames and still sends alerts.

| Key | Does |
| --- | --- |
| `q`, `Esc` | quit |
| `r` | re-read transcripts and sign-in now (usage still follows its cache and back-off) |
| `c` | hide or show cold rows (a cold parent stays while a child is warm) |
| `j` / `k`, `↓` / `↑` | move a highlight over the visible rows; it follows the row when the order changes |
| `y` | copy `cd <cwd> && claude --resume <session id>` for the highlighted row; a subagent copies its parent session. The line under the title shows `copied resume command` or `copy failed` |
| `?` | show or hide a longer help line (it lists every key, `U` included) |
| `U` | check for an update and restart into it, the way this copy was installed: Homebrew (`brew update`, then `brew upgrade aioue/tap/claude-watch` when GitHub has a newer release), uv or pipx (reinstall at the newer release's tag), or a git checkout (`git pull --ff-only` when behind and the tree is clean; code on disk that changed since start also counts). The same arguments are used again; on no update the line under the title says why |
| click a `run: ... claude auth login` hint | sign that home in, in a new pane of this terminal (see [Sign-in](#sign-in)) |

A one-line grey key hint sits under the legend. When the pane is short the hint goes first, then cold subagents fold into summary rows, then the legend, then rows are cut. The working directory is the latest `cwd` in the transcript.

### Alerts

In `--watch` (terminal or piped) a desktop notification is sent once per event:

- a warm cache that is expensive to re-warm is about to expire: `--alert-minutes` (default 5) left, and a WARM-UP of at least `--alert-percent` (default 1.0) percent of the session, or at least 50k tokens when there is no percent;
- a cache TTL dropped from 1h to 5m (the `↓5m` marker below).

On a terminal the alert also shows for about 10 seconds as an orange line under the title. `--no-alerts` turns both off.

### tmux status line

`--tmux` prints one line and exits. It uses transcripts within `--hours` and the cached usage file only: no network, no sign-in check, no calibration, no credential read. It shows the soonest warm cache countdown and the Session and Week percent used, in the same colours as the table, using tmux style codes. A usage window that has already reset is left out. The usage numbers are as fresh as the last normal run wrote them, so keep one `--watch` open or run `claude-watch` now and then.

```tmux
# ~/.tmux.conf
set -g status-right '#(claude-watch --tmux)'
set -g status-interval 15
```

tmux runs the command every `status-interval` seconds and it reads transcripts each time (about half a second on a busy day), so keep the interval at 10 or more.

### Claude Code status line (plan usage with no requests)

Claude Code passes the plan limits to its `statusLine` command as JSON on stdin (`rate_limits.five_hour` and `rate_limits.seven_day`, each with `used_percentage` 0 to 100 and `resets_at` in epoch seconds). `--statusline` saves them to `~/.cache/claude-watch/usage.statusline.json` (written atomically; see the multi-account note below), prints one line (soonest cache countdown from the session's own transcript, plus Session and Week percent, in ANSI colour) and exits 0 whatever it was given. Set it in `~/.claude/settings.json`:

```json
{
  "statusLine": { "type": "command", "command": "claude-watch --statusline" }
}
```

While the capture is under 10 minutes old and newer than the last endpoint fetch, the Plan usage box uses it and makes no usage request and no Keychain read. The box note then reads `from Claude Code status line`. Caveats:

- `rate_limits` is present only for Pro, Max and Ultra sign-ins, and only after the first API response of a session. Each window can be missing; a missing window keeps coming from the last endpoint data.
- The status line only runs while Claude Code is active (after a message, `/compact` and so on, or when a window resets), so after about 10 minutes idle the endpoint is asked again.
- The status line has no per-model weekly window, so the Fable row still comes from the endpoint when it is shown.
- A window whose reset time has passed is ignored, as Claude Code itself drops it.
- Claude Code shows whatever the command prints and has one status line, so this replaces an existing `statusLine` command. To keep your own, run both from one script: pipe the JSON to each (`tee`).
- Each Claude account has its own capture, named from the usage cache (`usage.statusline.json` for `~/.claude`, `usage.statusline-<folder>-<hash>.json` for another home set with `CLAUDE_CONFIG_DIR`) and recording which home wrote it. The status line command inherits Claude Code's environment, so it knows the account. Each account's rows use that account's own capture only. Only an unset variable is the default account: the CLI treats any set value, even `~/.claude` or a symlink to it, as a separate sign-in.
- Sessions run through the Claude Agent SDK (T3 Code, for one) never run the `statusLine` command, so an account used only that way has no capture and its numbers come from the endpoint.

## What it shows

The output is a title line (with the usage poll interval on the right, `poll 10m`, or the local time when usage is off) and three rounded boxes: Plan usage, Sign-in and Prompt cache. The width is the terminal's (100 when piped, at least 40) and is read on every redraw, so resizing works. Without colour (`--color never`, `NO_COLOR`, or piped) the layout is the same with ASCII borders, `#` and `.` bars and no escape codes. In `--watch` the terminal tab title shows the soonest warm cache.

### Plan usage

Session and weekly usage, as on the app's usage page: percent used and when each window resets.

- **Every signed-in account** gets its own Plan usage box, in the same format, stacked: claude-watch's own account (its `CLAUDE_CONFIG_DIR`, else `~/.claude`) first, then every other home the Sign-in box shows as signed in. With one account the title is `Plan usage`; with more, each title adds the home as the Sign-in box names it (`Plan usage · ~/.claude-work`). Each account is a separate request with its own token, its own cache file (`usage.json` for `~/.claude`, `usage-<folder>-<hash>.json` for another home) and so its own interval and back-off: one account's 429 never holds back another. A home whose sign-in has expired is not asked. In `--watch` the other accounts are re-read every 15 seconds, not every second. `--json` has a top-level `accounts` list (`home`, `fetched_at`, `source`, `warning`, `windows`); `usage` is the own account. `--tmux` and `--statusline` show the own account only.
- A Fable row (the weekly limit for that model) sits under the session row when the usage response includes it.
- Each window has a bar (20 cells, fewer on narrow screens), the percent used, the reset time and a countdown. Bar and percent are red over 90%, orange over 70%, green otherwise.
- The countdown on weekly rows is red with under 12 hours left and orange with under 2 days.
- **Pace:** once 15 minutes of the 5-hour Session, or 6 hours of a 7-day window, have passed, the row projects the percent used at reset from the time elapsed (`used × window length / elapsed`) and shows `pace 78%` (green under 90, orange up to 100). If the projection passes 100 it shows a red `hits 100% ~05:40`, the time the current rate reaches 100%. Nothing is shown for a window that is unknown, already at 100%, or too young. On a narrow box the countdown is dropped before the pace.
- The top-right note shows when the numbers were fetched and when the next refresh is due, or `from Claude Code status line` and its time when they came from the [status line capture](#claude-code-status-line-plan-usage-with-no-requests).
- Usage refreshes every 10 minutes (`--usage-interval`, else the saved value below; lower values are raised to 300, since the endpoint rate limits hard). A failure keeps the last numbers on screen with a `WARNING` line and pauses new requests. After a rate limit (HTTP 429) the wait starts at 10 minutes (or one interval, when that is longer) and doubles on each consecutive 429 (10 min, 20, 40 ... up to 4 hours), or the `Retry-After` time when that is longer. The count is saved in the usage cache so a restart keeps it, and one successful fetch resets it. Other failures wait one interval. The back-off runs on its own and never waits for you.
- **Long back-offs.** When any account's 429 wait reaches an hour, `--watch` asks on the line under the title whether to ask for usage less often: `~/.claude usage is rate limited, waiting 1h 20m. Ask for usage every 20m instead of 10m? [Y/n/minutes]`. `y` or Enter takes the suggestion (double the interval), digits then Enter take that many minutes, `n` or Esc says no. It asks at most once per interval in a run. An answer takes effect at once and is saved as `usage_interval` (seconds) in `~/.config/claude-watch/config.json` (`$XDG_CONFIG_HOME` if set), which later runs use unless `--usage-interval` is given.
- **Which limit.** The endpoint sends no rate-limit headers. Public reports in [anthropics/claude-code#30930](https://github.com/anthropics/claude-code/issues/30930) and [#31637](https://github.com/anthropics/claude-code/issues/31637) (March 2026, not confirmed by Anthropic) say the limit is per OAuth access token (about 5 requests, then 429; a refreshed token starts afresh), with a stricter bucket for clients that do not send a `claude-code/<version>` User-Agent. claude-watch sends the installed Claude Code's version (from the `claude` link's target, `.../versions/<version>`, else `claude --version` once per run; `claude-code/2.1.290` when neither works); each account has its own token, so asking several accounts does not share a limit.

### Sign-in

One line per Claude home, in the style of `gh auth status`: a tick, the account, plan and when the sign-in ends, or a cross and the command that signs it in. An expired login shows its account and `sign-in expired` with that command. A home that never logged in says `not logged in`.

In `--watch`, clicking a `run: ... claude auth login` hint runs that command (with `CLAUDE_CONFIG_DIR` set for that home, unset for `~/.claude`) from your home directory, in a new pane below claude-watch in the terminal it runs in: a tmux split inside tmux, a Rex block in Rex (`rex run`), an iTerm2 split in iTerm2 and a new window in Terminal.app (both by AppleScript, which macOS asks you to allow once). The pane waits for Enter when the command ends. In any other terminal the command is copied instead. Afterwards that home's sign-in is re-read every 20 seconds (one `claude auth status`) until it is signed in, for up to 10 minutes. Taking clicks means the terminal's plain drag-to-select needs its modifier (Option in iTerm2, Shift in most others); `--no-mouse` turns clicks off.

**Duplicate sign-ins.** The browser decides which account a login takes: when it is already signed in to claude.ai, the login gets that account, whatever home it was for. claude-watch guards against two homes ending up on one account (same email and organisation):

- It remembers which account each home was signed in to (`~/.cache/claude-watch/accounts.json`, home path to email), so after a sign-out or expiry the row still names that account, and a click runs `claude auth login --email <that account>`, which fills the address in on the login page (the copied command, where no pane can open, has it too). Whether that overrides a browser already signed in elsewhere is not verified. A home on another home's account is never remembered.
- After a login started by a click succeeds, the pane checks which account it got. When another home already uses it, it runs `claude auth logout` for this home at once and says why: sign out of claude.ai in the browser, or open the login link in a private window, then click again.
- A duplicate that got in another way (a login typed by hand) shows in the Sign-in box as `! <home>  <email> · same account as <first home> · sign out: CLAUDE_CONFIG_DIR=<home> claude auth logout`.

- Every Claude home is listed: `~/.claude` plus each `~/.claude-*` directory that holds `.claude.json` or `projects/`. The same list is the default for the session scan; `--projects` overrides both.
- It is read from `claude auth status --json` (`loginExpiresAt`), one call per home, run concurrently and re-read once per `--usage-interval`. The JSON reports only `loggedIn: false` for an expired login, so the `--text` output is then read for `Login: Expired` and the `Email:` line.
- The countdown is red under 3 days (the CLI says a sign-in can end up to 3 days before `loginExpiresAt`) and orange under a week. Under a week the line also shows the `claude auth login` command, since signing in again restarts the clock.
- A row is never cut to fit. Parts that do not fit wrap onto rows indented to start under the email.
- Homes are matched by real path, so a symlinked home shows once. `~/.claude` runs the CLI with `CLAUDE_CONFIG_DIR` unset, because the CLI keys its Keychain item on that variable's spelling. Setting it to a symlink target reports "not logged in".

### Prompt cache

One row per session, warm sessions first, soonest to expire at the top. The top-right note is the time in UTC. Cold rows whose cache expired more than an hour ago are hidden. A parent stays visible while any of its subagents is shown.

- **TIME:** time left until expiry, or `-` time since expiry for cold sessions. Whole minutes (`12m`, `1h 02m`), with seconds only under a minute; the title clock and the countdowns in the boxes follow the same rule. `--tmux` and `--statusline` keep seconds. TIME and SESSION are red under 10 minutes, orange under 30, green at 30 or more, grey once expired.
- **STATE:** a `WARM` pill on the row's colour, or a dim `COLD` pill.
- **WARM-UP:** the estimated share of the 5-hour session it costs to re-warm that cache, e.g. `≈0.4%` (`<0.1%` when tiny). It is grey on warm rows (what it would cost if the cache went cold) and normal colour on cold rows (what is owed). Without a calibration it shows tokens instead (`340k`). See Re-warm estimate.
- **↓5m:** an orange marker after TIME when the latest cache write used a 5-minute TTL and the write before it used 1 hour. Claude Code reportedly drops subscription sessions to 5m once they draw on usage credits. It also triggers an alert.
- **Subagents:** shown with `├─` (`└─` for the last) in the PROJECT column, under their parent. They are read from `<project>/<session>/subagents/agent-<id>.jsonl`, with the description and running or done status from the matching `.meta.json`.
- **TITLE:** takes the width that is left and is cut with `…`. A title already cut short at its source (T3 Code ends it `...`) is rebuilt from the first line of the session's first user message when that line starts with the title's text.
- **Duplicates:** a session that appears in more than one home is counted once, using its newest copy.

In `--watch` on a terminal the frame never exceeds the pane height. The title, Plan usage and Sign-in boxes stay whole. Only the Prompt cache box shrinks: the key hint goes first, then cold subagents fold into one `└─  +N cold  ≈3.2%` row per parent, then the legend goes, then rows are cut from the bottom behind a `… N more rows` note. One-shot, piped and `--json` output are always complete.

### Breakpoints

| Columns | Layout |
| --- | --- |
| 150 and up | Plan usage and Sign-in side by side (the bars shrink to 16 or 12 cells first if that keeps Sign-in from wrapping); cache box full width |
| 100 to 149 | stacked boxes, every column |
| 80 to 99 | PROJECT column dropped (the parent's title starts with the project name and a middle dot), usage bar 12 cells |
| 60 to 79 | SESSION dropped too, bar 8 cells, no banner subtitle |
| 40 to 59 | STATE is one letter (`W` / `C`), WARM-UP dropped, usage rows without bars |
| under 40 | drawn at 40 columns and clipped by the terminal |

### Re-warm estimate

A subscription has no published token limit, so the percent is calibrated from your own transcripts (`src/claude_watch/estimate.py`), once per transcript re-read:

1. Each assistant turn in the current Session window (`resets_at` minus 5 hours, up to now, every home, subagents included, duplicates counted once) gets a weighted cost: its tokens times the model's list price, with cache reads at 0.05 × input, 5-minute writes at 1.25 × and 1-hour writes at 2 ×. Prices are in `estimate.PRICES`. An unknown model is priced as Sonnet 5.5 and named in `--json`.
2. That total divided by the Session percent used (from the usage endpoint) is the cost of one percent.
3. A cold cache re-writes `recache_tokens` at the write price of its TTL, for the model of the session's last assistant message. Divided by the cost of one percent, that is the WARM-UP percent.

**Assumption:** plan limits are cost-weighted, so a turn uses the limit in proportion to its API price. Anthropic does not document this. If it is wrong, the percents are off by a constant factor per model. The estimate needs a Session percent of at least 2 and some work in the window, otherwise the column shows tokens. The legend gives the number of turns used. `--json` keeps `recache_tokens` and adds `recache_percent` (null without a calibration), plus a top-level `calibration`.

### How the cache time is found

- Session transcripts (`*/*.jsonl`) modified within the window are found in every home, plus subagent transcripts.
- Each cache lifetime is anchored at the start of the request: the latest user or tool-result record before the assistant reply.
- The TTL comes from the most recent turn that wrote cache: `ephemeral_1h_input_tokens` means 1 hour, `ephemeral_5m_input_tokens` means 5 minutes. The write before it gives the previous TTL, for the `↓5m` marker.
- Expiry is the request start plus the TTL.

Limits:

- The expiry is an estimate. The server refreshes the cache when it receives a request, which can differ slightly from the transcript timestamp.
- A session that has only read from the cache and never written falls back to 5 minutes, marked "unknown".
- Claude Code can delete old transcripts (the `cleanupPeriodDays` setting), so old sessions can disappear.

### T3 Code thread titles

Sessions started by a T3 Code thread have no Claude parent transcript. They are grouped under the thread's node, found from the sender line in their first user message. The node is titled from T3's `orchestration_v2_projection_threads` table, which is opened read-only. The default database is `~/.t3/userdata/statev2.sqlite`; `--t3-db` points elsewhere. If the title is missing the node reads `T3 thread (title not found)`. When a session title was cut short by T3 and the session's own first message does not rebuild it, the thread's first message in `orchestration_v2_projection_messages` is used. Without a T3 database nothing changes.

## Platform notes

**macOS.** The plan usage numbers need the token Claude Code keeps in the Keychain: `Claude Code-credentials` for the default login, or `Claude Code-credentials-<8 hex>` (the first 8 hex digits of the SHA-256 of the `CLAUDE_CONFIG_DIR` string, exactly as set) when `CLAUDE_CONFIG_DIR` names another home. claude-watch reads each signed-in home's own item (the item for the `CLAUDE_CONFIG_DIR` string the CLI is run with for that home), never the default one as a fallback; a missing item says which home to sign in. The first read of each item asks you to allow `security` to read it. Alerts use `osascript`, and `y` copies with `pbcopy`.

**Linux.** The token is read from `.credentials.json` in each signed-in home. Alerts use `notify-send`. `y` copies with `wl-copy`, `xclip` or `xsel`, whichever is installed.

**Windows** is not supported.

## Privacy

- The token stays in memory. It is never printed, logged or stored.
- `~/.config/claude-watch/config.json` holds an interval you chose at the long back-off prompt, and nothing else. `~/.cache/claude-watch/accounts.json` holds each home's email, for the login hint.
- A clicked sign-in writes a small script (the command shown, no secret) to a private temporary folder, which removes itself when its pane closes.
- Everything else written is in `~/.cache/claude-watch/`: `usage.json` and one `usage-<folder>-<hash>.json` per other signed-in home (the usage response: percentages and reset times, fetch times and the back-off state) and, with `--statusline`, `usage.statusline*.json` (the plan limits Claude Code passed, and when).
- Transcripts are read and never changed. They can contain pasted secrets, so keep the output local.
- The only network request is the usage call to `api.anthropic.com`, once per signed-in account per interval. `--no-usage` skips it, and `--demo` makes none.

## Caveat

The usage endpoint (`/api/oauth/usage`) is undocumented, rate limited and may change or disappear without notice. If it starts refusing requests, the `USER_AGENT` version in `usage.py` may need updating. The rest of the tool (cache countdowns, sign-in) does not depend on it.

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
uvx ruff check src tests && uvx ruff format src tests
scripts/screenshot.sh     # renders the --demo view to docs/screenshot.html (needs tmux)
```

Save API calls for every Claude account: prefer the `--statusline` captures and local transcripts over the OAuth usage endpoint, which rate limits hard (persistent 429s at 30 to 60 s polls). A feature that needs usage data reads the captures first. Poll the endpoint only as a fallback, never faster than 300 s, with exponential back-off on 429.

`docs/screenshot.png` is a browser screenshot of `docs/screenshot.html`. Only ever publish the `--demo` view: a real one shows your emails, homes and session titles.

Releases are described in [RELEASING.md](RELEASING.md).

The layout code is in `src/claude_watch/cli.py`; the colours are defined beside `RED` there. The fake data for `--demo` is in `src/claude_watch/demo.py`.

## License

MIT. See [LICENSE](LICENSE).
