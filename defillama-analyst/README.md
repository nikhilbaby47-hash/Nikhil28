# DefiLlama Analyst Agent

A hedge-fund-style scanner that reads live [DefiLlama](https://defillama.com) data and
surfaces **only** high-quality, asymmetric DeFi/infra opportunities (potential 2x–10x)
based on real on-chain growth — filtering out hype, meme coins, falling fees, declining
usage and one-time spikes.

It returns **at most 5–7 candidates**, ranks them by **risk/reward asymmetry**, and
highlights the **#1 best setup**. If nothing qualifies it says exactly:
`No high-quality setups found based on current filters.`

No API key and no `pip install` required — it uses only the Python standard library and
DefiLlama's free public API.

## Quick start

```bash
# Default scan (TVL $5M–$200M, real revenue + fees, growing TVL, no noise)
python3 scanner.py

# Focus on chains and categories
python3 scanner.py --chain solana base arbitrum --category dex lending perps

# Tighten the thesis: only protocols growing >5% (7D) and >20% (30D)
python3 scanner.py --min-tvl-7d 5 --min-tvl-30d 20

# Require strong monetization: >=15% annualized Fees/TVL
python3 scanner.py --min-fees-tvl 0.15

# Use a config file instead of flags
python3 scanner.py --config filters.example.json

# Machine-readable output (for piping into other tools)
python3 scanner.py --json
```

## What it evaluates (per protocol)

| Dimension | How it's measured |
|---|---|
| **TVL** | Size band filter ($5M–$200M by default) |
| **TVL growth** | 7D from `/protocols`, 30D computed from per-protocol history |
| **Fees & revenue** | 7D/30D totals + 7D-over-7D trend; revenue must be non-zero |
| **Efficiency ratio** | `Fees / TVL` — reported both monthly and annualized |
| **Activity** | DEX volume trend where available, else fees as a proxy |
| **Trend strength** | Consistency (up-day ratio), volatility, single-day spike share |
| **Market phase** | Early (best) / Mid (ok) / Late–Declining (rejected) |
| **Asymmetry** | `reward_score / risk_score` — used to rank and pick #1 |

## Noise it rejects automatically

- Collapsing or flat TVL (below your 7D/30D growth floor)
- Falling fees (below the fees-trend floor; "stable" is allowed within tolerance)
- Zero-revenue projects (no real business model)
- One-time spikes (a single day > 70% of the 30D TVL gain)
- Extremely volatile TVL (daily return stdev > 20%)
- Non-investable buckets: CEX, Chain, Bridge, Stablecoins, Staking Pool (configurable)

## Adjustable filters

| Flag | Config key | Default | Meaning |
|---|---|---|---|
| `--min-tvl` | `min_tvl` | `5e6` | Minimum TVL (accepts `5m`, `5e6`, `5_000_000`) |
| `--max-tvl` | `max_tvl` | `200e6` | Maximum TVL |
| `--min-tvl-7d` | `min_tvl_7d` | `0` | Min 7D TVL growth % |
| `--min-tvl-30d` | `min_tvl_30d` | `0` | Min 30D TVL growth % |
| `--min-fees-7d` | `min_fees_7d` | `-15` | Min 7D-over-7D fees change % (allows "stable") |
| `--min-fees-tvl` | `min_fees_tvl` | `0` | Min annualized Fees/TVL (fraction; `0.15` = 15%) |
| `--chain` | `chains` | all | e.g. `eth base solana arbitrum optimism bsc` |
| `--category` | `categories` | all | e.g. `dex lending perps yield rwa lst` |
| `--allow-no-revenue` | `require_revenue` | required | Allow zero-revenue protocols |
| `--max-results` | `max_results` | `7` | Cap on candidates shown |
| `--candidate-cap` | `candidate_cap` | `60` | Max protocols to pull history for (limits API calls) |

## Output fields

For each candidate: Name, Category, Chain, TVL, 7D/30D TVL change, Fees (7D trend),
Revenue, Fees/TVL ratio, Activity trend, Market phase, Why it's interesting (≤3),
Risk factors (≤2), and a Verdict of **Watch / Potential Buy / Strong Setup**.

## How to use the results (workflow)

1. Take the **top 1–2** only (start with the #1 best setup).
2. Verify the token off-platform on [DexScreener](https://dexscreener.com) — check FDV,
   liquidity, holders and unlock schedule (this scanner reads protocol fundamentals, not
   token charts).
3. Apply entry discipline: **wait for a pullback, don't chase.**

## Caveats

- DefiLlama's free DEX-volume endpoint covers spot DEXs; for derivatives/other categories
  the activity trend falls back to the fees trend (labeled "fees proxy").
- 30D TVL change is reconstructed from daily history; brand-new protocols (a few days old)
  will have partial windows — treat their phase/consistency signals with extra caution.
- This is research tooling, **not financial advice.** Always do your own diligence.

## Files

- `scanner.py` — the agent engine (data fetch + analysis + scoring + output).
- `filters.example.json` — copy/edit this for a saved filter preset.
- `AGENT.md` — the Kiro custom agent persona/instructions wired to this scanner.
