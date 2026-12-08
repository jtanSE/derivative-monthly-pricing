"""Tabular view + .xlsx export of a blotter check, shared by the UI and the
download so both show exactly the same columns."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from derivative_pricing.blotter.recon import (
    DISCREPANCY,
    NO_ID,
    NOT_IN_BLOTTER,
    NOT_IN_BROKER,
    BlotterCheckRow,
    client_direction,
)
from derivative_pricing.ingest.screening import parse_date
from derivative_pricing.schema import BrokerMark

COLUMNS = [
    "Status", "Digital", "Trade ID", "Broker", "Details", "Verification",
    "TradeNum", "Portfolio", "PAM CUSIP", "Index (blotter)", "Underlying (broker)",
    "Call/Put", "Long/Short", "Expiry (blotter)", "Expiry (broker)",
    "Strike (blotter)", "Strike (broker)", "Contracts (blotter)",
    "Contracts (broker)", "Notional (blotter)", "Broker MTM (as reported)",
]


def _iso(d) -> str | None:
    d = parse_date(d)
    return d.isoformat() if d else None


def _joined(values) -> str | None:
    distinct = list(dict.fromkeys(v for v in values if v))
    return ", ".join(distinct) or None


def as_table(rows: list[BlotterCheckRow]) -> list[dict]:
    out = []
    for r in rows:
        t, m, parts = r.blotter, r.mark, r.blotter_rows
        e = m.extra if m else {}
        qty = e.get("quantity")
        out.append({
            "Status": r.status,
            "Digital": r.digital,
            "Trade ID": r.trade_ref,
            "Broker": r.broker,
            "Details": "; ".join(r.issues),
            "Verification": _joined(p.verification for p in parts),
            "TradeNum": _joined(p.trade_num for p in parts),
            "Portfolio": _joined(p.portfolio for p in parts),
            "PAM CUSIP": t.pam_cusip if t else None,
            "Index (blotter)": t.equity_index if t else None,
            "Underlying (broker)": e.get("underlying"),
            "Call/Put": t.option_type if t and t.option_type else e.get("put_call"),
            "Long/Short": t.long_short if t else None,
            "Expiry (blotter)": t.expiry.isoformat() if t and t.expiry else None,
            "Expiry (broker)": _iso(e.get("expiry")),
            "Strike (blotter)": t.strike if t else None,
            "Strike (broker)": e.get("strike"),
            "Contracts (blotter)": abs(t.num_contracts) if t and t.num_contracts is not None
                                   else None,
            "Contracts (broker)": abs(qty) if isinstance(qty, (int, float)) else None,
            "Notional (blotter)": t.notional if t else None,
            "Broker MTM (as reported)": round(m.mtm_local, 2) if m else None,
        })
    return out


# --- Side by side: every broker statement row next to its blotter booking -----

NOT_IN_BLOTTER_FLAG = "Not in trade blotter"
GOOD = "✓ Good — matches blotter"

# Term name (as compare_terms words it) -> the side-by-side columns it covers,
# so a differing term can be highlighted in exactly those cells.
TERM_COLUMNS = {
    "Call/Put": ("Call/Put",),
    "Long/Short": ("Long/Short (broker)", "Long/Short (blotter)"),
    "Strike": ("Strike (broker)", "Strike (blotter)"),
    "Expiry": ("Expiry (broker)", "Expiry (blotter)"),
    "Contracts": ("Contracts (broker)", "Contracts (blotter)"),
    "Trade date": (),
    "Counterparty": (),
}

SIDE_BY_SIDE_COLUMNS = [
    "Trade Reference", "Result", "Call/Put", "Long/Short (broker)",
    "Long/Short (blotter)", "Strike (broker)", "Strike (blotter)", "Expiry (broker)",
    "Expiry (blotter)", "Contracts (broker)", "Contracts (blotter)", "MTM (Ccy)", "Ccy",
    "Underlying (broker)", "Index (blotter)", "TradeNum", "Portfolio", "Digital",
    "Decision", "Action",
]


def side_by_side(marks: list[BrokerMark], rows: list[BlotterCheckRow], *,
                 blotter_date: dt.date | None = None,
                 out_of_scope: dict[str, str] | None = None) -> list[dict]:
    """One record per broker statement row, in statement order, with the
    blotter's booking of the same trade beside it.

    Flagged trades get the likely reason appended to their Result when one is
    known: ``out_of_scope`` maps a ref (upper-case) the blotter does hold, but
    outside the month-end being run, to why; ``blotter_date`` (the blotter's
    own valuation date, when later than the statements) explains trades that
    matured before it -- a blotter run for a later month can't contain them.

    Each record also carries, outside SIDE_BY_SIDE_COLUMNS:
    - "Broker" for sectioning;
    - "Flag": set only when the trade is NOT in the blotter -- the ⚠ flag;
    - "Matured": True when the flagged trade expired before ``blotter_date``;
    - "Differs": the columns holding a term that disagrees with the blotter,
      for cell-level highlighting;
    - "Good": True when the trade is in the blotter and every term agrees."""
    out_of_scope = out_of_scope or {}
    by_mark = {id(r.mark): r for r in rows if r.mark is not None}
    in_blotter = {r.trade_ref.strip().upper() for r in rows if r.blotter is not None}
    out = []
    for m in marks:
        e = m.extra
        r = by_mark.get(id(m))
        t = r.blotter if r is not None else None
        parts = r.blotter_rows if r is not None else []
        missing = m.trade_ref.strip().upper() not in in_blotter or (
            r is not None and r.status == NOT_IN_BLOTTER)
        terms = [] if missing or r is None or r.status != DISCREPANCY else \
            [i.split(":")[0] for i in r.issues if i.split(":")[0] in TERM_COLUMNS]
        expiry = _iso(e.get("expiry"))
        matured = bool(missing and blotter_date and expiry
                       and str(expiry) < blotter_date.isoformat())
        if missing:
            state = "⚠ " + NOT_IN_BLOTTER_FLAG
            reason = out_of_scope.get(m.trade_ref.strip().upper())
            if reason:
                state += f" — {reason}"
            elif matured:
                state += (f" — matured {expiry}, before the blotter's date "
                          f"{blotter_date.isoformat()}")
        elif r is not None and r.status == DISCREPANCY:
            # A discrepancy can also come from the blotter side alone (split
            # rows disagreeing, a missing leg) -- then no single term is named.
            state = "Differs: " + (", ".join(terms) or "see Trade blotter check")
        else:
            state = GOOD
        qty = e.get("quantity")
        pc = str(e.get("put_call") or "").strip().upper()[:1]
        out.append({
            "Broker": m.broker.value,
            "Flag": NOT_IN_BLOTTER_FLAG if missing else None,
            "Matured": matured,
            "Differs": [c for term in terms for c in TERM_COLUMNS[term]],
            "Good": state == GOOD,
            "Trade Reference": m.trade_ref,
            "Result": state,
            "Call/Put": {"C": "Call", "P": "Put"}.get(pc, e.get("put_call")),
            "Long/Short (broker)": client_direction(m),
            "Long/Short (blotter)": t.long_short if t else None,
            "Strike (broker)": e.get("strike"),
            "Strike (blotter)": t.strike if t else None,
            "Expiry (broker)": expiry,
            "Expiry (blotter)": t.expiry.isoformat() if t and t.expiry else None,
            "Contracts (broker)": abs(qty) if isinstance(qty, (int, float)) else None,
            "Contracts (blotter)": abs(t.num_contracts) if t and t.num_contracts is not None
                                   else None,
            "MTM (Ccy)": round(m.mtm_local, 2),
            "Ccy": m.currency,
            "Underlying (broker)": e.get("underlying"),
            "Index (blotter)": t.equity_index if t else None,
            "TradeNum": _joined(p.trade_num for p in parts),
            "Portfolio": _joined(p.portfolio for p in parts),
            "Digital": r.digital if r is not None else "",
            # Filled by decisions.apply_decisions once the analyst chooses.
            "Decision": None,
            "Action": "",
            "Resolved": False,
        })
    return out


def write_side_by_side_xlsx(records: list[dict], path: Path | str, *, as_of: str,
                            blotter_file: str) -> Path:
    """Sectioned like the Call/Put sheets: one block per broker, flagged rows
    (not in the blotter) marked and tinted, differing cells amber, rows the
    analyst has decided (Decision / Action columns) tinted green."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    path = Path(path)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Broker vs blotter"
    ws.append([f"Broker statements vs trade blotter — as of {as_of} — blotter: "
               f"{blotter_file}"])
    ws["A1"].font = Font(bold=True)
    red = PatternFill("solid", fgColor="F8D7DA")
    amber = PatternFill("solid", fgColor="FCE4C4")
    green = PatternFill("solid", fgColor="D4EDDA")
    columns = ["⚠"] + SIDE_BY_SIDE_COLUMNS
    groups: dict[str, list[dict]] = {}
    for rec in records:
        groups.setdefault(rec["Broker"], []).append(rec)
    for broker, recs in groups.items():
        n_flag = sum(1 for r in recs if r["Flag"])
        n_good = sum(1 for r in recs if r["Good"])
        n_done = sum(1 for r in recs if r.get("Resolved"))
        ws.append([])
        ws.append([f"{broker} — {len(recs)} trades: {n_good} good, "
                   f"{len(recs) - n_good - n_flag} differ, {n_flag} not in blotter"
                   + (f" — {n_done} decided" if n_done else "")])
        ws.cell(ws.max_row, 1).font = Font(bold=True)
        ws.append(columns)
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)
        for rec in recs:
            ws.append(["⚠" if rec["Flag"] else None]
                      + [rec.get(c) for c in SIDE_BY_SIDE_COLUMNS])
            if rec.get("Resolved"):
                for c in ws[ws.max_row]:
                    c.fill = green
            elif rec["Flag"]:
                for c in ws[ws.max_row]:
                    c.fill = red
            for name in rec["Differs"]:
                ws.cell(ws.max_row, columns.index(name) + 1).fill = amber
    widths = {"⚠": 4, "Trade Reference": 20, "Result": 34, "Action": 50}
    for i, name in enumerate(columns, 1):
        ws.column_dimensions[get_column_letter(i)].width = widths.get(name, 15)
    wb.save(path)
    return path


