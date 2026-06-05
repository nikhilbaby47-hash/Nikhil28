#!/usr/bin/env python3
"""
DefiLlama Crypto Research Analyst Agent
=======================================

Scans DefiLlama protocol data and surfaces ONLY high-quality, asymmetric
opportunities (potential 2x-10x) based on real on-chain growth - not hype.

Acts like a hedge-fund analyst:
  - filters out noise, falling fees, declining usage, one-time spikes
  - requires real revenue + consistent TVL growth (7D and 30D)
  - scores monetization efficiency (Fees/TVL) and risk-vs-reward asymmetry
  - returns at most 5-7 candidates and highlights the #1 best setup

Uses only the Python standard library (no pip install required).

Run:
    python3 scanner.py                         # defaults
    python3 scanner.py --chain solana base     # filter chains
    python3 scanner.py --category dex perps     # filter categories
    python3 scanner.py --min-tvl 10e6 --max-tvl 150e6 --min-tvl-7d 5
    python3 scanner.py --config filters.example.json
    python3 scanner.py --json                   # machine-readable output

Data source: https://defillama.com  (free public API, no key required)
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from typing import Any, Optional

API = "https://api.llama.fi"
USER_AGENT = "defillama-analyst/1.0 (research; stdlib-urllib)"

# ----------------------------------------------------------------------------
# Defaults (every one of these is user-adjustable via CLI flags or --config)
# ----------------------------------------------------------------------------
DEFAULTS: dict[str, Any] = {
    # TVL band: avoid dust (too risky/illiquid) and mega-caps (no asymmetry).
    "min_tvl": 5_000_000.0,
    "max_tvl": 200_000_000.0,
    # Growth thresholds (percent).
    "min_tvl_7d": 0.0,      # 7D TVL change must be >= this (reject collapsing)
    "min_tvl_30d": 0.0,     # 30D TVL change must be >= this
    # Fees must be increasing or "stable" -> allow a small tolerance band.
    "min_fees_7d": -15.0,   # 7d-over-7d fees change must be >= this
    # Monetization. Annualized Fees/TVL yield, as a fraction (0.10 = 10%/yr).
    "min_fees_tvl": 0.0,    # off by default; still reported + top performers flagged
    # Hard requirements.
    "require_revenue": True,   # revenue must exist (not zero)
    "require_fees": True,      # fees must exist (not zero)
    # Scope filters (empty = all).
    "chains": [],              # e.g. ["ethereum", "base", "solana", "arbitrum"]
    "categories": [],          # e.g. ["dex", "lending", "derivatives"]
    # Categories that are never investable opportunities in this framework.
    "exclude_categories": ["CEX", "Chain", "Bridge", "Stablecoins", "Staking Pool"],
    # Spike / consistency guards (applied on per-protocol history).
    "max_spike_share": 0.70,   # reject if 1 day >70% of the 30D TVL gain
    "max_tvl_volatility": 0.20,  # reject if daily TVL return stdev > 20%
    # Output controls.
    "max_results": 7,
    "min_results": 5,          # informational target ("5-7")
    "candidate_cap": 60,       # max protocols to pull history for (limits API calls)
    "timeout": 30,
}

# Friendly aliases -> how they map onto DefiLlama category strings (substring match).
CATEGORY_ALIASES = {
    "dex": "dexs", "dexes": "dexs", "dexs": "dexs",
    "perp": "derivatives", "perps": "derivatives", "derivative": "derivatives",
    "derivatives": "derivatives",
    "lend": "lending", "lending": "lending",
    "lst": "liquid staking", "liquid staking": "liquid staking",
    "lrt": "restaking", "restaking": "restaking", "liquid restaking": "restaking",
    "yield": "yield", "cdp": "cdp", "rwa": "rwa",
    "bridge": "bridge", "ai": "ai", "depin": "depin",
    "options": "options", "launchpad": "launchpad",
}

# Friendly chain aliases -> DefiLlama chain-name substrings (lowercased).
CHAIN_ALIASES = {
    "eth": "ethereum", "ethereum": "ethereum",
    "arb": "arbitrum", "arbitrum": "arbitrum",
    "sol": "solana", "solana": "solana",
    "base": "base",
    "op": "optimism", "optimism": "optimism",
    "bsc": "bsc", "bnb": "bsc", "binance": "bsc",
    "poly": "polygon", "polygon": "polygon", "matic": "polygon",
    "avax": "avalanche", "avalanche": "avalanche",
    "ton": "ton", "sui": "sui", "apt": "aptos", "aptos": "aptos",
    "tron": "tron", "ronin": "ronin", "sonic": "sonic", "scroll": "scroll",
    "linea": "linea", "blast": "blast", "mantle": "mantle", "berachain": "berachain",
    "hyperliquid": "hyperliquid", "hype": "hyperliquid",
}

DAY = 86400


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
def fetch_json(url: str, timeout: int = 30, retries: int = 3) -> Any:
    """GET a URL and parse JSON, with simple exponential backoff."""
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: {last_err}")


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def num(x: Any) -> float:
    """Coerce to float, treating None/NaN as 0.0."""
    try:
        if x is None:
            return 0.0
        v = float(x)
        return 0.0 if math.isnan(v) or math.isinf(v) else v
    except (TypeError, ValueError):
        return 0.0


def opt_num(x: Any) -> Optional[float]:
    """Coerce to float or None (preserves 'unknown')."""
    try:
        if x is None:
            return None
        v = float(x)
        return None if math.isnan(v) or math.isinf(v) else v
    except (TypeError, ValueError):
        return None


def human_money(x: Optional[float]) -> str:
    if x is None:
        return "n/a"
    a = abs(x)
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if a >= div:
            return f"${x / div:.2f}{unit}"
    return f"${x:,.0f}"


def pct(x: Optional[float]) -> str:
    if x is None:
        return "n/a"
    return f"{x:+.1f}%"


def fees_trend_label(change_7dover7d: Optional[float]) -> str:
    if change_7dover7d is None:
        return "unknown"
    if change_7dover7d > 5:
        return "rising"
    if change_7dover7d < -5:
        return "falling"
    return "stable"


# ----------------------------------------------------------------------------
# Data model
# ----------------------------------------------------------------------------
@dataclass
class Protocol:
    name: str
    slug: str
    category: str
    chain: str
    chains: list[str]
    tvl: float
    tvl_change_1d: Optional[float] = None
    tvl_change_7d: Optional[float] = None
    tvl_change_30d: Optional[float] = None   # filled from history for finalists

    fees_24h: float = 0.0
    fees_7d: float = 0.0
    fees_30d: float = 0.0
    fees_change_7d: Optional[float] = None        # day-over-day-ish
    fees_change_7dover7d: Optional[float] = None   # truest 7D trend
    fees_change_30dover30d: Optional[float] = None

    rev_24h: float = 0.0
    rev_7d: float = 0.0
    rev_30d: float = 0.0
    rev_change_7dover7d: Optional[float] = None

    vol_7d: float = 0.0
    vol_30d: float = 0.0
    vol_change_7dover7d: Optional[float] = None
    vol_change_30dover30d: Optional[float] = None

    listed_at: Optional[int] = None

    # Derived
    fees_tvl_annual: float = 0.0     # annualized fee yield (fraction)
    fees_tvl_monthly: float = 0.0    # 30d fees / TVL (fraction)
    age_days: Optional[int] = None
    activity_trend: str = "unknown"
    activity_change: Optional[float] = None
    spike_share: Optional[float] = None
    volatility: Optional[float] = None
    consistency: Optional[float] = None  # fraction of up-days over the window
    phase: str = "unknown"
    reward_score: float = 0.0
    risk_score: float = 0.0
    asymmetry: float = 0.0
    reasons: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    verdict: str = "Watch"
    flags: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------------
# Data layer: fetch + merge
# ----------------------------------------------------------------------------
def load_universe(timeout: int) -> dict[str, Protocol]:
    """Fetch protocols, fees, revenue and DEX volume; merge by slug."""
    base = f"?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true"
    urls = {
        "protocols": f"{API}/protocols",
        "fees": f"{API}/overview/fees{base}",
        "revenue": f"{API}/overview/fees{base}&dataType=dailyRevenue",
        "dexs": f"{API}/overview/dexs{base}",
    }

    data: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fetch_json, u, timeout): k for k, u in urls.items()}
        for fut in as_completed(futs):
            data[futs[fut]] = fut.result()

    by_slug: dict[str, Protocol] = {}
    for p in data["protocols"]:
        slug = p.get("slug") or (p.get("name") or "").lower().replace(" ", "-")
        if not slug:
            continue
        chains = p.get("chains") or ([p["chain"]] if p.get("chain") else [])
        by_slug[slug] = Protocol(
            name=p.get("name") or slug,
            slug=slug,
            category=p.get("category") or "Unknown",
            chain=p.get("chain") or (chains[0] if chains else "Unknown"),
            chains=chains,
            tvl=num(p.get("tvl")),
            tvl_change_1d=opt_num(p.get("change_1d")),
            tvl_change_7d=opt_num(p.get("change_7d")),
        )

    def index_overview(rows: list[dict]) -> dict[str, dict]:
        idx: dict[str, dict] = {}
        for r in rows or []:
            s = r.get("slug") or (r.get("name") or "").lower().replace(" ", "-")
            if s:
                idx[s] = r
        return idx

    fees_idx = index_overview(data["fees"].get("protocols", []))
    rev_idx = index_overview(data["revenue"].get("protocols", []))
    dex_idx = index_overview(data["dexs"].get("protocols", []))

    for slug, proto in by_slug.items():
        f = fees_idx.get(slug)
        if f:
            proto.fees_24h = num(f.get("total24h"))
            proto.fees_7d = num(f.get("total7d"))
            proto.fees_30d = num(f.get("total30d"))
            proto.fees_change_7d = opt_num(f.get("change_7d"))
            proto.fees_change_7dover7d = opt_num(f.get("change_7dover7d"))
            proto.fees_change_30dover30d = opt_num(f.get("change_30dover30d"))
        r = rev_idx.get(slug)
        if r:
            proto.rev_24h = num(r.get("total24h"))
            proto.rev_7d = num(r.get("total7d"))
            proto.rev_30d = num(r.get("total30d"))
            proto.rev_change_7dover7d = opt_num(r.get("change_7dover7d"))
        d = dex_idx.get(slug)
        if d:
            proto.vol_7d = num(d.get("total7d"))
            proto.vol_30d = num(d.get("total30d"))
            proto.vol_change_7dover7d = opt_num(d.get("change_7dover7d"))
            proto.vol_change_30dover30d = opt_num(d.get("change_30dover30d"))

    return by_slug


# ----------------------------------------------------------------------------
# Analysis framework
# ----------------------------------------------------------------------------
def compute_efficiency(p: Protocol) -> None:
    """Fees/TVL monetization ratio (monthly and annualized)."""
    if p.tvl > 0:
        p.fees_tvl_monthly = p.fees_30d / p.tvl
        p.fees_tvl_annual = (p.fees_30d * 12.0) / p.tvl
    else:
        p.fees_tvl_monthly = 0.0
        p.fees_tvl_annual = 0.0


def set_activity(p: Protocol) -> None:
    """Activity trend: DEX volume if available, else fees as proxy."""
    if p.vol_30d > 0 and p.vol_change_7dover7d is not None:
        p.activity_change = p.vol_change_7dover7d
        p.activity_trend = fees_trend_label(p.vol_change_7dover7d) + " (volume)"
    elif p.fees_change_7dover7d is not None:
        p.activity_change = p.fees_change_7dover7d
        p.activity_trend = fees_trend_label(p.fees_change_7dover7d) + " (fees proxy)"
    else:
        p.activity_trend = "unknown"


def analyze_history(p: Protocol, timeout: int) -> None:
    """Pull per-protocol TVL history -> 30D change, spike share, volatility, consistency, age."""
    try:
        d = fetch_json(f"{API}/protocol/{p.slug}", timeout=timeout)
    except RuntimeError:
        return

    p.listed_at = d.get("listedAt") or p.listed_at
    if p.listed_at:
        p.age_days = int((time.time() - p.listed_at) / DAY)

    series = d.get("tvl") or []
    pts = [(int(x["date"]), num(x.get("totalLiquidityUSD"))) for x in series
           if x.get("totalLiquidityUSD") is not None]
    pts.sort(key=lambda t: t[0])
    if len(pts) < 8:
        return

    now_ts = pts[-1][0]
    cur = pts[-1][1]

    def value_at(days_ago: int) -> Optional[float]:
        target = now_ts - days_ago * DAY
        best = None
        for ts, v in pts:
            if best is None or abs(ts - target) < abs(best[0] - target):
                best = (ts, v)
        return best[1] if best else None

    v7 = value_at(7)
    v30 = value_at(30)
    if v7 and v7 > 0 and p.tvl_change_7d is None:
        p.tvl_change_7d = (cur - v7) / v7 * 100.0
    if v30 and v30 > 0:
        p.tvl_change_30d = (cur - v30) / v30 * 100.0

    # Last ~31 daily points for spike/volatility/consistency.
    window = pts[-31:] if len(pts) >= 31 else pts
    daily_returns: list[float] = []
    daily_gains: list[float] = []
    up_days = 0
    for (t0, a), (t1, b) in zip(window, window[1:]):
        if a > 0:
            ret = (b - a) / a
            daily_returns.append(ret)
            if b >= a:
                up_days += 1
            daily_gains.append(max(0.0, b - a))

    if daily_returns:
        mean = sum(daily_returns) / len(daily_returns)
        var = sum((r - mean) ** 2 for r in daily_returns) / len(daily_returns)
        p.volatility = math.sqrt(var)
        p.consistency = up_days / len(daily_returns)

    total_gain = sum(daily_gains)
    if total_gain > 0:
        p.spike_share = max(daily_gains) / total_gain


def classify_phase(p: Protocol) -> None:
    """Early (best) / Mid (ok) / Late-Declining (reject)."""
    g7 = p.tvl_change_7d or 0.0
    g30 = p.tvl_change_30d if p.tvl_change_30d is not None else g7
    young = (p.age_days is not None and p.age_days < 270)  # < ~9 months

    if g7 <= 0 and g30 <= 0:
        p.phase = "Late / Declining"
    elif g30 >= 20 and g7 > 0 and (young or p.tvl < 60_000_000):
        p.phase = "Early"
    elif g30 > 0:
        p.phase = "Mid"
    else:
        p.phase = "Mid"


# ----------------------------------------------------------------------------
# Filtering
# ----------------------------------------------------------------------------
def chain_matches(p: Protocol, wanted: list[str]) -> bool:
    if not wanted:
        return True
    targets = [CHAIN_ALIASES.get(w.lower(), w.lower()) for w in wanted]
    hay = [c.lower() for c in p.chains] + [p.chain.lower()]
    return any(t in h for t in targets for h in hay)


def category_matches(p: Protocol, wanted: list[str]) -> bool:
    if not wanted:
        return True
    cat = p.category.lower()
    targets = [CATEGORY_ALIASES.get(w.lower(), w.lower()) for w in wanted]
    return any(t in cat for t in targets)


def passes_prefilter(p: Protocol, cfg: dict) -> bool:
    """Cheap filters that don't need per-protocol history."""
    if not (cfg["min_tvl"] <= p.tvl <= cfg["max_tvl"]):
        return False
    if p.category in cfg["exclude_categories"]:
        return False
    if not chain_matches(p, cfg["chains"]):
        return False
    if not category_matches(p, cfg["categories"]):
        return False
    if cfg["require_fees"] and p.fees_30d <= 0:
        return False
    if cfg["require_revenue"] and p.rev_30d <= 0:
        return False
    # 7D TVL trend (reject collapsing).
    if p.tvl_change_7d is not None and p.tvl_change_7d < cfg["min_tvl_7d"]:
        return False
    # Fees must be increasing or stable.
    fees_trend = p.fees_change_7dover7d
    if fees_trend is not None and fees_trend < cfg["min_fees_7d"]:
        return False
    # Monetization floor (annualized fee yield).
    compute_efficiency(p)
    if cfg["min_fees_tvl"] > 0 and p.fees_tvl_annual < cfg["min_fees_tvl"]:
        return False
    return True


