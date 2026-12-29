"""AMFI and SEBI files in raw/<date>/ -> mutual fund source CSVs. Writes only with --apply.

Loads every open-ended equity plan (ELSS included) whose NAV is current. Everything comes from the
official files. A plan the two AMFI files do not describe clearly gets ``reviewed=no`` and is not
loaded. A scheme is followed by its plans' AMFI codes, so a new name does not make a new scheme.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from common import (
    FUND_RAW,
    FUND_SOURCE,
    FUNDS,
    CategoryLabelRow,
    FundCategoryRow,
    FundHouseRow,
    GraphError,
    HasPlanRow,
    InCategoryRow,
    OffersRow,
    PlanRow,
    RawFileRow,
    SchemeHistoryRow,
    SchemeRow,
    cli,
    read_rows,
    read_source,
    write_rows,
)

NAV_FILE = "amfi_nav_all.txt"
SCHEME_FILE = "amfi_scheme_data.csv"
SEBI_FILE = "sebi_scheme_categories.pdf"
OFFICIAL = {
    NAV_FILE: ("https://portal.amfiindia.com/spages/NAVAll.txt", "AMFI"),
    SCHEME_FILE: ("https://portal.amfiindia.com/DownloadSchemeData_Po.aspx?mf=0", "AMFI"),
    SEBI_FILE: ("https://www.sebi.gov.in/sebi_data/attachdocs/feb-2026/1772079826878.pdf", "SEBI"),
}
NAV_HEADER = [
    "Scheme Code",
    "ISIN Div Payout/ ISIN Growth",
    "ISIN Div Reinvestment",
    "Scheme Name",
    "Plan",
    "Option",
    "Net Asset Value",
    "Date",
]
SCHEME_HEADER = [
    "AMC",
    "Code",
    "Scheme Name",
    "Scheme Type",
    "Scheme Category",
    "Scheme NAV Name",
    "Scheme Minimum Amount",
    "Launch Date",
    "Closure Date",
    "ISIN Div Payout/ ISIN GrowthISIN Div Reinvestment",
]
SECTION = re.compile(r"^(?:Open Ended|Close Ended|Interval Fund) Schemes\((.*)\)$")
FUND_ISIN = re.compile(r"INF[A-Z0-9]{8}\d")
ACTIVE_DAYS = 7  # a plan with an older NAV has stopped
MAX_ENDED = 0.05  # one refresh may end this share of the current plans without being asked to
PLANS = {"Direct Plan": "Direct", "Regular Plan": "Regular"}
# In this order: "Growth Plan - Bonus Option" is a bonus option.
OPTIONS = (
    ("Bonus", re.compile(r"bonus", re.I)),
    ("IDCW", re.compile(r"idcw|idwc|income distribution|payout|reinvest|dividend", re.I)),
    ("Growth", re.compile(r"growth", re.I)),
)
HISTORY = {
    "name": "plan name",
    "plan": "plan",
    "option": "option",
    "isin": "isin",
    "isin_reinvestment": "isin_reinvestment",
}


# ----------------------------------------------------------------------------- reading raw files


@dataclass(frozen=True)
class NavRow:
    category: str
    house: str
    isin: str
    isin_reinvestment: str
    name: str
    plan: str
    option: str
    day: date


@dataclass(frozen=True)
class SchemeFileRow:
    company: str
    code: str
    name: str
    kind: str
    category: str
    nav_name: str
    launched: str
    isins: str


def _changed(file: str, what: str) -> GraphError:
    return GraphError(
        f"{file}: {what}. AMFI may have changed the file's layout. Nothing was written."
    )


def _day(text: str, file: str, line: int) -> date:
    try:
        return datetime.strptime(text, "%d-%b-%Y").date()  # noqa: DTZ007 - a date without a time
    except ValueError:
        raise _changed(file, f"line {line} has the date {text!r}") from None


def parse_nav(content: bytes) -> dict[str, NavRow]:
    """Sections name the category, then the fund house. Rows have eight fields.

    AMFI leaves the house out when the previous section ended with the same one. ``refresh``
    checks every house against the company named in the other file.
    """
    lines = content.decode("utf-8-sig").splitlines()
    if not lines or [cell.strip() for cell in lines[0].split(";")] != NAV_HEADER:
        raise _changed(NAV_FILE, "its column titles are not the known ones")
    found: dict[str, NavRow] = {}
    category = house = ""
    for number, line in enumerate(lines[1:], start=2):
        text = line.strip()
        if not text:
            continue
        cells = [cell.strip() for cell in line.split(";")]
        if len(cells) == 1:
            if section := SECTION.match(text):
                category = section[1].strip()
            else:
                house = text
            continue
        if len(cells) != len(NAV_HEADER) or not cells[0].isdigit() or not (category and house):
            raise _changed(NAV_FILE, f"line {number} is not a plan")
        code, isin, reinvest, name, plan, option, _, day = cells
        if code in found:
            raise _changed(NAV_FILE, f"code {code} appears twice")
        blank = {"-": ""}
        found[code] = NavRow(
            category,
            house,
            blank.get(isin, isin),
            blank.get(reinvest, reinvest),
            name,
            plan,
            option,
            _day(day, NAV_FILE, number),
        )
    if not found:
        raise _changed(NAV_FILE, "it has no plans")
    return found


def parse_schemes(content: bytes) -> dict[str, SchemeFileRow]:
    rows = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""))
    if [cell.strip() for cell in next(rows, [])] != SCHEME_HEADER:
        raise _changed(SCHEME_FILE, "its column titles are not the known ones")
    found: dict[str, SchemeFileRow] = {}
    for cells in rows:
        if not cells:
            continue
        if len(cells) != len(SCHEME_HEADER) or not cells[1].strip().isdigit():
            raise _changed(SCHEME_FILE, f"line {rows.line_num} is not a plan")
        company, code, name, kind, category, nav_name, _, launched, _, isins = (
            cell.strip() for cell in cells
        )
        if code in found:
            raise _changed(SCHEME_FILE, f"code {code} appears twice")
        found[code] = SchemeFileRow(company, code, name, kind, category, nav_name, launched, isins)
    if not found:
        raise _changed(SCHEME_FILE, "it has no plans")
    return found


def parse_categories(path: Path) -> tuple[str, dict[str, str]]:
    """The date of SEBI's circular, and each equity category's rule in SEBI's own words."""
    import pdfplumber

    number, category, rule, kind = 78.0, 95.0, 163.0, 400.0  # where each column starts
    names: dict[int, list[str]] = {}
    rules: dict[int, list[str]] = {}
    with pdfplumber.open(path) as pdf:
        first = pdf.pages[0].extract_text() or ""
        words = [
            (page.page_number, round(word["top"]), word["x0"], word["text"])
            for page in pdf.pages[1:4]
            for word in page.extract_words()
        ]
    current = 0
    ordered = sorted(words)
    for _, _, x, text in ordered:
        if text.startswith("2.6.3.1") and x < category:
            break
        if number <= x < category and text == str(current + 1):
            current += 1
            names[current], rules[current] = [], []
        elif current and category <= x < rule:
            names[current].append(text)
        elif current and rule <= x < kind:
            rules[current].append(text)
    printed = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4})", first)
    if printed is None or current != 13:
        raise GraphError(f"{path.name}: found {current} equity categories, not SEBI's 13")
    day = datetime.strptime(printed[1], "%B %d, %Y").date()  # noqa: DTZ007 - no time
    return day.isoformat(), {" ".join(names[n]): " ".join(rules[n]) for n in names}


