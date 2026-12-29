# memecheck

[![tests](https://github.com/Guannings/on-chain-risk-screener/actions/workflows/tests.yml/badge.svg)](https://github.com/Guannings/on-chain-risk-screener/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.9%2B-blue)
![dependencies](https://img.shields.io/badge/runtime%20deps-0-success)
![mypy](https://img.shields.io/badge/mypy-checked-blue)
![license](https://img.shields.io/badge/license-MIT-green)
![last commit](https://img.shields.io/github/last-commit/Guannings/on-chain-risk-screener)

> **Crypto risk toolkit.** A zero-dependency Python CLI that screens
> on-chain tokens *and* CEX perpetuals before you buy, sizes the position
> against your risk budget, and monitors it in real time after entry — all
> on a single command surface. Designed to keep you from buying the
> unsellable and over-sizing the survivable.

## Why this exists

This project started after I lost $10 on a 6,000% memecoin that turned
out to be totally illiquid. The screening tools that existed weren't
*wrong* — they correctly flagged the token. But I had to open four
different browser tabs (DexScreener, RugCheck, Solscan, a portfolio
tracker) to get a verdict, and I didn't bother. So I built a single
CLI that runs every check that would have stopped that trade, with
one command.

Then I generalized: the same risk surface exists for CEX perpetuals
(funding spikes, basis blowouts, liquidation distance), with no
unified tool. So `cex-check`, `cex-prep`, and `cex-watch` mirror the
DEX side. Then the math you actually want at entry — position
sizing, R-multiples, predicted-funding cost, tier-aware
maintenance-margin — got built as `plan`. Composed workflows
(`prep`, `cex-prep`) gate the planner output on the screen verdict,
so the calculator literally refuses to size a position the screen
flagged as a rug.

**On the business side:** this is a tool, not a product. Defensive
tools have weaker product-market fit than offensive ones because the
payoff (a loss you didn't take) is invisible. That's fine for a
free, MIT-licensed CLI written for one person who got tired of
opening four tabs. If you find it useful, the install is `pip
install memecheck`.

## What's in the box

The repo covers two halves of the crypto-trading risk landscape under one
binary. Pick the column that matches the trade you're about to make:

|                    | **On-chain DEX** (Raydium, Uniswap, etc.) | **CEX perpetual** (Kraken Futures, Hyperliquid) |
|--------------------|-------------------------------------------|--------------------------------------------------|
| **Pre-trade screen** | `scan <ADDR>` | `cex-check <SYMBOL>` |
| **Composed entry workflow** | `prep <ADDR>` (scan + plan, gated) | `cex-prep <SYMBOL>` (cex-check + plan, gated) |
| **Real-time monitor** | `watch <ADDR>` | `cex-watch <SYMBOL>` |
| **Position math** | `plan` (sizing, R-multiples, TPs, fees, funding, liquidation safety) — works for both |
| **Liquidation calculator** | `calc --liq P --lev L` — venue-agnostic |
| **Backtest harness** | `backtest <tape.csv>` — replays a tape through the decision engine, reports precision/recall vs labels |
| **Trade journal** | `journal` — auto-logged history of every `prep` / `cex-prep` run that reached a verdict |

> **Version 0.8.0 corrects earlier versions of this page and of the tool.**
> The largest items: the "100% recall" this page used to state came from
> four test tapes joined into one so that time ran backwards; `scan` used to
> report "no red flags" when its data sources had not answered; and the
> planner's margin table was not Kraken's. The full list is under
> [Corrections](#corrections-version-080-december-2026). 0.8.0 is in this
> repository; `pip install memecheck` still gives 0.7.2 until it is released
> (`pip install git+https://github.com/Guannings/on-chain-risk-screener` gives this one).

<p align="center">
  <img src="https://raw.githubusercontent.com/Guannings/on-chain-risk-screener/main/assets/architecture-layers.svg" alt="memecheck architecture: three input families (DEX, CEX perp, backtest tape, pure math) feed three shared engines (threshold analyzers, decider, position planner) that emit to stdout, audit log, trade journal, alert dispatcher, and exit codes." width="900">
  <br>
  <em>Three input families feed three shared engines and a common output bus. Each of the 12 subcommands is a path through this graph.</em>
</p>

## Quickstart

```bash
pip install memecheck
```

The package is on PyPI as
[`memecheck`](https://pypi.org/project/memecheck/), zero runtime
dependencies. Requires Python 3.9+. Until 0.8.0 is released there, this
command installs 0.7.2, which this page no longer describes; the note at
the top has the command for this version.

Then walk the four lifecycles:

```bash
# 1. On-chain DEX: pre-trade screen + optional exit-liquidity sim.
memecheck scan EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm
memecheck scan 0x6982508145454Ce325dDbE47a25d4ec3d2311933 --chain ethereum --buy-size 50

# 2. CEX perpetual: pre-trade screen + side-aware funding analysis.
memecheck cex-check XRP --side short
memecheck cex-check BTC --side long

# 3. Pure position math: planner, no network calls.
memecheck plan --account 1000 --entry 100 --stop 96 --leverage 5

# 4. Composed pre-entry workflows that gate the plan on the verdict.
memecheck prep      0x6982508145454Ce325dDbE47a25d4ec3d2311933 --account 1000 --entry 0.0001 --stop 0.000094
memecheck cex-prep  XRP                                       --account 1000 --entry 1.16   --stop 1.20
```

Without installing, you can run from a clone instead:

```bash
git clone https://github.com/Guannings/on-chain-risk-screener.git
cd on-chain-risk-screener
python3 -m memecheck                 # bare invocation prints the menu
```

Every command is described below, starting with the [DEX commands](#dex-commands).

## Try it on these

Copy-paste any of these to see real live output:

```bash
# DEX side — on-chain token addresses
memecheck scan EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm   # $WIF on Solana
memecheck scan 0x6982508145454Ce325dDbE47a25d4ec3d2311933 --chain ethereum   # PEPE on Ethereum

# CEX side — perpetual ticker symbols
memecheck cex-check XRP --side short
memecheck cex-check BTC --side long
```

> [!IMPORTANT]
> This is a screening tool, not a trading signal. It surfaces mechanical
> failure modes — rug pulls, honeypots, thin pools, crowded funding,
> basis blowouts — that a buyer can verify before sending funds. It does
> **not** predict price. **It is not financial advice.** See the full
> disclaimer at the bottom.

---

The repo is organised into four explicit parts. Skip to whichever applies
to the trade you're about to make:

- **Part 1 — On-chain DEX tokens.** `scan`, `watch`, `prep`, the
  exit-liquidity simulator. For when you're buying a memecoin on
  Raydium, Uniswap, pump.fun, etc.
- **Part 2 — CEX perpetuals.** `cex-check`, `cex-prep`, `cex-watch`.
  For when you're trading a perp on Kraken Futures, Hyperliquid, or
  any centralised venue.
- **Part 3 — Position math and analytics.** `plan`, `calc`,
  `backtest`, `journal`. Venue-agnostic — works for any trade in
  either part above.
- **Part 4 — Under the hood.** Architecture, financial concepts,
  threshold rationale, engineering choices, what isn't modelled.

Each part is self-contained. Part 1 doesn't mention CEX; Part 2 doesn't
mention DEX.

---

# Part 1 — On-chain DEX tokens

For tokens on Raydium, Uniswap, pump.fun, and other automated-market-maker
DEXes. Coverage: Solana + most major EVM chains (auto-detected from the
address format).

## DEX commands

### `scan` — one-shot pre-trade check

```bash
memecheck scan <ADDRESS>                                  # auto-detect chain
memecheck scan <ADDRESS> --chain ethereum                 # force EVM chain
memecheck scan <ADDRESS> --buy-size 50                    # also run exit-sim at $50
memecheck scan <ADDRESS> --buy-size 50 --max-slippage 3   # 3% price-impact target
memecheck scan <ADDRESS> --buy-size 50 --fee-bps 100      # override pool fee
memecheck scan <ADDRESS> --json                           # structured JSON output
memecheck scan <ADDRESS> --liq 0.0001 --lev 5             # scan + liquidation calc inline
```

`--chain` accepts `ethereum`, `bsc`, `base`, `arbitrum`, `polygon`,
`optimism`, `avalanche`, `solana`, and common aliases (`eth`, `arb`,
`matic`, `op`, `avax`, `bnb`). Without it the chain of the token's
deepest pool is used. Naming a chain the token has no pool on is an
error that lists the chains it is on; the scan never falls back to
adding up pools from other chains.

An option value the scan cannot use (a `--buy-size` of zero, `--liq`
without `--lev`, a `--fee-bps` of 10000) does not stop it. The token is
scanned, one line on stderr says which option was left out, the JSON
carries it as `options_not_used`, and the exit code is 3 unless the
scan itself says 1 or 2.

### `watch` — real-time monitor

```bash
memecheck watch <ADDRESS>                                 # default 5s poll, audit on
memecheck watch <ADDRESS> --interval 2                    # poll every 2s
memecheck watch <ADDRESS> --max-ticks 10                  # stop after 10 ticks
memecheck watch <ADDRESS> --chain base
memecheck watch <ADDRESS> --no-audit                      # disable JSONL log
memecheck watch <ADDRESS> --audit-dir /var/log/memecheck
memecheck watch <ADDRESS> --alert-repeat 60               # repeat a standing alert every 60s
```

`--max-ticks` counts polls, the ones that fail included, so a run with a
limit ends even if the source never answers.

Stops on `Ctrl+C`. Polls the deepest pool's USD liquidity and emits
alerts on three rules (critical floor / large single event / slow
bleed), and a fourth alert when it can no longer get a reading — see
"Decision rules" below.

### `prep` — composed pre-entry workflow

```bash
memecheck prep <ADDRESS> --account 1000 --entry 0.0001 --stop 0.000094
memecheck prep <ADDRESS> --account 1000 --entry 0.0001 --stop 0.000094 --leverage 5
memecheck prep <ADDRESS> --account 1000 --entry 0.0001 --stop 0.000094 --force
```

Runs `scan` and `plan` together. Plan's computed notional is fed into
scan's exit-sim so the price-impact check runs at your real size.
Refuses to print the plan if scan returns `HONEYPOT` or `HARD PASS`, or
finds no pool for the address at all (`--force` to override). A scan
that raised no flag but could not run every check is never called
clean: the plan is printed under an `INCOMPLETE` warning that says how
many checks are open. Not a trading bot.

Without `--leverage`, `--symbol` or `--funding` the plan is for a plain
spot purchase: the DEX's usual swap fee paid on the way in and on the
way out, no funding, no liquidation, and never a position larger than
the account. With any of the three options it makes a leveraged plan,
as `plan` does.

If no plan can be made of the numbers (the purchase would be larger
than the account, the stop is above the entry of a spot purchase, a
number cannot be used), `prep` still scans the token, simulates the
purchase at the size the risk and the stop ask for, and prints the
verdict without a plan. A `HONEYPOT` or `HARD PASS` is exit code 2 then
too. Where the numbers give no size at all (an entry equal to the stop),
the price impact is listed under `NOT CHECKED`.

## What `scan` checks

Every metric below is aggregated across **every pool for the token on a
single chain**, so a multi-pool token's depth and volume are not
under-counted, and liquidity is never summed across different
deployments of the same address.

### Market structure — [DexScreener](https://dexscreener.com) (all chains)

| Check | Why it matters |
|---|---|
| Aggregated USD liquidity | Below ~$20k, you are the slippage on exit. A pool reporting zero is zero, not unknown. When DexScreener gives no figure for any pool (bonding-curve pools such as pump.fun's before graduation), a Solana token is checked on RugCheck's figure for the pools it lists. |
| Liq / Market-Cap ratio | A ratio under ~0.03 means a tiny float is propping up a large nominal valuation. Exits move the price violently. |
| 24h volume / liquidity | Above ~50× hints at wash trading or bot churn. Below ~0.05× (and liquidity under $2M) signals dead interest. The tool intentionally distrusts the "dead" verdict on mega-cap tokens because DexScreener's token endpoint can under-count volume for many-pool assets. |
| Age (earliest pool) | Tokens under 24 hours old sit in the peak rug-pull window with no track record. |
| Buys vs sells (24h count) | Sell count above 1.5× buy count is consistent with active distribution. Sells with no buys at all count. |

### Contract authority and holder structure — [RugCheck](https://rugcheck.xyz) (Solana only)

| Check | Why it matters |
|---|---|
| RugCheck's own `rugged` mark | A token RugCheck itself marks as rugged is flagged, whatever the rest of its report says. |
| Mint authority | If not revoked, the deployer can mint more supply at any time and dilute holders to zero. |
| Freeze authority | If still active, the deployer can freeze your wallet and block sells. |
| LP locked / burned % | The locked dollars over the pooled dollars across every pool RugCheck lists, which is the figure RugCheck's own summary carries, and next to it the deepest pool's own figure. Flagged when either is under 50%: more than half of the liquidity, or of the main pool, can be withdrawn by whoever provided it. |
| Top-10 holder concentration | Above 50% means one coordinated dump ends the chart. |
| Insider wallet concentration | Wallets RugCheck flags as insider-controlled holding >15% is a separate, additive risk. |
| Explicit `risks[]` of level `danger` / `warning` | Surfaced verbatim, each as a flag. A risk can restate one of the checks above ("Top 10 holders high ownership" next to this scan's own top-10 flag); both count, so those facts weigh double in the verdict. |

### Contract behavior — [honeypot.is](https://honeypot.is) (Ethereum, BSC and Base)

| Check | Why it matters |
|---|---|
| Honeypot simulation | The contract is simulated end-to-end. If you can buy but the sell function reverts, it's a honeypot. "Can sell" is reported only when the simulation ran and answered no. |
| Buy tax / Sell tax | A sell tax above 10% is the contract skimming you on exit. |
| Open-source flag | Closed-source contracts can't be reviewed, so any behavior is possible. |

### When an answer is not what it should be

The sources are other people's services. For the same pools, the scan
aims to preserve every flag and refusal from 0.7.2.

- text where a number belongs, a list where an object belongs, a field
  that is missing: "not reported". No flag is raised on it, and the
  check is listed under `NOT CHECKED`;
- a figure too large to hold (`1e999`) is read as a huge figure and
  raises the flag a huge figure raises. The pools are put in order, their
  figures added up and the sums compared on the figures as they came,
  before any number is limited for display. Whole numbers stay whole, so
  counts of plus and minus 10^400 in two pools cancel and leave the real
  ones. A liquidity that is not a number is left as it is, so the pools
  come out in the order 0.7.2 put them in; read as zero it would send
  that pool to the end, and the scan could be made on another chain. If
  both sides of a ratio overflow, the ratio is listed under
  `NOT CHECKED`. A liquidity, volume, market-cap or
  fully-diluted figure of 10^15 dollars or more, above or below zero, is
  not one any market has: the comparisons still run on it, and the check
  it belongs to is also listed under `NOT CHECKED`, so a scan in which a
  pool reports one does not come out clean;
- `true` or `false` where a figure belongs is read as 1 or 0, as
  arithmetic always read it, and is also listed under `NOT CHECKED`;
- a yes/no field holding anything but a plain no (false, null, 0,
  empty) counts as a yes. The text `"false"` in honeypot.is's verdict
  field is therefore a honeypot, as it was in 0.7.2: for a trap check,
  an answer that is not a plain no is not taken for one.

`scripts/compare_with_0_7_2.py` runs the two versions side by side; the
figures are under [Corrections](#corrections-version-080-december-2026).

## Supported DEX chains

- **Solana**: full coverage (DexScreener + RugCheck). Auto-detected
  from a base58 mint address.
- **EVM**: full coverage (DexScreener + honeypot.is) on Ethereum,
  BNB Smart Chain and Base. honeypot.is answers for those three chains
  only (checked on 2026-12-28; for Arbitrum, Polygon, Optimism and
  Avalanche it replies "Invalid chain").
- **Arbitrum, Polygon, Optimism, Avalanche**: the market checks only.
  The contract check is listed under `NOT CHECKED`, and a scan with no
  flags ends `INCOMPLETE`, not clean.
- **A chain this tool has no id for, or no chain at all** (no pool found
  and no `--chain`): honeypot.is is asked about the same address on
  Ethereum, and the output says so. A trap found there counts as a flag;
  a fork such as PulseChain carries Ethereum's contracts at the same
  addresses. A pass there clears nothing: the contract check stays under
  `NOT CHECKED`. Up to 0.7.2 the answer for Ethereum was reported as the
  token's own, pass included.

## Exit codes (scan)

The scanner returns non-zero on findings, so it composes cleanly in shell
pipelines and CI checks.

| Code | Meaning |
|---|---|
| `0` | Every check ran and none raised a flag |
| `1` | Red flags raised (`RISKY` or `HARD PASS`) |
| `2` | Honeypot detected (highest severity) |
| `3` | No flags, but it could not tell: a check did not run (`INCOMPLETE`), or no pool was found for the address (`NO DATA`) |

A check "did not run" when its source did not answer, or answered
without the field the check reads. Each one is listed under
`NOT CHECKED` in the output and in `not_checked` in the JSON.

## Verdict thresholds (scan)

The verdict is a deterministic function of the flag list and is
documented as named constants in
[`memecheck/common/verdict.py`](memecheck/common/verdict.py):

- Honeypot detected → `HONEYPOT — do not buy` (exit 2)
- 4 or more flags → `HARD PASS` (exit 1)
- 1–3 flags → `RISKY — proceed only with money already written off` (exit 1)
- 0 flags and no pool found → `NO DATA` (exit 3)
- 0 flags and one or more checks did not run → `INCOMPLETE` (exit 3)
- 0 flags and every check ran → no automatic red flags (exit 0)

Tweak the constants if your risk tolerance differs.

## Sample output

Real answers for **$WIF** (`EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm`), an
established Solana memecoin, as the sources gave them on 2026-12-28. They are
saved in `tests/fixtures/` and a test rebuilds this block from them:

```
########## memecheck: EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm ##########

--- Market (DexScreener) ---
  Primary pool: $WIF/SOL on solana via raydium  (aggregated over 30 pools)
  Liquidity: $3.36M   MC/FDV: $108.31M   24h vol: $48.84K
  Age: 1133.6 days (27206h, earliest pool)
  Liq / MC ratio: 0.031
  24h vol / liq: 0.01x
  Low reported vol/liq, but DexScreener's token endpoint can under-count volume on large multi-pool tokens — eyeball the chart before trusting this.
  1 of 30 pools report no 24h volume; the total covers the rest.
  24h txns: 3182 buys / 3335 sells

--- Contract & holders (RugCheck / Solana) ---
  RugCheck score: 1 (lower = safer on the normalised scale)
  Mint authority: revoked
  Freeze authority: revoked
  LP locked/burned: 30.8% of pooled liquidity, 928 pools; deepest pool 0.0%
  Top 10 holders: 43.7% of supply

================ RED FLAGS ================
  [!] Only 30.8% of LP locked — the rest can be pulled.

Verdict: RISKY — proceed only with money already written off
Not financial advice. The checks catch rugs, not bad bets.
```

RugCheck lists 928 pools for this token. The largest one holds no locked
liquidity and the second largest is 99.7% locked; across all of them 30.8%
of the pooled dollars are locked.

And the EVM path against **PEPE** on Ethereum
(`0x6982508145454Ce325dDbE47a25d4ec3d2311933`), same day, also rebuilt by a test:

```
########## memecheck: 0x6982508145454Ce325dDbE47a25d4ec3d2311933 ##########

--- Market (DexScreener) ---
  Primary pool: PEPE/WETH on ethereum via uniswap  (aggregated over 15 pools)
  Liquidity: $25.53M   MC/FDV: $1.55B   24h vol: $617.70K
  Age: 1353.7 days (32488h, earliest pool)
  Liq / MC ratio: 0.016
  24h vol / liq: 0.02x
  Low reported vol/liq, but DexScreener's token endpoint can under-count volume on large multi-pool tokens — eyeball the chart before trusting this.
  24h txns: 740 buys / 539 sells

--- Contract (honeypot.is / EVM chainID 1) ---
  Honeypot check: can sell
  Buy tax: 0.0%   Sell tax: 0.0%

================ RED FLAGS ================
  [!] Liq/MC ratio 0.016 is very low — tiny float holding up a big 'valuation'.

Verdict: RISKY — proceed only with money already written off
Not financial advice. The checks catch rugs, not bad bets.
```

Both end `RISKY` with exit code 1. Neither has anything under `NOT CHECKED`,
so the section is not printed. When a source does not answer, it is:

```
================ RED FLAGS ================

================ NOT CHECKED ================
  [?] contract and holders — RugCheck did not answer (mint/freeze authority, LP lock, holder concentration)

Verdict: INCOMPLETE — no red flags in what could be checked, but 1 check did not run. Not a clean result.
```

### JSON mode

`--json` emits the same information as a structured object — flags, per-source
metrics, what was not checked, and the verdict — suitable for piping into other
tools. The same scan of $WIF, shortened to the main fields:

```json
{
  "address": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm",
  "chain_type": "solana",
  "chain": "solana",
  "sources": {
    "dexscreener": {
      "metrics": {
        "chain": "solana",
        "pool_count": 30,
        "liquidity_usd": 3359476.32,
        "market_cap_usd": 108308202.0,
        "volume_24h_usd": 48837.06,
        "liq_mc_ratio": 0.031,
        "age_hours": 27205.93,
        "not_checked": []
      }
    },
    "rugcheck": {
      "metrics": {
        "score": 1,
        "mint_authority": null,
        "freeze_authority": null,
        "lp_locked_pct": 30.83,
        "lp_pools_counted": 928,
        "top10_pct": 43.7,
        "not_checked": []
      }
    }
  },
  "flags": [
    "Only 30.8% of LP locked — the rest can be pulled."
  ],
  "not_checked": [],
  "complete": true,
  "verdict": "RISKY — proceed only with money already written off"
}
```

## Exit-liquidity simulator

The displayed price on a DEX is the *marginal* price of swapping one
infinitesimal unit. The price you actually pay on a real trade is determined
by the constant-product math against finite pool reserves. On thin pools, even
small buys walk the curve hard and the price you pay is meaningfully above
what the chart shows.

Pass `--buy-size <USD>` to simulate that explicitly:

```bash
memecheck <TOKEN_ADDRESS> --buy-size 100
memecheck <TOKEN_ADDRESS> --buy-size 25 --max-slippage 3
```

What it computes, for a constant-product AMM with reserves $(R_q, R_b)$ and
fee $f$ basis points:

$$\text{displayed price} = \frac{R_q}{R_b} \cdot P_q^\text{USD}$$

$$\Delta_b = \frac{R_b \cdot X(1 - f/10{,}000)}{R_q + X(1 - f/10{,}000)} \quad\quad \text{effective price} = \frac{X \cdot P_q^\text{USD}}{\Delta_b}$$

$$\text{price impact} = \frac{\text{effective}}{\text{displayed}} - 1$$

Where $X$ is your buy size in quote tokens and $\Delta_b$ is the number of base
tokens you actually receive.

The simulator reports two metrics:

| Metric | What it tells you |
|---|---|
| **Price impact** | How much higher than the displayed price you actually pay. This is the warning signal — scales with your trade size relative to pool depth. Flag at 5%, severe at 20%. |
| **Round-trip slippage** | What you'd lose buying then immediately selling. Reported as a sanity check, but capped by ~2 × fee on V2-style AMMs regardless of trade size — the fee stays in the pool. Not a useful measure of "stuck bag" risk. |

It also binary-searches the **max safe buy size** that keeps price impact under
your `--max-slippage` target (default 5%).

Sample output, a $100 buy of $WIF, rebuilt by a test from the answers
recorded on 2026-12-28:

```
--- Exit-liquidity simulator ---
  Exit-liquidity simulator (buy size: $100.00, fee 25 bps)
    Pool quote-side depth: $1.61M
    Displayed price:     $0.1087116259
    Effective buy price: $0.1089908558  (price impact +0.3%)
    Immediate round-trip: 0.50% loss  (would get back $99.50)
      — note: round-trip is bounded by ~2*fee on V2-style AMMs and is NOT a measure of 'stuck bag' risk.
    To stay under 5.0% PRICE IMPACT, buy ≤ $76.27K.
    Realistic (Jupiter, 1-hop route): price impact +0.00%  (vs +0.26% V2 single-pool estimate)
```

On a thin pool (~$100 quote-side depth) buying $10, the same metric
would read "price impact +11%" — a clear warning before you send the trade.

This is the check that would have caught the "I bought a 6000%-pumped memecoin
for $10 and now the unrealised P&L stays unrealised forever" failure mode.
That P&L was never realisable because the buy itself moved the marginal
price massively, and the pool can't absorb a sell of the resulting bag at
the displayed peak.

### Caveats

- The math assumes a **constant-product (V2-style) AMM**. Concentrated-liquidity
  pools (Uniswap V3, Orca Whirlpool, Meteora DLMM) are treated as if they were
  V2, and there the estimate can be wrong in either direction: too high for a
  small trade inside a range where the liquidity is concentrated, too low for
  a trade large enough to run past that range. Treat it as a rough guide on
  those pools, not as a bound.
- The simulator runs on the **deepest single pool**, not the aggregated route
  a real swap would take. Real routers (Jupiter on Solana, 1inch on EVM) split
  trades across pools and do better than this estimate.
- It does **not** account for MEV, sandwich attacks, or the pool's state
  changing between the time you check and the time you trade.

## `watch` decision rules

The DEX monitor polls the deepest pool's USD liquidity every
`--interval` seconds, maintains a rolling buffer, and evaluates three
rules with severity ordering `EXECUTE > ALERT > NONE`. "Liquidity" here
is twice the quote-side reserve in dollars: what can be taken out of
the pool by selling.

| Window | Use |
|---|---|
| Baseline (`L_0`) | Value when `watch` started — the reference for "is liquidity still where it was when you entered?" |
| 10s window | Fast-bleed signal |
| 60s window | Sustained-bleed signal |
| 300s window | Slow-bleed confirmation |

| Rule | Trigger | Action | Debounce |
|---|---|---|---|
| **Critical floor** | $L_t / L_0 < 0.5$ | `EXECUTE` | none |
| **Large single event** | $\Delta L_{10\text{s}} \le -20\%$ | `EXECUTE` | 2 consecutive ticks |
| **Slow bleed** | $\Delta L_{60\text{s}} \le -10\%$ AND $\Delta L_{300\text{s}} \le -15\%$ | `ALERT`, escalate to `EXECUTE` | escalate after 6 consecutive ticks |
| **No reading** | 3 polls in a row gave no reading, or the source stopped listing the pool | `ALERT` | none |

How to read them:

- **The change over a window of `W` seconds** shows the lower of two changes.
  Each rule counts consecutive ticks separately for each reference and
  fires when either count reaches its threshold. One change uses the
  most recent reading taken at
  least `W` seconds before the latest one (a reading more than `2W` old
  is not used: a reading from an hour ago says nothing about the last
  ten seconds). The other is measured from the oldest reading inside the
  last `W` seconds, the only one 0.7.2 used; the two counts never mix.
- **The 10-second rule needs a polling interval well under 10
  seconds.** It fires when a drop is seen on two ticks in a row, and the
  second tick sees a one-step drop only if it comes within 10 seconds of
  the first. A poll takes its interval plus the request, so `watch`
  says so at start-up from `--interval 9`.
- **A drained pool is a reading of zero**, which is the critical floor.
  A poll that fails, or a source that no longer lists the pool, is not a
  reading at all: every such poll is written to the audit log, and
  three in a row raise the "no reading" alert, because a monitor that
  cannot see the pool must say so. The all-clear goes out once three
  readings have arrived in a row. One or two readings between failures
  leave the same outage open, even over several cycles.
- **A poll's liquidity is the figure 0.7.2 worked out, whenever that is
  a finite number.** Figures that put it at zero or below (a reserve of
  `"0"` next to a healthy dollar figure, a negative price) are a reading
  of zero, which is the critical floor: 0.7.2 fired on these at once,
  and so does this version. A figure above zero is taken as it is. A
  liquidity that comes out infinite, or as no number at all, is not a
  reading. The poll is then read from whatever else it holds, and if
  that is nothing it is a poll without a reading: it is logged, and
  three in a row raise the alert above. 0.7.2 took an infinite figure
  for a reading, also for its baseline, after which every later reading
  was under the floor.
- **A watch started on an empty pool** says so, and takes its baseline
  `L_0` from the first reading that has liquidity in it. One more
  message says when that happens.
- **An alert that stays true is not repeated on every tick.** A new
  alert, a more severe one, and a different one go out at once; the
  same one again goes out every 5 minutes (`--alert-repeat SECONDS`,
  `0` for every tick). An alert that has been gone for three polls is
  forgotten, so if it comes back it is new and goes out at once. The
  tick rows on the console show every one. A channel that fails to
  deliver is tried again on every poll on which the alert still holds,
  which is when 0.7.2 sent it too; the channels that have it are left
  alone until the regular repeat. The retry runs beside the polling, so a
  channel that hangs does not hold up the next poll, and while one try is
  still waiting for its answer no second one is started.
- **A fall in this "liquidity" has two possible causes**: someone
  withdrew liquidity, or the price fell. In a constant-product pool the
  quote side shrinks with the square root of the price, so a 75%
  sell-off halves it with nobody withdrawing anything. Every alert
  therefore carries two numbers measured since the start: the pool's
  invariant √(base × quote), which falls only when liquidity is taken
  out, and the price. On concentrated-liquidity pools the invariant is
  a rough guide only.
- **The thresholds are hand-set.** Nothing in this repository measures
  them against real liquidity pulls; see
  [Measured performance](#measured-performance).

`EXECUTE` is currently informational — see
[Scope: no auto-execute](#scope-no-auto-execute) in Part 4 for the
choice not to sign or send transactions from this codebase.

## `watch` sample output

A real run of `memecheck watch EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm --max-ticks 14 --no-audit`
on 2026-12-28, default 5-second interval:

```
########## memecheck watch — $WIF/SOL on solana via raydium (EP2ib6dYdEeqD8MfE2ezHCxX3kP3K2eLKkirfPm5eyMx) ##########
alert channels: console

    # │      liq │      price │   vs L0 │   Δ 10s │   Δ 60s │    Δ 5m
─────┼──────────┼────────────┼─────────┼─────────┼─────────┼─────────
    1 │   $3.23M │  $0.109200 │  +0.00% │    ·    │    ·    │    ·
    2 │   $3.23M │  $0.109200 │  +0.00% │    ·    │    ·    │    ·
    3 │   $3.23M │  $0.109200 │  +0.00% │  +0.00% │    ·    │    ·
    4 │   $3.23M │  $0.109200 │  +0.00% │  +0.00% │    ·    │    ·
    5 │   $3.23M │  $0.109200 │  +0.00% │  +0.00% │    ·    │    ·
    6 │   $3.23M │  $0.109200 │  +0.00% │  +0.00% │    ·    │    ·
    7 │   $3.23M │  $0.109200 │  +0.00% │  +0.00% │    ·    │    ·
    8 │   $3.23M │  $0.109200 │  +0.00% │  +0.00% │    ·    │    ·
    9 │   $3.23M │  $0.109200 │  +0.00% │  +0.00% │    ·    │    ·
   10 │   $3.21M │  $0.108000 │  -0.60% │  -0.60% │    ·    │    ·
   11 │   $3.21M │  $0.108000 │  -0.60% │  -0.60% │    ·    │    ·
   12 │   $3.21M │  $0.108000 │  -0.60% │  +0.00% │    ·    │    ·
   13 │   $3.21M │  $0.108000 │  -0.60% │  +0.00% │  -0.60% │    ·
   14 │   $3.21M │  $0.108000 │  -0.60% │  +0.00% │  -0.60% │    ·
```

At the tenth reading the pool's depth fell by 0.6% (the price went from
$0.1092 to $0.1080). No rule is anywhere near firing on that, so there
is no alert in it. Rules of thumb when reading it:

- `·` means there is no reading old enough for that window yet. The
  10-second column fills at the third tick, the 60-second column after a
  minute (tick 13 here), the 5-minute column after five.
- A move shows in the 10-second column on the tick it happens and on
  the next one, then leaves it; it stays in the 60-second column for a
  minute.
- `[NONE]` rows have **no action text**. When `ALERT` or `EXECUTE`
  fires, it shows up as a coloured callout indented under the data row
  (yellow ⚠ for ALERT, red ⛔ for EXECUTE) so it stands out instead of
  drowning in a column of "NONE"s.
- The data row keeps printing every tick so you can confirm the tool is
  still alive and the deltas are still where you'd expect. A failed poll
  prints a `! poll error` line on stderr in its place.

## DEX-specific caveats

- **REST polling, not websocket subscriptions.** The slow-bleed case
  (the primary value prop) works fine at 5-second cadence; atomic LP
  pulls or millisecond-scale moves are detected one poll late by
  design. See
  [The watch loop is REST-polling](#the-watch-loop-is-rest-polling) in
  Part 4 for the architectural reasoning.
- **One pool at a time.** The monitor watches the pool DexScreener
  reports as deepest at startup. If that pool falls under half of its
  starting depth and another pool of the token holds at least 1.5 times
  as much, it switches to that pool and prints a notice; the baseline
  `L_0` stays that of the first pool, so restart if you want a fresh
  one. A pool emptied to zero is never switched away from: that is
  reported as what it is.
- **Strict windowed-delta semantics.** A delta over a window of `W`
  seconds is only computed once the readings span at least `W` seconds.
  The slow-bleed rule cannot fire in the first 5 minutes
  of a run — correct, but worth knowing.

---

# Part 2 — CEX perpetuals

For perpetual-futures positions on centralised exchanges. Funding,
basis, and open-interest signals are very different from on-chain pool
mechanics, so the rules and checks here are tuned for perp positioning
specifically. Coverage: Kraken Futures (primary) and Hyperliquid
(fallback for funding auto-fetch).

## CEX commands

### `cex-check` — pre-trade health screen

```bash
memecheck cex-check XRP                                   # screen the XRP perp
memecheck cex-check XRP --side short                      # add funding-direction analysis
memecheck cex-check BTC --json                            # structured JSON output
```

Pulls a live ticker from Kraken Futures and checks funding magnitude,
mark-vs-index basis, 24h volume, bid-ask spread, and 24h price move.
Adding `--side long` or `--side short` makes the funding-direction
check side-aware — it flags only when funding works *against* your
intended direction.

### `cex-prep` — composed pre-entry workflow

```bash
memecheck cex-prep XRP --account 1000 --entry 1.16 --stop 1.20 --leverage 5
memecheck cex-prep BTC --account 5000 --entry 64500 --stop 63000 --hold-hours 72
```

`cex-check` + `plan`, gated on `HARD PASS` like `prep`. Funding rate
is auto-fetched from the same ticker call, and the contract's margin
schedule is read from Kraken's public instruments list (one more
request), so the liquidation distance uses Kraken's default margin
levels for that contract and that position size. A ticker that lacks one
of the figures the screen reads ends `INCOMPLETE` (exit 3), not clean,
and the plan is printed under that warning. If no plan can be made of
the numbers, the screen is printed all the same, and a `HARD PASS` is
still exit code 2.

### `cex-watch` — real-time monitor

```bash
memecheck cex-watch XRP                                   # default 30s poll
memecheck cex-watch XRP --interval 10 --max-ticks 60
memecheck cex-watch BTC --side long                       # alert on long-side funding spikes
```

Polls Kraken Futures every N seconds and alerts on funding extremes,
basis blowouts, and OI drops. Uses the same console + JSONL audit +
env-gated push-channel machinery as the DEX `watch` (see Part 3 for
the shared alert configuration).

## What `cex-check` checks

Centralised-perpetual checks pulled live from
[Kraken Futures](https://futures.kraken.com), with optional side-aware
funding-direction analysis.

| Check | Why it matters |
|---|---|
| Funding magnitude (per 8h) | Annualised without compounding. Above ~0.05% per 8h (about 55% a year) is "crowded positioning" territory, and costly to hold through. |
| Funding direction vs side | If you're long and funding is positive (longs pay shorts), it's a daily headwind that your TP target must clear just to break even. Side-aware so the flag only fires when funding works *against* your direction. |
| Mark-vs-index basis | Perp premium / discount to spot. Sustained gaps above 0.5% almost always collapse via a violent unwind. |
| 24h volume | Below ~$1M of 24h volume signals a thin order book — stop-fill slippage will be material. |
| Bid-ask spread | Above ~20 bps means immediate-execution cost is meaningful before any price move. |
| 24h change | Above ±10% in 24h flags "you're chasing or fading after a violent candle" — statistically a coinflip entry. |

## `cex-watch` decision rules

Different signals than the DEX monitor, tuned to perp positioning:

| Rule | Trigger | Action |
|---|---|---|
| **Funding extreme** | funding magnitude per 8h reaches 0.05% (≈55% a year before compounding) or more | `ALERT` |
| **Funding direction unfavourable vs `--side`** | elevated funding (≥0.02% per 8h) working against your side | `ALERT` |
| **Basis blowout** | mark vs index gap of 0.5% or more in either direction | `ALERT` |
| **OI drop** | open interest sits 20% or more below the baseline | `ALERT` |

Pass `--side long` or `--side short` so the funding-direction rule
fires for *your* trade rather than just on magnitude. These conditions
last for hours, so a standing alert is sent when it appears or changes
and then every 5 minutes (`--alert-repeat`), not every 30 seconds.
Three polls in a row without a reading from Kraken raise an alert of
their own, as in `watch`. A figure in the ticker that is not what it
should be is read as `cex-check` reads it (`true` is 1, `1e999` is a
huge figure), so it raises the alert it raised in 0.7.2. A poll whose
mark price is missing, zero, below zero or not a number gave no reading.

## Supported CEX venues

- **Kraken Futures** is the primary source. Public, no auth, well-
  documented, non-China-aligned. Any symbol on their `PF_<TICKER>USD`
  perpetual listing works — BTC, ETH, SOL, XRP, DOGE, AVAX, ADA, and
  many more.
- **Hyperliquid** is the fallback for funding-rate auto-fetch when
  Kraken Futures doesn't list a symbol (typical for newer DEX-perp-
  only tokens like kPEPE, WIF perps, etc.).

## CEX-specific caveats

- **REST polling on a 30s cadence by default.** Funding rates and OI
  don't move sub-second; the slower cadence keeps you within Kraken's
  free-tier limits and is sufficient for the events the rules detect.
- **One symbol per process.** Run multiple `cex-watch` instances in
  parallel if you have multiple positions.
- **Funding sign convention matters.** Positive funding = longs pay
  shorts; negative = shorts pay longs. The planner and the side-aware
  rules respect this — see Part 4's "Engineering choices" for the math
  with worked examples.

---

# Part 3 — Position math and analytics

Venue-agnostic tools. The math works for any leveraged position on any
exchange (CEX perp, DEX perp, anything with a margin model). Pure-math
where possible — `plan` and `calc` never touch the network unless you
pass `--symbol`, which fetches the funding rate and, for Kraken, the
contract's margin schedule.

## `plan` — position sizing / R-multiples

```bash
memecheck plan --account 1000 --entry 100 --stop 96
memecheck plan --account 1000 --entry 1.16 --stop 1.20 --leverage 5 --symbol XRP
memecheck plan --account 1000 --entry 100 --stop 96 --tp 1 --tp 2 --tp 4
```

Pass `--symbol <TICKER>` to auto-fetch the current funding rate from
Kraken Futures (falls back to Hyperliquid if the symbol isn't listed
there). Explicit `--funding +0.05` always overrides the auto-fetch.

Computes position notional from your risk budget, the appropriate
liquidation distance for the leverage you're using, fees and funding
cost over your hold window, and prices for 1R / 2R / 3R take-profit
targets. It always prints the plan. When the stop is at or beyond the
liquidation price it says `DANGER` and exits 2; from 70% of the way
there it says `WARNING` and exits 1. It also says `DANGER` when the
position needs more margin than the account holds, when the venue does
not offer the leverage asked for at that size, and when the margin
posted at that leverage is not above the maintenance margin (the
position would be liquidated the moment it opened). Numbers it cannot
use (entry equal to stop, a risk above 100%, `nan`, a leverage of zero)
end in one line and exit 3, and so do numbers whose plan does not come
out in finite figures (an account of 1e308 with all of it at risk). Every `--json` output is
JSON: a figure that is not a finite number is written as `null`.

**Where the maintenance margin comes from.** The distance to liquidation
is roughly `1 / leverage − maintenance margin`, so the margin matters
most at high leverage. The plan prints the source next to the figure:

| You pass | Maintenance margin used |
|---|---|
| `--maint-margin 0.02` | that figure |
| `--symbol XRP` (venue Kraken, the default) | Kraken's default margin levels for the XRP perpetual (the `marginLevels` list of its public instruments answer), read live, at the step your position size falls in |
| the same, when Kraken cannot be reached, or `--venue kraken-futures` with no symbol | a copy of those lists taken on 2026-12-28: exact for BTC, ETH, SOL and fourteen other large contracts; for any other symbol, or none, a strict list (5% from the first dollar), which the plan names as a stand-in and not as that contract's schedule |
| `--venue bybit` or `--venue deribit` | a placeholder table that is **not** the venue's schedule; the plan says so |
| nothing | a flat 0.5% |

On 2026-12-28 Kraken's lowest maintenance margin was 0.5%, and only BTC,
ETH and SOL had it. XRP started at 1%, and 123 of its 195 perpetuals
started at 2.5% or more. The strict fallback is a list 55 contracts
shared; 194 of the 195 started at or below its 5%.

For larger positions Kraken's default can be lower than the old table.
This can affect BTC, ETH and SOL above $50,000 and 14 other contracts above
$500,000. For example, a $100,000 BTC position at 50× with a 1% stop
triggered DANGER in 0.7.2. Its 1% maintenance margin put liquidation
at the stop. With Kraken's default schedule copied on 2026-12-28, the
margin is 0.5% and the estimated liquidation distance is 1.5%, so the
warning disappears. The planner uses Kraken's figure even when lower.

**The default levels are not the only ones Kraken publishes.** The same
answer carries named schedules (`europa`, `europa_crypto`, `dlt`,
`dlt_onboarding`; 136 to 140 of the 195 contracts carry each). None of
them was laxer than the default list at any size, and most are stricter:
for BTC, 10% initial and 5% maintenance under `europa`, against 1% and
0.5% by default. (The professional lists of `dlt` and `dlt_onboarding`
equalled the default for 137 of the 140 contracts that carry them.) The
tool does not read them. If your account falls under one of them, pass
its figure with `--maint-margin`.

Bybit's own list for the BTCUSDT perpetual had 35 steps on 2026-12-28,
starting at 0.33% up to $300,000 and 0.5% up to $2,000,000; the `bybit`
table here has 0.4% up to $2,000,000. Deribit's public record for
BTC-PERPETUAL carries a maximum leverage and no table of margin by
size. Hence "placeholder".

## `calc` — liquidation-price calculator

```bash
memecheck calc --liq 0.0000123 --lev 10                   # both required
memecheck calc --liq 0.5 --lev 5 --json
```

Prints the approximate isolated-margin liquidation price for both
sides:

$$P_\text{liq}^{\text{long}} = P \left(1 - \frac{1}{L} + mm\right) \qquad P_\text{liq}^{\text{short}} = P \left(1 + \frac{1}{L} - mm\right)$$

Default $mm = 0.005$: the lowest figure in Kraken's default levels on
2026-12-28, which only three contracts had. Most ask for more, and then
the liquidation price is closer to the entry than `calc` shows. When the
margin posted, $1/L$, is not above $mm$ (from 200x at the default) there
is no room at all: the position would be liquidated as it opened, and
`calc` says that instead of printing a price. Pure math, no network, no
token lookup.

## `backtest` — replay a tape against the decision engine

```bash
memecheck backtest tape.csv                               # report Decider actions per tick
memecheck backtest tape.csv --labels labels.csv           # add precision/recall vs ground truth
memecheck backtest tape.csv --critical-ratio 0.4          # override threshold
memecheck backtest --corpus corpus/                       # every <event>/tape.csv on its own
```

CSV format: `timestamp,liquidity_usd,price_usd`. Labels CSV:
`timestamp,event` where event is one of `rug`, `migration`, `none`.
Four synthetic tapes ship in `samples/` for immediate use — try
`samples/atomic_pull.csv` and `samples/slow_bleed.csv`. The harness
runs the same `Decider` the monitor runs.

One tape is one pool, in time order: the decision engine measures
everything against the tape's first row, so several pools are replayed
one tape each (`--corpus`), and a tape that goes back in time is
refused. What a replay can and cannot show is under
[Measured performance](#measured-performance).

## `journal` — trade-prep history

```bash
memecheck journal                                         # last 20 entries
memecheck journal --last 50
memecheck journal --symbol XRP                            # filter
memecheck journal --json
```

Every `prep` and `cex-prep` run that reaches a verdict is logged with
it to `~/.memecheck/journal.sqlite`: planned notional, timestamp, and
whether the plan was refused or forced. Refused runs and `--json` runs
are logged too. A run that stops before a verdict (numbers the planner
cannot use, a symbol Kraken does not list) is not. The viewer lets you
close the feedback loop between *what the tool said* and *what
actually happened*.

## Alert channels (shared by `watch` and `cex-watch`)

Both real-time monitors use the same alert dispatcher. All channels
are off-by-default and constructed only if their environment variables
are set. The console channel is always on.

```bash
# Telegram — create a bot via @BotFather, /start it, get your chat id.
export MEMECHECK_TELEGRAM_TOKEN="123456:ABC-DEF1234ghIkl..."
export MEMECHECK_TELEGRAM_CHAT_ID="987654321"

# Discord webhook — channel settings → Integrations → Webhooks → New.
export MEMECHECK_DISCORD_WEBHOOK="https://discord.com/api/webhooks/..."

# ntfy — pick a hard-to-guess topic, install the ntfy app, subscribe.
export MEMECHECK_NTFY_TOPIC="memecheck-yourname-9f2a"
export MEMECHECK_NTFY_SERVER="https://ntfy.sh"   # optional, default shown
```

Set zero of these and the monitor still works — alerts go to stderr
and the audit log. Set all three and every alert fans out to console +
phone + Discord in parallel.

An alert that stays true is sent again every 5 minutes, not on every
tick; `--alert-repeat SECONDS` changes that (`0` sends every tick). A
new alert, a more severe one and a different one are always sent at once.

## Audit log (shared)

Every monitor run writes a newline-delimited JSON file to
`./audit/<chain>-<addr-fingerprint>-<utc-timestamp>.jsonl` by default
(override with `--audit-dir`, disable with `--no-audit`). One entry per
reading with its decision, one per poll that gave no reading, one per
alert sent (with the number of ticks it was held back since the last
one), plus `start` and `stop` markers.

## Where to run the monitors

- **Your laptop while open** — fine for short positions, dies when the
  lid closes.
- **A small VPS** (~$5/month) inside `tmux` or `screen` so it survives
  SSH disconnects. The right answer for any position you care about for
  more than a few hours.
- **A Raspberry Pi** at home if you've got one.

## Backward-compatible invocations

```bash
memecheck <ADDRESS>                                       # implicit scan
memecheck --liq 0.01 --lev 5                              # implicit calc
python3 -m memecheck <ADDRESS>                            # if not installed
python3 memecheck.py <ADDRESS>                            # if not installed, from repo
```

## Help

```bash
memecheck --help                                          # top-level menu
memecheck scan --help                                     # subcommand-specific
memecheck cex-check --help
memecheck plan --help
memecheck backtest --help
```

---

# Part 4 — Under the hood

`--liq <entry> --lev <leverage>` prints the approximate isolated-margin
liquidation price for both sides. The formulas, with maintenance margin $mm$:

$$P_\text{liq}^{\text{long}} = P \left(1 - \frac{1}{L} + mm\right) \qquad P_\text{liq}^{\text{short}} = P \left(1 + \frac{1}{L} - mm\right)$$

The default $mm = 0.005$ matches typical perp-DEX defaults. The calculator is a
sanity check — it ignores funding, slippage, and venue-specific liquidation
auctions, all of which make your real liquidation closer than this number.

## How it works

A reader's guide to the mechanics. Read this once and you can extend,
debug, or explain any part of the tool from first principles. The
architecture diagram at the top of the README is the visual companion
to the prose below.

### The data flow, one tick at a time

Every part of the tool, whether a one-shot `scan` or a long-running
`watch`, follows the same shape. Trace a single observation through:

1. A **source** emits an `Event` — for `watch`, a GET through
   `urllib.request` against DexScreener; for `cex-watch`, a GET of Kraken
   Futures `/tickers`; for `backtest`, the next CSV row. The event is a
   frozen dataclass with the raw numbers (reserves, mark, basis) and a
   unix timestamp. A poll that gives no reading emits a gap in its place.
2. The runner appends the event into **state** — a `deque(maxlen=512)`
   of past events. State is the only thing that holds memory.
3. The runner calls the **decider** with the current state. The decider
   reads recent events, computes windowed deltas, walks its rules in
   priority order, and returns a `Decision(action, reason, metrics)`.
4. If the action is `ALERT` or `EXECUTE`, the **action layer** fans the
   decision out to whatever channels are configured. Console always
   gets it; the optional channels run in parallel via
   `asyncio.gather`.
5. **Audit** writes one JSONL line per event with the raw observation
   and the decision, one per gap, and one per alert sent with its
   dispatch results. The file is line-buffered so a crash never loses a
   tick that was already evaluated.

The five steps are layers, not files. Each layer talks to the next
through a `dataclass(frozen=True)` and never reaches across. The same
decider can run on live DexScreener events or on a CSV tape — that's
why `backtest` replays tapes through this engine and has none of its own.

### Architectural layers

The repository organises those five steps into three concrete layers,
each replaceable on its own:

| Layer | What it does | Concrete modules |
|---|---|---|
| **Source** | Pulls live data, yields events | `monitor/source.py` (DexScreener), `monitor/cex_source.py` (Kraken Futures), `common/funding.py` (Kraken + Hyperliquid funding) |
| **State + decision** | Pure logic over a rolling buffer | `monitor/state.py`, `monitor/decision.py`, `common/cex_health.py` |
| **Action** | Audit, alert, optionally execute | `monitor/audit.py`, `monitor/action/alert.py` |

Add a new exchange by writing a new source. Add a new rule by editing
the decider. Add a new alert channel by implementing one method. None
of those touch the other layers.

### How the alert dispatcher fans out

`AlertDispatcher` holds a list of `AlertChannel` instances. On
construction it inspects environment variables and only instantiates the
channels whose credentials exist:

```
console      always (writes to stderr)
telegram     iff MEMECHECK_TELEGRAM_TOKEN + MEMECHECK_TELEGRAM_CHAT_ID
discord      iff MEMECHECK_DISCORD_WEBHOOK
ntfy         iff MEMECHECK_NTFY_TOPIC
```

When `dispatch(decision, event, header)` is called, it submits each
channel's `send_sync` to the asyncio executor pool and awaits them all
together, so a slow Telegram API call doesn't hold up the Discord
webhook. The watch waits for initial sends and regular repeats. Each
POST uses a 10-second timeout. Retries run in the background, one per
alert at a time, so a slow retry does not delay the next poll. The log
records the result of each send and the tick it belongs to, so a retry
that took long can be written after a later tick's record. On shutdown
the watch waits for outstanding retries before closing the log.

### How the journal stores entries

The trade journal uses stdlib `sqlite3` with a single table:

```
trades(id, ts, iso_ts, venue, symbol_or_addr, side,
       account_usd, entry_price, stop_price, leverage,
       position_notional_usd, risk_usd, verdict,
       refused, forced, funding_per_8h_pct, notes)
```

Indexes on `ts` and `symbol_or_addr` so common queries — recent
activity, per-symbol history — are sub-millisecond even after thousands
of trades. SQLite gives atomic single-statement writes for free; flat
files would need explicit locking on concurrent appends and would not
support filtered queries without scanning the whole file.

`prep` and `cex-prep` call `log_entry` as soon as the verdict and the
gate decision are known, before anything about the plan is printed, so
a refused run is recorded as well. The write is wrapped in a
`try/except` so a journal failure can never crash a prep run.

### How the backtest harness works

Given a tape of `(timestamp, liquidity_usd, price_usd)` rows, `replay`
constructs synthetic `LiquidityEvent`s, feeds them into `MonitorState`
in order, and asks the same `Decider` you'd use in production what it
would have done. Every non-`NONE` decision is recorded with its
timestamp and reason. If a labels file is provided, each labelled rug
is matched against the actions within `±60s` (default tolerance), and
the report includes:

$$\text{precision} = \frac{\text{actions that matched a rug}}{\text{total actions}} \qquad \text{recall} = \frac{\text{rugs matched}}{\text{rugs in labels}}$$

Tweaking `--critical-ratio` and re-running gives you a quick sensitivity
analysis — *how much does pulling the critical-floor threshold from 0.5
to 0.4 cost in recall?* Read recall next to the share of rows on which
the alarm was on at all: an alarm that is always on has 100% recall.

## Concepts & terminology

The financial mechanics the tool reasons about. Skim if you're already
fluent; read if any of the term in a flag or note is unfamiliar.

### Automated market maker (AMM)

A smart contract that holds two token reserves $R_b$ and $R_q$ and lets
anyone swap between them by paying into one side and withdrawing the
other. The simplest invariant is **constant product**:

$$R_b \cdot R_q = k \text{ (constant)}$$

Swapping $\Delta_q$ in changes the reserves to $(R_b - \Delta_b, R_q + \Delta_q)$
where $\Delta_b$ is computed so the product is preserved. The displayed
"price" of base in quote is $R_q / R_b$, which is the *marginal* price
for an infinitesimal trade. Larger trades walk the curve and pay
more — that's price impact.

Raydium, Uniswap V2, PancakeSwap, and pump.fun all use this shape with
different fee parameters. Uniswap V3, Orca Whirlpool, and Meteora DLMM
use **concentrated liquidity**, where each LP picks a price range; the
math reduces to constant-product *within* a price tick and re-balances
on tick crossings. The tool treats them all as V2 because the cross-
tick details require per-pool state. On those pools the V2 estimate is a
rough guide that can err either way: too high for a small trade inside a
range where liquidity is concentrated, too low for a trade that runs
past it.

### Perpetual futures ("perps")

A derivative contract that tracks the spot price of an asset but never
expires. Long if you think the asset goes up, short if you think it
goes down. Because there's no expiry to settle against, exchanges use
**funding rates** to keep the perp's price close to spot — see below.

The price you trade against on the exchange is the **mark price**, a
funding-adjusted index designed to resist manipulation by a single bad
print. The **index price** is the weighted spot average across several
venues. The **last price** is the most recent fill — useful for charts
but a bad trigger for stops, since it can be wicked.

### Funding rate

A periodic payment between the long and short sides of a perpetual. If
the perp trades above spot (positive basis), longs pay shorts; if it
trades below (negative basis), shorts pay longs. The payment is sized
to converge the perp back to spot. Funding is paid every cycle:

| Venue | Cycle |
|---|---|
| Kraken Futures | 1 hour (absolute USD/contract/hour units) |
| Binance, Bybit, OKX | 8 hours |
| Deribit, BitMEX | 8 hours |
| Hyperliquid | 1 hour |

memecheck normalises everything to **percent per 8h** so a single
number is comparable across venues, regardless of native cycle length.
For Kraken, the conversion is

$$\text{pct}_{8h} = \frac{\text{absolute rate}}{\text{mark}} \cdot 8 \cdot 100$$

For Hyperliquid (which already publishes a relative per-hour rate),

$$\text{pct}_{8h} = \text{rate} \cdot 8 \cdot 100$$

**Sign convention is universal**: positive funding means longs pay
shorts, negative means shorts pay longs. A short with negative funding
is paying out of pocket every cycle; a long with negative funding is
collecting.

### Open interest (OI)

The total notional value of all open perpetual positions on a contract.
Rising OI with rising price means new longs are entering (bullish
positioning). Falling OI in either direction usually means positions
are *closing* — sometimes voluntarily, sometimes via liquidation. A
sudden 20%+ drop in OI is the canonical signature of a liquidation
cascade or a cohort of leveraged shorts getting force-closed.

### Basis (perp premium / discount)

The percentage difference between the perp's mark price and the spot
index:

$$\text{basis} = \frac{\text{mark} - \text{index}}{\text{index}} \cdot 100\%$$

A positive basis ("premium") usually means leveraged longs are aggressive;
a negative basis ("discount") means leveraged shorts. Sustained basis
above ~0.5% is rare on a deep perp and usually collapses violently
within minutes — that's why `cex-check` flags it.

### Isolated vs cross margin

Two modes for how exchanges treat collateral.

- **Isolated margin.** Each position has its own dedicated chunk of
  collateral. If the position is liquidated, you lose that chunk
  exactly — never more.
- **Cross margin.** All positions share the futures wallet as collateral.
  Lower margin requirements (a winning position can subsidise a losing
  one), but a single cascade can liquidate *all* your positions.

The planner's liquidation calculation assumes **isolated**. Use
isolated for any high-volatility or low-conviction trade — the worst
case is bounded.

### Liquidation & maintenance margin

Your position is liquidated when your remaining collateral falls below
the exchange's **maintenance-margin requirement (MMR)** for that
position. For an isolated long at leverage $L$ with MMR $m$, the price
at which this happens is approximately

$$P_\text{liq} \approx P_\text{entry} \cdot \left(1 - \frac{1}{L} + m\right)$$

For a short, the sign in front of $1/L$ flips. Real exchanges use
*tiered* MMR — bigger positions need a higher $m$ — which means your
real liquidation is closer to entry than this formula suggests once
your notional is large. The calculator uses a constant $m = 0.005$
(0.5%) and the planner's safety check warns you when the stop sits
within 70% of the liquidation distance.

### Auto-deleveraging (ADL)

When a liquidation cascade overruns the exchange's insurance fund, the
exchange force-closes *profitable* positions on the opposite side at
the bankruptcy price to make the insurance fund whole. Your winning
position can be closed at a worse price than your TP. ADL queue
position is published by most CEXes and roughly tracks "how big and
how profitable is your position relative to others on this side."
Reduce size before known event-day risk to lower ADL exposure.

### MEV and sandwich attacks

On EVM chains, the public mempool lets searchers see pending swaps
before they're confirmed. A sandwich attack puts a buy *before* your
buy (driving price up) and a sell *after* your buy (taking the gain).
Mitigation: set tight slippage tolerance on the router, use private
mempool services (Flashbots Protect, MEV-Share), or batch through a
solver-based aggregator that gives MEV protection.

### R-multiples and position sizing

If you risk dollar amount $R$ on a trade with a stop at distance $d_\text{sl}$
percent below entry, then by definition the position notional must be

$$N = \frac{R}{d_\text{sl} / 100}$$

so that hitting the stop loses exactly $R$. Every take-profit target
is then expressed in *multiples of R*: a 2R TP means a position closed
there nets $2R$ minus fees and funding. Long-run profitability requires

$$E[\text{trade}] = p_w \cdot \overline{k_w} - p_l \cdot 1 > 0$$

so on a typical 35–50% win rate the average winner has to be at least
2R. The planner shows 1R / 2R / 3R as default targets because below
1.5R you're basically a coinflip after costs.

### Debounce (in the decision engine)

A counter that increments while a rule's condition holds and resets to
zero when it stops. A rule "with debounce N" fires only when the
counter reaches N — i.e. when the condition has been true for N
consecutive ticks. Used to suppress one-tick noise spikes that would
otherwise fire ALERT on a single bad polled sample. The slow-bleed
rule has the highest debounce (6 ticks ≈ 30 seconds of sustained
decline) because slow rugs are rarely a one-tick event.

### Price impact vs round-trip slippage

Two different things the user can ask about a buy:

- **Price impact** is how much higher than the displayed marginal
  price you *actually pay* on the buy, due to walking the curve. Grows
  monotonically with trade size relative to pool depth. This is the
  meaningful warning signal for "is this pool too thin for my buy?"
- **Round-trip slippage** is what you'd lose buying and immediately
  re-selling at the new pool state. On a constant-product AMM with fee
  $f$, this is bounded by approximately $2f$ regardless of trade size,
  because the fee stays in the pool and is partially recovered on the
  re-sell.

`scan --buy-size` reports both, but flags only on price impact —
because round-trip on a V2 AMM is structurally bounded and can't tell a
healthy pool from a thin one.

## What the thresholds express

Every magic number in the codebase is a named constant near the top of
its module, so anyone can grep for them and override them via
`DecisionConfig` or a CLI flag. Here's what each one *expresses*:

| Constant | Value | What it expresses |
|---|---|---|
| `THIN_LIQ_USD` | $20,000 | The level below which a $50–100 retail buy moves the price >1% by itself. |
| `LOW_LIQ_MC_RATIO` | 0.03 | The boundary between "tradeable float" and "tiny float propping up a big nominal valuation." Most legit memecoins sit between 0.03 and 0.10. |
| `WASH_VOL_LIQ_RATIO` | 50× | Healthy organic trading rarely turns the pool over more than 50 times in 24h. |
| `DEAD_VOL_LIQ_RATIO` | 0.05× | Below this, the token isn't really trading. Gated to liquidity under $2M to avoid mis-firing on multi-pool mega-caps that DexScreener under-counts. |
| `HARD_PASS_FLAG_COUNT` | 4 | The point at which the cumulative weight of issues makes "RISKY" feel dishonest. Three is "messy"; four is "the deck is stacked." |
| `EXIT_SLIPPAGE_FLAG_PCT` / `_SEVERE` | 5% / 20% | A 5% price-impact buy is bearable on a 1R-or-better thesis; 20% means a quarter of the alpha is already eaten by the curve before the chart moves. |
| `critical_liq_ratio` | 0.5 | Half the liquidity gone vs your `L_0` baseline. A round number, chosen by hand. |
| `large_event_pct` (10 s window) | −20% | Meant to sit above ordinary memecoin volatility: a fifth of the depth gone within 10 seconds. |
| `slow_bleed_60s_pct` / `slow_bleed_300s_pct` | −10% / −15% | A coordinated decay slow enough to dodge the large-event rule but persistent enough that both the 60-second and 5-minute windows agree something is wrong. |
| `slow_bleed_debounce` | 6 ticks | About 30 seconds at the default 5s cadence. Below this, one bad poll can fire; above this, the rule misses real slow rugs. |
| `EXTREME_FUNDING_PER_8H_PCT` | 0.05% | About 55% a year before compounding. Funding at that level is expensive to hold through. |
| `BASIS_BLOWOUT_PCT` | 0.5% | The level above which a perp has noticeably decoupled from index. |

These are hand-set defaults. None of them has been measured against
outcomes, here or in any study this page can point to. The point of
putting them in named constants is that you can change them, and that
the backtest harness lets you replay a tape with different settings and
see what changes.

## Engineering choices

### The watch loop is REST-polling

Both `watch` and `cex-watch` poll their data source on an interval
(default 5s for DEX, 30s for CEX) rather than maintaining a persistent
websocket subscription. Mechanically this means:

- One synchronous `urllib.request.urlopen` per tick, run in the asyncio
  default executor so the main loop isn't blocked.
- The source object stores no connection state — every tick is fresh,
  so transient errors recover automatically on the next tick.
- A dead poll (HTTP 503, JSON decode failure, missing fields) calls the
  `on_error` callback and puts a gap into the stream in place of a
  reading. The loop keeps going, the gap is written to the audit log,
  and three gaps in a row raise an alert.

The cost compared to websockets: 5–30 second latency on detection
instead of sub-second. The benefit: no paid RPC required, no
reconnection logic, no dropped-subscription edge cases, and every
chain DexScreener indexes works for free. For the design goal — catch
slow bleeds and notify the user fast enough to react manually — 5
seconds is more than sufficient.

### Funding cost respects trade side

The planner computes funding as a **cost to the trader**, signed so
that positive means outflow and negative means inflow. The mechanism
is:

$$\text{funding signed} = N \cdot \frac{r}{100} \cdot \text{cycles}$$

$$\text{cost}_{\text{long}} = +\text{funding signed} \qquad \text{cost}_{\text{short}} = -\text{funding signed}$$

In words: positive funding $r$ means longs pay shorts. A long *pays*
that amount (positive cost). A short *receives* it (negative cost).
For negative funding the relationship flips. The simple
`net = gross - fee - cost` formula then works for both sides without
any sign tricks at the call site.

The XRP example: shorts paying $-0.014\%$ per 8h while you hold for
72 hours (9 cycles) on a $290 position gives

$$\text{cost} = -\left( 290 \cdot \frac{-0.014}{100} \cdot 9 \right) = +\$0.37$$

so a 1R short of $10 nets $\$10 - \$0.29 - \$0.37 = \$9.34$, not the
$10.08 the old (sign-bug) version reported.

### Stdlib-only runtime

Zero third-party runtime dependencies. The async monitor uses
`urllib.request` via `asyncio.run_in_executor` instead of `httpx`. The
CEX ticker fetch uses raw `urllib.request` with a hand-rolled JSON POST
instead of `requests`. The trade journal uses stdlib `sqlite3`. The
audit log uses plain text I/O.

Tradeoffs:

- ~20 lines more boilerplate per module compared to `httpx` or
  `requests`.
- No connection pooling, so high-frequency parallel calls would benefit
  from `httpx` — but the polling loops here are sequential by design.
- In exchange: `pip install memecheck` works with nothing else
  installed, no version conflicts, no transitive supply-chain risk,
  smaller install size, faster `pip install`, and trivially provable
  "this code didn't import anything that could phone home."

The constraint also forced cleaner interfaces — every module is
testable in isolation because there's no shared third-party state to
mock around.

### Dynamic source dispatch

`fetch_funding_rate` resolves its source functions by *name* at call
time, not by reference at import time:

```python
_SOURCE_NAMES = ("fetch_kraken_funding", "fetch_hyperliquid_funding")

def fetch_funding_rate(symbol):
    module = sys.modules[__name__]
    for name in _SOURCE_NAMES:
        fetcher = getattr(module, name)
        result = fetcher(symbol)
        if result is not None:
            return result
    return None
```

The mechanism matters in tests: `monkeypatch.setattr(funding_mod,
"fetch_hyperliquid_funding", ...)` only affects future attribute
lookups on the module, not function references that were captured into
a tuple at import time. Dynamic lookup makes each source individually
patchable without leaking test machinery into production code.

### Scope: no auto-execute

The `prep` and `cex-prep` workflows stop at the planning stage. They
print the position you'd take, but nothing in the codebase signs or
sends a transaction. The architecture supports a future `--execute`
flag (the alert dispatcher is shaped the same as a hypothetical
execute dispatcher would be), but adding it requires:

- A wallet-isolation strategy (burner key in env, never in repo)
- A swap router (Jupiter on Solana, 1inch on EVM)
- An MEV-protected send (Jito on Solana, Flashbots on EVM)
- A kill switch (file-based or signal-based)

The current scope is "tell the user what they should do" rather than
"do it for them." That's intentional and aligned with the project's
target use case: a person who wants to make better trades, not an
operator running a bot at scale.

## Domain assumptions

Things explicitly outside the model, so anyone using the output as
input to a real decision knows where the math stops:

- **DexScreener under-reports volume on multi-pool mega-caps.** The
  token endpoint sometimes misses pools; the "dead volume" flag is
  gated to liquidity under $2M to avoid false positives on large
  tokens. Eyeball the chart before trusting that flag.
- **CEX MMR is tiered, and differs by contract.** `calc`, and `plan`
  without a symbol, use a flat 0.5%. That is Kraken's lowest figure and
  only three of its contracts have it, so for anything else the real
  liquidation is closer to entry than they show. Pass `--symbol` to
  `plan` (or use `cex-prep`) to get the contract's own schedule from
  Kraken. For other venues, look the contract up at the venue.
- **Stop fills slip.** The planner uses the mid-price as the realised
  fill price. Real stop-market fills slip — especially on weekends and
  on thin-book CEX perps. Assume 0.5–1× ATR of additional slippage on
  volatile assets.
- **ADL on CEX perps isn't modelled.** Your winning TP can be force-
  closed at bankruptcy price during a cascade.
- **Funding is assumed constant over the hold window.** It can flip
  sign during volatile events. For long holds, bake in a buffer.
- **Smart-contract risk beyond honeypot.is.** Honeypot.is catches most
  malicious selling logic; it doesn't detect proxy-pattern abuse,
  governance attacks, oracle manipulation, MEV exposure, or bridge
  risk. The tool is not a code audit.
- **MEV / sandwich attacks** on DEX trades are out of scope. Mitigate
  at the router by setting tight slippage tolerance.
- **Concentrated-liquidity AMMs** are approximated as constant-product
  V2. On those pools the estimate can be too high (a small trade inside
  a deep range) or too low (a trade that runs past the range), so it is
  a rough guide, not a bound.

## Compared with related tools

memecheck doesn't replace the established risk surfaces — it composes
them. Worth knowing what already exists and what this adds.

| Tool | What it does well | What memecheck adds on top |
|------|-------------------|-----------------------------|
| **[RugCheck.xyz](https://rugcheck.xyz)** | Solana contract risk score, mint/freeze authority, holder concentration. Used by memecheck as a data source. | Composed with DEX market structure, exit-liquidity sim and EVM honeypot detection. One verdict instead of one signal. |
| **[GoPlus Security](https://gopluslabs.io/)** | Broad multi-chain token safety API. | memecheck doesn't currently integrate GoPlus; it's on the roadmap. Today: focused on Solana-RugCheck + EVM-honeypot.is for narrower but deeper coverage. |
| **[DexScreener](https://dexscreener.com)** + **[GeckoTerminal](https://geckoterminal.com)** | Price, depth, volume, holders for thousands of pools across all chains. Both used by memecheck as data sources with automatic fallback. | A decision layer on top of the raw data — flags, verdict, exit-liquidity simulation, planner integration. |
| **[Birdeye](https://birdeye.so)** | Solana market data + wallet analytics. | memecheck doesn't depend on Birdeye (no API key needed). Trade-off: less wallet behaviour signal; more transparency on what's being checked. |
| **[Cielo Finance](https://cielo.finance)** / **[Nansen](https://nansen.ai)** | Smart-money wallet tracking, on-chain flow. | Out of scope — those are research tools, memecheck is a pre-trade gate. RugCheck's own "Creator history of rugged tokens" risk is shown among the flags; this tool's `--check-deployer` is switched off. |
| **[Phantom wallet built-in scanner](https://phantom.app)** | In-wallet risk score before approving a swap. | Phantom's scanner is the right surface for casual trades. memecheck is the same idea but scriptable + composable with the planner + CEX coverage. |
| **No public peer for the CEX side.** | Funding-rate aggregators exist (CoinGlass, etc.) but there's no equivalent of "pre-trade screen + position math + real-time monitor" for perpetuals. | The full `cex-check` / `cex-prep` / `cex-watch` / `plan --venue` pipeline is the differentiated surface. |

The honest one-liner: memecheck's value isn't any individual data
source — it's the *integration* (DEX + CEX + position math + decision
layer) and the fact that it runs from one CLI with zero runtime
dependencies.

## Measured performance

**The monitor's thresholds are hand-set, and nothing in this repository
measures them against real liquidity pulls.** An earlier version of this
section said they were measured and reported 100% recall. What it
reported, and why that does not hold, is under
[Corrections](#corrections-version-080-december-2026).

What is here is a replay tool and four real price collapses to run it
on. They are in `corpus/`, one folder per event, and this replays each
on its own tape, against its own first row:

```bash
python -m memecheck backtest --corpus corpus/
```

With the default thresholds:

| event | chain | fall from the peak to the labelled hour | rows | rows with the alarm on | alarm at the labelled hour | alarm on before it |
|---|---|---|---|---|---|---|
| DOGEUS / WETH | Ethereum | −85.0% | 571 | 175 (31%) | no | 39 of 365 rows |
| ASTEROID / WETH | Ethereum | −80.3% | 1,000 | 494 (49%) | no | 329 of 744 rows |
| ODIC / USDT | BSC | −85.4% | 1,000 | 755 (76%) | no | 747 of 984 rows |
| SOLANGELES / USDC | Solana | −80.7% | 706 | 699 (99%) | yes | 128 of 132 rows |

How many events count as caught depends on how far from the labelled
hour an alarm may be. On the labelled row itself (the tool's default
tolerance of 60 seconds, on hourly rows) it is 1 of 4, at every critical
floor from 0.3 to 0.7. Within one hour either side it is 2 of 4, within
two hours 3, within eight hours 4. In the one event caught on the row,
the alarm had already been on for 128 of the 132 hours before it; and an
alarm that is always on scores 4 of 4 at any tolerance. So this replay
says nothing for the thresholds and nothing against them, for three
reasons that no sweep of settings can fix:

- **The bars are hourly.** The 10-second, 60-second and 5-minute rules
  need readings a few seconds apart. On hourly bars they never
  evaluate; only the critical floor can fire, and every alarm row in
  the table is a row under half of the tape's first row.
- **The "liquidity" column is not liquidity, and not a quantity of
  anything.** GeckoTerminal's free bars carry no reserves. 0.7.2 filled
  the column with the bar's volume times its closing price, taking the
  volume for a token count; it is already in dollars, so the column is
  dollar volume multiplied by price. At the four labelled hours it
  stands at 3.08, 0.76, 7.38 and 0.01 times the tape's first row (the
  dollar volume itself at 0.70, 3.21, 36.05 and 0.009 times). The four
  tapes are kept as 0.7.2 wrote them, because they are what its figure
  was computed on. They could not be converted anyway: 223 rows (213 of
  the ODIC tape, 10 of the SOLANGELES tape) sit on a one-cent floor the
  builder applied. The ODIC tape also holds one hour twice (rows 4 and
  5, identical); it is counted as written.
- **There is nothing to compare with.** The four were picked because
  they collapsed. Without pools that did not, a false-alarm rate cannot
  be measured.

The tapes were built with `scripts/build_corpus.py`, which finds
collapses by their shape (a peak, a fall of 80% or more, no recovery)
in GeckoTerminal's free hourly bars. Running it today scans the pools
that are live today and writes other events; give it a folder of its
own (`--output my_corpus/`) so that it does not add to the four. It now
writes the bar's dollar volume into the column, so its tapes do not mean
the same as those four.

What a real test needs: reserves read from the chain block by block
(Uniswap-V2 `Sync` logs, Solana vault balances) for pools whose
liquidity was verifiably pulled and for pools where it was not, sampled
every few seconds, with an alarm counted once per episode. That is not
built.

## Operational caveats

Distinct from the Domain assumptions section above (which lists what's
*mathematically* outside the model), these are the **data-source
quirks and runtime behaviours** you should know about when reading
output day-to-day.

- **DexScreener under-counts 24h volume** on large multi-pool tokens,
  which is why the "dead volume" flag is only raised below $2M of
  aggregated liquidity. Eyeball the chart before trusting that flag in
  isolation.
- **RugCheck, honeypot.is, Kraken Futures all have rate limits and
  occasional downtime.** When a source is unavailable, the run
  continues with a `… unavailable (reason)` note and the remaining
  sources still produce flags, but the verdict cannot be clean: with no
  flags it is `INCOMPLETE` (exit 3). The honeypot error reason is
  classified (chain not covered / rate-limited / 5xx / pair-not-found /
  timeout) so you can tell apart "wait a minute" from "this token isn't
  tradable."
- **Bonding-curve pools often come without a liquidity figure**
  (pump.fun pools before graduation, for one). For a Solana token the
  thin-liquidity check then runs on RugCheck's figure for the pools it
  lists: eight pump.fun tokens recorded on 2026-12-28 had between
  $1,373 and $3,590 there and no DexScreener figure. With no figure from
  either, "liquidity size" is listed as not checked; the check is not
  skipped in silence.
- **DexScreener returns every pool indexed against the token
  address**, which on forked EVMs (e.g. PulseChain mirrors of Ethereum
  contracts) can return unexpected primary pools. Use `--chain
  ethereum` (or whichever) to constrain the primary chain.
- **A clean verdict reflects only the mechanical checks listed.** It
  means every one of them ran and none raised a flag: "the contract
  isn't obviously rigged and the position math is defensible," not
  "this is a good trade." Narrative, market timing,
  and base-rate scepticism are still yours to apply.
- **No code-level audit.** The tool does not disassemble bytecode or
  run static analysis. It relies on honeypot.is's behavioural
  simulation and on RugCheck's aggregated risk data.
- **Funding-rate freshness.** Kraken Futures and Hyperliquid both
  publish near-realtime rates, but a sudden funding swing during a
  liquidation cascade can leave the displayed value seconds stale.

---

# Project meta

## Corrections (version 0.8.0, December 2026)

Earlier versions of this page, of the changelog and of the blog post
made statements that do not hold, and the tool had the defects behind
some of them. Listed here so that nobody has to diff to find out.

**The "100% recall" result came from the test tape, not from the
rules.** This page said the thresholds were "measured against real
on-chain rug events" with "100% event-level recall" on four events. The
four tapes had been joined into one file, 10 days apart, although each
runs between 24 and 42 days. The joined tape (3,277 rows) went back in
time at each of its three joins and had 1,484 distinct timestamps; every
pool was measured against the first pool's first hour, which put 2,516
rows (77%) under the critical floor; and three of the four labelled
moments shared their timestamp with rows of other pools. Replayed one
tape at a time, the labelled hour has an alarm in 1 of 4 events (2, 3
and 4 of 4 if the alarm may be one, two and eight hours away). The
tapes' "liquidity" column also turned out to be dollar volume multiplied
by price. The joined tape is gone, a tape that goes back in time is now
refused, and [Measured performance](#measured-performance) says what the
four tapes can and cannot show. To see the old figure, check out tag
`v0.7.2` and run `python -m memecheck sweep corpus/aggregated.csv
corpus/aggregated.labels.csv`.

**`scan` said "No automatic red flags" when it had not been able to
look.** With every source down, with an address that is no token, or
with one source silent, the verdict was the clean one and the exit code
0; exit code 3, documented as "no data", could not be reached. A RugCheck
answer without authority fields was printed as "Mint authority:
revoked", and a honeypot.is answer without a verdict as "can sell". A
pool reporting zero liquidity was treated as unknown, which skipped the
thin-liquidity flag; sells with no buys at all switched the sell-pressure
check off. A clean verdict now needs every check to have run, and
`NOT CHECKED` lists the ones that did not. `cex-check` had the same gap
(a ticker with nothing but a price read as clean) and the same fix.

**Chains.** Naming a chain now selects only its pools. Flags caused
solely by pools on another chain disappear. In 0.7.2, `--chain` with
a short name such as `arb`, or with a chain
the token is not on, fell back to adding up the token's pools on every
chain: `scan 0x6982…1933 --chain base` (PEPE, which has no pool on Base)
reported its Ethereum and PulseChain pools together as the answer. This
page listed seven EVM chains for the contract check; honeypot.is answers
for three. A token on a chain the tool had no id for was checked against
Ethereum and the answer reported as its own, pass included. The question
still goes there, because a trap at the same address counts; a pass
there now clears nothing, and the output names the chain that was asked.

**"LP locked" was read from one pool.** The figure came from the first
pool in RugCheck's list. For BONK on 2026-12-28 that pool was 100%
locked while 38% of the token's pooled liquidity was. Both figures are
read now, and either one under 50% raises the flag.

**`watch` was blind at the moment it is for.** A failed poll, a pool
the source no longer listed and a pool drained to zero each produced a
line on stderr and nothing else: no tick, no alert, no record in the
audit log. The 10-second rule asks for a drop on two ticks in a row; it
was measured in a way that, with polls arriving 5.05 to 5.64 seconds
apart, showed a one-step drop on one tick only, so it could not fire on
a drop that happens in one step. Both ways of measuring are used now,
so that no fall 0.7.2 caught is caught later. An alert that stayed true
was sent again on every tick. The sample output on this page was not a
real run:
it showed a slow-bleed alert at −0.4%, where the rule needs −10% and
−15%.

**The planner.** The margin table presented as Kraken's published one
was not Kraken's: it started at 0.4% for every contract, where Kraken's
lowest is 0.5%, XRP's is 1% and most contracts start at 2.5% or 5%. For
positions up to $50,000 liquidation was therefore shown further from the
entry than it is; above that the table could be wrong in either
direction. The Bybit and Deribit tables are not those venues' schedules
either, and are now labelled as placeholders. This page said `plan`
"refuses to print" an unsafe plan; it always prints. A leverage whose
posted margin is under the maintenance margin was called safe (50x with
a 5% maintenance margin printed "stop is comfortably inside liquidation
distance"). `prep` costed a spot purchase with a perpetual's fee,
funding and liquidation price. A position needing more margin than the
account holds raised no objection, a short's distant targets were
printed as negative prices, `nan` was accepted as a number, and unusable
numbers ended in a traceback.

**Smaller things.** `scan --check-deployer` never ran: it answered
"token isn't on Solana" for every token, Solana ones included. It is
switched off and says so, because as written it could name the wrong
wallet. Refused and `--json` runs of `prep` were not written to the
journal that "every call" was said to be logged in. The tests wrote to
the real `~/.memecheck/journal.sqlite`. This page gave the number of
tests as 261 when it was 269, said 10 subcommands when there were 12,
named `httpx` in a tool that has no dependencies, and called an estimate
that can be too low "conservative". The blog post said ignoring margin
tiers understates the distance to liquidation by about ten times; it
overstates it, by the difference between the two margins. `calc --liq
100 --lev 250` printed a long's liquidation price of 100.1, above its
entry, as "a 0.1% adverse move wipes you"; at that leverage the margin
posted is under the maintenance margin and the position cannot be held
at all, which is what it says now. A tape row of `nan` went through the
rules as if nothing had happened; it is refused.

**What the correction was held to.** Whatever 0.7.2 flagged, refused
or alerted on is still flagged, refused or alerted on, and no later,
for the same pools, tickers and readings. Four things are outside that
rule, on purpose:

- The liquidation planner uses the exchange's default schedule for
  Kraken, as described above, also where that is lower than the old
  table.
- A plain `prep` plans a spot purchase, which has no liquidation. The
  `DANGER` or `WARNING` that 0.7.2's leveraged plan carried for the same
  numbers, and the exit code 2 or 1 that came with it, are not there.
- `--chain` naming a chain the token has no pool on gives `NO DATA` for
  the market checks. 0.7.2 ran them on the pools of the other chains and
  reported their flags as this chain's.
- `watch` does not take a liquidity that comes out infinite for a
  reading. 0.7.2 did, also for its baseline, and then fired on every
  later reading.

`scripts/compare_with_0_7_2.py` runs this version and the `v0.7.2` tag
side by side on inputs generated from a fixed seed: answers from the
three sources, three in four of them with one or more fields replaced
by unexpected values; lists of pools on up to three chains; `prep` runs
on those answers; whole runs of the command line with only the HTTP
request replaced; liquidity tapes at real poll timing, with and without
channels that are down for parts of the run; sequences of pool polls
and of exchange tickers with odd figures; and `cex-prep` runs.

```bash
git archive v0.7.2 memecheck | tar -x -C /tmp/v072
python scripts/compare_with_0_7_2.py --old /tmp/v072
```

On its default 20,000 answers, 0.7.2 flagged 11,985 (1,187 `HONEYPOT`,
4,861 `HARD PASS`, 5,937 `RISKY`). None of them has a lower verdict or
fewer flags now; 559 of the `RISKY` ones are `HARD PASS`. Of the 521 it
called clean, 68 still are; the others are `RISKY` (96), `INCOMPLETE`
(179) or `NO DATA` (178). On the remaining 7,494, 0.7.2 ended in a
traceback and gave no verdict; this version gives one for each, and for
10 of them it is the clean one. These include numeric text that can
be read, fields outside the checks and missing data in one pool among
several.

Of 20,000 lists of pools, 0.7.2 chose a pool in 18,173 (the others ended
in a traceback), and in all of them this version scans the same pool on
the same chain, with the pools in the same order. Of 5,000 `prep` runs,
in text and in JSON, 0.7.2 reached a verdict in 2,692; in each of those
the verdict now is the same or a stronger one, with no fewer flags, no
plan is printed where 0.7.2 printed none, and a refusal is still exit
code 2. Of 6,000 runs of `scan` and `prep` end to end (figures at the
edge of what a float holds, the GeckoTerminal fallback, pools on
several chains, option values `scan` cannot use), 0.7.2 reached a
verdict in 5,652, and each of those holds in the same way.

On its default 2,000 tapes
(288,980 ticks) the rules never say less on any tick than they did: an
alert comes on the same tick in 940 tapes, earlier in 112, and in 86
where 0.7.2 raised none. On 2,000 tapes with two channels that are each
down for parts of the run, 0.7.2 got 65,823 messages through; for every
one of them this version had the same alert, or a stronger one, through
to that channel by then. Of 4,000 sequences of pool polls with odd
figures, 0.7.2 ended in a traceback in 714; in 48 of the others its
alert came after it had taken a liquidity of infinity for a reading,
which is the difference named above, and in none of the rest is this
version's first alert later. Of the 4,374 times a rule fired in 0.7.2
on 15,000 polls of exchange tickers, it fires on the same poll now each
time. Of 5,000 `cex-prep` runs, 0.7.2 reached a verdict in 4,703; each
of those has the same verdict or a stronger one now, with no fewer
flags, and a `HARD PASS` is still exit code 2.

The scans are made on a chain both versions can read. What happens on
other chains and with `--chain` is covered by the tests, not by this
comparison.

## Built with AI assistance

Code generation, refactoring, and most of the test scaffolding were
done in collaboration with [Claude](https://claude.ai). The original
~350-line `memecheck.py` was the seed; every product decision,
threshold value, architectural split, and reviewer-facing claim in
this README is the human maintainer's. By mid-2026, this is how most
working engineering teams ship — the interesting evaluation axis is
"does the maintainer understand and own the artifact" rather than
"who typed each character."

**What "own the artifact" means here.** The maintainer can defend
any line on a whiteboard: the constant-product AMM math behind the
exit simulator, the windowed-delta semantics in `state.py`, the
side-aware funding sign convention in the planner, the Raydium AMM
v4 byte offsets, the RFC 6455 frame layout in `ws_client.py`. Part 4
of this README walks through the design end-to-end and is the
honest answer to that test. If an interviewer wants to pick a file
and ask why it's structured the way it is, that's the right
question — and the right document.

**What this means for users.** AI-assisted authorship is not a
correctness claim. The credibility of the verdicts comes from the
hand-set threshold values you can read and change, the arithmetic
written out next to each formula, and the tests that mock every
external surface and replay recorded real answers — not from how the
code was written.

## Development

Install from a clone and run the full quality pipeline:

```bash
git clone https://github.com/Guannings/on-chain-risk-screener.git
cd on-chain-risk-screener
pip install -e ".[dev]"

pytest -v                                          # the whole suite, offline, in about a second
mypy memecheck/                                    # static type-check
python -m memecheck backtest samples/atomic_pull.csv \
                  --labels samples/atomic_pull.labels.csv
```

- **Tests** use mocked API payloads with fixtures for a clean token, a
  honeypot, a high-concentration token, and the four CEX-side
  threshold cases, plus real answers recorded on 2026-12-28 for two
  tokens and for Kraken's margin schedules. No live network calls during
  the test suite: a test that opens a connection fails, and the trade
  journal is redirected to a temporary folder.
- **mypy** runs in CI on Python 3.11 and fails the build on any new
  errors.
- **Samples** (`samples/*.csv`) are four synthetic tapes (clean,
  slow-bleed, atomic pull, wash trade) plus two ground-truth labels
  files so the backtest harness is usable immediately. They are in the
  repository, not in the pip package.
- **Releases** are tracked in [CHANGELOG.md](CHANGELOG.md). Package
  metadata + entry points are defined in
  [pyproject.toml](pyproject.toml).

## License

[MIT](LICENSE).

====================================================================================

# **Disclaimer and Terms of Use**

**1. Educational Purpose Only**

This software is for educational and research purposes only and was built as a personal project by PARVAUX, a Public Finance and Economics double major at National Chengchi University (NCCU). It is not intended to be a source of financial advice, and the author is not a registered financial advisor or licensed securities professional. The heuristics implemented herein — DexScreener liquidity aggregation, RugCheck authority and concentration analysis, honeypot.is behavioural simulation, and the leverage-liquidation calculator — are demonstrations of mechanical risk-screening concepts and should not be construed as a recommendation to buy, sell, hold, short, or leverage any specific token, contract, or asset.

**2. No Financial Advice**

Nothing in this repository constitutes professional financial, legal, or tax advice. Investment and trading decisions should be made based on your own research and consultation with a qualified financial professional in your jurisdiction. The screening logic modelled in this software may not be suitable for your specific financial situation, risk tolerance, or regulatory environment. Cryptocurrency may be restricted, taxed, or unregulated where you live; compliance is solely your responsibility.

**3. Risk of Loss**

All cryptocurrency activity involves risk, including the total loss of principal and, when leverage is used, the loss of more than the principal originally committed.

a. Past Mechanical Safety: A clean screening result is not a guarantee of future safety. Tokens that pass every check in this tool have rugged, been exploited, and lost all value. Conversely, tokens that fail multiple checks have continued to trade.

b. Screening Limitations: This tool performs aggregated metric checks, authority lookups, and a third-party honeypot simulation. It does not disassemble bytecode, perform static or dynamic analysis on the contract, audit upgrade paths, or detect proxy-pattern abuse, governance attacks, oracle manipulation, MEV exposure, bridge risk, or social-engineering risk.

c. Threshold Sensitivity: Verdicts are derived from documented numeric thresholds (liquidity floor, liq/MC ratio, vol/liq ratio, holder concentration, sell tax, etc.) that may not reflect appropriate risk limits for every market regime, chain, or token category.

d. Market Data: Data fetched from third-party APIs (DexScreener, RugCheck, honeypot.is) may be delayed, rate-limited, incomplete, or temporarily unavailable. The tool degrades gracefully but cannot validate the upstream data's correctness.

e. Leverage Math: The liquidation-price calculator is an approximation. It ignores funding rates, slippage, partial-liquidation auctions, insurance-fund socialisation, oracle-based liquidations, and venue-specific maintenance-margin schedules. Your real liquidation will almost always be closer to entry than the formula suggests.

**4. Data Provider Reliability**

The author has no affiliation with DexScreener, RugCheck, or honeypot.is and assumes no responsibility for outages, incorrect data, API breaking changes, or rate-limit denials originating from those services. The tool may stop working at any time if an upstream provider changes its public endpoints. Users are responsible for verifying any flagged or unflagged finding directly against on-chain data and the underlying contract source.

**5. "AS-IS" SOFTWARE WARRANTY**

**THIS SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE, AND NON-INFRINGEMENT. IN NO EVENT SHALL THE AUTHOR OR COPYRIGHT HOLDER BE LIABLE FOR ANY CLAIM, DAMAGES, OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT, OR OTHERWISE, ARISING FROM, OUT OF, OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.**

**BY USING THIS SOFTWARE, YOU AGREE TO ASSUME ALL RISKS ASSOCIATED WITH YOUR TRADING, INVESTMENT, AND LEVERAGE DECISIONS, RELEASING THE AUTHOR (PARVAUX) FROM ANY LIABILITY REGARDING YOUR FINANCIAL OUTCOMES, SMART-CONTRACT INTERACTIONS, OR EXCHANGE-LEVEL POSITION OUTCOMES.**

====================================================================================
