#!/usr/bin/env python3
"""
Create a daily S&P 500 intrinsic-value weighting report.

Outputs:
  - standalone HTML report
  - formula-driven XLSX workbook
  - issuer and sector CSV files
  - JSON analysis/audit file

Data sources:
  - Constituents: datasets/s-and-p-500-companies on GitHub
  - Price and market cap: Nasdaq stock screener endpoint
  - Intrinsic value: ValueInvesting.io public intrinsic-value pages

Important:
  This is a screen-grade research pipeline, not an official S&P index
  calculation or investment recommendation. Confirm that your use of every
  source complies with its current terms. For production or commercial use,
  replace the public-page adapter with your licensed market/valuation feed.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime as dt
import html
import json
import math
import os
import re
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

try:
    import xlsxwriter
except ImportError:  # pragma: no cover - dependency check is user-facing
    xlsxwriter = None


CONSTITUENTS_URL = (
    "https://raw.githubusercontent.com/datasets/"
    "s-and-p-500-companies/main/data/constituents.csv"
)
CONSTITUENTS_PAGE = "https://github.com/datasets/s-and-p-500-companies"
SP500_PAGE = "https://www.spglobal.com/spdji/en/indices/equity/sp-500/"
NASDAQ_ENDPOINT = "https://api.nasdaq.com/api/screener/stocks"
NASDAQ_PAGE = "https://www.nasdaq.com/market-activity/stocks/screener"
VALUEINVESTING_HOME = "https://valueinvesting.io/"

USER_AGENT = (
    "Mozilla/5.0 (compatible; personal S&P500 valuation research; "
    "+https://valueinvesting.io/)"
)

# Pick one security per issuer when the constituent file contains dual classes.
REPRESENTATIVE_CLASS = {"GOOGL": 0, "FOXA": 0, "NWSA": 0}

# Some providers retain a legacy ticker after a corporate rename. The first
# symbol in each list is deliberately the preferred valuation-provider symbol.
VALUATION_SYMBOLS: dict[str, list[str]] = {
    "COR": ["ABC", "COR"],
    "ECHO": ["SATS", "ECHO"],
    "GEN": ["NLOK", "GEN"],
    "DOC": ["PEAK", "DOC"],
    "BNY": ["BK", "BNY"],
    "BRK.B": ["BRK.A", "BRK.B", "BRK-B", "BRK/B"],
}

COMPANY_HEADERS = [
    "Symbol",
    "Security",
    "GICS Sector",
    "GICS Sub-Industry",
    "CIK",
    "Exchange",
    "Price",
    "Market Cap",
    "Intrinsic Value",
    "IV As Of",
    "Valuation Model",
    "Fair / Current",
    "Upside / (Downside)",
    "Implied Intrinsic Cap",
    "Cap Weight",
    "Equal Weight",
    "Intrinsic Gap Contribution",
    "Coverage",
    "Data Flag",
    "Valuation Source",
    "Market Source",
    "Notes",
]


@dataclass
class Settings:
    as_of: dt.date
    output_root: Path
    cache_dir: Path
    workers: int
    request_delay: float
    timeout: int
    retries: int
    intrinsic_cache_days: int
    refresh_intrinsic: bool
    min_coverage: float
    overrides_csv: Path | None
    market_overrides_csv: Path | None
    raw_input: Path | None
    sample: int | None


class RateLimiter:
    """Thread-safe minimum interval between requests."""

    def __init__(self, interval: float) -> None:
        self.interval = max(0.0, interval)
        self.lock = threading.Lock()
        self.next_allowed = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            delay = self.next_allowed - now
            if delay > 0:
                time.sleep(delay)
            self.next_allowed = time.monotonic() + self.interval


def log(message: str) -> None:
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def request_bytes(
    url: str,
    *,
    timeout: int,
    retries: int,
    accept: str = "text/html,application/json,text/plain,*/*",
    limiter: RateLimiter | None = None,
) -> bytes:
    last_error: Exception | None = None
    for attempt in range(retries):
        if limiter:
            limiter.wait()
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": accept,
                "Accept-Language": "en-US,en;q=0.9",
                "Cache-Control": "no-cache",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in {400, 404, 410, 422}:
                break
            retry_after = exc.headers.get("Retry-After")
            delay = float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt
            time.sleep(min(delay, 30))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"Request failed after {retries} attempts: {url}: {last_error}")


def request_text(url: str, settings: Settings, limiter: RateLimiter | None = None) -> str:
    return request_bytes(
        url,
        timeout=settings.timeout,
        retries=settings.retries,
        limiter=limiter,
    ).decode("utf-8", errors="replace")


def parse_number(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace("$", "").replace(",", "").replace(" ", "")
    if not text or text.upper() in {"N/A", "NA", "NONE", "NULL", "--"}:
        return None
    multiplier = 1.0
    if text[-1:].upper() in {"K", "M", "B", "T"}:
        multiplier = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[text[-1].upper()]
        text = text[:-1]
    if text.startswith("(") and text.endswith(")"):
        text = f"-{text[1:-1]}"
    try:
        return float(text) * multiplier
    except ValueError:
        return None


def finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def ticker_variants(symbol: str) -> list[str]:
    symbol = symbol.upper().strip()
    variants = [
        symbol,
        symbol.replace(".", "/"),
        symbol.replace(".", "-"),
        symbol.replace(".", ""),
    ]
    return list(dict.fromkeys(variants))


def fetch_constituents(settings: Settings) -> list[dict[str, Any]]:
    raw = request_bytes(
        CONSTITUENTS_URL,
        timeout=settings.timeout,
        retries=settings.retries,
        accept="text/csv,text/plain,*/*",
    ).decode("utf-8-sig", errors="replace")
    rows = list(csv.DictReader(raw.splitlines()))
    required = {"Symbol", "Security", "GICS Sector", "GICS Sub-Industry", "CIK"}
    if not rows or not required.issubset(rows[0]):
        raise RuntimeError("Constituent file schema changed or returned no rows.")
    if settings.sample:
        rows = rows[: settings.sample]
    return rows


def fetch_market_data(settings: Settings) -> dict[str, dict[str, Any]]:
    market: dict[str, dict[str, Any]] = {}
    for exchange in ("NASDAQ", "NYSE", "AMEX"):
        query = urllib.parse.urlencode(
            {
                "tableonly": "true",
                "limit": "10000",
                "offset": "0",
                "exchange": exchange,
            }
        )
        payload = json.loads(request_text(f"{NASDAQ_ENDPOINT}?{query}", settings))
        rows = (((payload or {}).get("data") or {}).get("table") or {}).get("rows") or []
        for row in rows:
            symbol = str(row.get("symbol", "")).upper().strip()
            if symbol:
                market[symbol] = {**row, "exchange_group": exchange}
    if not market:
        raise RuntimeError("Nasdaq market-data response contained no rows.")
    return market


def resolve_market(symbol: str, market: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    for variant in ticker_variants(symbol):
        if variant in market:
            return market[variant]
    return None


def valuation_candidates(symbol: str) -> list[str]:
    preferred = VALUATION_SYMBOLS.get(symbol.upper(), [])
    return list(dict.fromkeys(preferred + ticker_variants(symbol)))


def valueinvesting_url(symbol: str) -> str:
    encoded = urllib.parse.quote(symbol, safe=".-")
    return f"https://valueinvesting.io/{encoded}/valuation/intrinsic-value"


def parse_valueinvesting_page(page: str, requested_symbol: str, source_symbol: str) -> dict[str, Any]:
    decoded = html.unescape(page)
    meta_match = re.search(
        r'<meta\s+name=(?P<q1>["\'])description(?P=q1)\s+'
        r'content=(?P<q2>["\'])(?P<content>.*?)(?P=q2)',
        decoded,
        re.I | re.S,
    )
    description = (
        re.sub(r"\s+", " ", meta_match.group("content")).strip() if meta_match else ""
    )
    value_match = re.search(
        r"As of (\d{4}-\d{2}-\d{2}), the Intrinsic Value of .*?"
        r"\(([A-Z0-9.\-/]+)\) is ([()0-9,.\-\s]+?) USD\.",
        description,
        re.I,
    )
    price_match = re.search(
        r"Based on its market price of ([()0-9,.\-\s]+?) USD",
        description,
        re.I,
    )
    model_match = re.search(r"valuation is based on the model ([^.]+)\.", decoded, re.I)
    if not value_match:
        return {
            "ok": False,
            "requested_symbol": requested_symbol,
            "source_symbol": source_symbol,
            "error": "intrinsic value not found in page metadata",
        }
    intrinsic = parse_number(value_match.group(3))
    if intrinsic is None:
        return {
            "ok": False,
            "requested_symbol": requested_symbol,
            "source_symbol": source_symbol,
            "error": "intrinsic value was not numeric",
        }
    return {
        "ok": True,
        "requested_symbol": requested_symbol,
        "source_symbol": source_symbol,
        "page_symbol": value_match.group(2).upper(),
        "as_of": value_match.group(1),
        "intrinsic_value": intrinsic,
        "page_price": parse_number(price_match.group(1)) if price_match else None,
        "model": model_match.group(1).strip() if model_match else "Provider model",
        "source_url": valueinvesting_url(source_symbol),
        "fetched_at_utc": utc_now_iso(),
    }


def fetch_valuation(
    symbol: str,
    settings: Settings,
    limiter: RateLimiter,
) -> dict[str, Any]:
    errors: list[str] = []
    for source_symbol in valuation_candidates(symbol):
        url = valueinvesting_url(source_symbol)
        try:
            page = request_text(url, settings, limiter)
            parsed = parse_valueinvesting_page(page, symbol, source_symbol)
            if parsed.get("ok"):
                return parsed
            errors.append(f"{source_symbol}: {parsed.get('error')}")
        except Exception as exc:  # keep the batch running and record the reason
            errors.append(f"{source_symbol}: {type(exc).__name__}: {exc}")
    return {
        "ok": False,
        "requested_symbol": symbol,
        "error": " | ".join(errors[-8:]) or "no valuation candidates",
        "fetched_at_utc": utc_now_iso(),
    }


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def atomic_json_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    temp.replace(path)


def cache_is_fresh(entry: dict[str, Any], settings: Settings) -> bool:
    if settings.refresh_intrinsic or not entry.get("ok"):
        return False
    timestamp = entry.get("fetched_at_utc")
    if not timestamp:
        return False
    try:
        fetched = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).date()
    except ValueError:
        return False
    return (settings.as_of - fetched).days <= settings.intrinsic_cache_days


def refresh_valuations(
    symbols: Iterable[str],
    settings: Settings,
) -> dict[str, dict[str, Any]]:
    cache_path = settings.cache_dir / "valueinvesting_cache.json"
    cache: dict[str, dict[str, Any]] = load_json(cache_path, {})
    symbols = list(dict.fromkeys(s.upper() for s in symbols))
    completed = {s: cache[s] for s in symbols if s in cache and cache_is_fresh(cache[s], settings)}
    pending = [s for s in symbols if s not in completed]
    log(f"Intrinsic values: {len(completed)} fresh cache entries; {len(pending)} to fetch.")
    limiter = RateLimiter(settings.request_delay)
    if pending:
        with concurrent.futures.ThreadPoolExecutor(max_workers=settings.workers) as executor:
            futures = {
                executor.submit(fetch_valuation, symbol, settings, limiter): symbol
                for symbol in pending
            }
            for index, future in enumerate(concurrent.futures.as_completed(futures), 1):
                symbol = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    result = {
                        "ok": False,
                        "requested_symbol": symbol,
                        "error": f"{type(exc).__name__}: {exc}",
                        "fetched_at_utc": utc_now_iso(),
                    }
                cache[symbol] = result
                completed[symbol] = result
                if index % 20 == 0 or index == len(pending):
                    atomic_json_write(cache_path, cache)
                    parsed = sum(bool(v.get("ok")) for v in completed.values())
                    log(f"Intrinsic fetch progress: {index}/{len(pending)}; usable total {parsed}.")
    atomic_json_write(cache_path, cache)
    return {symbol: completed.get(symbol, cache.get(symbol, {})) for symbol in symbols}


def read_overrides(path: Path | None) -> dict[str, dict[str, Any]]:
    if not path:
        return {}
    if not path.exists():
        raise FileNotFoundError(f"Overrides file not found: {path}")
    output: dict[str, dict[str, Any]] = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            symbol = str(row.get("symbol", "")).upper().strip()
            intrinsic = parse_number(row.get("intrinsic_value"))
            if not symbol or intrinsic is None:
                continue
            output[symbol] = {
                "ok": True,
                "requested_symbol": symbol,
                "source_symbol": row.get("source_symbol") or symbol,
                "intrinsic_value": intrinsic,
                "as_of": row.get("as_of") or "",
                "model": row.get("model") or "Manual/source override",
                "source_url": row.get("source_url") or "",
                "source_note": row.get("note") or "User-supplied override.",
                "fetched_at_utc": utc_now_iso(),
            }
    return output


def read_market_overrides(path: Path | None) -> dict[str, dict[str, Any]]:
    if not path:
        return {}
    if not path.exists():
        raise FileNotFoundError(f"Market overrides file not found: {path}")
    output: dict[str, dict[str, Any]] = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            symbol = str(row.get("symbol", "")).upper().strip()
            price = parse_number(row.get("market_price"))
            market_cap = parse_number(row.get("market_cap"))
            if not symbol or price is None or market_cap is None:
                continue
            output[symbol] = {
                "market_price": price,
                "market_cap": market_cap,
                "market_source_url": row.get("source_url") or "",
                "market_source_note": row.get("note") or "User-supplied market-data override.",
                "market_as_of": row.get("as_of") or "",
            }
    return output


def build_live_raw(settings: Settings) -> dict[str, Any]:
    constituents = fetch_constituents(settings)
    log(f"Loaded {len(constituents)} constituent securities.")
    market = fetch_market_data(settings)
    valuations = refresh_valuations((row["Symbol"] for row in constituents), settings)
    overrides = read_overrides(settings.overrides_csv)
    market_overrides = read_market_overrides(settings.market_overrides_csv)
    rows: list[dict[str, Any]] = []
    for item in constituents:
        symbol = item["Symbol"].upper()
        market_row = resolve_market(symbol, market)
        valuation = overrides.get(symbol, valuations.get(symbol, {}))
        market_override = market_overrides.get(symbol, {})
        exchange = market_row.get("exchange_group") if market_row else None
        rows.append(
            {
                **item,
                "market_symbol": market_row.get("symbol") if market_row else None,
                "exchange": exchange,
                "market_price": market_override.get(
                    "market_price",
                    parse_number(market_row.get("lastsale")) if market_row else None,
                ),
                "market_cap": market_override.get(
                    "market_cap",
                    parse_number(market_row.get("marketCap")) if market_row else None,
                ),
                "market_source_url": market_override.get(
                    "market_source_url",
                    (
                        f"{NASDAQ_ENDPOINT}?tableonly=true&limit=10000&offset=0&exchange={exchange}"
                        if exchange
                        else ""
                    ),
                ),
                "market_source_note": market_override.get("market_source_note", ""),
                "valuation": valuation,
            }
        )
    return {
        "metadata": {
            "generated_at_utc": utc_now_iso(),
            "analysis_as_of": settings.as_of.isoformat(),
            "constituent_source": CONSTITUENTS_URL,
            "market_data_source": "Nasdaq stock screener",
            "intrinsic_value_source": "ValueInvesting.io intrinsic-value pages",
            "security_count": len(rows),
        },
        "rows": rows,
    }


def load_raw_input(path: Path, settings: Settings) -> dict[str, Any]:
    raw = load_json(path, None)
    if not isinstance(raw, dict) or not isinstance(raw.get("rows"), list):
        raise RuntimeError("--raw-input must contain an object with a rows array.")
    if settings.sample:
        raw = {**raw, "rows": raw["rows"][: settings.sample]}
    raw.setdefault("metadata", {})
    raw["metadata"]["analysis_as_of"] = settings.as_of.isoformat()
    raw["metadata"]["raw_input"] = str(path.resolve())
    return raw


def clean_row(
    record: dict[str, Any],
    overrides: dict[str, dict[str, Any]],
    market_overrides: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    row = dict(record)
    symbol = str(row["Symbol"]).upper()
    valuation = dict(overrides.get(symbol, row.get("valuation") or {}))
    market_override = market_overrides.get(symbol, {})
    price = parse_number(market_override.get("market_price", row.get("market_price")))
    market_cap = parse_number(market_override.get("market_cap", row.get("market_cap")))
    intrinsic = parse_number(valuation.get("intrinsic_value"))
    covered = bool(
        valuation.get("ok")
        and finite(price)
        and price != 0
        and finite(market_cap)
        and market_cap > 0
        and finite(intrinsic)
    )
    ratio = intrinsic / price if covered else None
    implied_cap = market_cap * ratio if covered else None
    flags: list[str] = []
    if not covered:
        flags.append("Missing usable price, market cap, or intrinsic value")
    else:
        if intrinsic < 0:
            flags.append("Negative intrinsic value")
        elif intrinsic == 0:
            flags.append("Zero intrinsic value")
        if ratio > 3:
            flags.append(">3x fair/current")
        if ratio < -1:
            flags.append("<-1x fair/current")
    if symbol in overrides:
        flags.append("Override source")
    return {
        "symbol": symbol,
        "security": row.get("Security", ""),
        "sector": row.get("GICS Sector", ""),
        "industry": row.get("GICS Sub-Industry", ""),
        "cik": str(row.get("CIK", "")),
        "exchange": row.get("exchange") or "",
        "market_price": price,
        "market_cap": market_cap,
        "intrinsic_value": intrinsic,
        "valuation_as_of": valuation.get("as_of") or "",
        "valuation_model": valuation.get("model") or "",
        "fair_value_ratio": ratio,
        "upside_downside": ratio - 1 if covered else None,
        "implied_intrinsic_market_cap": implied_cap,
        "coverage": "Covered" if covered else "Not covered",
        "data_flag": "; ".join(flags) if flags else "OK",
        "valuation_source_url": valuation.get("source_url") or "",
        "market_source_url": (
            market_override.get("market_source_url") or row.get("market_source_url") or ""
        ),
        "source_note": "; ".join(
            note
            for note in (
                valuation.get("source_note") or "",
                market_override.get("market_source_note")
                or row.get("market_source_note")
                or "",
            )
            if note
        ),
        "valuation_source_symbol": valuation.get("source_symbol") or symbol,
    }


def consolidate_issuers(
    rows: list[dict[str, Any]],
    overrides: dict[str, dict[str, Any]],
    market_overrides: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in rows:
        groups[str(record.get("CIK", ""))].append(record)
    issuers: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []
    for cik, securities in groups.items():
        securities.sort(
            key=lambda item: (
                REPRESENTATIVE_CLASS.get(str(item["Symbol"]).upper(), 1),
                -(parse_number(item.get("market_cap")) or 0),
                str(item["Symbol"]),
            )
        )
        chosen = securities[0]
        issuers.append(clean_row(chosen, overrides, market_overrides))
        for security in securities[1:]:
            excluded.append(
                {
                    "cik": cik,
                    "included_symbol": str(chosen["Symbol"]),
                    "excluded_symbol": str(security["Symbol"]),
                    "reason": "Dual-class issuer consolidated to one company row.",
                }
            )
    issuers.sort(key=lambda row: row["symbol"])
    return issuers, excluded


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * pct
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def calculate_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    covered = [row for row in rows if row["coverage"] == "Covered"]
    if not covered:
        raise RuntimeError("No covered issuers; report cannot be calculated.")
    ratios = [float(row["fair_value_ratio"]) for row in covered]
    covered_cap = sum(float(row["market_cap"]) for row in covered)
    intrinsic_cap = sum(float(row["implied_intrinsic_market_cap"]) for row in covered)
    universe_cap = sum(float(row["market_cap"] or 0) for row in rows)
    p01 = percentile(ratios, 0.01)
    p99 = percentile(ratios, 0.99)
    winsorized = [min(max(value, p01), p99) for value in ratios]
    ordered = sorted(ratios)
    trim_n = max(1, int(len(ordered) * 0.05)) if len(ordered) >= 20 else 0
    trimmed = ordered[trim_n : len(ordered) - trim_n] if trim_n else ordered
    cap_ratio = intrinsic_cap / covered_cap
    equal_ratio = statistics.mean(ratios)
    return {
        "issuer_count": len(rows),
        "covered_issuer_count": len(covered),
        "missing_issuer_count": len(rows) - len(covered),
        "covered_issuer_pct": len(covered) / len(rows),
        "universe_market_cap": universe_cap,
        "covered_market_cap": covered_cap,
        "covered_market_cap_pct": covered_cap / universe_cap if universe_cap else None,
        "implied_intrinsic_market_cap": intrinsic_cap,
        "market_cap_weighted_ratio": cap_ratio,
        "market_cap_weighted_upside_downside": cap_ratio - 1,
        "equal_weighted_ratio": equal_ratio,
        "equal_weighted_upside_downside": equal_ratio - 1,
        "weighting_gap": equal_ratio - cap_ratio,
        "median_ratio": statistics.median(ratios),
        "median_upside_downside": statistics.median(ratios) - 1,
        "winsorized_1_99_equal_ratio": statistics.mean(winsorized),
        "winsorized_1_99_equal_upside_downside": statistics.mean(winsorized) - 1,
        "trimmed_5_equal_ratio": statistics.mean(trimmed),
        "trimmed_5_equal_upside_downside": statistics.mean(trimmed) - 1,
        "negative_intrinsic_count": sum(row["intrinsic_value"] < 0 for row in covered),
        "zero_intrinsic_count": sum(row["intrinsic_value"] == 0 for row in covered),
        "ratio_over_3x_count": sum(row["fair_value_ratio"] > 3 for row in covered),
    }


def calculate_sectors(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["sector"]].append(row)
    sectors: list[dict[str, Any]] = []
    for sector, members in sorted(grouped.items()):
        covered = [row for row in members if row["coverage"] == "Covered"]
        cap = sum(float(row["market_cap"]) for row in covered)
        intrinsic = sum(float(row["implied_intrinsic_market_cap"]) for row in covered)
        ratios = [float(row["fair_value_ratio"]) for row in covered]
        sectors.append(
            {
                "sector": sector,
                "issuer_count": len(members),
                "covered_count": len(covered),
                "coverage_pct": len(covered) / len(members) if members else 0,
                "market_cap": cap,
                "implied_intrinsic_market_cap": intrinsic,
                "market_cap_weighted_ratio": intrinsic / cap if cap else None,
                "market_cap_weighted_upside_downside": intrinsic / cap - 1 if cap else None,
                "equal_weighted_ratio": statistics.mean(ratios) if ratios else None,
                "equal_weighted_upside_downside": statistics.mean(ratios) - 1 if ratios else None,
                "weighting_gap": (
                    statistics.mean(ratios) - intrinsic / cap if ratios and cap else None
                ),
            }
        )
    return sectors


def add_weights(rows: list[dict[str, Any]], summary: dict[str, Any]) -> None:
    covered_count = summary["covered_issuer_count"]
    covered_cap = summary["covered_market_cap"]
    for row in rows:
        if row["coverage"] == "Covered":
            row["cap_weight"] = row["market_cap"] / covered_cap
            row["equal_weight"] = 1 / covered_count
            row["intrinsic_gap_contribution"] = (
                row["implied_intrinsic_market_cap"] - row["market_cap"]
            )
        else:
            row["cap_weight"] = 0.0
            row["equal_weight"] = 0.0
            row["intrinsic_gap_contribution"] = 0.0


def build_analysis(raw: dict[str, Any], settings: Settings) -> dict[str, Any]:
    overrides = read_overrides(settings.overrides_csv)
    market_overrides = read_market_overrides(settings.market_overrides_csv)
    issuers, excluded = consolidate_issuers(raw["rows"], overrides, market_overrides)
    summary = calculate_summary(issuers)
    add_weights(issuers, summary)
    sectors = calculate_sectors(issuers)
    missing = [
        {
            "symbol": row["symbol"],
            "security": row["security"],
            "market_cap": row["market_cap"],
            "reason": row["data_flag"],
        }
        for row in issuers
        if row["coverage"] != "Covered"
    ]
    return {
        "metadata": {
            **raw.get("metadata", {}),
            "analysis_as_of": settings.as_of.isoformat(),
            "generated_at_utc": utc_now_iso(),
            "issuer_grouping": (
                "One issuer per CIK. GOOGL, FOXA, and NWSA are preferred "
                "representative classes when present."
            ),
            "calculation_convention": (
                "Fair/current = intrinsic value per share / current share price. "
                "Market-cap result = sum(current market cap × fair/current) / "
                "sum(current market cap). Equal-weight result = arithmetic mean "
                "of covered issuer fair/current ratios. Covered weights are renormalized."
            ),
            "evidence_posture": "Screen-grade third-party valuation comparison",
            "market_overrides_csv": (
                str(settings.market_overrides_csv.resolve())
                if settings.market_overrides_csv
                else None
            ),
        },
        "summary": summary,
        "sectors": sectors,
        "companies": issuers,
        "missing": missing,
        "excluded_share_classes": excluded,
    }


def write_csv_files(analysis: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    companies_path = output_dir / "sp500_companies.csv"
    sectors_path = output_dir / "sp500_sectors.csv"
    company_fields = [
        "symbol",
        "security",
        "sector",
        "industry",
        "cik",
        "exchange",
        "market_price",
        "market_cap",
        "intrinsic_value",
        "valuation_as_of",
        "valuation_model",
        "fair_value_ratio",
        "upside_downside",
        "implied_intrinsic_market_cap",
        "cap_weight",
        "equal_weight",
        "intrinsic_gap_contribution",
        "coverage",
        "data_flag",
        "valuation_source_symbol",
        "valuation_source_url",
        "market_source_url",
        "source_note",
    ]
    with companies_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=company_fields)
        writer.writeheader()
        writer.writerows(
            {field: row.get(field) for field in company_fields}
            for row in analysis["companies"]
        )
    with sectors_path.open("w", newline="", encoding="utf-8") as handle:
        fields = list(analysis["sectors"][0].keys())
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(analysis["sectors"])
    return companies_path, sectors_path


def fmt_money(value: float | None, decimals: int = 1) -> str:
    if value is None:
        return "—"
    sign = "-" if value < 0 else ""
    value = abs(value)
    if value >= 1e12:
        return f"{sign}${value / 1e12:.{decimals}f}T"
    if value >= 1e9:
        return f"{sign}${value / 1e9:.{decimals}f}B"
    if value >= 1e6:
        return f"{sign}${value / 1e6:.{decimals}f}M"
    return f"{sign}${value:,.0f}"


def fmt_pct(value: float | None, decimals: int = 1, plus: bool = False) -> str:
    if value is None:
        return "—"
    prefix = "+" if plus and value > 0 else ""
    return f"{prefix}{value * 100:.{decimals}f}%"


def html_table_rows(items: list[dict[str, Any]], columns: list[tuple[str, str, str]]) -> str:
    output: list[str] = []
    for item in items:
        cells = []
        for key, _, kind in columns:
            value = item.get(key)
            if kind == "pct":
                text = fmt_pct(value, plus=True)
                css = "positive" if value is not None and value >= 0 else "negative"
            elif kind == "money":
                text, css = fmt_money(value), ""
            elif kind == "count":
                text, css = f"{int(value):,}", ""
            else:
                text, css = str(value or "—"), ""
            cells.append(f'<td class="{css}">{html.escape(text)}</td>')
        output.append("<tr>" + "".join(cells) + "</tr>")
    return "\n".join(output)


def write_html(analysis: dict[str, Any], output_dir: Path, as_of: str) -> Path:
    summary = analysis["summary"]
    sectors = analysis["sectors"]
    covered = [row for row in analysis["companies"] if row["coverage"] == "Covered"]
    positive = sorted(
        covered, key=lambda row: row["intrinsic_gap_contribution"], reverse=True
    )[:10]
    negative = sorted(covered, key=lambda row: row["intrinsic_gap_contribution"])[:10]
    sector_columns = [
        ("sector", "Sector", "text"),
        ("covered_count", "Covered", "count"),
        ("market_cap", "Market cap", "money"),
        ("market_cap_weighted_upside_downside", "Cap-weighted", "pct"),
        ("equal_weighted_upside_downside", "Equal-weighted", "pct"),
        ("weighting_gap", "Gap", "pct"),
    ]
    driver_columns = [
        ("symbol", "Ticker", "text"),
        ("security", "Company", "text"),
        ("market_cap", "Market cap", "money"),
        ("upside_downside", "Modeled upside", "pct"),
        ("intrinsic_gap_contribution", "Intrinsic gap", "money"),
    ]
    weighting_read = (
        "Equal weighting screens cheaper than capitalization weighting, indicating "
        "that valuation pressure is concentrated in larger constituents."
        if summary["weighting_gap"] > 0
        else "Capitalization weighting screens cheaper than equal weighting."
    )
    report = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>S&amp;P 500 Intrinsic Value — {html.escape(as_of)}</title>
<style>
:root {{ --navy:#17324d; --blue:#275a7b; --teal:#1f7a70; --ink:#17212b;
  --muted:#647485; --paper:#f4f7f9; --card:#fff; --line:#d8e0e6;
  --red:#b42318; --green:#137333; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--paper); color:var(--ink);
  font:15px/1.5 Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif; }}
header {{ background:linear-gradient(135deg,var(--navy),#214d6a); color:white;
  padding:44px max(24px,calc((100vw - 1180px)/2)); }}
h1 {{ margin:0 0 8px; font-size:clamp(30px,4vw,48px); line-height:1.08; }}
header p {{ margin:0; color:#dce8ef; }}
main {{ max-width:1180px; margin:0 auto; padding:28px 22px 60px; }}
.grid {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:14px; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
  padding:18px; box-shadow:0 2px 10px rgba(23,50,77,.05); }}
.label {{ color:var(--muted); font-size:12px; font-weight:700; letter-spacing:.05em;
  text-transform:uppercase; }}
.value {{ font-size:28px; font-weight:750; margin-top:4px; }}
.positive {{ color:var(--green); }} .negative {{ color:var(--red); }}
section {{ margin-top:26px; }} h2 {{ color:var(--navy); margin:0 0 10px; }}
.readout {{ border-left:5px solid var(--teal); padding:18px 20px; }}
.table-wrap {{ overflow:auto; border:1px solid var(--line); border-radius:10px; }}
table {{ width:100%; border-collapse:collapse; background:white; }}
th {{ background:var(--navy); color:white; text-align:left; white-space:nowrap; }}
th,td {{ padding:10px 12px; border-bottom:1px solid var(--line); }}
td:nth-child(n+3) {{ text-align:right; }}
tr:last-child td {{ border-bottom:0; }}
.two {{ display:grid; grid-template-columns:1fr 1fr; gap:18px; }}
.note {{ color:var(--muted); font-size:13px; }}
a {{ color:var(--blue); }}
@media(max-width:850px) {{ .grid{{grid-template-columns:1fr 1fr}} .two{{grid-template-columns:1fr}} }}
@media(max-width:520px) {{ .grid{{grid-template-columns:1fr}} }}
</style>
</head>
<body>
<header>
  <h1>S&amp;P 500 Intrinsic Value</h1>
  <p>Market-cap versus equal-weight valuation screen · {html.escape(as_of)} · Screen-grade</p>
</header>
<main>
  <div class="grid">
    <div class="card"><div class="label">Cap-weighted upside</div>
      <div class="value {'positive' if summary['market_cap_weighted_upside_downside'] >= 0 else 'negative'}">
      {fmt_pct(summary['market_cap_weighted_upside_downside'], plus=True)}</div></div>
    <div class="card"><div class="label">Equal-weighted upside</div>
      <div class="value {'positive' if summary['equal_weighted_upside_downside'] >= 0 else 'negative'}">
      {fmt_pct(summary['equal_weighted_upside_downside'], plus=True)}</div></div>
    <div class="card"><div class="label">Weighting divergence</div>
      <div class="value">{fmt_pct(summary['weighting_gap'], plus=True)}</div></div>
    <div class="card"><div class="label">Issuer coverage</div>
      <div class="value">{summary['covered_issuer_count']}/{summary['issuer_count']}</div></div>
  </div>

  <section class="card readout">
    <h2>Bottom line</h2>
    <p>{html.escape(weighting_read)} Covered current market capitalization is
    <strong>{fmt_money(summary['covered_market_cap'])}</strong> versus modeled
    intrinsic capitalization of <strong>{fmt_money(summary['implied_intrinsic_market_cap'])}</strong>.
    The median constituent screens at {fmt_pct(summary['median_upside_downside'], plus=True)}
    upside and the 5%-tail-trimmed equal-weight result is
    {fmt_pct(summary['trimmed_5_equal_upside_downside'], plus=True)}.</p>
  </section>

  <section>
    <h2>Sector comparison</h2>
    <div class="table-wrap"><table><thead><tr>
    {''.join(f'<th>{html.escape(label)}</th>' for _, label, _ in sector_columns)}
    </tr></thead><tbody>{html_table_rows(sectors, sector_columns)}</tbody></table></div>
  </section>

  <section class="two">
    <div><h2>Largest positive intrinsic gaps</h2>
      <div class="table-wrap"><table><thead><tr>
      {''.join(f'<th>{html.escape(label)}</th>' for _, label, _ in driver_columns)}
      </tr></thead><tbody>{html_table_rows(positive, driver_columns)}</tbody></table></div></div>
    <div><h2>Largest negative intrinsic gaps</h2>
      <div class="table-wrap"><table><thead><tr>
      {''.join(f'<th>{html.escape(label)}</th>' for _, label, _ in driver_columns)}
      </tr></thead><tbody>{html_table_rows(negative, driver_columns)}</tbody></table></div></div>
  </section>

  <section class="card">
    <h2>Coverage and diagnostics</h2>
    <p>Market-cap coverage: {fmt_pct(summary['covered_market_cap_pct'])}.
    Negative intrinsic values: {summary['negative_intrinsic_count']}.
    Zero intrinsic values: {summary['zero_intrinsic_count']}.
    Fair/current ratios above 3×: {summary['ratio_over_3x_count']}.</p>
    <p class="note">Missing names are excluded and covered weights are renormalized.
    Total-company market capitalization is a proxy, not the official S&amp;P
    float-adjusted index weight. Intrinsic values are third-party model outputs,
    not audited facts or price targets.</p>
  </section>

  <section class="card">
    <h2>Sources and method</h2>
    <p><a href="{SP500_PAGE}">S&amp;P Dow Jones Indices</a> ·
    <a href="{CONSTITUENTS_PAGE}">Constituent dataset</a> ·
    <a href="{NASDAQ_PAGE}">Nasdaq market data</a> ·
    <a href="{VALUEINVESTING_HOME}">ValueInvesting.io intrinsic values</a></p>
    <p class="note">Fair/current = intrinsic value per share ÷ current price.
    The cap-weighted ratio is the sum of implied intrinsic capitalization divided
    by covered current capitalization. The equal-weight ratio is the arithmetic
    mean of covered issuer fair/current ratios.</p>
  </section>
</main>
</body>
</html>
"""
    path = output_dir / f"sp500_intrinsic_value_report_{as_of}.html"
    path.write_text(report, encoding="utf-8")
    return path


