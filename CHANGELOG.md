# Changelog

All notable changes to memecheck. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## v0.8.0 — not yet released

A correction release. An audit of 0.7.2 found that the result this project
led with came from four test tapes joined into one so that time ran
backwards, that the scanner passed tokens it had not been able to look
at, that the monitor was silent at the moment it exists for, and that the
planner's margin table was not the exchange's. The README has the same
list in prose under "Corrections".

The correction was held to one rule: whatever 0.7.2 flagged, refused or
alerted on is still flagged, refused or alerted on, and no later, for
the same pools, tickers and readings. `scripts/compare_with_0_7_2.py`
runs the code of the `v0.7.2` tag and this version on the same generated
inputs. Of the 11,985 answers that 0.7.2 flagged among its default
20,000, none has a lower verdict or fewer flags now, and on its 2,000
tapes (288,980 ticks) the monitor's rules never say less on any tick
than they did. The same script compares which pool is scanned (20,000
lists of pools), the verdict `prep` reports (5,000 runs), whole runs of
`scan` and `prep` with only the HTTP request replaced (6,000), when
channels that were down get an alert (2,000 tapes), how `watch` reads a
poll (4,000 sequences), what `cex-watch` says of odd tickers (15,000
polls) and the verdict `cex-prep` reports (5,000 runs); in none of them
does this version say less or say it later. Four things are outside the
rule on purpose, and the README names them: the planner uses Kraken's
own margin schedule also where it is lower than the old table; a plain
`prep` plans a spot purchase, without the leveraged plan's warnings;
`--chain` no longer falls back to the pools of other chains; and
`watch` does not take a liquidity of infinity for a reading.

### The "100% recall" claim is withdrawn

- The four corpus tapes were joined into one file 10 days apart although
  each runs 24 to 42 days. The joined tape (3,277 rows) went back in time
  at its three joins, had 1,484 distinct timestamps, measured every pool
  against the first pool's first hour (2,516 rows, 77%, under the floor)
  and let a labelled moment be matched by another pool's rows.
- Replayed one tape at a time, the labelled hour has an alarm in 1 of 4
  events, at every critical floor from 0.3 to 0.7 (2, 3 and 4 of 4 if the
  alarm may be one, two and eight hours away from it). On these tapes
  nothing can be learned about the thresholds: the bars are hourly, there
  are no pools that did not collapse, and the "liquidity" column is the
  hour's dollar volume multiplied by its price (0.7.2 took GeckoTerminal's
  volume, which is in dollars, for a token count).
- `corpus/aggregated.csv`, its labels and `write_aggregated` are removed.
  `backtest --corpus DIR` replays every event on its own tape. A tape
  that goes back in time is refused, and so is a row whose figures are
  not finite numbers. The four tapes are kept as written; the builder
  now writes dollar volume into the column.
- When every alarm misses the label, both precision and recall can be
  zero. The `sweep` frontier now prints `F1=N/A` in that case instead
  of crashing. The JSON result remains `null`.

### scan: a check that did not run clears nothing
- New verdicts `NO DATA` (no pool found for the address) and `INCOMPLETE`
  (no flags, but one or more checks did not run), both exit code 3. Up to
  0.7.2 both cases printed "No automatic red flags" with exit code 0, and
  the documented exit code 3 could not be reached.
- The output lists every check that did not run under `NOT CHECKED`; the
  JSON carries `not_checked`, `complete` and `chain`.
- RugCheck's summary answer (no authority fields) is no longer printed as
  "Mint authority: revoked". Zero liquidity is thin liquidity, not
  unknown; liquidity that no pool reports is listed as not checked.
- A honeypot.is answer without an explicit verdict, or without a
  simulation that explicitly succeeded, is no longer printed as "can
  sell". Anything but a plain no in the verdict field is a honeypot, as
  it was.
- Sells with no buys at all raise the sell-pressure flag (a count of zero
  buys used to switch the check off). A token RugCheck marks as rugged is
  flagged. A RugCheck risk of a level the scan does not know is listed as
  not checked.
