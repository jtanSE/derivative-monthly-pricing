"""Analyst decisions on broker-vs-blotter differences.

For every statement trade that differs from the blotter (or is missing from
it) the analyst records which side is right:

- "Blotter": the blotter booking stands -- the broker statement is queried;
- "Broker":  the broker statement is right -- the blotter must be corrected
             (or, for a trade missing from the blotter, the trade added).

Decisions are kept per month-end, so a difference accepted in August is asked
about again if it is still there in September. Stored as JSON so they survive
restarts and can be reviewed:

    {"<as_of>|<broker>|<ref>|<n>": {"choice": "Broker", "at": "<iso>",
                                    "result": "<Result when decided>"}}

``n`` numbers the statement rows that share a ref within one broker's
statement (the legs of a spread), in statement order.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

BLOTTER = "Blotter"
BROKER = "Broker"
CHOICES = (BLOTTER, BROKER)

_DEFAULT_PATH = Path(__file__).resolve().parents[3] / "data" / "blotter_decisions.json"


def _path(path: Path | str | None) -> Path:
    return Path(path) if path is not None else _DEFAULT_PATH


def load_decisions(path: Path | str | None = None) -> dict[str, dict]:
    """key -> {choice, at, result}. Empty when there is no file / it is unreadable."""
    try:
        data = json.loads(_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_decisions(updates: dict[str, str | None], records: list[dict] | None = None,
                   path: Path | str | None = None) -> dict[str, dict]:
    """Apply ``updates`` (key -> "Blotter" / "Broker", or None to clear) and
    write the file. ``records`` (with "Key") lets each decision keep the
    Result it was made against, for the audit trail. Returns the new map."""
    by_key = {r["Key"]: r for r in records or []}
    dec = load_decisions(path)
    now = dt.datetime.now().isoformat(timespec="seconds")
    for key, choice in updates.items():
        if choice in CHOICES:
            dec[key] = {"choice": choice, "at": now,
                        "result": by_key.get(key, {}).get("Result")}
        else:
            dec.pop(key, None)
    p = _path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(dec, indent=2, sort_keys=True), encoding="utf-8")
    return dec


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:,.4f}".rstrip("0").rstrip(".")
    return "—" if v in (None, "") else str(v)


def _term_pairs(rec: dict) -> list[tuple[str, object, object]]:
    """(term, broker value, blotter value) for each differing term with a
    value on both sides."""
    out = []
    for col in rec.get("Differs", []):
        if col.endswith(" (broker)"):
            term = col[: -len(" (broker)")]
            out.append((term, rec.get(col), rec.get(f"{term} (blotter)")))
    return out


def action_for(rec: dict, choice: str | None) -> str:
    """What the decision means in practice, in words."""
    if not choice or rec.get("Good"):
        return ""
    if rec.get("Flag"):
        return ("Add the trade to the blotter (per broker statement)" if choice == BROKER
                else "Blotter stands — query the broker: trade is not in the blotter")
    pairs = _term_pairs(rec)
    if choice == BROKER:
        if not pairs:
            return "Correct the blotter to match the broker statement"
        return "Correct the blotter: " + "; ".join(
            f"{t} {_fmt(bl)} → {_fmt(br)}" for t, br, bl in pairs)
    terms = ", ".join(t for t, _, _ in pairs) or "the differing terms"
    return f"Blotter stands — query the broker on {terms}"


def apply_decisions(records: list[dict], as_of: str,
                    decisions: dict[str, dict] | None = None) -> list[dict]:
    """Give each side-by-side record a stable "Key" and its recorded
    "Decision" / "Action" / "Resolved" (in place; also returned)."""
    decisions = load_decisions() if decisions is None else decisions
    seen: dict[tuple[str, str], int] = {}
    for rec in records:
        ident = (rec["Broker"], str(rec["Trade Reference"]).strip().upper())
        n = seen.get(ident, 0)
        seen[ident] = n + 1
        rec["Key"] = f"{as_of}|{ident[0]}|{ident[1]}|{n}"
        choice = None if rec.get("Good") else (decisions.get(rec["Key"]) or {}).get("choice")
        rec["Decision"] = choice if choice in CHOICES else None
        rec["Action"] = action_for(rec, rec["Decision"])
        rec["Resolved"] = rec["Decision"] is not None
    return records
