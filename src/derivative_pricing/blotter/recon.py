"""Blotter vs broker statements: find and label every discrepancy.

Join key: the blotter's CounterpartyTradeID == the broker statement's trade
reference (verified: Barclays refs of the form EDR########EU appear verbatim on both).
Refs are compared trimmed and case-insensitively.

Portfolio splits: the blotter books one broker trade as several rows, one per
portfolio (pamPort), all sharing the CounterpartyTradeID. The broker shows the
trade once, with the full size. So rows are grouped by ID and their contracts
summed before comparing (verified on a Barclays trade split across the IFIA and
FIAX portfolios: the two blotter rows sum to the statement's one row). The other terms
must agree across the split rows; where they don't, that is flagged too.

Each trade is compared term by term in the CLIENT's view: Barclays and Nomura
report position direction and size from the dealer's side (rule F3,
parsers.base), so their "Short" is the client's "Long" and is not a mismatch.

Every trade on either side lands in exactly one row -- nothing is dropped:

- Matched                       ID found, all terms agree
- Discrepancy                   ID found, one or more terms differ
- No trade ID in blotter        blotter row with a blank CounterpartyTradeID
- Not in broker statement       blotter trade, its broker's file was loaded,
                                but the ID is not on it
- Broker statement not loaded   blotter trade whose counterparty has no file
                                in this run (so absence proves nothing)
- Expired                       blotter trade past expiry and not on the
                                statement -- expected, listed for completeness
- Not in blotter                on a broker statement, missing from the blotter

Digitals: the blotter labels them itself (PutCall "Digital Call"). Beyond
that, the business rule is that a trade the blotter calls a regular call but
which disagrees with the broker on its terms is most likely a digital booked
as a regular call, so it is labelled "Likely digital call".
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field, replace

from derivative_pricing.blotter.reader import BlotterTrade
from derivative_pricing.ingest.screening import parse_date
from derivative_pricing.parsers.base import BROKER_MTM_SIGN
from derivative_pricing.schema import Broker, BrokerMark

MATCHED = "Matched"
DISCREPANCY = "Discrepancy"
NO_ID = "No trade ID in blotter"
NOT_IN_BROKER = "Not in broker statement"
NO_STATEMENT = "Broker statement not loaded"
EXPIRED = "Expired"
NOT_IN_BLOTTER = "Not in blotter"

# Display/sort order: what needs a human first.
STATUS_ORDER = (DISCREPANCY, NO_ID, NOT_IN_BROKER, NOT_IN_BLOTTER, NO_STATEMENT, EXPIRED,
                MATCHED)

# Digital labels shown per row.
DIGITAL_PER_BLOTTER = "Digital (per blotter)"
LIKELY_DIGITAL = "Likely digital call"

# Tolerances. Relative so they scale with the figure; the floor on contracts
# absorbs the 2-dp rounding brokers apply to share counts.
STRIKE_REL_TOL = 1e-4
CONTRACTS_REL_TOL = 1e-4
CONTRACTS_ABS_TOL = 0.01

# Counterparty names as traders write them -> the broker whose statement
# carries the trade. Matched by substring on the folded name.
_COUNTERPARTY_ALIASES: tuple[tuple[str, Broker], ...] = (
    ("barclays", Broker.BARCLAYS),
    ("bnp", Broker.BNP_PARIBAS),
    ("morgan stanley", Broker.MORGAN_STANLEY),
    ("goldman", Broker.GOLDMAN_SACHS),
    ("wells", Broker.WELLS_FARGO),
    ("baml", Broker.BAML),
    ("bank of america", Broker.BAML),
    ("bofa", Broker.BAML),
    ("merrill", Broker.BAML),
    ("credit suisse", Broker.CREDIT_SUISSE),
    ("nomura", Broker.NOMURA),
    ("jp morgan", Broker.JP_MORGAN),
    ("jpmorgan", Broker.JP_MORGAN),
    ("jpm", Broker.JP_MORGAN),  # also "JPMC", as the blotter writes it
    ("hsbc", Broker.HSBC),
)
_COUNTERPARTY_EXACT = {"gs": Broker.GOLDMAN_SACHS, "ms": Broker.MORGAN_STANLEY,
                       "cs": Broker.CREDIT_SUISSE, "wf": Broker.WELLS_FARGO}


def broker_for_counterparty(name: str | None) -> Broker | None:
    s = " ".join(str(name or "").casefold().split())
    if not s:
        return None
    if s in _COUNTERPARTY_EXACT:
        return _COUNTERPARTY_EXACT[s]
    for needle, broker in _COUNTERPARTY_ALIASES:
        if needle in s:
            return broker
    return None


@dataclass
class BlotterCheckRow:
    status: str
    trade_ref: str
    broker: str | None = None
    issues: list[str] = field(default_factory=list)
    digital: str = ""  # "", DIGITAL_PER_BLOTTER or LIKELY_DIGITAL
    # The blotter side: the combined trade (contracts/notional summed over the
    # portfolio split) and the individual rows it came from.
    blotter: BlotterTrade | None = None
    blotter_rows: list[BlotterTrade] = field(default_factory=list)
    mark: BrokerMark | None = None  # the broker row compared against
    broker_rows: int = 0  # how many statement rows carry this ref

    @property
    def likely_digital(self) -> bool:
        return self.digital == LIKELY_DIGITAL


def _ref(s: str) -> str:
    return str(s).strip().upper()


def _put_call(raw) -> str | None:
    s = str(raw or "").strip().upper()
    return s[0] if s[:1] in ("C", "P") else None


def client_direction(mark: BrokerMark) -> str | None:
    """Broker-stated direction converted to the client's view (F3)."""
    d = str(mark.extra.get("direction") or "").strip().casefold()
    if d not in ("long", "short"):
        return None
    if BROKER_MTM_SIGN[mark.broker] == -1:
        d = "short" if d == "long" else "long"
    return d.capitalize()