- Answers in unexpected shapes (text where a number belongs, a list where
  an object does) are read as "not reported" and listed as not checked.
  A figure too large to hold counts as huge and `true`/`false` as 1/0, as
  they did. The latter is also listed as not checked. The pools are put
  in order, their figures added and the sums compared on the figures as
  they came, before any number is limited for display; so are the
  liquidity ratios, and in `cex-check` and `cex-watch` the basis, the
  spread, the funding and the open interest against its first reading.
  Indeterminate liquidity
  ratios and non-finite transaction counts are listed as not checked.
  What an analyzer has found is kept when the rest of an answer cannot be
  read. The scan no longer ends in a traceback, whose exit code 1 means
  "red flags".
- The pools' figures are added as 0.7.2 added them: whole numbers
  exactly, however large, so two counts of plus and minus 10^400 cancel
  and the real counts decide, and floats by Python's own `sum`. A zero
  is the whole number 0 however a pool wrote it, and the two liquidity
  ratios are divided on the sums as they came. A
  liquidity, volume, market-cap or fully-diluted figure of 10^15 dollars
  or more, above or below zero, still takes part in the comparisons, and
  the check it belongs to is also listed as not checked, so a scan in
  which a pool reports one does not come out clean.
- Every `--json` output is JSON. A figure that is not a finite number
  (a token symbol that was the number Infinity, copied as it came) is
  written as `null`; 0.7.2 printed `NaN` and `Infinity`. A label nested
  deeper than 64 levels is cut there.
- Where DexScreener gives no liquidity figure (bonding-curve pools), a
  Solana token's thin-liquidity check runs on RugCheck's figure.
- `--buy-size`, `--max-slippage`, `--fee-bps`, `--liq` and `--lev` are
  checked. A value that cannot be used does not stop the scan, which ran
  whatever stood next to the address in 0.7.2: the token is scanned, a
  line on stderr names the option left out, and the exit code is 3
  unless the scan itself says 1 or 2.
- A price impact too large for a float (a pool reporting a liquidity of
  1e-310) is flagged, as it was; it is not a figure that "could not be
  worked out".
- GeckoTerminal fallback: a transaction count of `""` or `[]` is read as
  no trades, as it was, and a pool with a count that is no count is kept
  with that side unknown. Each side is read by itself.
- `--chain` accepts short names (`eth`, `arb`, `matic`, `op`, `avax`,
  `bnb`, `sol`). If the token has no pool on the requested chain, the
  scan reports that and still shows any contract flags. Flags from
  pools on other chains no longer contribute to the verdict.
- honeypot.is answers for Ethereum, BSC and Base; on Arbitrum, Polygon,
  Optimism and Avalanche the contract check is listed as not run. For a
  chain the tool has no id for, and when no chain is known, it is asked
  about Ethereum as before, and the output now says so: a flag there
  counts, a pass there clears nothing. Up to 0.7.2 the pass was reported
  as the token's own.
- "LP locked" is the locked share of all pooled liquidity RugCheck lists
  (its own summary figure), read next to the deepest pool's own share,
  which used to be the only figure read. Either one under 50% raises the
  flag.
- `--check-deployer` is switched off and says so. It never ran in earlier
  versions (it answered "token isn't on Solana" for every token), and as
  written it could name the wrong wallet.

### watch / cex-watch
- A poll that gives no reading is written to the audit log, and three in
  a row raise an alert; so does a source that stops listing the pool. The
  all-clear is sent once three readings have arrived in a row. A pool
  drained to zero is a reading
  of zero and trips the critical floor, and is not switched away from.
  Up to 0.7.2 each of the three produced a line on stderr and nothing
  else: no tick, no alert, no audit record.
- No answer, however oddly shaped, ends the stream. In `watch` the
  liquidity of a poll is the figure 0.7.2 worked out whenever that is a
  finite number: zero or below is a reading of zero (the critical
  floor), as it fired then. A liquidity that comes out infinite or as no
  number is not a reading; if the poll holds nothing else to read, it is
  logged as failed, and three in a row raise an alert. This is a
  difference from 0.7.2 on purpose: it took an infinite figure for a
  reading, also for its baseline, and then fired on every later reading.