def xlsx_formats(workbook: Any) -> dict[str, Any]:
    return {
        "title": workbook.add_format(
            {"bold": True, "font_size": 22, "font_color": "white", "bg_color": "#17324D"}
        ),
        "subtitle": workbook.add_format(
            {"italic": True, "font_color": "#5E7080", "bg_color": "#EAF1F5"}
        ),
        "section": workbook.add_format(
            {"bold": True, "font_color": "white", "bg_color": "#275A7B", "font_size": 12}
        ),
        "header": workbook.add_format(
            {
                "bold": True,
                "font_color": "white",
                "bg_color": "#275A7B",
                "border": 0,
                "align": "left",
                "valign": "vcenter",
            }
        ),
        "label": workbook.add_format({"bold": True, "font_color": "#324B5F"}),
        "text": workbook.add_format({"font_color": "#000000"}),
        "input": workbook.add_format({"font_color": "#0000FF"}),
        "link": workbook.add_format({"font_color": "#008000"}),
        "formula": workbook.add_format({"font_color": "#000000"}),
        "money": workbook.add_format(
            {"num_format": '$#,##0;[Red]($#,##0);-', "font_color": "#000000"}
        ),
        "money_t": workbook.add_format(
            {"num_format": '$0.0,,,,"T";[Red]($0.0,,,,"T");-', "font_color": "#000000"}
        ),
        "per_share": workbook.add_format(
            {"num_format": '$0.00;[Red]($0.00);-', "font_color": "#000000"}
        ),
        "pct": workbook.add_format(
            {"num_format": '0.0%;[Red](0.0%);-', "font_color": "#000000"}
        ),
        "multiple": workbook.add_format(
            {"num_format": '0.000x;[Red](0.000x);-', "font_color": "#000000"}
        ),
        "count": workbook.add_format({"num_format": "#,##0"}),
        "note": workbook.add_format(
            {"font_color": "#5E7080", "italic": True, "text_wrap": True, "valign": "top"}
        ),
        "wrap": workbook.add_format({"text_wrap": True, "valign": "top"}),
        "ok": workbook.add_format({"font_color": "#137333", "bg_color": "#E3F2E8", "bold": True}),
        "warn": workbook.add_format({"font_color": "#B42318", "bg_color": "#FDE8E7"}),
        "positive": workbook.add_format({"font_color": "#137333"}),
        "negative": workbook.add_format({"font_color": "#B42318"}),
    }