# ----------------------------------------------------------------------------- choosing plans


@dataclass(frozen=True)
class Candidate:
    """One plan in scope, with the reasons it is unclear, if any."""

    nav: NavRow
    scheme: SchemeFileRow
    plan: str | None
    option: str | None
    unclear: tuple[str, ...]


@dataclass
class Selection:
    plans: dict[str, Candidate] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)


def option_of(text: str) -> str | None:
    text = re.sub(r"dividend yield", "", text, flags=re.I)
    return next((name for name, pattern in OPTIONS if pattern.search(text)), None)


def plan_words(text: str) -> set[str]:
    return {word for word in ("Direct", "Regular") if re.search(rf"\b{word}\b", text, re.I)}


def in_scope(row: SchemeFileRow) -> bool:
    return row.kind == "Open Ended" and (
        row.category.startswith("Equity Scheme") or row.category == "ELSS"
    )


def judge(nav: NavRow, scheme: SchemeFileRow) -> Candidate:
    unclear = []
    plan, option = PLANS.get(nav.plan), option_of(nav.option)
    if plan is None:
        unclear.append(f"AMFI's plan column says {nav.plan!r}")
    if option is None:
        unclear.append(f"AMFI's option column says {nav.option!r}")
    # The other file's full plan name must not say something else.
    rest = re.sub(re.escape(scheme.name), "", scheme.nav_name, flags=re.I)
    rest = re.sub(r"regular premium", "", rest, flags=re.I)  # an insurance term, not a plan
    named = option_of(rest)
    if option and named and named != option:
        unclear.append(f"AMFI's option column says {nav.option!r} but the plan name says {named}")
    for words in (plan_words(rest), plan_words(nav.option)):
        if plan and words and plan not in words:  # "Direct Plan - Regular IDCW" is Direct
            unclear.append(f"AMFI's plan column says {plan} but another field says {min(words)}")
    if re.search(r"\binstitutional\b", f"{rest} {nav.option}", re.I):
        unclear.append("it is an institutional plan, though AMFI's plan column does not say so")
    if scheme.isins != nav.isin + nav.isin_reinvestment:
        unclear.append("the two AMFI files give different ISINs")
    isins = [isin for isin in (nav.isin, nav.isin_reinvestment) if isin]
    if not isins:
        unclear.append("AMFI gives no ISIN")
    for isin in isins:
        if not FUND_ISIN.fullmatch(isin):
            unclear.append(f"{isin!r} is not a fund ISIN")
    return Candidate(nav, scheme, plan, option, tuple(dict.fromkeys(unclear)))