- Each windowed rule counts consecutive ticks separately for each reference
  and fires when either count reaches its threshold. The display shows the
  lower of the two changes. The references are the most
  recent reading at least that old (and at most twice that old), and
  the oldest reading inside the window, which 0.7.2 used alone.
  With real poll timing the old reference by itself made the 10-second
  rule unable to fire on a drop that happens in one step.
- An alert that stays true is sent again every 5 minutes instead of every
  tick (`--alert-repeat`). New, more severe and different alerts are sent
  at once, and so is one that had been gone for three polls. Outage
  alerts stay open until three consecutive readings confirm recovery.
  A channel that failed to deliver is tried again on every poll on which
  the alert still holds, as it was in 0.7.2, in the background and one
  try per alert at a time; the channels that have the alert are left
  alone until the regular repeat.
- `cex-watch` reads a ticker's figures as `cex-check` does (`true` is 1,
  `1e999` is a huge figure), so a figure that is not what it should be
  raises the alert it raised in 0.7.2. A poll whose mark price is
  missing, zero, below zero or not a number gave no reading.
- `--max-ticks` counts polls, failed ones included, so a limited run
  always ends. A watch started on an empty pool says so, and takes its
  baseline from the first reading with liquidity in it.
- Alerts carry the pool invariant and the price since the start, which
  tell a liquidity withdrawal from a sell-off.

### plan / prep / cex-prep
- For larger positions Kraken's default can be lower than the old table.
  This can affect BTC, ETH and SOL above $50,000 and 14 other contracts above
  $500,000. For example, a $100,000 BTC position at 50× with a 1% stop
  triggered DANGER in 0.7.2. Its 1% maintenance margin put liquidation
  at the stop. With Kraken's default schedule copied on 2026-12-28, the
  margin is 0.5% and the estimated liquidation distance is 1.5%, so the
  warning disappears. The planner uses Kraken's figure even when lower.
- Kraken's default margin levels are read from Kraken (live when a symbol
  is given, otherwise a dated copy; a strict list for a symbol that is not
  in the copy). The old table started at 0.4% for every contract; Kraken's
  lowest is 0.5% and most contracts start at 2.5% or 5%, so for positions
  up to $50,000 liquidation was shown too far from the entry. Kraken also
  publishes named schedules, none laxer than the default and most
  stricter, which are not read; the README says so. The strict list is
  named as a stand-in in the plan. The Bybit and Deribit tables are
  labelled as placeholders.
- Leverage the venue does not offer at that size, margin the account does
  not hold, and a margin posted at or under the maintenance margin are
  reported as `DANGER`. The last one used to print "stop is comfortably
  inside liquidation distance".
- `nan`, `inf`, a leverage of zero and take-profit multiples of zero or
  less are refused.
- `calc` no longer prints a liquidation price on the far side of the
  entry: from 200x at its 0.5% margin it says the position cannot be
  held.
- `cex-check` and `cex-prep` list the figures a ticker lacks and end
  `INCOMPLETE` (exit 3) instead of clean; `cex-prep` says when the funding
  rate it uses is the default and not a fetched one.
- `prep` without `--leverage`, `--symbol` or `--funding` plans a spot
  purchase: swap fees, no funding, no liquidation, never larger than the
  account. It refuses whenever no pool was found, whatever the verdict,
  and warns on `INCOMPLETE`.
- When no plan can be made of the numbers (a spot purchase larger than
  the account or with its stop above the entry, a number that cannot be
  used), `prep` still scans the token, at the purchase size the risk and
  the stop ask for, and `cex-prep` still prints its screen. A `HONEYPOT`
  or `HARD PASS` is exit code 2 then too. 0.7.2 planned with a stop on
  either side of the entry, a negative leverage and `nan`, and reached
  the verdict with each.
- A short's target at or below a price of zero is shown as not reachable.
- Numbers `plan` cannot use end in one line and exit code 3, and so do
  numbers whose plan does not come out in finite figures.
