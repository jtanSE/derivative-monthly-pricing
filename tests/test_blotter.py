"""Trade blotter: reading the traders' export and labelling every discrepancy
against the broker statements. Synthetic blotters only -- same layout as the
real exports (valuation-date row, colour legend, table offset to B8, padded
headers/values), no client data."""

import datetime as dt

import openpyxl
import pytest
from openpyxl.styles import PatternFill

from derivative_pricing.blotter import (
    BLOTTER,
    BROKER,
    action_for,
    apply_decisions,
    load_decisions,
    save_decisions,
    DIGITAL_PER_BLOTTER,
    DISCREPANCY,
    EXPIRED,
    LIKELY_DIGITAL,
    MATCHED,
    NO_ID,
    NO_STATEMENT,
    NOT_IN_BLOTTER,
    NOT_IN_BLOTTER_FLAG,
    NOT_IN_BROKER,
    as_table,
    broker_for_counterparty,
    is_blotter,
    read_blotter,
    reconcile_blotter,
    scope_to_month_end,
    side_by_side,
    write_blotter_check_xlsx,
    write_side_by_side_xlsx,
)
from derivative_pricing.blotter.reader import BlotterTrade
from derivative_pricing.schema import Broker, BrokerMark, Lineage

HEADER = ["TradeNum", "Trade_ID", "PAM_CUSIP", "CounterpartyTradeID", "EquityIndex",
          "PutCall", "Date_Expiry", " Strike ", "Notional", "NumContracts", " LongShort ",
          " TotalPremium_LOCAL ", "TotalPremium_USD", "Counterparty", "Date_Traded",
          "Date_Settlement", "FIA_Pct", "pamPort"]
GREEN = PatternFill("solid", fgColor="C6E0B4")
BLUE = PatternFill("solid", fgColor="BDD7EE")


def _write_blotter(path, rows, valuation=dt.datetime(2026, 3, 31)):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Valuation Date:", valuation])
    ws.append(HEADER)
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


def _row(ref, *, strike=100.0, contracts=1000.0, notional=None, expiry=" 2026-12-14 ",
         ls=" Long ", pc="Call", cpty="Barclays", traded=dt.datetime(2025, 12, 12),
         port="IFIA", num=1730):
    notional = contracts * strike if notional is None else notional
    return [num, None, "CUSIP$1", ref, "SPX Index", pc, expiry, strike, notional,
            contracts, ls, 5000.0, 5000.0, cpty, traded, traded, 1, port]


def _trade(ref="T1", **kw) -> BlotterTrade:
    base = dict(counterparty_trade_id=ref, put_call="C", expiry=dt.date(2026, 12, 14),
                strike=100.0, notional=100_000.0, num_contracts=1000.0,
                long_short="Long", counterparty="HSBC", trade_date=dt.date(2025, 12, 12))
    base.update(kw)
    return BlotterTrade(**base)


def _mark(ref="T1", broker=Broker.HSBC, **extra) -> BrokerMark:
    e = dict(put_call="Call", expiry="14-Dec-2026", trade_date="2025-12-12",
             strike=100.0, quantity=1000.0, direction="Long")
    e.update(extra)
    return BrokerMark(broker=broker, trade_ref=ref, mtm_local=1234.5, extra=e,
                      lineage=Lineage(source_file="s.xlsx"))


# --- reader ------------------------------------------------------------------

def test_reads_sample_layout_with_padding(tmp_path):
    p = _write_blotter(tmp_path / "blotter.xlsx", [_row("EDR1", strike=178.88,
                                                        contracts=7351.34)])
    b = read_blotter(p)
    assert b.valuation_date == dt.date(2026, 3, 31)
    t = b.trades[0]
    assert t.counterparty_trade_id == "EDR1"
    assert (t.option_type, t.long_short) == ("Call", "Long")
    assert t.expiry == dt.date(2026, 12, 14)  # padded text date
    assert t.strike == 178.88 and t.num_contracts == 7351.34
    assert t.trade_date == dt.date(2025, 12, 12) and t.row == 3
    assert b.verification_legend == [] and t.verification is None


