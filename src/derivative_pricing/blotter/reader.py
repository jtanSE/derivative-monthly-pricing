"""Trade blotter reader.

The blotter is the traders' own record of each trade -- the export that feeds
their separate database. It is NOT a broker statement: it has no MTM, and it
lists trades across every counterparty. Verified against two real exports
(a 3-trade sample, and the full Aug-2026 "Purchased Call_Options_Assets_
Blotter" with 1,746 rows):

    above header   "Valuation Date:" | <date>
                   optional colour legend, e.g. a cell filled one colour
                   reading "Verified using final confirm", another "Verfied
                   using prelim" (sic)
    header row     TradeNum, Trade_ID, PAM_CUSIP, CounterpartyTradeID,
                   EquityIndex, PutCall, Date_Expiry, Strike, Notional,
                   NumContracts, LongShort, TotalPremium_LOCAL,
                   TotalPremium_USD, Counterparty, Date_Traded,
                   Date_Settlement, <allocation %s>, pamPort
    below          one row per trade per portfolio

Things the real exports do that the reader relies on:
- The table can start in any column/row (the full export starts at B8), so
  the header row is found by name and columns are looked up by name.
- Header and text cells carry stray padding (" Strike ", " Long "), so every
  header and value is stripped.
- PutCall is "Call", "Put" or "Digital Call" -- the blotter itself labels
  digitals.
- One broker trade can be split over several rows, one per portfolio (pamPort
  IFIA / FIAX / VA / AIUL), all sharing a CounterpartyTradeID. The reader keeps
  every row; recon.py adds the split rows back together.
- A row can be missing its CounterpartyTradeID. It is kept (with an empty ID)
  so it is reported, not silently dropped.
- Rows are colour-coded by how they were verified; the colour is matched to
  the legend above the header (.xlsx only -- .xls carries no fills here).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path

from derivative_pricing.adaptive.reader import Grid, load_grid
from derivative_pricing.ingest.screening import parse_date

# Headers that together identify a blotter. CounterpartyTradeID is the join key
# to the broker statements; the rest are what no broker statement carries.
SIGNATURE_HEADERS = ("TradeNum", "CounterpartyTradeID", "PAM_CUSIP", "LongShort")
# Columns the comparison reads. One that is missing doesn't stop the read, but
# every trade will be blank in that field, so it is reported to the user.
EXPECTED_HEADERS = ("CounterpartyTradeID", "TradeNum", "PAM_CUSIP", "EquityIndex", "PutCall",
                    "Date_Expiry", "Strike", "Notional", "NumContracts", "LongShort",
                    "Counterparty", "Date_Traded")
# Fields every trade needs for a full comparison; a trade missing any of them
# is read but flagged as incomplete.
KEY_FIELDS = {"counterparty_trade_id": "CounterpartyTradeID", "put_call": "Call/Put",
              "expiry": "Expiry", "strike": "Strike", "num_contracts": "Contracts",
              "long_short": "Long/Short", "counterparty": "Counterparty"}
_HEADER_SCAN_ROWS = 30


@dataclass
class BlotterTrade:
    counterparty_trade_id: str  # "" when the blotter row has none
    trade_num: str | None = None
    pam_cusip: str | None = None
    equity_index: str | None = None
    put_call: str | None = None  # "C" | "P" | None
    digital: bool = False  # PutCall said "Digital ..."
    expiry: dt.date | None = None
    strike: float | None = None
    notional: float | None = None
    num_contracts: float | None = None
    long_short: str | None = None  # "Long" | "Short" | None
    counterparty: str | None = None
    trade_date: dt.date | None = None
    settlement_date: dt.date | None = None
    portfolio: str | None = None
    verification: str | None = None  # legend text of the row's colour, if any
    row: int | None = None  # 1-based Excel row

    @property
    def option_type(self) -> str | None:
        """'Call' | 'Put' | 'Digital Call' | 'Digital Put' | None."""
        base = {"C": "Call", "P": "Put"}.get(self.put_call)
        if base is None:
            return None
        return f"Digital {base}" if self.digital else base

    def missing_fields(self) -> list[str]:
        """Display names of KEY_FIELDS this trade has no value for."""
        return [label for attr, label in KEY_FIELDS.items()
                if getattr(self, attr) in (None, "")]


@dataclass
class Blotter:
    source_file: str
    valuation_date: dt.date | None = None
    trades: list[BlotterTrade] = field(default_factory=list)
    missing_columns: list[str] = field(default_factory=list)
    # Legend labels found above the header, in legend order (e.g. "Verified
    # using final confirm"). Empty when the file has no colour legend.
    verification_legend: list[str] = field(default_factory=list)

    @property
    def incomplete(self) -> list[BlotterTrade]:
        return [t for t in self.trades if t.missing_fields()]


def _norm(header: str) -> str:
    return "".join(header.split()).casefold()


def _find_header(grid: Grid) -> tuple[int, dict[str, int]] | None:
    """(row index, {normalized header: column}) of the blotter header row."""
    wanted = {_norm(h) for h in SIGNATURE_HEADERS}
    for r in range(min(grid.nrows, _HEADER_SCAN_ROWS)):
        cols = {_norm(grid.text(r, c)): c for c in range(grid.ncols) if grid.text(r, c)}
        if wanted <= cols.keys():
            return r, cols
    return None


def is_blotter(path: Path | str) -> bool:
    """True when the file's header row is a trade blotter's. Never raises: an
    unreadable file is simply not a blotter (the statement router reports it)."""
    try:
        return _find_header(load_grid(path)) is not None
    except Exception:  # noqa: BLE001
        return False


def _put_call(raw: str) -> tuple[str | None, bool]:
    """('C'|'P'|None, is_digital) from 'Call' / 'Put' / 'Digital Call' / ..."""
    s = raw.strip().upper()
    digital = "DIGITAL" in s or "BINARY" in s
    s = s.replace("DIGITAL", "").replace("BINARY", "").strip()
    if s.startswith("C"):
        return "C", digital
    if s.startswith("P"):
        return "P", digital
    return None, digital


def _long_short(raw: str) -> str | None:
    s = raw.strip().casefold()
    if s in ("long", "l", "buy", "b"):
        return "Long"
    if s in ("short", "s", "sell"):
        return "Short"
    return None


def _valuation_date(grid: Grid, header_row: int) -> dt.date | None:
    for r in range(header_row):
        for c in range(grid.ncols):
            if grid.text(r, c).casefold().startswith("valuation date"):
                for c2 in range(c + 1, grid.ncols):
                    d = parse_date(grid._raw(r, c2))
                    if d:
                        return d
    return None


def _fill_key(cell):
    """Comparable identity of a cell's solid fill, or None for no/white fill."""
    f = cell.fill
    if f is None or f.fill_type != "solid":
        return None
    c = f.fgColor
    key = (c.type, c.rgb if c.type == "rgb" else c.theme if c.type == "theme" else c.indexed,
           round(c.tint or 0, 2))
    # theme 0 untinted / opaque white are "filled white" -- i.e. no colour
    if key in (("theme", 0, 0), ("rgb", "FFFFFFFF", 0)):
        return None
    return key


