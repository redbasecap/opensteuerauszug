#!/usr/bin/env python3
"""Regenerate the Schwab ticker → eCH-0196 ISIN/Valor map as an importable module.

Schwab exports identify holdings by ticker symbol only; the eCH-0196 Kursliste is
keyed by ISIN / Swiss Valor. ``CleanupCalculator``'s ``identifier_map`` bridges
the two — this builds that bridge from authoritative sources:

  * ISIN + Swiss Valor  ← the ESTV Kursliste SQLite (the same file the engine loads)
  * ticker symbol       ← OpenFIGI (ISIN → primary US-composite ticker)

joined on ISIN, and writes it as ``symbol_identifiers.py`` (``IDENTIFIER_MAP``),
shipped with the package so consumers just import it. Re-run yearly against the
new Kursliste to pick up newly listed companies.

    python scripts/build_security_identifiers.py \
        --sqlite /path/kursliste_2024.sqlite \
        --sqlite /path/kursliste_2025.sqlite \
        --out src/opensteuerauszug/importers/schwab/symbol_identifiers.py

The run is crash-safe and resumable: the module is rewritten atomically every few
batches, and a re-run reads the existing module and skips symbols already mapped.
Set ``OPENFIGI_API_KEY`` (free) to raise throughput from ~25 to ~250 req/min.
"""
from __future__ import annotations

import argparse
import os
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request

OPENFIGI_URL = "https://api.openfigi.com/v3/mapping"
FLUSH_EVERY_BATCHES = 20  # rewrite the module this often so a crash loses little

_HEADER = (
    '"""Schwab ticker → eCH-0196 ISIN/Valor map. GENERATED — do not edit by hand.\n\n'
    "Built by scripts/build_security_identifiers.py: ISIN + Swiss Valor from the\n"
    "ESTV Kursliste, ticker from OpenFIGI, joined on ISIN. Re-run yearly.\n"
    '"""\n\n'
)


def collect_us_isins(sqlite_paths: list[str]) -> dict[str, int | None]:
    """Return ``{isin: valor}`` for every US-ISIN security across the Kursliste(s)."""
    out: dict[str, int | None] = {}
    for path in sqlite_paths:
        con = sqlite3.connect(path)
        try:
            rows = con.execute(
                "SELECT isin, valor_number FROM securities "
                "WHERE isin LIKE 'US%' AND isin IS NOT NULL"
            ).fetchall()
        finally:
            con.close()
        for isin, valor in rows:
            if not isin or isin in out:
                continue
            try:
                out[isin] = int(valor) if valor not in (None, "") else None
            except (TypeError, ValueError):
                out[isin] = None
    return out


def _openfigi_batch(isins: list[str], api_key: str | None) -> list[dict]:
    jobs = [{"idType": "ID_ISIN", "idValue": i} for i in isins]
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-OPENFIGI-APIKEY"] = api_key
    req = urllib.request.Request(
        OPENFIGI_URL, data=json.dumps(jobs).encode(), headers=headers
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def _openfigi_batch_resilient(isins: list[str], api_key: str | None) -> list[dict] | None:
    """One batch with retry/backoff. Returns None if it can't be fetched."""
    for attempt in range(6):
        try:
            return _openfigi_batch(isins, api_key)
        except urllib.error.HTTPError as exc:
            # 429 (rate limit) and 5xx (transient server) are retryable; a 4xx like
            # 400 is a bad request — fail fast rather than loop forever.
            if exc.code == 429 or exc.code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, OSError):
            # OSError covers ConnectionResetError / socket timeouts / SSL read resets.
            time.sleep(5 * (attempt + 1))
            continue
    return None


# Bloomberg-style exchCodes for US listings. "US" is the all-US composite
# (preferred); the rest are individual US exchanges/tiers. Anything outside this
# set is a foreign listing and must be skipped so a US-ISIN cross-listed abroad
# can't accidentally pick up a foreign ticker.
_US_EXCH_CODES = frozenset({"US", "UN", "UW", "UQ", "UA", "UR", "UP", "UV", "UF", "UD"})


