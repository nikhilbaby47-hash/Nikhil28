#!/usr/bin/env python3
"""
DefiLlama Analyst — Telegram Bot
=================================
Commands
  /start        welcome message
  /scan         default scan (all chains, all categories)
  /scan <args>  custom scan, e.g.  /scan solana base dex perps
  /filter       show current default filters + quick-set buttons
  /help         command reference

Inline keyboards let the user fire common scans without typing.

Run:
    python3 bot.py

Requires:
    python-telegram-bot==20.7   (pip install python-telegram-bot==20.7)

Config (env vars or a .env file):
    BOT_TOKEN   — Telegram bot token from @BotFather
    CHAT_ID     — (optional) your personal chat ID; used for startup ping
    SCANNER_PATH — path to scanner.py  (default: same directory as bot.py)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

# ── Config ──────────────────────────────────────────────────────────────────
def _env(key: str, default: str = "") -> str:
    """Read from environment, falling back to a .env file in the same dir."""
    val = os.environ.get(key)
    if val:
        return val
    env_file = Path(__file__).parent / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    return default


BOT_TOKEN    = _env("BOT_TOKEN")
CHAT_ID      = _env("CHAT_ID")
SCANNER_PATH = Path(_env("SCANNER_PATH", str(Path(__file__).parent / "scanner.py")))
PYTHON       = sys.executable

if not BOT_TOKEN:
    sys.exit("ERROR: BOT_TOKEN is not set. Add it to .env or export it.")

logging.basicConfig(
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("defi-bot")

# ── Scanner helper ───────────────────────────────────────────────────────────
SCAN_TIMEOUT = 120   # seconds — scanner calls several APIs concurrently

def _build_cmd(args: list[str]) -> list[str]:
    """Turn extra args from the user message into a scanner CLI invocation."""
    cmd = [PYTHON, str(SCANNER_PATH)]

    # Tokenise: split all words, then categorise as chain/category keywords
    # or pass through as raw flags (so power users can still type --min-tvl 10m)
    CHAIN_WORDS = {
        "eth","ethereum","sol","solana","base","arb","arbitrum",
        "op","optimism","bsc","bnb","poly","polygon","avax","avalanche",
        "ton","sui","apt","aptos","tron","sonic","scroll","blast",
        "mantle","linea","berachain","hyperliquid","hype",
    }
    CATEGORY_WORDS = {
        "dex","dexs","dexes","perp","perps","derivatives","derivative",
        "lend","lending","lst","lrt","restaking","yield","cdp","rwa",
        "bridge","ai","depin","options","launchpad",
    }

    chains: list[str] = []
    cats:   list[str] = []
    raw:    list[str] = []

    for token in args:
        low = token.lower()
        if low in CHAIN_WORDS:
            chains.append(low)
        elif low in CATEGORY_WORDS:
            cats.append(low)
        else:
            raw.append(token)   # flags like --min-tvl, 10m, etc.

    if chains:
        cmd += ["--chain"] + chains
    if cats:
        cmd += ["--category"] + cats
    cmd += raw
    return cmd


async def run_scanner(cmd: list[str]) -> str:
    """Run the scanner in a thread so we don't block the event loop."""
    loop = asyncio.get_running_loop()

    def _run():
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=SCAN_TIMEOUT,
                cwd=str(SCANNER_PATH.parent),
            )
            out = result.stdout.strip()
            err = result.stderr.strip()
            if result.returncode != 0 and not out:
                return f"⚠️ Scanner error:\n{err or 'unknown error'}"
            return out or err or "No output."
        except subprocess.TimeoutExpired:
            return "⏱ Scan timed out. Try a narrower filter."
        except Exception as exc:
            return f"⚠️ Failed to run scanner: {exc}"

    return await loop.run_in_executor(None, _run)


# ── Formatters ───────────────────────────────────────────────────────────────
MAX_MSG = 4000   # Telegram limit is 4096; leave a small margin