def passes_final(p: Protocol, cfg: dict) -> bool:
    """Filters that depend on per-protocol history."""
    if p.tvl_change_30d is not None and p.tvl_change_30d < cfg["min_tvl_30d"]:
        return False
    if p.phase == "Late / Declining":
        return False
    # One-time spike rejection.
    if p.spike_share is not None and p.spike_share > cfg["max_spike_share"]:
        p.flags.append(f"single-day spike = {p.spike_share*100:.0f}% of 30D gain")
        return False
    # Excessive volatility rejection.
    if p.volatility is not None and p.volatility > cfg["max_tvl_volatility"]:
        p.flags.append(f"high TVL volatility ({p.volatility*100:.0f}%/day)")
        return False
    return True


# ----------------------------------------------------------------------------
# Asymmetry (risk vs reward) scoring
# ----------------------------------------------------------------------------
def score(p: Protocol, cfg: dict) -> None:
    g7 = p.tvl_change_7d or 0.0
    g30 = p.tvl_change_30d if p.tvl_change_30d is not None else g7
    fee_growth = p.fees_change_7dover7d or 0.0
    act = p.activity_change or 0.0

    # --- Reward: growth momentum + monetization + room-to-run ---
    reward = 0.0
    reward += min(g30, 200) * 0.40           # 30D TVL growth
    reward += min(g7, 100) * 0.30            # 7D TVL growth
    reward += min(fee_growth, 200) * 0.25    # fee acceleration
    reward += min(act, 200) * 0.15           # usage acceleration
    reward += min(p.fees_tvl_annual * 100, 150) * 0.50  # annualized yield (%)
    # Room-to-run: smaller TVL inside the band => more asymmetric upside.
    span = max(cfg["max_tvl"] - cfg["min_tvl"], 1.0)
    room = 1.0 - (p.tvl - cfg["min_tvl"]) / span      # 1 at floor, 0 at ceiling
    reward += max(0.0, room) * 30.0
    p.reward_score = round(reward, 2)

    # --- Risk: volatility + concentration + youth + size + spike dependence ---
    risk = 10.0  # baseline
    if p.volatility is not None:
        risk += min(p.volatility * 100, 40)          # daily vol in %
    if p.consistency is not None:
        risk += (1.0 - p.consistency) * 20.0         # fewer up-days => riskier
    if p.spike_share is not None:
        risk += p.spike_share * 25.0                 # spike dependence
    if len(p.chains) <= 1:
        risk += 8.0                                   # single-chain concentration
    if p.age_days is not None and p.age_days < 90:
        risk += 15.0                                  # very young / short track record
    elif p.age_days is not None and p.age_days < 180:
        risk += 7.0
    if p.tvl < cfg["min_tvl"] * 2:
        risk += 10.0                                  # near the dust floor
    if p.rev_30d <= 0:
        risk += 12.0
    p.risk_score = round(max(risk, 1.0), 2)

    p.asymmetry = round(p.reward_score / p.risk_score, 3)


