import html
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests

# دریافت کلیدها از GitHub Secrets و ورودی اجرای دستی
TELEGRAM_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()
FORCE_HEARTBEAT = os.getenv("FORCE_HEARTBEAT", "false").strip().lower() == "true"

# منطقه زمانی ثابت ایران (UTC+03:30)
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

CONFIG = {
    "chains": ["solana", "base", "bsc"],
    "cooldown_hours": 24,
    "cache_file": "alerted_tokens.json",
    "state_file": "bot_state.json",
    "max_alerts_per_chain": 5,

    # --- تنظیمات گزارش سلامت روزانه (Heartbeat) به وقت تهران ---
    "heartbeat_enabled": True,
    "heartbeat_hour_tehran": 9,      # ساعت (۰ تا ۲۳) - پیش‌فرض ۹ صبح
    "heartbeat_minute_tehran": 0,    # دقیقه (۰ تا ۵۹)

    # --- فیلترهای مومنتوم قبل از حرکت شارپ ---
    "min_liquidity_usd": 20_000,
    "min_fdv_usd": 50_000,
    "max_fdv_usd": 2_000_000,
    "min_vol_h1_usd": 15_000,
    "min_price_change_h1": 5.0,
    "max_price_change_h1": 60.0,
    "max_price_change_h24": 150.0,
    "min_buy_ratio_h1": 0.55,
    "min_txns_h1": 40,
    "min_age_hours": 0.5,
    "max_age_hours": 72.0,

    # --- فیلترهای امنیتی ---
    "max_rugcheck_norm_score": 25,
    "max_evm_tax_pct": 5.0,

    # --- تنظیمات مدیریت سرمایه ---
    "memecoin_bankroll_usd": 1000.0,
    "position_size_pct": 2.0,
    "stop_loss_pct": 45.0,
}

DEX_BASE = "https://api.dexscreener.com"
RUGCHECK_BASE = "https://api.rugcheck.xyz/v1"
GOPLUS_BASE = "https://api.gopluslabs.io/api/v1/token_security"

EVM_CHAIN_IDS = {"base": "8453", "bsc": "56"}
BUBBLEMAPS_SLUGS = {"solana": "sol", "base": "base", "bsc": "bsc"}


def fmt_price(val: float) -> str:
    if val >= 1:
        return f"{val:,.4f}"
    if val >= 0.001:
        return f"{val:.6f}"
    return f"{val:.10f}".rstrip("0").rstrip(".")