def check_houses(navs: dict[str, NavRow], schemes: dict[str, SchemeFileRow]) -> None:
    """Every fund house must go with one company, in both directions and over the whole file."""
    company: dict[str, str] = {}
    house: dict[str, str] = {}
    for code, nav in navs.items():
        if code not in schemes:
            raise _changed(SCHEME_FILE, f"code {code} is only in {NAV_FILE}")
        name = schemes[code].company
        if company.setdefault(nav.house, name) != name or house.setdefault(name, nav.house) != (
            nav.house
        ):
            raise _changed(NAV_FILE, f"code {code} joins {nav.house!r} and {name!r}")


def select(
    navs: dict[str, NavRow], schemes: dict[str, SchemeFileRow], downloaded: str
) -> Selection:
    newest = max(row.day for row in navs.values())
    if newest.isoformat() > downloaded:
        raise _changed(NAV_FILE, f"it has a NAV from {newest}, after the download on {downloaded}")
    check_houses(navs, schemes)
    result, apart = Selection(), []
    for code, scheme in schemes.items():
        nav = navs.get(code)
        if scheme.kind != "Open Ended":
            result.skipped[code] = f"not open-ended: {scheme.kind}"
        elif not in_scope(scheme):
            result.skipped[code] = f"not an equity scheme: {scheme.category}"
        elif nav is None:
            result.skipped[code] = "no NAV published"
        elif (newest - nav.day).days > ACTIVE_DAYS:
            result.skipped[code] = f"last NAV is from {nav.day}"
        else:
            result.plans[code] = judge(nav, scheme)
            if (nav.name, nav.category) != (scheme.name, scheme.category):
                apart.append(f"{code} {scheme.name!r}")
    if apart:
        raise GraphError(
            f"AMFI's two files give different scheme names or categories for {len(apart)} plans: "
            f"{', '.join(apart[:5])}. Download both again, one right after the other. "
            "Nothing was written."
        )
    return result


# ----------------------------------------------------------------------------- updating the CSVs


def rows_or_empty(name: str, folder: Path) -> list[Any]:
    return read_rows(name, folder) if (folder / f"{name}.csv").exists() else []