- Every `prep` / `cex-prep` run that reaches a verdict is journalled,
  refused and `--json` runs included.

### Documentation
- README: the scan, JSON and exit-simulator samples are rebuilt by a test
  from recorded answers; the `watch` sample is a real run (the old one
  showed an alert the rules cannot produce); "Measured performance"
  rewritten; corrections listed. What the page says about other
  services (Kraken, Bybit, Deribit, RugCheck, pump.fun pools) is checked
  against answers recorded in `tests/fixtures/`.
- Blog post corrected and marked as corrected.

### Tests and CI
- 269 → 935 tests. No test can reach the network (a connection attempt
  fails the test) or write to the home folder (the prep tests used to
  write to the real `~/.memecheck/journal.sqlite`).
- CI also runs on Python 3.13 and 3.14. One new job builds the wheel,
  installs it into a clean environment and runs it; another runs
  `scripts/compare_with_0_7_2.py` against the `v0.7.2` tag.

---

## v0.7.2 — 2026-06-20

Documentation + portfolio pass. Adds `blog/memecheck.md` — a 1521-word
post written for finance students and engineering recruiters covering
origin, math derivations (constant-product AMM, R-multiples,
liquidation, side-aware funding), architecture, measured corpus
results, honest weakspots, and what building this taught.

The blog post is the portfolio artifact for the project — what a
recruiter actually reads. The repo is what they explore after.

### Added
- `blog/memecheck.md` — long-form post describing the project's
  design, math, and validation status. Written to be read cold
  without any prior context.

### Not changed
- No code changes. v0.7.1's pipeline + corpus + tests are unchanged.

---

## v0.7.1 — 2026-06-20

Validation-with-real-data pass. The biggest open question after the
v0.7 self-review closure was "do the thresholds actually work on real
on-chain events?" This release answers that question with measured
numbers from a live corpus.

### Added — automated corpus builder (`memecheck/common/corpus.py` + `scripts/build_corpus.py`)
- New module auto-detects historical rug events from GeckoTerminal's
  free public OHLCV endpoint (no API key, no auth, rate-limit aware).
- `detect_rug` is pure: given a pool's OHLCV, finds the peak →
  collapse → no-recovery pattern. Two threshold modes:
    - STRICT (default): close <5% of peak, max(post-rug 24h) <20%
      of peak → pure rugs
    - RELAXED (`--relaxed`): <20% / <50% → deep corrections too
- `find_rug_candidates` scans multiple candidate universes (top
  pools, trending pools, new pools) across pages with built-in
  per-call throttling.
- `write_tape` + `write_aggregated` produce CSVs in the format
  `memecheck backtest` and `memecheck sweep` already consume.
- New `--seed-addresses` flag accepts curated address lists for
  higher-purity corpus building from public rug databases.

### Measured — N=4 real on-chain rug corpus
- Built a starter corpus from live GT data across Solana, Ethereum,
  and BSC: SOLANGELES (Solana, −80.7%), ASTEROID (Ethereum,
  −80.3%), DOGEUS (Ethereum, −85.0%), ODIC (BSC, −85.4%).
- **Sweep result: 100% event-level recall across the entire shipped
  threshold grid.** Every rug fires an ALERT or EXECUTE decision
  within the 60-second tolerance window. Tick-level precision is
  ~0.2% due to repeated-firing artifact (the rules keep firing once
  threshold crossed), not real false positives.
  > **Withdrawn in v0.8.0.** This figure was produced by the joined
  > tape, not by the rules. Replayed one tape at a time the count is 1
  > of 4. See the v0.8.0 entry.
- Documented in README under new **Measured performance** section
  with honest caveats: N=4 is starting point not final claim;
  liquidity proxy is volume×close not reserve_in_usd; pattern
  circularity acknowledged.

### Fixed
- mypy cleanup: typed `fetchers` dict in `find_rug_candidates`
  explicitly so the dispatch passes strict type-check.

### Tests
269 passing (was 261). mypy clean across 42 source files.

---

## v0.7.0 — 2026-06-19