def build_narrative(p: Protocol) -> None:
    """Reasons (<=3), risks (<=2), verdict."""
    reasons: list[str] = []
    g30 = p.tvl_change_30d if p.tvl_change_30d is not None else p.tvl_change_7d
    if g30 is not None and g30 > 0:
        reasons.append(
            f"TVL growing {pct(p.tvl_change_7d)} (7D) / {pct(g30)} (30D) - real inflows, not a one-off")
    if (p.fees_change_7dover7d or 0) > 0:
        reasons.append(
            f"Fees accelerating ({pct(p.fees_change_7dover7d)} 7D-over-7D) on {human_money(p.fees_30d)}/30D")
    if p.fees_tvl_annual > 0.15:
        reasons.append(
            f"Strong monetization: ~{p.fees_tvl_annual*100:.0f}% annualized fee yield on TVL")
    if p.rev_30d > 0 and len(reasons) < 3:
        reasons.append(f"Generating real revenue ({human_money(p.rev_30d)}/30D), not just fees")
    if p.activity_change is not None and p.activity_change > 0 and len(reasons) < 3:
        reasons.append(f"Usage rising: activity {pct(p.activity_change)} ({p.activity_trend})")
    p.reasons = reasons[:3]

    risks: list[str] = list(p.flags)
    if p.age_days is not None and p.age_days < 180 and len(risks) < 2:
        risks.append(f"Short track record (~{p.age_days}d live) - unproven through a full cycle")
    if len(p.chains) <= 1 and len(risks) < 2:
        risks.append(f"Single-chain concentration ({p.chain}) - ecosystem/bridge risk")
    if p.volatility is not None and p.volatility > 0.10 and len(risks) < 2:
        risks.append(f"Elevated TVL volatility (~{p.volatility*100:.0f}%/day) - manage sizing")
    if (p.fees_change_7dover7d or 0) < 0 and len(risks) < 2:
        risks.append(f"Fees softened recently ({pct(p.fees_change_7dover7d)}) - watch for follow-through")
    if not risks:
        risks.append("No major red flags in the data - still verify token/unlocks off-platform")
    p.risks = risks[:2]

    # Verdict from asymmetry + phase.
    if p.asymmetry >= 3.0 and p.phase == "Early":
        p.verdict = "Strong Setup"
    elif p.asymmetry >= 2.0:
        p.verdict = "Potential Buy"
    else:
        p.verdict = "Watch"