def _verification(path: Path, header_row: int, ref_col: int | None,
                  first_row: int, last_row: int) -> tuple[list[str], dict[int, str]]:
    """(legend labels, {0-based grid row: label}) from the colour legend above
    the header (``header_row`` is 0-based, so Excel rows 1..header_row are the
    rows above it). Only .xlsx keeps fills; anything else returns nothing."""
    if path.suffix.lower() != ".xlsx" or ref_col is None:
        return [], {}
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        legend: dict[tuple, str] = {}
        for row in ws.iter_rows(min_row=1, max_row=header_row):
            for cell in row:
                key = _fill_key(cell)
                if key and isinstance(cell.value, str) and cell.value.strip() \
                        and key not in legend:
                    legend[key] = cell.value.strip()
        if not legend:
            return [], {}
        by_row = {}
        for r in range(first_row, last_row):
            label = legend.get(_fill_key(ws.cell(row=r + 1, column=ref_col + 1)))
            if label:
                by_row[r] = label
        return list(legend.values()), by_row
    finally:
        wb.close()


def read_blotter(path: Path | str) -> Blotter:
    path = Path(path)
    grid = load_grid(path)
    found = _find_header(grid)
    if found is None:
        raise ValueError(f"{path.name} is not a trade blotter (no TradeNum/"
                         "CounterpartyTradeID header row found)")
    header_row, cols = found

    def col(name: str, *aliases: str) -> int | None:
        for n in (name, *aliases):
            if _norm(n) in cols:
                return cols[_norm(n)]
        return None

    c_ref = col("CounterpartyTradeID")
    c_num = col("TradeNum")
    c_cusip = col("PAM_CUSIP")
    c_index = col("EquityIndex")
    c_pc = col("PutCall")
    c_exp = col("Date_Expiry")
    c_strike = col("Strike")
    c_notional = col("Notional")
    c_contracts = col("NumContracts", "NumContract")
    c_ls = col("LongShort")
    c_cpty = col("Counterparty")
    c_traded = col("Date_Traded")
    c_settle = col("Date_Settlement")
    c_port = col("pamPort")

    def text(r, c):
        return grid.text(r, c) or None if c is not None else None

    def num(r, c):
        return grid.num(r, c) if c is not None else None

    def date(r, c):
        return parse_date(grid._raw(r, c)) if c is not None else None

    legend, verified = _verification(path, header_row, c_ref, header_row + 1, grid.nrows)
    blotter = Blotter(
        source_file=path.name,
        valuation_date=_valuation_date(grid, header_row),
        missing_columns=[h for h in EXPECTED_HEADERS
                         if col(h, *(("NumContract",) if h == "NumContracts" else ())) is None],
        verification_legend=legend,
    )
    for r in range(header_row + 1, grid.nrows):
        ref = text(r, c_ref)
        num_text = text(r, c_num)
        if not ref and not num_text:
            continue  # blank / total / footer rows carry no trade identity
        put_call, digital = _put_call(text(r, c_pc) or "")
        blotter.trades.append(BlotterTrade(
            counterparty_trade_id=ref or "",
            trade_num=num_text,
            pam_cusip=text(r, c_cusip),
            equity_index=text(r, c_index),
            put_call=put_call,
            digital=digital,
            expiry=date(r, c_exp),
            strike=num(r, c_strike),
            notional=num(r, c_notional),
            num_contracts=num(r, c_contracts),
            long_short=_long_short(text(r, c_ls) or ""),
            counterparty=text(r, c_cpty),
            trade_date=date(r, c_traded),
            settlement_date=date(r, c_settle),
            portfolio=text(r, c_port),
            verification=verified.get(r),
            row=r + 1,
        ))
    return blotter