def _fmt(x: float) -> str:
    return f"{x:,.4f}".rstrip("0").rstrip(".")


def _close(a: float, b: float, rel: float, floor: float = 0.0) -> bool:
    return abs(a - b) <= max(floor, rel * max(abs(a), abs(b)))


def _sum(values) -> float | None:
    values = list(values)
    if any(v is None for v in values):
        return None
    return sum(abs(v) for v in values)


_SPLIT_TERMS = (("option_type", "Call/Put"), ("expiry", "Expiry"), ("strike", "Strike"),
                ("long_short", "Long/Short"), ("counterparty", "Counterparty"),
                ("trade_date", "Trade date"))


def combine_split(rows: list[BlotterTrade]) -> tuple[BlotterTrade, list[str]]:
    """One trade from the rows sharing an ID: contracts and notional summed,
    other terms taken from the first row. Returns (trade, disagreements)."""
    first = rows[0]
    if len(rows) == 1:
        return first, []
    issues = []
    for attr, label in _SPLIT_TERMS:
        values = []
        for t in rows:
            v = getattr(t, attr)
            if v is not None and v not in values:
                values.append(v)
        if attr == "strike" and values and all(_close(v, values[0], STRIKE_REL_TOL)
                                               for v in values):
            continue
        if len(values) > 1:
            issues.append(f"Blotter rows for this ID disagree on {label}: "
                          + " / ".join(str(v) for v in values))
    combined = replace(first, num_contracts=_sum(t.num_contracts for t in rows),
                       notional=_sum(t.notional for t in rows),
                       digital=any(t.digital for t in rows))
    return combined, issues


def compare_terms(t: BlotterTrade, m: BrokerMark) -> list[str]:
    """Every term that differs between a blotter trade and one broker row."""
    e = m.extra
    issues: list[str] = []

    pc = _put_call(e.get("put_call"))
    if t.put_call and pc and t.put_call != pc:
        name = {"C": "Call", "P": "Put"}
        issues.append(f"Call/Put: blotter {t.option_type}, broker {name[pc]}")

    direction = client_direction(m)
    if t.long_short and direction and t.long_short != direction:
        issues.append(f"Long/Short: blotter {t.long_short}, broker {direction} (client view)")

    for label, ours, theirs in (("Expiry", t.expiry, e.get("expiry")),
                                ("Trade date", t.trade_date, e.get("trade_date"))):
        theirs = parse_date(theirs)
        if ours and theirs and ours != theirs:
            days = (theirs - ours).days
            issues.append(f"{label}: blotter {ours}, broker {theirs} ({days:+d} days)")

    strike = e.get("strike")
    if t.strike is not None and isinstance(strike, (int, float)) \
            and not _close(t.strike, strike, STRIKE_REL_TOL):
        msg = f"Strike: blotter {_fmt(t.strike)}, broker {_fmt(strike)}"
        # BNP quotes some strikes as % of the initial index level (100, 105.86)
        # where the blotter has the level itself (2,397.06, 2,537.53). That
        # can't be converted without the initial level, so it stays flagged --
        # but says what it most likely is.
        if 50 <= strike <= 200 and t.strike > 5 * strike:
            msg += " (broker likely quotes strike as % of initial level)"
        issues.append(msg)

    qty = e.get("quantity")
    if t.num_contracts is not None and isinstance(qty, (int, float)) \
            and not _close(abs(t.num_contracts), abs(qty), CONTRACTS_REL_TOL, CONTRACTS_ABS_TOL):
        issues.append(f"Contracts: blotter {_fmt(abs(t.num_contracts))}, "
                      f"broker {_fmt(abs(qty))}")

    expected = broker_for_counterparty(t.counterparty)
    if expected and expected != m.broker:
        issues.append(f"Counterparty: blotter {t.counterparty}, "
                      f"statement is {m.broker.value}")
    return issues


