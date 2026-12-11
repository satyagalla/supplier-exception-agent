"""Ground a supplier's explicit delivery date in a verbatim sentence."""

import re
from dataclasses import dataclass
from datetime import date


MONTHS = r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
DATE = re.compile(
    rf"\b(?:[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}|"
    rf"(?:{MONTHS})\.?\s+[0-9]{{1,2}}(?:st|nd|rd|th)?,?\s+[0-9]{{4}}|"
    rf"[0-9]{{1,2}}(?:st|nd|rd|th)?\s+(?:{MONTHS})\.?\s+[0-9]{{4}})\b", re.I,
)
MONTH_NUMBER = {name: index for index, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
)}
ARRIVAL = re.compile(r"\b(?:ETA|arriv(?:e|es|ing|al)|deliver(?:y|ed))\b", re.I)
CONFIRMED_DATE_PREFIX = re.compile(
    r"\b(?:"
    r"(?:eta|(?:arrival|delivery)(?: date)?)(?: (?:for|of) PO-[0-9]+)? *"
    r"(?::|(?:is|will be)(?: now)?(?: set for)?|(?:is |has been )?(?:now )?"
    r"(?:scheduled|confirmed|moved|updated) (?:for|to|on))"
    r"|(?:will (?:now )?|(?:is )?(?:now )?expected to |(?:is )?(?:now )?scheduled to "
    r"|expect(?:s|ing)? (?:PO-[0-9]+|it|the shipment) to )"
    r"(?:arrive|be delivered)(?: on)?"
    r"|(?:expect(?:s|ing)? (?:the )?(?:arrival|delivery)(?: (?:of|for) PO-[0-9]+)?"
    r"|(?:scheduled|confirmed|set) for (?:arrival|delivery))(?: on)?"
    r"|(?:now arrives|will be arriving)(?: on)?"
    r")\s*$", re.I,
)
UNCERTAIN = re.compile(
    r"\?|\b(?:may|might|could|if|unless|depending|tentative(?:ly)?|"
    r"unconfirmed|possible|possibly|probably|maybe|not|never|between|or|pending|"
    r"no earlier than|no later than|at the earliest|at the latest|at best|subject to|for pickup|"
    r"cannot|can't|won't|isn't|ain't)\b", re.I,
)
HISTORICAL = re.compile(r"\b(?:original(?:ly)?|previous(?:ly)?|prior|old|was scheduled)\b", re.I)
CURRENT = re.compile(r"\b(?:now|revised|new|will|correction|current|updated|still|remains)\b", re.I)
ALTERNATIVE = re.compile(r"\b(?:instead|otherwise|or)\b", re.I)


class EvidenceError(ValueError):
    """The email or the proposed extraction needs clarification."""


@dataclass(frozen=True)
class Evidence:
    po_id: str
    revised_eta: date
    quotes: tuple[str, ...]


def parse_explicit_date(value: str) -> date:
    if "-" in value:
        return date.fromisoformat(value)
    first, second, year = value.replace(".", "").replace(",", "").lower().split()
    month, day = (second, first) if first.isdigit() else (first, second)
    return date(int(year), MONTH_NUMBER[month[:3]], int(re.sub(r"(st|nd|rd|th)$", "", day)))


def read_evidence(email: str) -> Evidence:
    """Accept only a single PO and an explicit, unambiguous arrival claim."""
    lines = [line.strip() for line in email.splitlines() if not line.lstrip().startswith(">")]
    po_ids = {match.upper() for match in re.findall(r"\bPO-[0-9]+\b", "\n".join(lines), re.I)}
    if len(po_ids) != 1:
        raise EvidenceError("Which PO does this update apply to? Expected one distinct PO reference.")

    quotes = []
    dates = set()
    for line in lines:
        # An abbreviation such as Jan. 20 stays in the same sentence.
        for sentence in re.split(r"(?<=[.!?])\s+(?![0-9])", line):
            if not ARRIVAL.search(sentence):
                if DATE.search(sentence) and ALTERNATIVE.search(sentence):
                    raise EvidenceError("Confirm whether the alternative date is an arrival ETA.")
                continue
            if HISTORICAL.search(sentence) and not CURRENT.search(sentence):
                continue
            matches = list(DATE.finditer(sentence))
            if not matches:
                if UNCERTAIN.search(sentence) or CONFIRMED_DATE_PREFIX.search(sentence):
                    raise EvidenceError("Confirm the arrival date. The delivery statement is unclear.")
                continue
            if len(matches) != 1:
                raise EvidenceError("Confirm which of the stated dates is the revised arrival date.")
            match = matches[0]
            # Scan around the date so month names such as May are never uncertainty cues.
            surrounding = sentence[:match.start()] + " " + sentence[match.end():]
            if (UNCERTAIN.search(surrounding)
                    or not CONFIRMED_DATE_PREFIX.search(sentence[:match.start()])):
                raise EvidenceError("Confirm the date as an arrival ETA. The delivery statement is unclear.")
            try:
                dates.add(parse_explicit_date(match[0]))
            except ValueError as error:
                raise EvidenceError("The revised ETA is not a calendar date.") from error
            quotes.append(sentence)
    if len(dates) != 1:
        raise EvidenceError("Confirm one unambiguous revised arrival date.")
    return Evidence(po_ids.pop(), dates.pop(), tuple(quotes))