def carry(
    rows: Iterable[Any], wanted: dict[tuple[str, str], Any], today: str, key: Callable[[Any], Any]
) -> list[Any]:
    """End links that are gone, add new ones, and keep every ended one."""
    result, current = [], set()
    for row in rows:
        if row.end is None and key(row) not in wanted:
            row = row.model_copy(update={"end": today})
        elif row.start == row.end == today and key(row) in wanted:
            row = row.model_copy(update={"end": None})  # ended by an earlier run today
        if row.end is None:
            current.add(key(row))
        result.append(row)
    result += [row for pair, row in wanted.items() if pair not in current]
    return sorted(result, key=lambda row: (*key(row), row.start))


class Schemes:
    """Finds the permanent ID of a scheme from the AMFI codes of its plans, not from its name."""

    def __init__(self, folder: Path) -> None:
        self.rows: dict[str, SchemeRow] = {r.scheme_id: r for r in rows_or_empty("schemes", folder)}
        links = rows_or_empty("scheme_plan_links", folder)
        links.sort(key=lambda r: (r.start, r.end is None))  # the newest link counts
        self.of_code = {r.amfi_code: r.scheme_id for r in links}
        self.current = {
            (r.fund_house, self.rows[r.scheme_id].name): r.scheme_id
            for r in rows_or_empty("scheme_houses", folder)
            if r.end is None
        }
        decided = rows_or_empty("scheme_history", folder)
        self.taken_over = {r.old: r.new for r in decided if r.what == "merged"}
        self.split_off = {(r.old, r.new) for r in decided if r.what == "split"}

    def resolve(self, groups: dict[tuple[str, str], list[str]]) -> dict[tuple[str, str], str]:
        found: dict[tuple[str, str], str] = {}
        for pair, codes in groups.items():
            known = {self.of_code[code] for code in codes if code in self.of_code}
            known -= {old for old, new in self.taken_over.items() if new in known}
            known -= {old for old, new in self.split_off if new == pair[1] and old in known}
            if len(known) > 1:
                known &= {self.current.get(pair, "")}  # a merger that kept one of the names
                if not known:
                    raise GraphError(
                        f"{pair[1]!r} now has the plans of several schemes. Say which one "
                        "continues: for each of the others add a row to scheme_history.csv with "
                        "what=merged, old=<its ID>, new=<the ID that continues>."
                    )
            if known:
                found[pair] = known.pop()
        for pair in groups.keys() - found.keys():
            # AMFI gave a scheme we know all new codes, unless its old codes live on elsewhere.
            same_name = self.current.get(pair)
            if same_name and same_name not in found.values():
                found[pair] = same_name
        taken = set(self.rows) | set(found.values())
        for pair in sorted(groups.keys() - found.keys()):
            found[pair] = self._new_id(groups[pair], taken)
            taken.add(found[pair])
        self._refuse_two_heirs(found)
        return found

    def _new_id(self, codes: list[str], taken: set[str]) -> str:
        wanted = [f"MF-{code}" for code in sorted(codes, key=int)]
        wanted += [f"{wanted[0]}-{number}" for number in range(2, 100)]
        return next(scheme_id for scheme_id in wanted if scheme_id not in taken)

    def _refuse_two_heirs(self, found: dict[tuple[str, str], str]) -> None:
        heirs: dict[str, str] = {}
        for (_, name), scheme_id in sorted(found.items()):
            if scheme_id in heirs:
                raise GraphError(
                    f"the plans of {scheme_id} are now under two names, {heirs[scheme_id]!r} and "
                    f"{name!r}. If AMFI is halfway through a rename, wait for it to finish. If the "
                    "scheme really split, add a row to scheme_history.csv with what=split, "
                    f"old={scheme_id}, new=<the name of the new scheme>."
                )
            heirs[scheme_id] = name


def limit_endings(old: list[Any], new: list[Any], allowed: bool) -> None:
    before, after = (sum(row.end is None for row in rows) for rows in (old, new))
    ended = sum(row.end is not None for row in new) - sum(row.end is not None for row in old)
    print(f"{ended} plans ended, {after} are current (before: {before})")
    if ended > max(10, before * MAX_ENDED) and not allowed:
        raise GraphError(
            f"{ended} of {before} plans would end in one refresh. The download may be incomplete. "
            "If it is right, run this again with --many-ended. Nothing was written."
        )