# ----------------------------------------------------------------------------
# Orchestration
# ----------------------------------------------------------------------------
def run(cfg: dict) -> list[Protocol]:
    universe = load_universe(cfg["timeout"])

    # Cheap pre-filter.
    candidates = [p for p in universe.values() if passes_prefilter(p, cfg)]

    # Rank candidates cheaply to cap the number of history calls.
    for p in candidates:
        set_activity(p)
    candidates.sort(
        key=lambda p: ((p.tvl_change_7d or 0) + p.fees_tvl_annual * 50
                       + (p.fees_change_7dover7d or 0) * 0.5),
        reverse=True,
    )
    candidates = candidates[: cfg["candidate_cap"]]

    # Pull history concurrently for the capped candidate set.
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(analyze_history, p, cfg["timeout"]) for p in candidates]
        for _ in as_completed(futs):
            pass

    finalists: list[Protocol] = []
    for p in candidates:
        classify_phase(p)
        if passes_final(p, cfg):
            score(p, cfg)
            build_narrative(p)
            finalists.append(p)

    finalists.sort(key=lambda p: p.asymmetry, reverse=True)
    return finalists[: cfg["max_results"]]


# ----------------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------------
def render_text(finalists: list[Protocol], cfg: dict) -> str:
    if not finalists:
        return "No high-quality setups found based on current filters."

    out: list[str] = []
    out.append("=" * 70)
    out.append("DEFILLAMA ANALYST - HIGH-QUALITY ASYMMETRIC SETUPS")
    out.append("=" * 70)

    best = finalists[0]
    out.append(f"\n>>> #1 BEST SETUP (highest risk/reward asymmetry): "
               f"{best.name} - {best.verdict} "
               f"(asymmetry {best.asymmetry}, reward {best.reward_score} / risk {best.risk_score})\n")

    for i, p in enumerate(finalists, 1):
        chain = p.chain if len(p.chains) <= 1 else f"{p.chain} (+{len(p.chains)-1})"
        out.append("-" * 70)
        out.append(f"{i}. {p.name}    [asymmetry {p.asymmetry}]")
        out.append(f"   Name:               {p.name}")
        out.append(f"   Category:           {p.category}")
        out.append(f"   Chain:              {chain}")
        out.append(f"   TVL:                {human_money(p.tvl)}")
        out.append(f"   7D / 30D TVL:       {pct(p.tvl_change_7d)} / {pct(p.tvl_change_30d)}")
        out.append(f"   Fees (7D trend):    {human_money(p.fees_7d)}/7D, "
                   f"{fees_trend_label(p.fees_change_7dover7d)} ({pct(p.fees_change_7dover7d)})")
        out.append(f"   Revenue:            {human_money(p.rev_30d)}/30D ({human_money(p.rev_7d)}/7D)")
        out.append(f"   Fees/TVL ratio:     {p.fees_tvl_annual*100:.1f}% annualized "
                   f"({p.fees_tvl_monthly*100:.2f}% monthly)")
        out.append(f"   Activity trend:     {p.activity_trend} {pct(p.activity_change)}")
        out.append(f"   Market phase:       {p.phase}"
                   + (f"  (~{p.age_days}d live)" if p.age_days is not None else ""))
        out.append("   Why it's interesting:")
        for r in p.reasons:
            out.append(f"     - {r}")
        out.append("   Risk factors:")
        for r in p.risks:
            out.append(f"     - {r}")
        out.append(f"   Verdict:            {p.verdict}")

    out.append("-" * 70)
    out.append(f"\n{len(finalists)} candidate(s) shown (cap {cfg['max_results']}). "
               "Quality over quantity. Always verify token, FDV and unlocks off-platform "
               "(e.g. DexScreener) and wait for a pullback - don't chase.")
    return "\n".join(out)