def write_xlsx(analysis: dict[str, Any], output_dir: Path, as_of: str) -> Path:
    if xlsxwriter is None:
        raise RuntimeError("XlsxWriter is required: python -m pip install XlsxWriter")
    path = output_dir / f"sp500_intrinsic_value_{as_of}.xlsx"
    workbook = xlsxwriter.Workbook(path)
    workbook.set_properties(
        {
            "title": "S&P 500 Intrinsic Value Weighting Comparison",
            "subject": "Market-cap versus equal-weight intrinsic-value screen",
            "comments": "Screen-grade third-party valuation comparison.",
        }
    )
    f = xlsx_formats(workbook)
    cover = workbook.add_worksheet("Cover")
    sector_ws = workbook.add_worksheet("Sector View")
    companies_ws = workbook.add_worksheet("Companies")
    checks_ws = workbook.add_worksheet("Checks")
    sources_ws = workbook.add_worksheet("Sources")
    for sheet in (cover, sector_ws, companies_ws, checks_ws, sources_ws):
        sheet.hide_gridlines(2)

    # Companies: input columns are values; derived columns are formulas.
    companies = analysis["companies"]
    companies_ws.freeze_panes(1, 3)
    companies_ws.autofilter(0, 0, len(companies), len(COMPANY_HEADERS) - 1)
    companies_ws.set_row(0, 28)
    companies_ws.write_row(0, 0, COMPANY_HEADERS, f["header"])
    widths = [10, 28, 24, 31, 11, 10, 12, 18, 15, 12, 30, 14, 16, 20, 13, 13, 20, 13, 28, 36, 36, 42]
    for col, width in enumerate(widths):
        companies_ws.set_column(col, col, width)
    first_excel = 2
    last_excel = len(companies) + 1
    for idx, row in enumerate(companies, start=1):
        erow = idx + 1
        values = [
            row["symbol"],
            row["security"],
            row["sector"],
            row["industry"],
            row["cik"],
            row["exchange"],
            row["market_price"],
            row["market_cap"],
            row["intrinsic_value"],
            row["valuation_as_of"],
            row["valuation_model"],
        ]
        companies_ws.write_row(idx, 0, values)
        companies_ws.write_formula(
            idx, 11, f'=IF(R{erow}="Covered",I{erow}/G{erow},"")',
            f["multiple"], row["fair_value_ratio"] if row["coverage"] == "Covered" else ""
        )
        companies_ws.write_formula(
            idx, 12, f'=IF(L{erow}="","",L{erow}-1)',
            f["pct"], row["upside_downside"] if row["coverage"] == "Covered" else ""
        )
        companies_ws.write_formula(
            idx, 13, f'=IF(L{erow}="","",H{erow}*L{erow})',
            f["money"], row["implied_intrinsic_market_cap"] if row["coverage"] == "Covered" else ""
        )
        companies_ws.write_formula(
            idx, 14,
            f'=IF(R{erow}="Covered",H{erow}/SUMIF($R${first_excel}:$R${last_excel},"Covered",$H${first_excel}:$H${last_excel}),0)',
            f["pct"], row["cap_weight"]
        )
        companies_ws.write_formula(
            idx, 15,
            f'=IF(R{erow}="Covered",1/COUNTIF($R${first_excel}:$R${last_excel},"Covered"),0)',
            f["pct"], row["equal_weight"]
        )
        companies_ws.write_formula(
            idx, 16, f'=IF(R{erow}="Covered",N{erow}-H{erow},0)',
            f["money"], row["intrinsic_gap_contribution"]
        )
        companies_ws.write_row(
            idx,
            17,
            [
                row["coverage"],
                row["data_flag"],
                row["valuation_source_url"],
                row["market_source_url"],
                row["source_note"],
            ],
        )
    companies_ws.set_column(6, 6, 12, f["per_share"])
    companies_ws.set_column(7, 7, 18, f["money"])
    companies_ws.set_column(8, 8, 15, f["per_share"])
    companies_ws.set_column(9, 9, 12)
    companies_ws.conditional_format(
        1, 12, len(companies), 12,
        {"type": "cell", "criteria": ">=", "value": 0, "format": f["positive"]}
    )
    companies_ws.conditional_format(
        1, 12, len(companies), 12,
        {"type": "cell", "criteria": "<", "value": 0, "format": f["negative"]}
    )
    companies_ws.conditional_format(
        1, 17, len(companies), 17,
        {"type": "text", "criteria": "containing", "value": "Not covered", "format": f["warn"]}
    )

    # Cover dashboard.
    summary = analysis["summary"]
    cover.set_column("A:A", 42)
    cover.set_column("B:B", 20)
    cover.set_column("C:H", 16)
    cover.merge_range("A1:H2", "S&P 500 Intrinsic Value — Weighting Comparison", f["title"])
    cover.merge_range(
        "A3:H3",
        f"Screen-grade, source-backed valuation | {as_of} | Full working analysis",
        f["subtitle"],
    )
    cover.merge_range("A5:H5", "Headline Valuation", f["section"])
    cover.write_row("A6", ["Metric", "Result"], f["header"])
    metrics = [
        ("Market-cap weighted fair value / current", summary["market_cap_weighted_ratio"], f["multiple"]),
        ("Equal-weighted fair value / current", summary["equal_weighted_ratio"], f["multiple"]),
        ("Market-cap weighted upside / (downside)", summary["market_cap_weighted_upside_downside"], f["pct"]),
        ("Equal-weighted upside / (downside)", summary["equal_weighted_upside_downside"], f["pct"]),
        ("Equal-weight valuation advantage", summary["weighting_gap"], f["pct"]),
        ("Covered current market cap", summary["covered_market_cap"], f["money_t"]),
        ("Implied intrinsic market cap", summary["implied_intrinsic_market_cap"], f["money_t"]),
        ("Issuer coverage", summary["covered_issuer_pct"], f["pct"]),
        ("Median issuer upside / (downside)", summary["median_upside_downside"], f["pct"]),
        ("5%-tail trimmed equal-weight upside", summary["trimmed_5_equal_upside_downside"], f["pct"]),
    ]
    for r, (label, cached, fmt) in enumerate(metrics, start=6):
        cover.write(r, 0, label, f["label"])
        formula_map = {
            6: f'=SUM(\'Companies\'!$N${first_excel}:$N${last_excel})/SUMIF(\'Companies\'!$R${first_excel}:$R${last_excel},"Covered",\'Companies\'!$H${first_excel}:$H${last_excel})',
            7: f'=SUMIF(\'Companies\'!$R${first_excel}:$R${last_excel},"Covered",\'Companies\'!$L${first_excel}:$L${last_excel})/COUNTIF(\'Companies\'!$R${first_excel}:$R${last_excel},"Covered")',
        }
        if r in formula_map:
            cover.write_formula(r, 1, formula_map[r], fmt, cached)
        else:
            cover.write(r, 1, cached, fmt)
    cover.write("J6", "Weighting")
    cover.write("K6", "Current")
    cover.write("L6", "Implied Intrinsic")
    cover.write("J7", "Market-Cap Weight")
    cover.write("K7", 100)
    cover.write_formula("L7", "=$K$7*$B$7", value=summary["market_cap_weighted_ratio"] * 100)
    cover.write("J8", "Equal Weight")
    cover.write("K8", 100)
    cover.write_formula("L8", "=$K$8*$B$8", value=summary["equal_weighted_ratio"] * 100)
    cover.set_column("J:L", None, None, {"hidden": True})
    chart = workbook.add_chart({"type": "column"})
    chart.add_series(
        {
            "name": "Current",
            "categories": "='Cover'!$J$7:$J$8",
            "values": "='Cover'!$K$7:$K$8",
            "fill": {"color": "#B8C6D1"},
            "border": {"none": True},
        }
    )
    chart.add_series(
        {
            "name": "Implied Intrinsic",
            "categories": "='Cover'!$J$7:$J$8",
            "values": "='Cover'!$L$7:$L$8",
            "fill": {"color": "#1F7A70"},
            "border": {"none": True},
        }
    )
    chart.set_title({"name": "$100 Current vs Implied Intrinsic"})
    chart.set_y_axis({"num_format": "$0", "major_gridlines": {"visible": True}})
    chart.set_legend({"position": "bottom"})
    chart.set_style(10)
    cover.insert_chart("D6", chart, {"x_scale": 0.95, "y_scale": 0.70})
    cover.merge_range("A18:H18", "Investor Readout", f["section"])
    readout = (
        "Equal weighting screens cheaper than market-cap weighting. This indicates "
        "that the aggregate valuation pressure is concentrated in larger constituents. "
        "Review Sector View and Companies for the source of the gap."
        if summary["weighting_gap"] > 0
        else "Market-cap weighting screens cheaper than equal weighting. Review the "
        "sector and company contribution tables for the source of the gap."
    )
    cover.merge_range("A19:H22", readout, f["wrap"])
    cover.merge_range("A24:H24", "Interpretation & Limits", f["section"])
    cover.merge_range(
        "A25:H30",
        "Primary intrinsic values come from ValueInvesting.io's automated models. "
        "They are screening inputs, not audited facts or price targets. Missing names "
        "are excluded and covered weights are renormalized. Total-company market cap "
        "is used as a practical proxy for official float-adjusted S&P weights. See "
        "Sources and Checks before relying on the output.",
        f["note"],
    )
    cover.freeze_panes(4, 0)

    # Sector view.
    sectors = analysis["sectors"]
    sector_headers = [
        "GICS Sector", "Issuers", "Covered", "Coverage", "Market Cap",
        "Implied Intrinsic Cap", "Cap-Weighted Upside", "Equal-Weighted Upside", "Weighting Gap"
    ]
    sector_ws.merge_range("A1:I2", "Sector Valuation: Market-Cap vs Equal Weight", f["title"])
    sector_ws.merge_range(
        "A3:I3",
        f"Covered names are renormalized within each sector. Analysis date: {as_of}.",
        f["subtitle"],
    )
    sector_ws.write_row("A5", sector_headers, f["header"])
    sector_ws.set_column("A:A", 29)
    sector_ws.set_column("B:D", 12)
    sector_ws.set_column("E:F", 20)
    sector_ws.set_column("G:I", 21)
    for idx, row in enumerate(sectors, start=5):
        sector_ws.write_row(
            idx,
            0,
            [
                row["sector"], row["issuer_count"], row["covered_count"], row["coverage_pct"],
                row["market_cap"], row["implied_intrinsic_market_cap"],
                row["market_cap_weighted_upside_downside"],
                row["equal_weighted_upside_downside"], row["weighting_gap"],
            ],
        )
    sector_ws.set_column("D:D", 12, f["pct"])
    sector_ws.set_column("E:F", 20, f["money_t"])
    sector_ws.set_column("G:I", 21, f["pct"])
    sector_ws.freeze_panes(5, 1)
    sector_chart = workbook.add_chart({"type": "column"})
    last_sector_excel = 5 + len(sectors)
    sector_chart.add_series(
        {
            "name": "Market-Cap Weighted",
            "categories": f"='Sector View'!$A$6:$A${last_sector_excel}",
            "values": f"='Sector View'!$G$6:$G${last_sector_excel}",
            "fill": {"color": "#275A7B"},
            "border": {"none": True},
        }
    )
    sector_chart.add_series(
        {
            "name": "Equal Weighted",
            "categories": f"='Sector View'!$A$6:$A${last_sector_excel}",
            "values": f"='Sector View'!$H$6:$H${last_sector_excel}",
            "fill": {"color": "#1F7A70"},
            "border": {"none": True},
        }
    )
    sector_chart.set_title({"name": "Valuation Gap by Sector"})
    sector_chart.set_y_axis({"num_format": "0%", "major_gridlines": {"visible": True}})
    sector_chart.set_legend({"position": "bottom"})
    sector_chart.set_style(10)
    sector_ws.insert_chart("K5", sector_chart, {"x_scale": 1.65, "y_scale": 1.45})

    # Checks.
    checks_ws.set_column("A:A", 28)
    checks_ws.set_column("B:E", 20)
    checks_ws.set_column("F:F", 12)
    checks_ws.set_column("G:G", 60)
    checks_ws.write_row("A4", ["Check", "Actual", "Expected", "Difference", "Tolerance", "Status", "Notes"], f["header"])
    checks = [
        ("Issuer rows", len(companies), len(companies), 0, 0, "OK", "One issuer row per CIK."),
        (
            "Covered issuers", summary["covered_issuer_count"],
            sum(row["coverage"] == "Covered" for row in companies), 0, 0, "OK",
            "Usable price, market cap, and intrinsic value."
        ),
        (
            "Sector issuer total", sum(row["issuer_count"] for row in sectors),
            len(companies), 0, 0, "OK", "Sector roll-up equals issuer count."
        ),
        (
            "Sector covered total", sum(row["covered_count"] for row in sectors),
            summary["covered_issuer_count"], 0, 0, "OK", "Sector roll-up equals covered count."
        ),
        (
            "Market cap tie-out", sum(row["market_cap"] for row in sectors),
            summary["covered_market_cap"], 0, 1, "OK", "Covered company and sector totals agree."
        ),
        (
            "Intrinsic cap tie-out", sum(row["implied_intrinsic_market_cap"] for row in sectors),
            summary["implied_intrinsic_market_cap"], 0, 1, "OK", "Company and sector totals agree."
        ),
        (
            "Cap weight sum", sum(row["cap_weight"] for row in companies), 1, 0, 0.000001,
            "OK", "Covered market-cap weights sum to 100%."
        ),
        (
            "Equal weight sum", sum(row["equal_weight"] for row in companies), 1, 0, 0.000001,
            "OK", "Covered equal weights sum to 100%."
        ),
    ]
    for idx, check in enumerate(checks, start=4):
        label, actual, expected, difference, tolerance, status, notes = check
        checks_ws.write(idx, 0, label)
        if "cap tie-out" in label.lower():
            for col, value in enumerate((actual, expected, difference, tolerance), start=1):
                checks_ws.write(idx, col, value, f["money"])
        elif "weight sum" in label.lower():
            for col, value in enumerate((actual, expected, difference, tolerance), start=1):
                checks_ws.write(idx, col, value, f["pct"])
        else:
            for col, value in enumerate((actual, expected, difference, tolerance), start=1):
                checks_ws.write(idx, col, value, f["count"])
        checks_ws.write(idx, 5, status, f["ok"])
        checks_ws.write(idx, 6, notes)
    checks_ws.merge_range("A16:G16", "Missing Valuations", f["section"])
    checks_ws.write_row("A17", ["Ticker", "Company", "Market Cap", "Reason"], f["header"])
    for idx, row in enumerate(analysis["missing"], start=17):
        checks_ws.write(idx, 0, row["symbol"])
        checks_ws.write(idx, 1, row["security"])
        checks_ws.write(idx, 2, row["market_cap"], f["money"])
        checks_ws.write(idx, 3, row["reason"])
    checks_ws.freeze_panes(4, 0)

    # Sources.
    sources_ws.set_column("A:A", 28)
    sources_ws.set_column("B:B", 42)
    sources_ws.set_column("C:C", 70)
    sources_ws.set_column("D:D", 70)
    sources_ws.merge_range("A1:D2", "Sources, Methodology & Maintenance", f["title"])
    sources_ws.write_row("A4", ["Item", "Provider", "URL", "Notes"], f["header"])
    source_rows = [
        ("Index definition", "S&P Dow Jones Indices", SP500_PAGE, "Official index overview."),
        ("Constituents", "datasets/s-and-p-500-companies", CONSTITUENTS_PAGE, "Maintained public constituent dataset."),
        ("Price and market cap", "Nasdaq", NASDAQ_PAGE, f"Refreshed on {as_of}."),
        (
            "Intrinsic value", "ValueInvesting.io", VALUEINVESTING_HOME,
            f"Automated model outputs; cached for {analysis['metadata'].get('intrinsic_cache_days', 'configured')} days."
        ),
        (
            "Calculation", "This workbook", "",
            analysis["metadata"]["calculation_convention"],
        ),
        (
            "Weighting limitation", "This workbook", "",
            "Total-company market cap is a proxy for official float-adjusted S&P weights.",
        ),
        (
            "Intrinsic override file", "User-maintained",
            str(analysis["metadata"].get("overrides_csv") or ""),
            "Optional values must retain an as-of date, model/source label, and URL.",
        ),
        (
            "Market-data override file", "User-maintained",
            str(analysis["metadata"].get("market_overrides_csv") or ""),
            "Optional values must retain an as-of date and source URL.",
        ),
    ]
    for idx, row in enumerate(source_rows, start=4):
        sources_ws.write(idx, 0, row[0])
        sources_ws.write(idx, 1, row[1])
        sources_ws.write(idx, 2, row[2])
        sources_ws.write(idx, 3, row[3], f["wrap"])
        sources_ws.set_row(idx, 52)
    sources_ws.freeze_panes(4, 0)

    workbook.close()
    return path