def write_blotter_check_xlsx(rows: list[BlotterCheckRow], path: Path | str,
                             *, as_of: str, blotter_file: str) -> Path:
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    path = Path(path)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Blotter check"
    ws.append([f"Trade blotter vs broker statements — as of {as_of} "
               f"— blotter: {blotter_file}"])
    ws["A1"].font = Font(bold=True)
    ws.append(COLUMNS)
    for c in ws[2]:
        c.font = Font(bold=True)

    red = PatternFill("solid", fgColor="F8D7DA")
    fills = {DISCREPANCY: PatternFill("solid", fgColor="FCE4C4"),
             NO_ID: red, NOT_IN_BROKER: red, NOT_IN_BLOTTER: red}
    for rec in as_table(rows):
        ws.append([rec[c] for c in COLUMNS])
        fill = fills.get(rec["Status"])
        if fill:
            for c in ws[ws.max_row]:
                c.fill = fill

    ws.freeze_panes = "D3"
    ws.auto_filter.ref = f"A2:{get_column_letter(len(COLUMNS))}{ws.max_row}"
    widths = {"Status": 26, "Digital": 20, "Trade ID": 18, "Broker": 16, "Details": 70,
              "Verification": 28}
    for i, name in enumerate(COLUMNS, 1):
        ws.column_dimensions[get_column_letter(i)].width = widths.get(name, 16)
    wb.save(path)
    return path