def _split(text: str) -> list[str]:
    """Split long output into Telegram-sized chunks, breaking on blank lines."""
    if len(text) <= MAX_MSG:
        return [text]
    parts: list[str] = []
    buf = ""
    for para in text.split("\n\n"):
        chunk = para + "\n\n"
        if len(buf) + len(chunk) > MAX_MSG:
            if buf:
                parts.append(buf.rstrip())
            buf = chunk
        else:
            buf += chunk
    if buf.strip():
        parts.append(buf.rstrip())
    return parts or [text[:MAX_MSG]]


def _escape(text: str) -> str:
    """Minimal MarkdownV2 escaping for the subset we actually use."""
    for ch in r"\_*[]()~`>#+-=|{}.!":
        text = text.replace(ch, f"\\{ch}")
    return text


def format_scan_output(raw: str) -> list[str]:
    """
    Convert the plain-text scanner output into Telegram-friendly text.
    We keep it simple (no MarkdownV2) to avoid escaping headaches.
    """
    lines: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        # Section header
        if stripped.startswith("===") and stripped.endswith("==="):
            lines.append(f"\n{'─'*38}")
            inner = stripped.strip("= ").strip()
            lines.append(f"📊  {inner}")
            lines.append(f"{'─'*38}")
        elif stripped.startswith(">>>"):
            lines.append(f"\n🏆 {stripped.lstrip('> ').strip()}\n")
        elif stripped.startswith("---"):
            lines.append("─" * 38)
        elif stripped.startswith("Verdict:"):
            verdict = stripped.replace("Verdict:", "").strip()
            emoji = {"Strong Setup": "🟢", "Potential Buy": "🟡", "Watch": "🔵"}.get(verdict, "⚪")
            lines.append(f"   Verdict: {emoji} {verdict}")
        elif stripped.startswith("Why it"):
            lines.append(f"\n   {stripped}")
        elif stripped.startswith("Risk factors"):
            lines.append(f"\n   {stripped}")
        elif stripped.startswith("- "):
            lines.append(f"   • {stripped[2:]}")
        elif stripped.startswith("Market phase"):
            phase = stripped
            emoji = "🌱" if "Early" in phase else ("🌿" if "Mid" in phase else "🍂")
            lines.append(f"   {emoji} {phase}")
        elif stripped:
            lines.append(f"   {stripped}" if line.startswith("   ") else stripped)
        else:
            lines.append("")
    return _split("\n".join(lines))


# ── Keyboards ────────────────────────────────────────────────────────────────
def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔍 Full scan",        callback_data="scan:"),
            InlineKeyboardButton("🌱 Early only",       callback_data="scan:--min-tvl-7d 3 --min-tvl-30d 10"),
        ],
        [
            InlineKeyboardButton("🔵 Solana",           callback_data="scan:solana"),
            InlineKeyboardButton("🔷 Base",             callback_data="scan:base"),
            InlineKeyboardButton("🔶 Ethereum",         callback_data="scan:eth"),
        ],
        [
            InlineKeyboardButton("💱 DEX",              callback_data="scan:dex"),
            InlineKeyboardButton("📈 Perps",            callback_data="scan:perps"),
            InlineKeyboardButton("🏦 Lending",          callback_data="scan:lending"),
        ],
        [
            InlineKeyboardButton("⚡ Solana DEX",       callback_data="scan:solana dex"),
            InlineKeyboardButton("⚡ Base DEX",         callback_data="scan:base dex"),
        ],
        [
            InlineKeyboardButton("💎 High yield (≥15% fees/TVL)",
                                 callback_data="scan:--min-fees-tvl 0.15"),
        ],
        [
            InlineKeyboardButton("📖 Help",             callback_data="help"),
        ],
    ])


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("« Back to menu", callback_data="menu"),
    ]])