Self-review closure pass. All 17 items from the post-v0.5 self-review
are addressed; 14 with concrete code, 3 with documentation. Plus a
GitHub Actions Trusted-Publishing workflow so every future tag
auto-ships to PyPI.

### Closed — validation infrastructure (#1, #2, #3)
- v0.5 already shipped the threshold-sweep CLI (`memecheck sweep
  <tape> <labels>` over a grid of decision-rule thresholds), the
  Pareto frontier reporter, and the `SignalModel` pluggable interface
  with a stdlib `LogisticSignalModel` baseline. This release rounds
  out the backtest report with per-tick precision / recall /
  specificity alongside the existing event-level numbers and full
  confusion matrix.
- Fixed two latent issues exposed when wiring everything together:
  `features_from_state` called `count()`, `current()`, `baseline()`
  as methods but they are `@property`; mypy `unused-ignore` cleanup
  in `threshold_sweep.format_sweep_table`.

### Closed — documentation framing (#10, #13, #14)
- New README section: **Compared with related tools.** Honest table
  acknowledging RugCheck, GoPlus, DexScreener, GeckoTerminal,
  Birdeye, Cielo, Nansen, Phantom's built-in scanner. Memecheck's
  differentiator (composed DEX + CEX + position math + on-chain
  decoder + zero deps) is stated plainly without overclaiming.
- New README section: **Why this exists.** Reframes the $10-loss
  origin story with explicit acknowledgement that defensive tools
  have weaker product-market fit than offensive ones — and that
  that's fine for a free MIT CLI written for one person who got
  tired of opening four browser tabs.
- Strengthened **Built with AI assistance** note: explicit
  description of what "own the artifact" means for the maintainer
  and what it means for users (correctness comes from validated
  thresholds + live-verified math + 261 mocked tests, not from
  authorship).

### Added — PyPI Trusted Publishing workflow
- New `.github/workflows/publish.yml` builds the sdist + wheel and
  uploads to PyPI on every `v*` tag push via PyPI Trusted Publishing
  (OIDC). No API tokens, nothing to rotate. One-time setup steps
  documented inline in the workflow.

### Tests
261 passing (was 248). mypy clean across 41 source files.

### Closing the self-review
All 17 items from the post-v0.5 self-review have an answer now:
mathematical accuracy (15/16/17 → v0.6.0), real-time gaps
(5/6/9 → v0.6.1), multi-source fallbacks (4 → v0.6.2),
on-chain + deployer (8/11 → v0.6.3), validation infrastructure
(1/2/3 → v0.7.0), documentation framing (10/13/14 → v0.7.0).
The 17-item list was a self-graded audit; the public scorecard
is now whatever a recruiter or interviewer actually probes.

---

## v0.6.3 — 2026-06-19

On-chain pass. Closes self-review #8 (no on-chain decoder) and #11 (no
deployer-history signal). The tool can now read Solana directly and
score the human behind a token.

### Added — Solana RPC client + Base58 codec (`solana_rpc.py`)
- Minimal JSON-RPC client built on stdlib `urllib` + `json`. POSTs to
  `api.mainnet-beta.solana.com`. Wrappers for `getAccountInfo`,
  `getTokenAccountBalance`, `getSignaturesForAddress`, `getTransaction`.
- Hand-rolled Base58 codec (Bitcoin / Solana alphabet) — no `base58`
  dependency. Handles leading-zero preservation correctly.

### Added — Raydium AMM v4 on-chain decoder (`raydium.py`)
- Decodes the 752-byte liquidity-state account at the verified field
  offsets (baseVault @ 336, quoteVault @ 368, baseMint @ 400,
  quoteMint @ 432; baseDecimal @ 32, quoteDecimal @ 40).
- Three RPC calls per pool: one `getAccountInfo`, two
  `getTokenAccountBalance`. Returns a `RaydiumPool` dataclass with
  token-side reserves in UI units.
- Live verified against the WIF/SOL pool (`EP2ib...zMx`): decoder
  reports $4.11M from on-chain reserves, matches DexScreener's $4.10M
  display number within rounding.