def approved(old: PlanRow, new: PlanRow) -> bool:
    """A person already settled this unclear plan, and AMFI's words are still the same.

    The note tells a person's "yes" from this script's own, so it must stay in the row.
    """
    same = ("name", "plan_label", "option_label", "isin", "isin_reinvestment")
    return (
        old.reviewed == "yes"
        and old.note is not None
        and all(getattr(old, name) == getattr(new, name) for name in same)
    )


def refresh(
    selection: Selection, folder: Path, today: str, raw: str, many_ended: bool = False
) -> dict[str, list[Any]]:
    nav_source, scheme_source = f"{raw}/{NAV_FILE}", f"{raw}/{SCHEME_FILE}"
    labels = {r.amfi_label: r.category for r in rows_or_empty("fund_category_labels", folder)}
    history: list[SchemeHistoryRow] = rows_or_empty("scheme_history", folder)

    def changed(scheme_id: str, what: str, old: str | None, new: str | None, source: str) -> None:
        if old != new:
            history.append(
                SchemeHistoryRow.model_validate(
                    {
                        "scheme_id": scheme_id,
                        "what": what,
                        "old": old,
                        "new": new,
                        "date": today,
                        "source": source,
                    }
                )
            )

    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for code, found in selection.plans.items():
        groups[(found.nav.house, found.scheme.name)].append(code)
    known = Schemes(folder)
    ids = known.resolve(groups)

    companies: dict[str, set[str]] = defaultdict(set)
    for found in selection.plans.values():
        companies[found.nav.house].add(found.scheme.company)
    houses = {r.name: r for r in rows_or_empty("fund_houses", folder)}
    for house, (company,) in companies.items():  # check_houses made sure there is just one
        if house not in houses or houses[house].company != company:
            if house in houses:
                print(f"{house}: company {houses[house].company!r} is now {company!r}")
            seen = houses[house].first_seen if house in houses else today
            houses[house] = FundHouseRow(
                name=house, company=company, first_seen=seen, source=scheme_source
            )

    known_links = rows_or_empty("scheme_plan_links", folder)
    owner = {code: ids[pair] for pair, codes in groups.items() for code in codes}
    offers, categories, plan_links = {}, {}, {}
    for (house, name), codes in groups.items():
        scheme_id = ids[(house, name)]
        found_labels = {selection.plans[code].scheme.category for code in codes}
        launches = {selection.plans[code].scheme.launched for code in codes}
        if len(found_labels) > 1:
            raise GraphError(f"{name!r} has two categories in {SCHEME_FILE}: {found_labels}")
        (label,) = found_labels
        if label not in labels:
            raise GraphError(
                f"{label!r} is a category wording not seen before. Add it, and the category it "
                "stands for, to fund_category_labels.csv."
            )
        old = known.rows.get(scheme_id)
        launched = old.inception_date if old else None
        if len(launches) == 1 and (text := launches.pop()):
            launched = _day(text, SCHEME_FILE, 0).isoformat()
        else:
            print(f"{name}: AMFI gives no single launch date, so {launched or 'none'} is kept")
        if old is None or (old.name, old.inception_date) != (name, launched):
            if old:
                changed(scheme_id, "name", old.name, name, scheme_source)
                changed(scheme_id, "launch date", old.inception_date, launched, scheme_source)
            known.rows[scheme_id] = SchemeRow(
                scheme_id=scheme_id,
                name=name,
                inception_date=launched,
                first_seen=old.first_seen if old else today,
                source=scheme_source,
            )
        span = {"scheme_id": scheme_id, "from": today, "source": scheme_source}
        offers[(house, scheme_id)] = OffersRow.model_validate({**span, "fund_house": house})
        categories[(scheme_id, labels[label])] = InCategoryRow.model_validate(
            {**span, "category": labels[label], "amfi_label": label}
        )
        for code in codes:
            plan_links[(scheme_id, code)] = HasPlanRow.model_validate({**span, "amfi_code": code})
            if (before := known.of_code.get(code)) and before != scheme_id:
                changed(before, "code moved", code, scheme_id, scheme_source)
    ended = {r.scheme_id for r in known_links if r.end is None} - set(ids.values())
    for scheme_id in sorted(ended - set(known.taken_over)):
        codes = [r.amfi_code for r in known_links if r.end is None and r.scheme_id == scheme_id]
        heirs = {owner[code] for code in codes if code in owner}
        if len(heirs) == 1:
            changed(scheme_id, "merged", scheme_id, heirs.pop(), scheme_source)

    plans: dict[str, PlanRow] = {r.amfi_code: r for r in rows_or_empty("scheme_plans", folder)}
    for code, found in selection.plans.items():
        old_plan = plans.get(code)
        values = {
            "amfi_code": code,
            "name": found.scheme.nav_name,
            "plan": None if found.unclear else found.plan,
            "option": None if found.unclear else found.option,
            "plan_label": found.nav.plan or None,
            "option_label": found.nav.option or None,
            "isin": found.nav.isin if FUND_ISIN.fullmatch(found.nav.isin) else None,
            "isin_reinvestment": found.nav.isin_reinvestment
            if FUND_ISIN.fullmatch(found.nav.isin_reinvestment)
            else None,
            "first_seen": old_plan.first_seen if old_plan else today,
            "source": nav_source,
            "reviewed": "no" if found.unclear else "yes",
            "note": "; ".join(found.unclear) or None,
        }
        new_plan = PlanRow.model_validate(values)
        if old_plan:
            if approved(old_plan, new_plan):
                continue
            if old_plan.reviewed == "yes" and found.unclear:
                # It is in Neo4j already. Keep its last clear values until a person decides.
                print(f"{code} {new_plan.name}: NOW UNCLEAR, not updated: {new_plan.note}")
                if not any(
                    (h.what, h.old, h.new) == ("unclear", code, new_plan.note) for h in history
                ):
                    changed(owner[code], "unclear", code, new_plan.note, nav_source)
                continue
            if old_plan.model_copy(update={"source": nav_source}) == new_plan:
                continue
            for column, what in HISTORY.items():
                before, after = getattr(old_plan, column), getattr(new_plan, column)
                changed(owner[code], what, before, after, nav_source)
        plans[code] = new_plan

    kept_categories = []
    for row in rows_or_empty("scheme_categories", folder):
        now = categories.get((row.scheme_id, row.category))
        if row.end is None and now and now.amfi_label != row.amfi_label:
            changed(row.scheme_id, "category label", row.amfi_label, now.amfi_label, now.source)
            row = row.model_copy(update={"amfi_label": now.amfi_label, "source": now.source})
        kept_categories.append(row)
    links = carry(known_links, plan_links, today, lambda r: (r.scheme_id, r.amfi_code))
    limit_endings(known_links, links, many_ended)
    return {
        "fund_houses": sorted(houses.values(), key=lambda r: r.name.lower()),
        "schemes": sorted(
            known.rows.values(), key=lambda r: [int(part) for part in r.scheme_id[3:].split("-")]
        ),
        "scheme_plans": sorted(plans.values(), key=lambda r: int(r.amfi_code)),
        "scheme_houses": carry(
            rows_or_empty("scheme_houses", folder),
            offers,
            today,
            lambda r: (r.fund_house, r.scheme_id),
        ),
        "scheme_categories": carry(
            kept_categories, categories, today, lambda r: (r.scheme_id, r.category)
        ),
        "scheme_plan_links": links,
        "scheme_history": history,
    }


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", text.lower())