def _split_note(rows: list[BlotterTrade]) -> str | None:
    if len(rows) < 2:
        return None
    ports = ", ".join(dict.fromkeys(t.portfolio or "?" for t in rows))
    return f"Split over {len(rows)} blotter rows ({ports}) — contracts summed"


def _leg_key(t: BlotterTrade) -> tuple:
    """What makes two blotter rows the SAME leg (so their contracts add up)
    rather than different legs of one multi-leg deal (e.g. a call spread:
    Long one strike, Short another, under one CounterpartyTradeID)."""
    return (t.put_call, t.digital, t.long_short, t.expiry,
            None if t.strike is None else round(t.strike, 4))


def _legs(group: list[BlotterTrade]) -> list[list[BlotterTrade]]:
    legs: dict[tuple, list[BlotterTrade]] = {}
    for t in group:
        legs.setdefault(_leg_key(t), []).append(t)
    return list(legs.values())


def _assign_legs(legs: list[BlotterTrade], marks: list[BrokerMark]
                 ) -> list[tuple[BrokerMark | None, list[str]]]:
    """Pair each blotter leg with a statement row of the same ID, closest
    first, never giving one statement row to two legs. A leg left over (more
    blotter legs than statement rows) gets None."""
    scored = sorted(((len(compare_terms(t, m)), i, j)
                     for i, t in enumerate(legs) for j, m in enumerate(marks)))
    out: list[tuple[BrokerMark | None, list[str]]] = [(None, [])] * len(legs)
    used_legs: set[int] = set()
    used_marks: set[int] = set()
    for _, i, j in scored:
        if i in used_legs or j in used_marks:
            continue
        used_legs.add(i)
        used_marks.add(j)
        out[i] = (marks[j], compare_terms(legs[i], marks[j]))
    return out


@dataclass
class BlotterScope:
    """The blotter cut down to the trades live at the month-end being run.

    A trade is live at month-end when it was booked on or before it and has not
    expired before it. Rows with no trade date / expiry are kept (a blank date
    proves nothing either way)."""
    as_of: dt.date | None
    live: list[BlotterTrade]
    booked_after: list[BlotterTrade]
    expired_before: list[BlotterTrade]

    @property
    def total(self) -> int:
        return len(self.live) + len(self.booked_after) + len(self.expired_before)

    @property
    def excluded(self) -> int:
        return len(self.booked_after) + len(self.expired_before)


def scope_to_month_end(trades: list[BlotterTrade], as_of: str | dt.date | None) -> BlotterScope:
    """Split the blotter into trades live at ``as_of`` and those left out
    because they were booked after it or had already expired by it. The blotter
    can hold any span of history; only the live book is comparable with that
    month's broker statements."""
    as_of = parse_date(as_of) if as_of else None
    if as_of is None:
        return BlotterScope(None, list(trades), [], [])
    live, after, expired = [], [], []
    for t in trades:
        if t.trade_date and t.trade_date > as_of:
            after.append(t)
        elif t.expiry and t.expiry < as_of:
            expired.append(t)
        else:
            live.append(t)
    return BlotterScope(as_of, live, after, expired)