- Verifies account owner is the AMM v4 program before decoding (CPMM
  and CLMM pools have different layouts and are intentionally rejected).

### Added — deployer-history scoring (`deployer.py` + `scan --check-deployer`)
- `find_deployer(mint)` walks the mint's signature history newest →
  oldest (up to 5 pages of 1000 sigs each), pulls the fee-payer of the
  oldest known transaction.
- `recent_mints_for_deployer(deployer)` scans the wallet's recent
  transactions for `Program log: Instruction: InitializeMint` / `…Mint2`
  log lines, dedupes, returns the mint pubkeys.
- `score_deployer` evaluates depth of each prior mint via
  `fetch_dex_pairs` (DexScreener → GT fallback). A mint with <$1k
  liquidity is "dead". Returns flag string when dead-ratio crosses 50%
  (caution) or 75% (strong serial-rugger).
- New scan flag: `--check-deployer`. Solana-only by design; EVM has a
  different deployer concept (contract creator) and is out of scope.
- 30-second wall-clock budget + 20-mint cap keep the scan from hanging
  on prolific deployers.

### Tests
248 passing (was 227). mypy clean across 38 source files.

---

## v0.6.2 — 2026-06-19

Multi-source fallback pass. Closes self-review #4 (single-source dependency).

### Added — GeckoTerminal DEX fallback (`geckoterminal.py` + `fetch_dex_pairs`)
- New module adapts CoinGecko's GeckoTerminal pools API to the
  DexScreener pair-dict shape that the rest of the codebase consumes.
  No new dependencies; same `derive_reserves` math works end-to-end.
- Unified `fetch_dex_pairs(addr, forced_chain)` tries DexScreener
  first, then GeckoTerminal. Result is tagged with `_source` so
  callers know where the data came from.
- Scanner and monitor source both use the unified dispatcher.
  Tool keeps working when DexScreener is down.
- Network slug translation table covers Ethereum/BSC/Base/Arbitrum/
  Polygon/Optimism/Avalanche/Solana/Fantom.

### Added — Deribit + BitMEX funding sources (`funding.py`)
- `fetch_deribit_funding` hits `/public/ticker?instrument_name=
  BTC-PERPETUAL` and normalises `current_funding` from per-8h decimal
  to per-8h percent. Mark price carried through. Deribit doesn't
  publish a stable predicted rate, so that field stays None.
- `fetch_bitmex_funding` hits `/instrument?symbol=XBTUSD`, normalises
  `fundingRate` (per-8h decimal → per-8h percent) AND
  `indicativeFundingRate` (next-cycle prediction → also normalised).
  BTC → XBT alias built in.
- Source order: Kraken Futures → Hyperliquid → Deribit → BitMEX.
  Dispatched dynamically by name so each source is individually
  monkey-patchable.
- All four sources picked for non-China / non-Musk-firm criteria.

### Tests
227 passing (was 209). mypy clean across 35 source files.

---

## v0.6.1 — 2026-06-19

Real-time gaps pass. Three additions close the longstanding "is this thing
actually real-time?" critiques from the self-review (#5, #6, #9).

### Added — stdlib-only WebSocket client (`ws_client.py` + `hyperliquid_ws.py`)
- Minimal RFC 6455 client built on `socket` + `ssl`. No `websockets`
  dependency added — zero-runtime-dep promise preserved.
- Supports TLS, the upgrade handshake (key generation + Accept validation),
  text frames at all three payload-length encodings (7/16/64-bit), masked
  outbound frames, ping → automatic pong, and close frames.
- Hyperliquid wrapper subscribes to `trades` and `allMids`. Sub-second event
  flow against `wss://api.hyperliquid.xyz/ws`.
- New subcommand `memecheck hl-stream <COIN>` prints live trades; `--mids`
  switches to the all-coins mid-price tick stream. `--max-events` bounds.

### Added — pool-migration auto-resolve (`source.py`)
- The DEX watch source now detects when the watched pool's liquidity
  drops below 50% of its baseline AND a *different* pool for the same
  token has at least 1.5× the watched depth. When both fire, it
  switches the watched pool, re-baselines liquidity, and emits a
  `migration:` notice. 60-second cooldown prevents thrashing.