def test_reads_full_export_layout_offset_with_colour_legend(tmp_path):
    # The full export: table starts at B8, legend rows above, rows coloured by
    # how they were verified.
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["B2"], ws["C2"] = "Valuation Date:", dt.datetime(2026, 8, 31)
    ws["B4"], ws["B5"] = "Verified using final confirm", "Verfied using prelim"
    ws["B4"].fill, ws["B5"].fill = GREEN, BLUE
    for c, h in enumerate(HEADER, start=2):
        ws.cell(row=8, column=c, value=h)
    for r, (vals, fill) in enumerate([(_row("A"), GREEN), (_row("B"), BLUE),
                                      (_row("C"), None)], start=9):
        for c, v in enumerate(vals, start=2):
            cell = ws.cell(row=r, column=c, value=v)
            if fill:
                cell.fill = fill
    wb.save(tmp_path / "full.xlsx")

    b = read_blotter(tmp_path / "full.xlsx")
    assert b.valuation_date == dt.date(2026, 8, 31)
    assert b.verification_legend == ["Verified using final confirm", "Verfied using prelim"]
    assert [(t.counterparty_trade_id, t.row, t.verification) for t in b.trades] == [
        ("A", 9, "Verified using final confirm"), ("B", 10, "Verfied using prelim"),
        ("C", 11, None)]


def test_digital_call_is_parsed_as_a_call_flagged_digital(tmp_path):
    b = read_blotter(_write_blotter(tmp_path / "b.xlsx", [_row("D", pc="Digital Call"),
                                                          _row("P", pc="Put")]))
    d, p = b.trades
    assert (d.put_call, d.digital, d.option_type) == ("C", True, "Digital Call")
    assert (p.put_call, p.digital, p.option_type) == ("P", False, "Put")
    assert b.incomplete == []


def test_row_without_trade_id_is_kept_and_reported(tmp_path):
    b = read_blotter(_write_blotter(tmp_path / "b.xlsx", [_row("A"), _row(None, num=2165)]))
    assert [t.counterparty_trade_id for t in b.trades] == ["A", ""]
    assert [t.missing_fields() for t in b.incomplete] == [["CounterpartyTradeID"]]


def test_complete_blotter_has_no_gaps(tmp_path):
    b = read_blotter(_write_blotter(tmp_path / "b.xlsx", [_row("A")]))
    assert b.missing_columns == [] and b.incomplete == []