def _pick_us_ticker(rows: list[dict]) -> str | None:
    """Pick the Schwab-facing US ticker for an ISIN.

    Prefer the all-US composite (``exchCode == "US"``). If OpenFIGI returned no
    composite for this ISIN (common for ETFs, ADRs and some equity share-classes),
    fall back to any single US-exchange row's ticker.
    """
    for d in rows:
        if d.get("exchCode") == "US" and d.get("ticker"):
            return d["ticker"]
    for d in rows:
        if d.get("exchCode") in _US_EXCH_CODES and d.get("ticker"):
            return d["ticker"]
    return None


def read_existing(py_path: str) -> dict[str, tuple[str, int | None]]:
    """Load the existing module's IDENTIFIER_MAP so a re-run resumes."""
    if not os.path.exists(py_path):
        return {}
    namespace: dict = {}
    with open(py_path, encoding="utf-8") as f:
        exec(compile(f.read(), py_path, "exec"), namespace)  # trusted: our own output
    return {
        symbol: (ids.get("isin") or "", ids.get("valor"))
        for symbol, ids in (namespace.get("IDENTIFIER_MAP") or {}).items()
    }


def write_module(path: str, rows: dict[str, tuple[str, int | None]]) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(_HEADER)
        f.write("IDENTIFIER_MAP: dict[str, dict[str, object]] = {\n")
        for symbol in sorted(rows):
            isin, valor = rows[symbol]
            f.write(f"    {symbol!r}: {{'isin': {isin!r}, 'valor': {valor!r}}},\n")
        f.write("}\n")
    os.replace(tmp, path)  # atomic — a crash mid-write can't corrupt the module


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sqlite", action="append", required=True, help="Kursliste SQLite path (repeatable)")
    ap.add_argument("--out", required=True, help="Output Python module path (the shipped artifact)")
    ap.add_argument("--limit", type=int, default=0, help="Map only the first N ISINs (validation)")
    args = ap.parse_args()

    api_key = os.environ.get("OPENFIGI_API_KEY")
    batch = 100 if api_key else 10
    per_min = 250 if api_key else 25
    sleep = 60.0 / per_min

    isin_valor = collect_us_isins(args.sqlite)
    rows = read_existing(args.out)  # resume from the module itself
    done_isins = {isin for isin, _ in rows.values() if isin}

    isins = [i for i in sorted(isin_valor) if i not in done_isins]
    if args.limit:
        isins = isins[: args.limit]
    print(
        f"US ISINs: {len(isin_valor)} total, {len(done_isins)} already mapped, "
        f"{len(isins)} to map (batch={batch}, ~{per_min} req/min, key={'yes' if api_key else 'no'})",
        file=sys.stderr,
    )

    batches_since_flush = 0
    try:
        for start in range(0, len(isins), batch):
            chunk = isins[start : start + batch]
            resp = _openfigi_batch_resilient(chunk, api_key)
            if resp is None:
                print(f"  skipped chunk at {start} (unreachable after retries)", file=sys.stderr)
            else:
                for isin, result in zip(chunk, resp):
                    ticker = _pick_us_ticker(result.get("data") or [])
                    # First-claim wins on collisions: a ticker that's already
                    # mapped came from an earlier run (typically a "US" composite
                    # pick, the canonical one) — don't silently overwrite it with
                    # a fallback pick on a second ISIN that resolves to the same
                    # ticker (e.g. post-corporate-action share-class duplicates).
                    if ticker and ticker not in rows:
                        rows[ticker] = (isin, isin_valor.get(isin))
            batches_since_flush += 1
            if batches_since_flush >= FLUSH_EVERY_BATCHES:
                write_module(args.out, rows)
                batches_since_flush = 0
                print(f"  flushed at {min(start + batch, len(isins))}/{len(isins)}", file=sys.stderr)
            time.sleep(sleep)
    finally:
        write_module(args.out, rows)  # always persist whatever we have

    print(f"wrote {len(rows)} entries → {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