- Closes the pump.fun → Raydium migration blind spot — previously the
  monitor would stare at the empty old pool indefinitely.
- New `enable_migration_resolve` flag on `DexScreenerPollSource` lets
  callers disable the behaviour for testing.

### Added — latency-SLO instrumentation (`latency.py`)
- New `LatencyRecorder` collects per-tick `fetch_s / decide_s /
  dispatch_s / total_s` samples and computes p50/p99 percentiles.
- `watch` accepts `--latency-log <PATH>` to write per-tick JSONL for
  offline analysis. Summary is always printed at exit.
- Ring buffer caps at 50k samples so 24-hour runs don't balloon memory.
- Answers the "how slow is this thing?" question with actual measured
  numbers instead of vibes (typical WIF poll: ~360ms p50, ~580ms p99
  end-to-end on consumer broadband).

### Tests
209 passing (was 187). mypy clean across 34 source files. Closes
self-review items #5, #6, #9 from the v0.5 post-mortem.

---

## v0.6.0 — 2026-06-19

Math-layer accuracy pass. Three sharp upgrades to the position planner and
exit simulator, all surfacing higher-fidelity numbers than the previous
release.

### Added — tiered maintenance margin (`mmr_tiers.py`)
- Published MMR schedules for Kraken Futures, Bybit, and Deribit (BTC + alt
  defaults per venue).
- `plan` accepts `--venue {kraken-futures, bybit, deribit}`. Combined with
  `--symbol`, the planner looks up the correct tier for the position notional
  and uses that MMR for the liquidation formula instead of the constant 0.5%.
- `--maint-margin` still wins if explicitly set. New `maint_margin_source`
  field on `PositionPlan` records which path was taken.
- `cex-prep` automatically passes `venue="kraken-futures"` so its liquidation
  distance reflects exchange-real behaviour at any size.

### Added — predicted-funding-aware planner
- `FundingRateResult` now carries `rate_per_8h_pct_next`. Kraken's
  `fundingRatePrediction` field is normalised the same way as the current rate
  and populated; Hyperliquid leaves it `None`.
- `compute_plan` accepts `funding_pct_8h_next`. When held for ≥1 cycle, the
  first cycle uses the predicted rate and remaining cycles use the current
  rate. Better cost estimate than the previous "current rate × all cycles".
- Output shows both numbers, e.g.
  `(cycle-1 uses -0.007% predicted, then -0.004%)`.

### Added — Jupiter-routed multi-pool exit-sim (`jupiter.py`)
- New module hitting Jupiter's public quote API
  (`lite-api.jup.ag/swap/v1/quote`). For Solana scans with `--buy-size`, the
  scanner reports a *realistic* multi-pool price-impact estimate alongside
  the V2 single-pool estimate.