def fund_categories(
    labels: list[CategoryLabelRow], rules: dict[str, str], day: str, raw: str
) -> list[FundCategoryRow]:
    """One row for each category in fund_category_labels.csv, with SEBI's rule.

    AMFI's wordings for the current rules start with "Equity Schemes", the older ones with "Equity
    Scheme". Only a category that has just an older wording may be missing from the circular.
    """
    current = {row.category for row in labels if row.amfi_label.startswith("Equity Schemes")}
    result = []
    for name in sorted({row.category for row in labels}):
        found = [
            rule for title, rule in rules.items() if _letters(title).startswith(_letters(name))
        ]
        if len(found) != (1 if name in current else 0):
            raise GraphError(f"{name!r} matches {len(found)} categories in {SEBI_FILE}")
        result.append(
            FundCategoryRow(
                name=name,
                asset_class="Equity",
                mandate_rule=found[0] if found else None,
                as_of=day,
                source=f"{raw}/{SEBI_FILE}",
                note=None
                if found
                else "An older AMFI category that is not in SEBI's circular: no rule here.",
            )
        )
    return result


def manifest_rows(
    folder: Path,
    facts: dict[str, tuple[str, int, str | None]],
    official: dict[str, tuple[str, str]] = OFFICIAL,
) -> list[RawFileRow]:
    result = []
    for name, (as_of, rows, note) in facts.items():
        path = folder / name
        url, publisher = official[name]
        saved = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        result.append(
            RawFileRow(
                file=f"{folder.name}/{name}",
                url=url,
                publisher=publisher,
                as_of=as_of,
                downloaded_at=saved.isoformat(timespec="seconds"),
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                rows=rows,
                note=note,
            )
        )
    return result