def load_json_file(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_json_if_changed(path: str, data: dict) -> None:
    p = Path(path)
    new_content = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if p.exists() and p.read_text(encoding="utf-8") == new_content:
        return
    p.write_text(new_content, encoding="utf-8")


def clean_cache(cache: dict) -> dict:
    now = time.time()
    ttl = CONFIG["cooldown_hours"] * 3600
    return {k: ts for k, ts in cache.items() if now - ts < ttl}


def fetch_candidates_by_chain(target_chains: list[str], run_errors: list[str]) -> dict[str, list[str]]:
    endpoints = [
        f"{DEX_BASE}/token-profiles/latest/v1",
        f"{DEX_BASE}/token-boosts/latest/v1",
        f"{DEX_BASE}/token-boosts/top/v1",
    ]
    by_chain = {c: set() for c in target_chains}
    for url in endpoints:
        try:
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                for item in data:
                    chain = item.get("chainId")
                    addr = item.get("tokenAddress")
                    if chain in by_chain and addr:
                        by_chain[chain].add(addr)
            time.sleep(0.4)
        except requests.RequestException as exc:
            err = f"DexScreener ({url.split('/')[-2]}): {exc}"
            print(f"[Error] {err}")
            run_errors.append(err)
    return {c: list(addrs) for c, addrs in by_chain.items()}


def fetch_pairs_in_batches(chain: str, addresses: list[str], run_errors: list[str]) -> list[dict]:
    all_pairs = []
    for i in range(0, len(addresses), 30):
        batch = ",".join(addresses[i : i + 30])
        url = f"{DEX_BASE}/tokens/v1/{chain}/{batch}"
        try:
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                all_pairs.extend(data)
            time.sleep(0.35)
        except requests.RequestException as exc:
            err = f"Pairs {chain}: {exc}"
            print(f"[Error] {err}")
            run_errors.append(err)
    return all_pairs


def check_security_solana(token_address: str) -> tuple[bool, str]:
    url = f"{RUGCHECK_BASE}/tokens/{token_address}/report/summary"
    try:
        resp = requests.get(url, timeout=12)
        if resp.status_code != 200:
            return False, f"RugCheck HTTP {resp.status_code}"
        report = resp.json()
        score_norm = report.get("score_normalised")
        risks = report.get("risks") or []

        danger_flags = [
            r.get("name", "Unknown")
            for r in risks
            if str(r.get("level", "")).lower() in ("danger", "critical")
        ]
        if danger_flags:
            return False, f"خطر بحرانی: {', '.join(danger_flags[:2])}"

        if score_norm is None or score_norm > CONFIG["max_rugcheck_norm_score"]:
            return False, f"امتیاز ریسک بالا ({score_norm})"

        return True, f"RugCheck نرمال (امتیاز ریسک: {score_norm}/100)"
    except requests.RequestException:
        return False, "خطا در ارتباط با RugCheck"


def check_security_evm_goplus(chain: str, token_address: str) -> tuple[bool, str]:
    chain_id = EVM_CHAIN_IDS.get(chain)
    if not chain_id:
        return False, "شبکه نامعتبر"

    url = f"{GOPLUS_BASE}/{chain_id}"
    try:
        resp = requests.get(url, params={"contract_addresses": token_address}, timeout=15)
        resp.raise_for_status()
        info = (resp.json().get("result") or {}).get(token_address.lower())
        if not info:
            return False, "دیتای GoPlus موجود نیست"

        if info.get("is_honeypot") != "0":
            return False, "احتمال هانی‌پات"
        if info.get("cannot_sell_all") == "1":
            return False, "محدودیت فروش کل موجودی"
        if info.get("owner_change_balance") == "1":
            return False, "امکان تغییر موجودی توسط مالک"
        if info.get("is_mintable") == "1":
            return False, "قابلیت چاپ توکن نامحدود"
        if info.get("is_open_source") != "1":
            return False, "قرارداد وریفای نیست"

        raw_buy, raw_sell = info.get("buy_tax", ""), info.get("sell_tax", "")
        if raw_buy == "" or raw_sell == "":
            return False, "مالیات نامشخص"

        buy_tax, sell_tax = float(raw_buy) * 100, float(raw_sell) * 100
        if buy_tax > CONFIG["max_evm_tax_pct"] or sell_tax > CONFIG["max_evm_tax_pct"]:
            return False, f"مالیات بالا ({buy_tax:.1f}% / {sell_tax:.1f}%)"

        return True, f"GoPlus تایید شد (مالیات {buy_tax:.1f}% / {sell_tax:.1f}%)"
    except (requests.RequestException, ValueError):
        return False, "خطا در ارتباط با GoPlus"


def run_security_check(chain: str, token_address: str) -> tuple[bool, str]:
    if chain == "solana":
        return check_security_solana(token_address)
    return check_security_evm_goplus(chain, token_address)


def filter_chain_gems(chain: str, pairs: list[dict], alerted_cache: dict) -> list[dict]:
    best_by_token = {}
    for p in pairs:
        addr = p.get("baseToken", {}).get("address")
        liq = (p.get("liquidity") or {}).get("usd") or 0
        if not addr:
            continue
        if addr not in best_by_token or liq > ((best_by_token[addr].get("liquidity") or {}).get("usd") or 0):
            best_by_token[addr] = p

    now_ms = datetime.now(timezone.utc).timestamp() * 1000
    gems = []

    for addr, p in best_by_token.items():
        cache_key = f"{chain}:{addr.lower()}"
        if cache_key in alerted_cache:
            continue

        liq = (p.get("liquidity") or {}).get("usd") or 0
        fdv = p.get("fdv") or p.get("marketCap") or 0
        vol_h1 = (p.get("volume") or {}).get("h1") or 0
        chg_h1 = (p.get("priceChange") or {}).get("h1")
        chg_h24 = (p.get("priceChange") or {}).get("h24")
        txns_h1 = (p.get("txns") or {}).get("h1") or {}
        buys = txns_h1.get("buys") or 0
        sells = txns_h1.get("sells") or 0
        total_txns = buys + sells
        created_at = p.get("pairCreatedAt")
        price_str = p.get("priceUsd")

        if None in (chg_h1, chg_h24, created_at, price_str) or total_txns < CONFIG["min_txns_h1"]:
            continue

        try:
            price_val = float(price_str)
            if price_val <= 0:
                continue
        except ValueError:
            continue

        age_hours = (now_ms - created_at) / (1000 * 3600)
        buy_ratio = buys / total_txns

        passes_metrics = (
            liq >= CONFIG["min_liquidity_usd"]
            and CONFIG["min_fdv_usd"] <= fdv <= CONFIG["max_fdv_usd"]
            and vol_h1 >= CONFIG["min_vol_h1_usd"]
            and CONFIG["min_price_change_h1"] <= chg_h1 <= CONFIG["max_price_change_h1"]
            and chg_h24 <= CONFIG["max_price_change_h24"]
            and buy_ratio >= CONFIG["min_buy_ratio_h1"]
            and CONFIG["min_age_hours"] <= age_hours <= CONFIG["max_age_hours"]
        )

        if passes_metrics:
            is_safe, sec_note = run_security_check(chain, addr)
            time.sleep(0.25)
            if is_safe:
                gems.append({
                    "chain": chain,
                    "cache_key": cache_key,
                    "symbol": p["baseToken"].get("symbol", "???"),
                    "name": p["baseToken"].get("name", ""),
                    "address": addr,
                    "price_usd": price_val,
                    "fdv": fdv,
                    "liquidity": liq,
                    "vol_h1": vol_h1,
                    "chg_h1": chg_h1,
                    "buy_ratio": buy_ratio * 100,
                    "age_hours": age_hours,
                    "security": sec_note,
                    "dex_url": p.get("url", ""),
                })

    gems.sort(key=lambda x: x["vol_h1"] / max(x["fdv"], 1), reverse=True)
    return gems


def format_telegram_message(g: dict) -> str:
    chain, addr = g["chain"], g["address"]
    sym, name = html.escape(g["symbol"]), html.escape(g["name"])
    sec = html.escape(g["security"])

    pos_usd = CONFIG["memecoin_bankroll_usd"] * (CONFIG["position_size_pct"] / 100.0)
    p0 = g["price_usd"]
    sl_price = p0 * (1 - CONFIG["stop_loss_pct"] / 100.0)
    tp1_price = p0 * 2.0
    tp2_price = p0 * 4.0

    sec_url = (
        f"https://rugcheck.xyz/tokens/{addr}"
        if chain == "solana"
        else f"https://gopluslabs.io/token-security/{EVM_CHAIN_IDS[chain]}/{addr}"
    )
    bmap_url = f"https://app.bubblemaps.io/{BUBBLEMAPS_SLUGS[chain]}/token/{addr}"

    return (
        f"🚨 <b>کاندیدای جدید قبل از پامپ ({chain.upper()})</b>\n"
        f"🪙 <b>{sym}</b> — {name}\n"
        f"<code>{addr}</code>\n\n"
        f"💵 قیمت فعلی: <b>${fmt_price(p0)}</b>\n"
        f"📊 مارکت‌کپ: <b>${g['fdv']:,.0f}</b> | نقدینگی: <b>${g['liquidity']:,.0f}</b>\n"
        f"🔥 حجم ۱ساعته: <b>${g['vol_h1']:,.0f}</b> | رشد ۱ساعته: <b>+{g['chg_h1']:.1f}%</b>\n"
        f"🟢 فشار خرید ۱ساعته: <b>{g['buy_ratio']:.1f}%</b> | عمر: <b>{g['age_hours']:.1f}h</b>\n"
        f"🛡 امنیت: {sec}\n\n"
        f"🎯 <b>پلن مدیریت سرمایه:</b>\n"
        f"• حجم ورود ({CONFIG['position_size_pct']}%): <b>${pos_usd:,.2f}</b>\n"
        f"• حد ضرر (-{CONFIG['stop_loss_pct']:.0f}%): <code>${fmt_price(sl_price)}</code>\n"
        f"• پله ۱ (2x - خروج اصل پول ۵۰٪): <code>${fmt_price(tp1_price)}</code>\n"
        f"• پله ۲ (4x - فروش ۲۵٪): <code>${fmt_price(tp2_price)}</code>\n\n"
        f"🔗 <a href=\"{g['dex_url']}\">چارت DexScreener</a> | "
        f"<a href=\"{sec_url}\">گزارش امنیت</a> | "
        f"<a href=\"{bmap_url}\">Bubblemaps</a>"
    )


def send_telegram_alert(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ کلیدهای TG_BOT_TOKEN یا TG_CHAT_ID در Secrets تنظیم نشده‌اند.")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        resp.raise_for_status()
        return True
    except requests.RequestException as exc:
        print(f"[Telegram Send Error]: {exc}")
        return False


# ================= سیستم گزارش سلامت روزانه (Heartbeat) =================
def should_send_heartbeat(state: dict) -> tuple[bool, bool]:
    """بررسی زمان ارسال گزارش سلامت. خروجی: (آیا ارسال شود؟, آیا ارسال برنامه‌ریزی‌شده است؟)"""
    if FORCE_HEARTBEAT:
        return True, False

    if not CONFIG["heartbeat_enabled"]:
        return False, False

    now_ir = datetime.now(TEHRAN_TZ)
    today_str = now_ir.strftime("%Y-%m-%d")

    if state.get("last_heartbeat_date") == today_str:
        return False, False

    target_reached = (now_ir.hour, now_ir.minute) >= (
        CONFIG["heartbeat_hour_tehran"],
        CONFIG["heartbeat_minute_tehran"],
    )
    return target_reached, target_reached


def format_heartbeat_message(
    scanned_counts: dict[str, int],
    alerts_in_run: int,
    active_cache_count: int,
    run_errors: list[str],
    is_manual_test: bool,
) -> str:
    now_ir = datetime.now(TEHRAN_TZ)
    time_ir_str = now_ir.strftime("%Y-%m-%d | %H:%M")
    status_line = "🟢 سالم و فعال (بدون خطای API)" if not run_errors else f"🟡 فعال با {len(run_errors)} خطای موقت API"
    tag = " (تست دستی)" if is_manual_test else ""

    chain_lines = "\n".join(
        f"• <b>{c.upper()}</b>: {scanned_counts.get(c, 0)} توکن فعال بررسی شد"
        for c in CONFIG["chains"]
    )

    return (
        f"💓 <b>گزارش سلامت روزانه ربات شکارچی میم‌کوین{tag}</b>\n\n"
        f"📡 وضعیت سیستم: <b>{status_line}</b>\n"
        f"🕒 زمان بررسی (تهران): <code>{time_ir_str}</code>\n"
        f"⏱ بازه اسکن خودکار: هر ۱۰ دقیقه روی GitHub Actions\n\n"
        f"🔎 <b>نتیجه آخرین اسکن زنده:</b>\n"
        f"{chain_lines}\n"
        f"• هشدارهای ارسال‌شده در این چرخه: <b>{alerts_in_run}</b>\n"
        f"• سیگنال‌های ثبت‌شده در کش ۲۴ ساعته: <b>{active_cache_count}</b>\n\n"
        f"⚙️ <b>فیلترهای فعال:</b>\n"
        f"MC: ${CONFIG['min_fdv_usd']:,} تا ${CONFIG['max_fdv_usd']:,} | "
        f"Liq ≥ ${CONFIG['min_liquidity_usd']:,} | "
        f"حجم ۱ساعته ≥ ${CONFIG['min_vol_h1_usd']:,}"
    )


def main():
    now_utc = datetime.now(timezone.utc)
    print(f"🚀 شروع اسکن در {now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}")

    cache = clean_cache(load_json_file(CONFIG["cache_file"]))
    state = load_json_file(CONFIG["state_file"])
    run_errors: list[str] = []

    candidates_by_chain = fetch_candidates_by_chain(CONFIG["chains"], run_errors)
    scanned_counts = {c: len(addrs) for c, addrs in candidates_by_chain.items()}
    total_sent = 0

    for chain, addresses in candidates_by_chain.items():
        if not addresses:
            print(f"• {chain.upper()}: توکن فعالی یافت نشد.")
            continue

        pairs = fetch_pairs_in_batches(chain, addresses, run_errors)
        gems = filter_chain_gems(chain, pairs, cache)
        print(f"• {chain.upper()}: بررسی {len(addresses)} توکن | تاییدشده: {len(gems)}")

        for g in gems[: CONFIG["max_alerts_per_chain"]]:
            msg = format_telegram_message(g)
            if send_telegram_alert(msg):
                cache[g["cache_key"]] = time.time()
                total_sent += 1
                print(f"  ✅ ارسال شد: {g['symbol']} ({g['address']})")
            time.sleep(1.0)

    # ذخیره کش فقط در صورت تغییر
    save_json_if_changed(CONFIG["cache_file"], cache)

    # بررسی و ارسال پیام گزارش سلامت روزانه (Heartbeat)
    send_hb, is_scheduled = should_send_heartbeat(state)
    if send_hb:
        hb_msg = format_heartbeat_message(
            scanned_counts=scanned_counts,
            alerts_in_run=total_sent,
            active_cache_count=len(cache),
            run_errors=run_errors,
            is_manual_test=not is_scheduled,
        )
        if send_telegram_alert(hb_msg):
            print("💓 پیام گزارش سلامت (Heartbeat) با موفقیت ارسال شد.")
            if is_scheduled:
                state["last_heartbeat_date"] = datetime.now(TEHRAN_TZ).strftime("%Y-%m-%d")
                state["last_heartbeat_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                save_json_if_changed(CONFIG["state_file"], state)

    print(f"🏁 پایان اسکن. مجموع هشدارهای جدید: {total_sent}")


if __name__ == "__main__":
    main()