- Output adds a `Realistic (Jupiter, N-hop route)` line and, when V2 fired
  a conservative flag that Jupiter contradicts, a softening note ("Jupiter
  would route around the thin pool").
- Covers concentrated-liquidity (Whirlpool, CLMM) and multi-pool splits —
  both of which the V2 math previously ignored. EVM still V2-only (1inch or
  0x would be the parallel client; out of scope here).

### Tests
187 passing (was 169). mypy clean across 30 source files. Closes
self-review items #15, #16, #17 from the v0.5 post-mortem.

---

## v0.5.0 — 2026-06-18

### Added

- **`cex-check` subcommand** — pre-trade health screen for CEX perpetuals.
  Pulls a live ticker from Kraken Futures and checks funding magnitude,
  funding direction vs trade side, mark-vs-index basis, 24h volume, bid-ask
  spread, and 24h price move. Same `(flags, notes, verdict)` shape as `scan`.
- **`cex-prep` subcommand** — composed CEX pre-entry workflow that runs
  `cex-check` and the position planner together. Funding rate is auto-fetched
  from the same ticker call (one round trip). Refuses to print the plan if
  the screen returns `HARD PASS` (`--force` to override).
- **`prep` subcommand** — composed DEX pre-entry workflow. Runs `scan` then
  the planner; plan's computed notional is fed into scan's exit-sim so the
  price-impact check runs at the actual size you'd trade. Refuses to print
  the plan on `HONEYPOT` or `HARD PASS`.
- **Hyperliquid funding source** in `fetch_funding_rate` — closes the
  DEX-perp gap. Symbol auto-detect prefers Kraken Futures and falls back
  to Hyperliquid for symbols only listed there.
- **`cex-watch` subcommand** — real-time CEX perp monitor. Polls
  Kraken Futures every N seconds; alerts on funding spikes, basis
  blowouts, and sudden OI drops via the same dispatcher as `watch`.
- **Trade journal** — every `prep` / `cex-prep` run auto-logs verdict, planned
  notional, and outcome to `~/.memecheck/journal.sqlite`. New `journal`
  subcommand to view history (`memecheck journal --last 20`).
- **Backtest harness** — `memecheck backtest <tape.csv> --labels labels.csv`
  replays a tape of (ts, liquidity_usd, price_usd) through the Decider
  and reports precision / recall vs ground-truth labels. Ships with four
  synthetic tapes for immediate use.

### Fixed

- **Funding sign for shorts.** Previously the planner treated funding
  uniformly regardless of side: a short paying negative funding was
  credited as income instead of charged as cost, so net P&L came out
  *higher* than gross. Fixed: `estimated_funding_usd` now represents the
  cost to the trader, with the sign flipping correctly based on
  inferred side. Verified across all four side × funding-sign cases.

### Changed

- README updated with the DEX × CEX matrix and a current command map.
- Architecture diagram refreshed to show both screening and monitoring
  flows on both venues.
- `pyproject.toml` description updated to reflect current scope.
- `mypy` added to CI; type errors now fail the build.

## v0.4.0 — 2026-06-18

### Added

- Real-time monitor decision engine (`Decider`) with three rules:
  critical floor, large single event, slow bleed. Per-rule debounce
  counters. Severity ordering: `EXECUTE > ALERT > NONE`.
- JSONL audit log written to `./audit/<chain>-<addr>-<utc>.jsonl` per
  watch run. `--no-audit` and `--audit-dir` flags.
- Four alert channels with env-gated activation: console (always on),
  Telegram, Discord webhook, ntfy. Stdlib urllib for all HTTP — zero
  new runtime deps.

### Changed

- Strict windowed-delta semantics: `windowed_delta_pct(W)` returns
  `None` unless the buffer spans at least `W` seconds. Prevents the
  60-second slow-bleed rule from firing off 10 seconds of observations.

## v0.3.0 — 2026-06-18

### Added

- `watch` subcommand. Polls DexScreener every N seconds, maintains a
  rolling buffer of liquidity events, computes windowed deltas (`vs L0`,
  `Δ 10s`, `Δ 60s`, `Δ 5m`) for display. Noop decision engine; alert
  channels and real rules in v0.4.

## v0.2.0 — 2026-06-18

### Added

- Package refactor: flat `memecheck.py` split into `memecheck/` with
  `common/`, `scanner/`, and `monitor/` subpackages. Backward-compat
  shim retained for `python3 memecheck.py <addr>` invocations.
- **Exit-liquidity simulator** (`scan --buy-size <USD>`). Constant-product
  math on the deepest pool; reports price impact, immediate round-trip
  slippage, and the max safe buy size at a target impact threshold.

### Fixed

- Documented that round-trip slippage on a constant-product AMM is
  bounded by ~2 × fee regardless of pool depth — the metric users
  actually want to look at is *price impact*, which scales with trade
  size relative to depth.

## v0.1.0 — 2026-06-18

### Added

- Initial release. `scan` subcommand: pre-trade risk screen aggregating
  DexScreener, RugCheck (Solana), and honeypot.is (EVM). Auto-detects
  chain from address format. `calc` subcommand: isolated-margin
  liquidation-price calculator. Zero runtime dependencies.