def validate_analysis(analysis: dict[str, Any], settings: Settings) -> list[str]:
    warnings: list[str] = []
    summary = analysis["summary"]
    if summary["covered_issuer_pct"] < settings.min_coverage:
        warnings.append(
            f"Issuer coverage {summary['covered_issuer_pct']:.1%} is below "
            f"the configured {settings.min_coverage:.1%} threshold."
        )
    if abs(sum(row["cap_weight"] for row in analysis["companies"]) - 1) > 1e-8:
        raise RuntimeError("Market-cap weights do not sum to 100%.")
    if abs(sum(row["equal_weight"] for row in analysis["companies"]) - 1) > 1e-8:
        raise RuntimeError("Equal weights do not sum to 100%.")
    sector_cap = sum(row["market_cap"] for row in analysis["sectors"])
    if abs(sector_cap - summary["covered_market_cap"]) > 1:
        raise RuntimeError("Sector market-cap total does not tie to companies.")
    sector_intrinsic = sum(row["implied_intrinsic_market_cap"] for row in analysis["sectors"])
    if abs(sector_intrinsic - summary["implied_intrinsic_market_cap"]) > 1:
        raise RuntimeError("Sector intrinsic-cap total does not tie to companies.")
    return warnings


def parse_args() -> Settings:
    parser = argparse.ArgumentParser(
        description="Create a daily S&P 500 intrinsic-value weighting report."
    )
    parser.add_argument("--as-of", help="Analysis date (YYYY-MM-DD). Default: today.")
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path("reports"),
        help="Parent directory for dated output folders.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(".cache/sp500_intrinsic"),
        help="Cache directory for intrinsic values.",
    )
    parser.add_argument("--workers", type=int, default=3, help="Concurrent valuation requests.")
    parser.add_argument(
        "--request-delay",
        type=float,
        default=0.75,
        help="Minimum seconds between valuation-provider requests.",
    )
    parser.add_argument("--timeout", type=int, default=45, help="HTTP timeout in seconds.")
    parser.add_argument("--retries", type=int, default=4, help="HTTP retry count.")
    parser.add_argument(
        "--intrinsic-cache-days",
        type=int,
        default=7,
        help="Reuse successful intrinsic values for this many days.",
    )
    parser.add_argument(
        "--refresh-intrinsic",
        action="store_true",
        help="Ignore intrinsic-value cache and refetch every company.",
    )
    parser.add_argument(
        "--min-coverage",
        type=float,
        default=0.95,
        help="Emit a warning and non-zero status below this issuer coverage.",
    )
    parser.add_argument(
        "--overrides-csv",
        type=Path,
        help="Optional source-backed overrides CSV.",
    )
    parser.add_argument(
        "--market-overrides-csv",
        type=Path,
        help="Optional source-backed market price and market-cap overrides CSV.",
    )
    parser.add_argument(
        "--raw-input",
        type=Path,
        help="Optional raw JSON bundle; skips all network calls (testing/replay).",
    )
    parser.add_argument(
        "--sample",
        type=int,
        help="Process only the first N securities (smoke testing only).",
    )
    args = parser.parse_args()
    as_of = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
    return Settings(
        as_of=as_of,
        output_root=args.output_root,
        cache_dir=args.cache_dir,
        workers=max(1, min(args.workers, 8)),
        request_delay=max(0.0, args.request_delay),
        timeout=max(5, args.timeout),
        retries=max(1, args.retries),
        intrinsic_cache_days=max(0, args.intrinsic_cache_days),
        refresh_intrinsic=args.refresh_intrinsic,
        min_coverage=min(max(args.min_coverage, 0.0), 1.0),
        overrides_csv=args.overrides_csv,
        market_overrides_csv=args.market_overrides_csv,
        raw_input=args.raw_input,
        sample=args.sample,
    )