def test_missing_column_and_blank_values_are_reported(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    header = [h for h in HEADER if h.strip() != "Strike"]
    ws.append(header)
    row = dict(zip(HEADER, _row("A")))
    row["Date_Expiry"] = None
    ws.append([row[h] for h in header])
    wb.save(tmp_path / "b.xlsx")
    b = read_blotter(tmp_path / "b.xlsx")
    assert b.missing_columns == ["Strike"]
    assert [t.missing_fields() for t in b.incomplete] == [["Expiry", "Strike"]]


def test_blank_rows_skipped(tmp_path):
    p = _write_blotter(tmp_path / "b.xlsx", [_row("A"), [None] * len(HEADER), _row("B")])
    assert [t.counterparty_trade_id for t in read_blotter(p).trades] == ["A", "B"]


def test_is_blotter_distinguishes_statements(tmp_path):
    assert is_blotter(_write_blotter(tmp_path / "b.xlsx", [_row("A")]))
    wb = openpyxl.Workbook()
    wb.active.append(["Trade Ref", "MTM", "Strike"])
    wb.save(tmp_path / "statement.xlsx")
    assert not is_blotter(tmp_path / "statement.xlsx")
    assert not is_blotter(tmp_path / "missing.xlsx")  # never raises


def test_read_blotter_rejects_non_blotter(tmp_path):
    wb = openpyxl.Workbook()
    wb.active.append(["Trade Ref", "MTM"])
    wb.save(tmp_path / "s.xlsx")
    with pytest.raises(ValueError, match="not a trade blotter"):
        read_blotter(tmp_path / "s.xlsx")


# --- matching & labels ---------------------------------------------------------

def test_exact_match_is_matched_and_not_digital():
    [row] = reconcile_blotter([_trade()], [_mark()], "2026-03-31")
    assert row.status == MATCHED and not row.issues and row.digital == ""


def test_ref_match_ignores_case_and_padding():
    [row] = reconcile_blotter([_trade(" t1 ")], [_mark("T1")], "2026-03-31")
    assert row.status == MATCHED


def test_dealer_perspective_direction_is_flipped():
    # Barclays reports the client's Long as Short (F3) -- not a discrepancy.
    t = _trade(counterparty="Barclays")
    [row] = reconcile_blotter([t], [_mark(broker=Broker.BARCLAYS, direction="Short",
                                          quantity=-1000.0)], "2026-03-31")
    assert row.status == MATCHED
    [row] = reconcile_blotter([t], [_mark(broker=Broker.BARCLAYS, direction="Long")],
                              "2026-03-31")
    assert row.status == DISCREPANCY
    assert row.issues == ["Long/Short: blotter Long, broker Short (client view)"]


def test_each_term_difference_is_spelled_out():
    m = _mark(expiry="2026-12-17", trade_date="2025-12-10", strike=95.0, quantity=2000.0,
              put_call="Put")
    [row] = reconcile_blotter([_trade()], [m], "2026-03-31")
    assert row.status == DISCREPANCY
    assert row.issues == [
        "Call/Put: blotter Call, broker Put",
        "Expiry: blotter 2026-12-14, broker 2026-12-17 (+3 days)",
        "Trade date: blotter 2025-12-12, broker 2025-12-10 (-2 days)",
        "Strike: blotter 100, broker 95",
        "Contracts: blotter 1,000, broker 2,000",
    ]


def test_rounding_inside_tolerance_is_not_a_discrepancy():
    [row] = reconcile_blotter([_trade(num_contracts=13287.66902)],
                              [_mark(quantity=13287.67, strike=100.000001)], "2026-03-31")
    assert row.status == MATCHED


def test_percent_quoted_strike_is_explained_but_still_flagged():
    [row] = reconcile_blotter([_trade(strike=2397.063)], [_mark(strike=100.0)], "2026-03-31")
    assert row.status == DISCREPANCY
    assert row.issues == ["Strike: blotter 2,397.063, broker 100 "
                          "(broker likely quotes strike as % of initial level)"]


def test_flagged_regular_call_is_likely_digital_but_flagged_put_is_not():
    [call] = reconcile_blotter([_trade()], [_mark(strike=90.0)], "2026-03-31")
    assert call.digital == LIKELY_DIGITAL and call.likely_digital
    [put] = reconcile_blotter([_trade(put_call="P")], [_mark(strike=90.0, put_call="P")],
                              "2026-03-31")
    assert put.status == DISCREPANCY and put.digital == ""


def test_blotter_digital_is_labelled_as_such_matched_or_not():
    [row] = reconcile_blotter([_trade(digital=True)], [_mark()], "2026-03-31")
    assert row.status == MATCHED and row.digital == DIGITAL_PER_BLOTTER
    [row] = reconcile_blotter([_trade(digital=True)], [_mark(strike=90.0)], "2026-03-31")
    assert row.status == DISCREPANCY and row.digital == DIGITAL_PER_BLOTTER


def test_portfolio_split_is_summed_before_comparing():
    # Real case: one Barclays trade = 13,287.67 IFIA + 15,854.45 FIAX = 29,142.12.
    a = _trade("EDR1", num_contracts=13287.66902, portfolio="IFIA", trade_num="1747")
    b = _trade("EDR1", num_contracts=15854.45098, portfolio="FIAX", trade_num="1748")
    [row] = reconcile_blotter([a, b], [_mark("EDR1", quantity=29142.12)], "2026-03-31")
    assert row.status == MATCHED
    assert row.issues == ["Split over 2 blotter rows (IFIA, FIAX) — contracts summed"]
    assert row.blotter.num_contracts == pytest.approx(29142.12)
    rec = as_table([row])[0]
    assert (rec["TradeNum"], rec["Portfolio"]) == ("1747, 1748", "IFIA, FIAX")


def test_multi_leg_deal_is_matched_leg_by_leg():
    # A call spread: Long one strike, Short another, one ID on both sides.
    long_leg = _trade("SPR", strike=100.0)
    short_leg = _trade("SPR", strike=120.0, long_short="Short")
    marks = [_mark("SPR", strike=120.0, direction="Short"), _mark("SPR", strike=100.0)]
    rows = reconcile_blotter([long_leg, short_leg], marks, "2026-03-31")
    assert [r.status for r in rows] == [MATCHED, MATCHED]
    assert {r.mark.extra["strike"] for r in rows} == {100.0, 120.0}
    assert all("One of 2 legs under this ID" in r.issues[0] for r in rows)


def test_leg_count_mismatch_is_flagged_on_both_sides():
    long_leg = _trade("SPR", strike=100.0)
    short_leg = _trade("SPR", strike=120.0, long_short="Short")
    rows = reconcile_blotter([long_leg, short_leg], [_mark("SPR", strike=100.0)], "2026-03-31")
    assert sorted(r.status for r in rows) == [DISCREPANCY, MATCHED]
    [extra] = [r for r in rows if r.status == DISCREPANCY]
    assert "no statement row left for this leg" in " ".join(extra.issues)

    rows = reconcile_blotter([long_leg], [_mark("SPR", strike=100.0),
                                          _mark("SPR", strike=120.0, direction="Short")],
                             "2026-03-31")
    assert sorted(r.status for r in rows) == [MATCHED, NOT_IN_BLOTTER]


def test_missing_trades_on_each_side():
    rows = reconcile_blotter([_trade("ONLY_BLOTTER")], [_mark("ONLY_BROKER")], "2026-03-31")
    by_ref = {r.trade_ref: r for r in rows}
    assert by_ref["ONLY_BLOTTER"].status == NOT_IN_BROKER
    assert by_ref["ONLY_BROKER"].status == NOT_IN_BLOTTER
    assert by_ref["ONLY_BLOTTER"].digital == ""  # missing alone isn't digital


def test_row_without_trade_id_gets_its_own_status():
    rows = reconcile_blotter([_trade(""), _trade("T1")], [_mark()], "2026-03-31")
    assert [r.status for r in rows] == [NO_ID, MATCHED]


def test_absence_is_not_evidence_without_that_brokers_statement():
    # Only HSBC's statement was loaded, so a missing GS trade proves nothing.
    t = _trade("GS1", counterparty="Goldman Sachs")
    rows = {r.trade_ref: r.status for r in
            reconcile_blotter([t], [_mark("X", broker=Broker.HSBC)], "2026-03-31")}
    assert rows == {"GS1": NO_STATEMENT, "X": NOT_IN_BLOTTER}


def test_expired_blotter_trade_missing_from_statement():
    [row] = reconcile_blotter([_trade(expiry=dt.date(2026, 3, 13))], [], "2026-03-31")
    assert row.status == EXPIRED


def test_counterparty_on_wrong_statement_is_flagged():
    [row] = reconcile_blotter([_trade(counterparty="Nomura")], [_mark()], "2026-03-31")
    assert row.issues == ["Counterparty: blotter Nomura, statement is HSBC"]


@pytest.mark.parametrize("name,broker", [
    ("Barclays", Broker.BARCLAYS), ("BNP Paribas", Broker.BNP_PARIBAS),
    ("GS", Broker.GOLDMAN_SACHS), ("Merrill Lynch", Broker.BAML),
    ("JPMC", Broker.JP_MORGAN), ("JP Morgan", Broker.JP_MORGAN),
    ("Morgan Stanley", Broker.MORGAN_STANLEY), ("Unknown Bank", None), (None, None),
])
def test_counterparty_names(name, broker):
    assert broker_for_counterparty(name) is broker


def test_discrepancies_sort_first():
    rows = reconcile_blotter([_trade("OK"), _trade("BAD")],
                             [_mark("OK"), _mark("BAD", strike=1.0), _mark("EXTRA")],
                             "2026-03-31")
    assert [r.status for r in rows] == [DISCREPANCY, NOT_IN_BLOTTER, MATCHED]


# --- side by side ----------------------------------------------------------------

def test_side_by_side_marks_good_differs_and_missing():
    marks = [_mark("GOOD"), _mark("DIFF", strike=90.0, expiry="2026-12-17"), _mark("GONE"),
             _mark("GONE")]  # a ref not in the blotter, on two statement rows
    rows = reconcile_blotter([_trade("GOOD"), _trade("DIFF")], marks, "2026-03-31")
    recs = side_by_side(marks, rows)
    assert [r["Trade Reference"] for r in recs] == ["GOOD", "DIFF", "GONE", "GONE"]  # statement order
    good, diff, gone1, gone2 = recs
    assert good["Good"] and not good["Flag"] and good["Result"].startswith("✓ Good")
    assert good["Strike (broker)"] == good["Strike (blotter)"] == 100.0
    assert not diff["Good"] and not diff["Flag"]
    assert diff["Result"] == "Differs: Expiry, Strike"
    assert diff["Differs"] == ["Expiry (broker)", "Expiry (blotter)",
                               "Strike (broker)", "Strike (blotter)"]
    # Every statement row of a missing ref is flagged, not just the first.
    assert gone1["Flag"] == gone2["Flag"] == NOT_IN_BLOTTER_FLAG
    assert gone1["Strike (blotter)"] is None and gone1["Differs"] == []


def test_side_by_side_flags_statement_leg_the_blotter_lacks():
    marks = [_mark("SPR", strike=100.0), _mark("SPR", strike=120.0, direction="Short")]
    rows = reconcile_blotter([_trade("SPR", strike=100.0)], marks, "2026-03-31")
    recs = side_by_side(marks, rows)
    assert [(r["Strike (broker)"], bool(r["Flag"])) for r in recs] == [(100.0, False),
                                                                        (120.0, True)]


def test_side_by_side_shows_client_view_and_split_bookings():
    a = _trade("EDR1", num_contracts=13287.66902, portfolio="IFIA", trade_num="1747",
               counterparty="Barclays")
    b = _trade("EDR1", num_contracts=15854.45098, portfolio="FIAX", trade_num="1748",
               counterparty="Barclays")
    marks = [_mark("EDR1", broker=Broker.BARCLAYS, direction="Short", quantity=-29142.12)]
    [rec] = side_by_side(marks, reconcile_blotter([a, b], marks, "2026-03-31"))
    assert rec["Good"]
    assert rec["Long/Short (broker)"] == rec["Long/Short (blotter)"] == "Long"
    assert (rec["TradeNum"], rec["Portfolio"]) == ("1747, 1748", "IFIA, FIAX")
    assert rec["Contracts (broker)"] == pytest.approx(rec["Contracts (blotter)"])


def test_scope_keeps_only_trades_live_at_month_end():
    trades = [
        _trade("OLD", trade_date=dt.date(2024, 1, 5)),                        # live
        _trade("ON", trade_date=dt.date(2026, 3, 31)),                        # booked on it
        _trade("AFTER", trade_date=dt.date(2026, 4, 1)),                      # booked later
        _trade("GONE", expiry=dt.date(2026, 3, 30)),                          # expired before
        _trade("LAST", expiry=dt.date(2026, 3, 31)),                          # expires on it
        _trade("NODATE", trade_date=None, expiry=None),                       # kept
    ]
    s = scope_to_month_end(trades, "2026-03-31")
    assert [t.counterparty_trade_id for t in s.live] == ["OLD", "ON", "LAST", "NODATE"]
    assert [t.counterparty_trade_id for t in s.booked_after] == ["AFTER"]
    assert [t.counterparty_trade_id for t in s.expired_before] == ["GONE"]
    assert (s.total, s.excluded) == (6, 2)
    assert scope_to_month_end(trades, None).live == trades


def test_scoped_blotter_does_not_flag_later_trades_as_missing_from_broker():
    trades = [_trade("T1"), _trade("NEW", trade_date=dt.date(2026, 6, 2))]
    marks = [_mark("T1")]
    s = scope_to_month_end(trades, "2026-03-31")
    rows = reconcile_blotter(s.live, marks, "2026-03-31")
    assert [r.status for r in rows] == [MATCHED]


def test_side_by_side_explains_why_a_trade_is_not_in_the_blotter():
    marks = [_mark("MAT", expiry="2026-05-15"), _mark("LIVE", expiry="2026-12-14"),
             _mark("LATE")]
    recs = side_by_side(marks, reconcile_blotter([], marks, "2026-03-31"),
                        blotter_date=dt.date(2026, 8, 31),
                        out_of_scope={"LATE": "blotter books it on 2026-04-02, after month-end"})
    mat, live, late = recs
    assert all(r["Flag"] == NOT_IN_BLOTTER_FLAG for r in recs)
    assert mat["Matured"] and "matured 2026-05-15, before the blotter's date 2026-08-31" \
        in mat["Result"]
    assert not live["Matured"] and live["Result"] == "⚠ " + NOT_IN_BLOTTER_FLAG
    assert late["Result"].endswith("after month-end")


def _sbs_case():
    marks = [_mark("GOOD"), _mark("DIFF", strike=90.0), _mark("SPR", strike=100.0),
             _mark("SPR", strike=120.0, direction="Short"), _mark("GONE")]
    rows = reconcile_blotter([_trade("GOOD"), _trade("DIFF"), _trade("SPR")], marks,
                             "2026-08-31")
    return side_by_side(marks, rows)


def test_decisions_are_keyed_per_month_broker_ref_and_leg():
    recs = apply_decisions(_sbs_case(), "2026-08-31", {})
    assert [r["Key"] for r in recs] == [
        "2026-08-31|HSBC|GOOD|0", "2026-08-31|HSBC|DIFF|0", "2026-08-31|HSBC|SPR|0",
        "2026-08-31|HSBC|SPR|1", "2026-08-31|HSBC|GONE|0"]
    assert not any(r["Resolved"] or r["Decision"] or r["Action"] for r in recs)


def test_accepting_either_side_records_the_follow_up(tmp_path):
    p = tmp_path / "decisions.json"
    recs = apply_decisions(_sbs_case(), "2026-08-31", {})
    good, diff, _, leg2, gone = recs
    dec = save_decisions({diff["Key"]: BROKER, leg2["Key"]: BLOTTER, gone["Key"]: BROKER,
                          good["Key"]: BLOTTER}, recs, path=p)
    assert dec[diff["Key"]]["result"] == "Differs: Strike"
    recs = apply_decisions(_sbs_case(), "2026-08-31", load_decisions(p))
    good, diff, leg1, leg2, gone = recs
    assert diff["Resolved"] and diff["Action"] == "Correct the blotter: Strike 100 → 90"
    assert leg2["Action"] == "Blotter stands — query the broker: trade is not in the blotter"
    assert gone["Action"] == "Add the trade to the blotter (per broker statement)"
    assert not leg1["Resolved"]
    # A choice on a trade that already matches means nothing.
    assert not good["Resolved"] and good["Action"] == ""
    # Another month asks again.
    assert not any(r["Resolved"] for r in apply_decisions(_sbs_case(), "2026-09-30",
                                                          load_decisions(p)))
    # Clearing removes it.
    save_decisions({diff["Key"]: None}, path=p)
    assert diff["Key"] not in load_decisions(p)


def test_accept_blotter_on_a_difference_names_the_terms_to_query():
    rec = apply_decisions(_sbs_case(), "2026-08-31", {})[1]
    assert action_for(rec, BLOTTER) == "Blotter stands — query the broker on Strike"


def test_side_by_side_xlsx_carries_decisions(tmp_path):
    recs = _sbs_case()
    apply_decisions(recs, "2026-08-31", {f"2026-08-31|HSBC|DIFF|0": {"choice": BROKER}})
    out = write_side_by_side_xlsx(recs, tmp_path / "sbs.xlsx", as_of="2026-08-31",
                                  blotter_file="b.xlsx")
    ws = openpyxl.load_workbook(out).active
    values = list(ws.iter_rows(values_only=True))
    header = next(r for r in values if r[1] == "Trade Reference")
    diff = next(r for r in values if r[1] == "DIFF")
    row = dict(zip(header, diff))
    assert (row["Decision"], row["Action"]) == (BROKER, "Correct the blotter: Strike 100 → 90")
    assert any("1 decided" in str(r[0]) for r in values if r[0])


def test_side_by_side_xlsx_is_sectioned_and_flagged(tmp_path):
    marks = [_mark("GOOD"), _mark("GONE", broker=Broker.BNP_PARIBAS)]
    recs = side_by_side(marks, reconcile_blotter([_trade("GOOD")], marks, "2026-03-31"))
    out = write_side_by_side_xlsx(recs, tmp_path / "sbs.xlsx", as_of="2026-03-31",
                                  blotter_file="b.xlsx")
    values = [[c for c in row] for row in openpyxl.load_workbook(out).active.iter_rows(
        values_only=True)]
    headings = [r[0] for r in values if r[0] and " trades: " in str(r[0])]
    assert headings == ["HSBC — 1 trades: 1 good, 0 differ, 0 not in blotter",
                        "BNP Paribas — 1 trades: 0 good, 0 differ, 1 not in blotter"]
    flagged = [r for r in values if r[0] == "⚠" and r[1] != "Trade Reference"]
    assert [r[1] for r in flagged] == ["GONE"]


# --- report --------------------------------------------------------------------

def test_report_table_and_xlsx(tmp_path):
    rows = reconcile_blotter([_trade()], [_mark(strike=90.0)], "2026-03-31")
    [rec] = as_table(rows)
    assert rec["Status"] == DISCREPANCY and rec["Digital"] == LIKELY_DIGITAL
    assert rec["Strike (blotter)"] == 100.0 and rec["Strike (broker)"] == 90.0
    assert rec["Expiry (broker)"] == "2026-12-14" and rec["Call/Put"] == "Call"

    out = write_blotter_check_xlsx(rows, tmp_path / "check.xlsx", as_of="2026-03-31",
                                   blotter_file="b.xlsx")
    ws = openpyxl.load_workbook(out).active
    assert ws.cell(2, 1).value == "Status"
    assert ws.cell(3, 1).value == DISCREPANCY
    assert ws.cell(3, 2).value == LIKELY_DIGITAL