def render_json(finalists: list[Protocol]) -> str:
    payload = []
    for rank, p in enumerate(finalists, 1):
        d = asdict(p)
        d["rank"] = rank
        d["is_best_setup"] = (rank == 1)
        payload.append(d)
    return json.dumps(
        {"count": len(finalists),
         "message": ("No high-quality setups found based on current filters."
                     if not finalists else "ok"),
         "candidates": payload},
        indent=2,
    )


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def parse_money(s: str) -> float:
    """Accept 5e6, 5_000_000, 5m, 200M, 1.5b etc."""
    s = str(s).strip().lower().replace("_", "").replace("$", "").replace(",", "")
    mult = 1.0
    if s and s[-1] in "kmb":
        mult = {"k": 1e3, "m": 1e6, "b": 1e9}[s[-1]]
        s = s[:-1]
    return float(s) * mult


def build_config(args: argparse.Namespace) -> dict:
    cfg = dict(DEFAULTS)
    if args.config:
        with open(args.config, "r", encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    # CLI overrides (only when provided).
    mapping = {
        "min_tvl": args.min_tvl, "max_tvl": args.max_tvl,
        "min_tvl_7d": args.min_tvl_7d, "min_tvl_30d": args.min_tvl_30d,
        "min_fees_7d": args.min_fees_7d, "min_fees_tvl": args.min_fees_tvl,
        "max_results": args.max_results, "candidate_cap": args.candidate_cap,
    }
    for k, v in mapping.items():
        if v is not None:
            cfg[k] = v
    if args.chain:
        cfg["chains"] = args.chain
    if args.category:
        cfg["categories"] = args.category
    if args.allow_no_revenue:
        cfg["require_revenue"] = False
    return cfg


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="DefiLlama hedge-fund-style scanner for asymmetric DeFi setups.")
    ap.add_argument("--config", help="JSON file with filter overrides.")
    ap.add_argument("--min-tvl", type=parse_money, help="Min TVL (e.g. 5e6, 5m).")
    ap.add_argument("--max-tvl", type=parse_money, help="Max TVL (e.g. 200m).")
    ap.add_argument("--min-tvl-7d", type=float, help="Min 7D TVL growth %%.")
    ap.add_argument("--min-tvl-30d", type=float, help="Min 30D TVL growth %%.")
    ap.add_argument("--min-fees-7d", type=float, help="Min 7D-over-7D fees change %%.")
    ap.add_argument("--min-fees-tvl", type=float,
                    help="Min annualized Fees/TVL as fraction (0.10 = 10%%).")
    ap.add_argument("--chain", nargs="+", help="Chain filter, e.g. eth base solana.")
    ap.add_argument("--category", nargs="+", help="Category filter, e.g. dex lending perps.")
    ap.add_argument("--allow-no-revenue", action="store_true",
                    help="Do not require non-zero revenue.")
    ap.add_argument("--max-results", type=int, help="Max candidates to show (default 7).")
    ap.add_argument("--candidate-cap", type=int,
                    help="Max protocols to pull history for (limits API calls).")
    ap.add_argument("--json", action="store_true", help="Emit JSON instead of text.")
    args = ap.parse_args(argv)

    cfg = build_config(args)

    if not args.json:
        sys.stderr.write("Scanning DefiLlama universe... (this takes ~10-30s)\n")
        sys.stderr.flush()

    try:
        finalists = run(cfg)
    except RuntimeError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2

    print(render_json(finalists) if args.json else render_text(finalists, cfg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