def reconcile_blotter(
    trades: list[BlotterTrade],
    marks: list[BrokerMark],
    as_of: str | dt.date,
) -> list[BlotterCheckRow]:
    """One row per blotter trade ID (portfolio splits combined), one per blotter
    row with no ID, and one per statement ref missing from the blotter;
    ordered by STATUS_ORDER. ``marks`` is everything parsed from the broker
    statements in this run; the brokers present in it are the ones whose
    absence of a ref counts as evidence."""
    as_of = parse_date(as_of)
    loaded = {m.broker for m in marks}
    marks_by_ref: dict[str, list[BrokerMark]] = {}
    for m in marks:
        marks_by_ref.setdefault(_ref(m.trade_ref), []).append(m)
    groups: dict[str, list[BlotterTrade]] = {}
    rows: list[BlotterCheckRow] = []
    for t in trades:
        key = _ref(t.counterparty_trade_id)
        if not key:
            rows.append(BlotterCheckRow(
                NO_ID, f"(row {t.row})", t.counterparty,
                ["CounterpartyTradeID is blank — this trade can't be matched to a "
                 "broker statement"],
                digital=DIGITAL_PER_BLOTTER if t.digital else "",
                blotter=t, blotter_rows=[t]))
            continue
        groups.setdefault(key, []).append(t)

    for key, group in groups.items():
        # Rows of one ID are either a portfolio split of one leg (combined,
        # contracts summed) or separate legs of a multi-leg deal (each kept and
        # matched to its own statement row).
        legs = [combine_split(leg_rows) + (leg_rows,) for leg_rows in _legs(group)]
        candidates = marks_by_ref.get(key, [])
        pairs = _assign_legs([t for t, _, _ in legs], candidates) if candidates else \
            [(None, [])] * len(legs)
        n_legs = len(legs)

        for (t, split_issues, leg_rows), (mark, term_issues) in zip(legs, pairs):
            notes = [n for n in (_split_note(leg_rows),) if n]
            if n_legs > 1:
                notes.append(f"One of {n_legs} legs under this ID ({t.long_short} "
                             f"{t.option_type} @ {_fmt(t.strike) if t.strike else '?'})")
            if len(candidates) > 1:
                notes.append(f"{len(candidates)} statement rows share this ID")
            expected = broker_for_counterparty(t.counterparty)

            if mark is not None:
                problems = split_issues + term_issues
                status = DISCREPANCY if problems else MATCHED
                row = BlotterCheckRow(status, t.counterparty_trade_id, mark.broker.value,
                                      problems + notes, blotter=t, blotter_rows=leg_rows,
                                      mark=mark, broker_rows=len(candidates))
            else:
                if candidates:
                    # The ID is on the statement, but with fewer legs than the
                    # blotter books -- that is a discrepancy, not an absence.
                    status = DISCREPANCY
                    split_issues = split_issues + [
                        f"Blotter has {n_legs} legs under this ID, statement has "
                        f"{len(candidates)} — no statement row left for this leg"]
                elif as_of and t.expiry and t.expiry < as_of:
                    status = EXPIRED
                elif expected is not None and expected not in loaded:
                    status = NO_STATEMENT
                else:
                    status = NOT_IN_BROKER
                row = BlotterCheckRow(status, t.counterparty_trade_id,
                                      candidates[0].broker.value if candidates
                                      else expected.value if expected else t.counterparty,
                                      split_issues + notes, blotter=t, blotter_rows=leg_rows,
                                      broker_rows=len(candidates))

            if t.digital:
                row.digital = DIGITAL_PER_BLOTTER
            elif t.put_call == "C" and status == DISCREPANCY:
                row.digital = LIKELY_DIGITAL
            rows.append(row)

        # Statement legs no blotter leg claimed (more statement rows than legs).
        claimed = {id(m) for m, _ in pairs if m is not None}
        for m in candidates:
            if id(m) not in claimed:
                rows.append(BlotterCheckRow(
                    NOT_IN_BLOTTER, m.trade_ref, m.broker.value,
                    [f"Statement has {len(candidates)} rows under this ID, blotter has "
                     f"{n_legs} leg(s) — this statement row has no blotter leg"],
                    mark=m, broker_rows=len(candidates)))

    for key, ms in marks_by_ref.items():
        if key in groups:
            continue
        m = ms[0]
        extra = [f"{len(ms)} statement rows share this ID"] if len(ms) > 1 else []
        rows.append(BlotterCheckRow(NOT_IN_BLOTTER, m.trade_ref, m.broker.value, extra,
                                    mark=m, broker_rows=len(ms)))

    order = {s: i for i, s in enumerate(STATUS_ORDER)}
    rows.sort(key=lambda r: (order[r.status], r.broker or "", r.trade_ref))
    return rows