# ── Handlers ─────────────────────────────────────────────────────────────────
WELCOME = textwrap.dedent("""
👋 *DeFi Research Analyst* — powered by DefiLlama

I scan 7,000\+ DeFi protocols in real time and surface only the highest\-quality, asymmetric setups \(2x–10x potential\) based on real on\-chain growth\.

*Quick commands:*
/scan — full default scan
/scan solana base dex perps — scan with filters
/filter — show quick\-filter menu
/help — all options

Or tap a button below 👇
""").strip()


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        WELCOME, parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=main_keyboard(),
    )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = textwrap.dedent("""
    📖 *DeFi Analyst Bot — Commands*

    /scan — default scan \(TVL $5M–$200M, all chains/categories\)
    /scan \<args\> — custom scan, e\.g\.:
      /scan solana base
      /scan dex perps
      /scan solana dex
      /scan \-\-min\-tvl 10m \-\-max\-tvl 100m \-\-min\-tvl\-7d 5
      /scan \-\-min\-fees\-tvl 0\.15
    /filter — inline quick\-filter menu
    /help — this message

    *Chain keywords:* eth, sol, base, arb, op, bsc, poly, avax, ton, sui, berachain, hype
    *Category keywords:* dex, perps, lending, yield, rwa, lst, depin, ai

    *Verdict scale:*
    🟢 Strong Setup — high asymmetry \+ Early phase
    🟡 Potential Buy — solid fundamentals
    🔵 Watch — on radar, not quite there yet

    ⚠️ Research tooling, not financial advice\. Always verify on DexScreener\.
    """).strip()
    await update.message.reply_text(
        text, parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=back_keyboard(),
    )


async def cmd_filter(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🎛 *Quick filters* — tap to scan instantly:",
        parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=main_keyboard(),
    )


async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    args = ctx.args or []
    await _do_scan(update.message.reply_text, args)


async def _do_scan(reply_fn, args: list[str]) -> None:
    """Build command, show 'scanning…' placeholder, run, then send results."""
    cmd = _build_cmd(args)
    label = " ".join(args) if args else "default"
    log.info("Scan: %s", " ".join(cmd))

    wait_msg = await reply_fn(f"⏳ Scanning DefiLlama… ({label})\nThis takes ~15–30s.")

    raw = await run_scanner(cmd)
    chunks = format_scan_output(raw)

    # Edit the wait message to be the first chunk, then send the rest.
    try:
        await wait_msg.edit_text(chunks[0], reply_markup=back_keyboard())
    except Exception:
        await reply_fn(chunks[0], reply_markup=back_keyboard())

    for chunk in chunks[1:]:
        await reply_fn(chunk)


# ── Callback query handler (inline buttons) ───────────────────────────────────
async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "menu":
        await query.message.reply_text(
            "🎛 *Quick filters:*",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=main_keyboard(),
        )
        return

    if data == "help":
        text = textwrap.dedent("""
        📖 *Commands*

        /scan — default scan
        /scan solana base dex — filtered scan
        /filter — this menu
        /help — full reference

        🟢 Strong Setup  🟡 Potential Buy  🔵 Watch

        ⚠️ Research tooling, not financial advice\.
        """).strip()
        await query.message.reply_text(
            text, parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=back_keyboard(),
        )
        return

    if data.startswith("scan:"):
        raw_args = data[len("scan:"):].strip()
        args = raw_args.split() if raw_args else []
        await _do_scan(query.message.reply_text, args)
        return


# ── Startup ping ──────────────────────────────────────────────────────────────
async def post_init(app: Application) -> None:
    if CHAT_ID:
        try:
            await app.bot.send_message(
                chat_id=CHAT_ID,
                text="✅ DeFi Analyst Bot is online. Send /scan or tap /filter.",
            )
            log.info("Startup ping sent to chat %s", CHAT_ID)
        except Exception as exc:
            log.warning("Could not send startup ping: %s", exc)


# ── Main ──────────────────────────────────────────────────────────────────────
def main() -> None:
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start",  cmd_start))
    app.add_handler(CommandHandler("help",   cmd_help))
    app.add_handler(CommandHandler("filter", cmd_filter))
    app.add_handler(CommandHandler("scan",   cmd_scan))
    app.add_handler(CallbackQueryHandler(on_button))

    log.info("Bot starting (polling)…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