def add_to_manifest(old: list[RawFileRow], new: list[RawFileRow]) -> list[RawFileRow]:
    rows = {row.file: row for row in old}
    for row in new:
        if row.file in rows and rows[row.file].sha256 != row.sha256:
            raise GraphError(f"raw/{row.file} is no longer the file described in raw_manifest.csv")
        # The file is the same, but it may be used for more schemes than before.
        kept = rows.get(row.file, row)
        rows[row.file] = kept.model_copy(update={"rows": row.rows, "note": row.note})
    return sorted(rows.values(), key=lambda row: row.file)


def check_together(result: dict[str, list[Any]], folder: Path) -> None:
    """Reads the new files as load.py would, before any of them replaces an old one."""
    with tempfile.TemporaryDirectory() as temporary:
        trial = Path(temporary)
        shutil.copytree(folder, trial, dirs_exist_ok=True)
        for name, rows in result.items():
            write_rows(name, rows, trial)
        read_source(trial, FUNDS)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", required=True, help="the folder in raw/, such as 2026-12-30")
    parser.add_argument("--apply", action="store_true", help="write the changes to source/")
    parser.add_argument("--many-ended", action="store_true", help="many plans really did end")
    options = parser.parse_args()
    folder = FUND_RAW / options.raw
    day = date.fromisoformat(options.raw).isoformat()
    for name, (url, _) in OFFICIAL.items():
        if not (folder / name).is_file():
            raise GraphError(f"save {url}\nas {folder / name}\nand run this again")
    manifest = rows_or_empty("raw_manifest", FUND_SOURCE)
    if newer := [row.file for row in manifest if row.file.split("/")[0] > options.raw]:
        raise GraphError(f"source/ already uses {newer[0]}, which is newer than {options.raw}")
    navs = parse_nav((folder / NAV_FILE).read_bytes())
    schemes = parse_schemes((folder / SCHEME_FILE).read_bytes())
    circular, rules = parse_categories(folder / SEBI_FILE)
    selection = select(navs, schemes, day)
    result = refresh(selection, FUND_SOURCE, day, options.raw, options.many_ended)
    result["fund_categories"] = fund_categories(
        read_rows("fund_category_labels", FUND_SOURCE), rules, circular, options.raw
    )
    newest = max(row.day for row in navs.values()).isoformat()
    undated = "The file states no date: this is the download day."
    new = manifest_rows(
        folder,
        {
            NAV_FILE: (newest, len(navs), None),
            SCHEME_FILE: (day, len(schemes), undated),
            SEBI_FILE: (circular, len(rules), "Rows are the equity categories."),
        },
    )
    result["raw_manifest"] = add_to_manifest(manifest, new)
    waiting = sum(bool(found.unclear) for found in selection.plans.values())
    print(
        f"{len(schemes)} plans in AMFI's file: {len(selection.plans) - waiting} clear, "
        f"{waiting} waiting for review, {len(selection.skipped)} skipped"
    )
    for name, rows in result.items():
        before = rows_or_empty(name, FUND_SOURCE)
        fresh = sum(row not in before for row in rows)
        print(f"{name}: {len(rows)} rows, {fresh} new or changed")
    check_together(result, FUND_SOURCE)
    if not options.apply:
        print("\nNothing written. Run again with --apply to update the source files.")
        return 0
    for name, rows in result.items():
        write_rows(name, rows, FUND_SOURCE)
    print("\nSource files updated. Review them, then run load.py and verify.py.")
    return 0


if __name__ == "__main__":
    cli(main)