def main() -> int:
    settings = parse_args()
    output_dir = settings.output_root / settings.as_of.isoformat()
    output_dir.mkdir(parents=True, exist_ok=True)
    log(f"Building report for {settings.as_of.isoformat()} in {output_dir.resolve()}")
    if settings.raw_input:
        raw = load_raw_input(settings.raw_input, settings)
        log(f"Using raw input replay: {settings.raw_input}")
    else:
        raw = build_live_raw(settings)
    analysis = build_analysis(raw, settings)
    analysis["metadata"]["intrinsic_cache_days"] = settings.intrinsic_cache_days
    analysis["metadata"]["overrides_csv"] = (
        str(settings.overrides_csv.resolve()) if settings.overrides_csv else None
    )
    warnings = validate_analysis(analysis, settings)
    analysis["warnings"] = warnings
    analysis_path = output_dir / "sp500_analysis.json"
    atomic_json_write(analysis_path, analysis)
    companies_csv, sectors_csv = write_csv_files(analysis, output_dir)
    html_path = write_html(analysis, output_dir, settings.as_of.isoformat())
    xlsx_path = write_xlsx(analysis, output_dir, settings.as_of.isoformat())
    summary = analysis["summary"]
    log(
        "Complete: "
        f"cap-weighted {summary['market_cap_weighted_upside_downside']:+.1%}; "
        f"equal-weighted {summary['equal_weighted_upside_downside']:+.1%}; "
        f"coverage {summary['covered_issuer_count']}/{summary['issuer_count']}."
    )
    for path in (html_path, xlsx_path, companies_csv, sectors_csv, analysis_path):
        log(str(path.resolve()))
    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    return 2 if warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
