# Tarmac

<a href="assets/workstack-mark-full.png"><img src="assets/workstack-mark.png" alt="Tarmac mascot" width="180"></a>

Read-only usage tracker for Claude, Codex / ChatGPT and Antigravity / Gemini,
plus estimated API promo balances for OpenAI and Anthropic and an optional
DeepSeek prepaid balance.
Tarmac observes existing sign-ins. It doesn't manage credentials or block work.

## Run from a checkout

Use Python 3.11 or newer on a Unix system with `flock` support. No package
install or third-party Python dependencies are required. If you're replacing
an earlier installation, [stop the old service first](#moving-from-the-previous-version).

```sh
git clone https://github.com/batteryshark/tarmac.git
cd tarmac
bin/tarmac status --passive --json
bin/tarmac serve
```

Open <http://127.0.0.1:8767/>. A fresh checkout with no saved readings shows
`{}` in the CLI and an empty dashboard. To get a first reading, sign in with
the provider's own tool, then run, for example, `bin/tarmac refresh codex`
in another terminal from the checkout. Stop the server with Ctrl+C.
Keep the server on loopback: local clients can read status and request refreshes
without authentication.

## Moving from the previous version

This is a breaking replacement. Stop the old server and scheduled jobs before
updating. If you installed the macOS LaunchAgent, run `tarmac service uninstall`
with the **old** command first. The rebuild runs from source. It doesn't ship
the pip package, LaunchAgent installer or OpenChamber panel. A previous pip
command may still be on your PATH; use `bin/tarmac` from the new checkout.

Keep the old SQLite database if you need its history. Tarmac doesn't import
or modify it. The rebuild saves the latest readings in [JSON files](#state-and-tests)
and refreshes on demand instead of polling providers in the background.
Update HTTP clients to the `/api/` routes below; the old panel and API
payloads aren't compatible.

There are no `sources` or `login` commands, external adapter plugins or
automatic OAuth renewals. The adapters below replace the previous catalogue;
OpenRouter, xAI, Z.ai, Kimi, MiniMax and Meta are no longer supported.
DeepSeek uses an explicit key file, and API promo estimates require a
[configured broker](#api-promo-credits).

## Use

```
bin/tarmac refresh [SOURCE]                     read providers now and save the result
bin/tarmac status [--passive] [--json]          --passive shows the saved reading only
bin/tarmac advise [--horizon 48] [--json]       rank what to burn first
bin/tarmac grant set SOURCE --amount N [--monthly] [--start YYYY-MM-DD] [--expires YYYY-MM-DD] [--unit UNIT] [--note TEXT]
bin/tarmac grant list | clear SOURCE
bin/tarmac prefer add SOURCE [--window ID] [--until ISO] [--note TEXT]
bin/tarmac prefer list
bin/tarmac prefer clear ID|all
bin/tarmac serve [--host 127.0.0.1] [--port 8767]
```

The dashboard at `http://127.0.0.1:8767/` reads saved snapshots and active preferences
from `GET /api/status` every minute. Each card shows when the provider was read.
Bars show what's left. Once a window resets, its current usage is unknown until the
next reading. **Refresh now** calls `POST /api/refresh` and displays the returned
status. API clients can refresh one source with `POST /api/refresh?source=NAME`.

## Where the numbers come from

| Source | Read from |
|---|---|
| claude | `api.anthropic.com/api/oauth/usage`, with the token in `~/.claude/.credentials.json` |
| codex | newest `rate_limits` record in `~/.codex/sessions` if under 10 minutes old; otherwise `chatgpt.com/backend-api/wham/usage` with `~/.codex/auth.json`. Banked resets come only from the endpoint. |
| antigravity | `~/.local/bin/agy usage --json` (uses `SSH_CONNECTION=1` fallback for file-backed token on headless Linux; surfaces optional AI credit grants) |
| openai-api | Broker action `codex.usage`; subtracts period spend from configured grant (estimate) |
| anthropic-api | Broker action `claude.usage`; subtracts period spend from configured grant (estimate) |
| deepseek | [DeepSeek user balance](https://api-docs.deepseek.com/api/get-user-balance/), `total_balance` in USD if present, otherwise CNY |

A source that cannot be read is saved as `unknown` with a short reason (`HTTP 401`,
`offline: ...`, `unexpected shape: keys ...`, `agy is not signed in`). It is never shown as 0%.

## Second Codex account

`codex` always uses `~/.codex`. To also observe a separately signed-in
`~/.codex-work`, set one name in the CLI and dashboard server environments:

```
export TARMAC_CODEX_ACCOUNT=work
bin/tarmac refresh codex:work
bin/tarmac prefer add codex:work --window weekly
bin/tarmac status --passive --json
```

Restart a running server after changing its environment. **Codex · work** uses
the same telemetry-first rule, reading only that home's `sessions` and
`auth.json`. Use separate directories and files, not links. Tarmac never
switches sign-ins or looks for other homes. `POST /api/refresh?source=codex%3Awork`
refreshes just that card; bulk refresh includes both. Preferences and grants
use the full source key. Codex grants are stored only, not applied to usage.

The name identifies one account, not a path or credential. Use 1–16 lowercase
letters, digits or hyphens starting with a letter. Invalid names are ignored
with a warning; an unavailable or shared home reports `unknown` on refresh.
Unset the variable to hide that account's readings, preferences and grants.
They stay on disk under the same key, so don't reuse a name for another account.

## DeepSeek and Gemini API balances

Set `TARMAC_DEEPSEEK_KEY_FILE` to the path of a file containing your DeepSeek API
key in the CLI or server environment. `bin/tarmac refresh deepseek` reads
`https://api.deepseek.com/user/balance` directly, without proxies or redirects.
Without the setting, bulk refresh skips DeepSeek and keeps any saved reading.
An explicit refresh reports `unknown` if the key is missing.

Gemini API prepaid credits are separate from Antigravity quotas and AI credits.
Google directs users to [AI Studio Billing](https://ai.google.dev/gemini-api/docs/billing#balance-history)
for the balance and documents no Gemini API-key read for it.
[Cloud Billing reports](https://ai.google.dev/gemini-api/docs/billing#evaluate-spend)
show usage cost, not the remaining prepaid balance.

## API promo credits

Set `TARMAC_BROKER_URL` to a compatible broker's base URL in the environment of
the CLI or server, for example `export TARMAC_BROKER_URL=https://broker.example.com`.
The read-only token defaults to `~/.config/tarmac/broker.token`. To use an existing
file, set `TARMAC_BROKER_TOKEN_FILE` to its path, not the token itself. If the URL
is unset or blank, both API sources report `unknown` on refresh without reading
the token or contacting a broker.

The broker must accept a bearer-authenticated `POST /v1/actions/{action}` with
`{"arguments":{}}` for the actions above. It returns a JSON report, directly or
under `result`, with a `since` date and a `days` list of `date` and numeric `usd`
entries. Tarmac bypasses proxies and does not follow redirects for these calls.

For example, `bin/tarmac grant set openai-api --amount 200 --monthly` records a
$200 monthly grant. Refresh that source to see its estimated remaining balance.
OpenAI and Anthropic API grants must be in USD, the currency of the daily charges.
Charges count from the first of the UTC month unless you give a one-time grant
an inclusive `--start`. Use `YYYY-MM-DD` dates only. `--expires` sets a deadline
of 23:59:59 UTC on that day. Monthly grants reset at the next UTC month boundary
unless the deadline comes first.

Before the start, at or after expiry, or with an invalid saved grant, refresh
reports `unknown` with the reason instead of estimating a balance or period spend.
Replace invalid grants with `tarmac grant set` and refresh. Manual Antigravity
grants can use other units; an unusable grant leaves its quota windows visible.

In `status --json` and the HTTP status and refresh responses, the `api_credits`
entry in `credits` reports `period_start`, `spent_usd`, `grant_amount` and
`grant_note`. Its `balance` is the estimated remainder (`estimated: true`),
floored at zero. Check `expires_at` before treating a saved balance as available.
Without a grant, spend is still reported, but the grant, balance and expiry are
`null`. Older readings retain their balance and detail; refresh for period fields.

## Advice

`bin/tarmac advise` and `GET /api/advise?horizon=48` rank the saved readings.
The dashboard shows provider facts and preference notes in place, without ranking.

| Urgency | Meaning |
|---|---|
| spare | resets within the horizon with 20% or more likely unused, or a credit that expires within it |
| tight | 80% or more used |
| exhausted | limit reached, or credit gone |
| paid | credit with no expiry: spending it costs money |
| ok | none of the above |
| unknown | not readable, or the window has reset since the reading |

"Likely unused" projects the burn so far to the end of a 5-hour or weekly window.
A preference added with `prefer` marks a source as the one to burn first. It ends at `--until`,
or when the window named by `--window` resets.

## State and tests

State lives in `~/.local/state/tarmac/` by default (`TARMAC_STATE_DIR` overrides it).
`snapshots.json` is the authoritative, legacy-compatible cache. The optional
`snapshots.rich.json` holds metadata for richer readings and refresh ordering
with the same private file permissions. Grants and preferences live in
`grants.json` and `prefs.json`. Concurrent CLI and server writes
require a local Unix filesystem that supports `flock` on the state directory.

```
python3 -B -m unittest -v
```

For future updates, stop the server and other writers before changing the
checkout. The server reads the dashboard from disk on each request. Back up
the JSON files together, including hidden accounts, and record the commit.
Check `bin/tarmac status --passive --json` and the dashboard before resuming
refreshes. To roll back, stop all writers, save any newer state separately
and restore the matching commit and backup together. Older readers may show
accounts hidden by a newer version.

## License

Owned source and documentation are [MIT licensed](LICENSE). See [RIGHTS.md](RIGHTS.md)
for the mascot artwork and third-party notices.
