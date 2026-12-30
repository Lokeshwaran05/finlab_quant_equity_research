"""Fixed wording rules: what a filing or news item says, sector-wide news, and headline names.

No model reads anything here. A summary states only what the words show, never how big it is.
"""

from __future__ import annotations

import re


def _pattern(expression: str) -> re.Pattern[str]:
    return re.compile(expression, re.IGNORECASE)


# Official names and boilerplate that contain the words of a rule without being that event.
_BOILERPLATE = _pattern(
    r"substantial acquisition of shares and takeovers|"
    r"granting\s*/\s*withdrawal[^|]{0,120}?regulatory approvals|"
    r"(unclaimed|unpaid)[^.|]{0,20}dividend|whistle[- ]?blower (policy|mechanism)|"
    r"(interest|dividend)\s*/\s*(dividend|principal)[^.|]{0,40}obligations?"
)
_RELIEF = _pattern(
    r"set aside|quash|in (its |our )?favou?r|dropped|waived|relief|nil demand|refund"
)
_ADVERSE_ORDER = _pattern(r"penalt|tax demand|demand (order|notice)|show[- ]cause|gst demand")
_DENIAL = _pattern(
    r"\b(rules? out|ruled out|denies|denied|deny|calls? off|called off|scraps|scrapped|"
    r"no plans?|not considering)\b"
)
# A board that will only consider something has not decided it.
_TO_CONSIDER = r"\b(to|will|shall) (\w+[- ]){0,2}consider\b[^|]{0,200}?"
_SENIOR_ROLE = (
    r"(chief executive|chief financial|\bceo\b|\bcfo\b|managing director|statutory auditor)"
)
_PRODUCT = (
    r"(car|suv|vehicle|scooter|motorcycle|bike|truck|bus|ev|model|variant|product|drug|tablet|"
    r"injection|platform|smartphone|brand|range|solution|service)s?\b"
)
_SPACE = r"(satellite|rocket|space mission|launch vehicle|PSLV|GSLV|LVM3|SSLV)"

DIVIDEND = "Declared or recommended a dividend."
SPECIAL_DIVIDEND = "Declared or recommended a special dividend."
BUYBACK = "Announced a buyback."
DIVIDEND_DUE = "The board is due to consider a dividend."
BUYBACK_DUE = "The board is due to consider a buyback."
EX_DIVIDEND = "A dividend has its ex-date coming up."
EX_SPECIAL_DIVIDEND = "A special dividend has its ex-date coming up."
EX_BUYBACK = "A buyback has its record date coming up."
MERGER = "Disclosed a merger or amalgamation."
ACQUISITION = "Disclosed an acquisition."
DEMERGER = "Disclosed a demerger."
DISPOSAL = "Disclosed a sale or disposal of a unit or subsidiary."
LAUNCH = "Mentions a product or vehicle launch."
SPACE_LAUNCH = "Mentions a satellite or rocket launch."
SPACE_FAILURE = "Mentions a failed or aborted space launch."
LICENCE = "Received a licence."
ORDER_WIN = "Received an order or contract."

# Dropped when the text is a denial: these are things a company says it will not do.
_DENIABLE = frozenset(
    {
        DIVIDEND, SPECIAL_DIVIDEND, BUYBACK, DIVIDEND_DUE, BUYBACK_DUE, MERGER, ACQUISITION,
        DEMERGER, DISPOSAL, LAUNCH,
    }
)  # fmt: skip

Rule = tuple[float, str, re.Pattern[str] | None, re.Pattern[str] | None]

# (score, what to say, pattern for the SUBJECT, pattern for the description)
_RULES: tuple[Rule, ...] = (
    (
        -0.8,
        "Disclosed a default on a payment.",
        _pattern(r"\bdefault"),
        _pattern(r"\bdefault(ed)? (in|on) (the )?(payment|repayment|interest|principal)"),
    ),
    (
        -0.7,
        "Mentions fraud, a raid or a search by authorities.",
        _pattern(r"fraud"),
        _pattern(r"\bfraud\b|\braid(s|ed)?\b|search and seizure|forensic audit"),
    ),
    (
        -0.6,
        "Mentions insolvency proceedings.",
        None,
        _pattern(r"insolvency (petition|proceeding|resolution)|\bCIRP\b"),
    ),
    (
        -0.6,
        "Mentions a whistleblower complaint or allegation.",
        None,
        _pattern(
            r"whistle[- ]?blower(['\u2019]s)?[^.|]{0,80}(complaint|alleg|letter|claim|flag)|"
            r"(complaint|allegation)s?[^.|]{0,60}whistle[- ]?blower"
        ),
    ),
    (
        -0.6,
        "A licence or approval was suspended, cancelled or withdrawn.",
        None,
        _pattern(
            r"\b(suspension|suspends|suspended|cancellation|cancels|cancelled|revocation|revokes|"
            r"revoked|withdrawal|withdraws|withdrawn)\b[^.|]{0,60}\b(licen[cs]e|certificate of "
            r"registration|regulatory approval)|\b(licen[cs]e|certificate of registration)\b"
            r"[^.|]{0,60}\b(suspended|cancelled|revoked|withdrawn)"
        ),
    ),
    (
        -0.35,
        "Disclosed an order, penalty or tax demand; its size was not judged.",
        _pattern(r"orders? passed"),
        _ADVERSE_ORDER,
    ),
    (
        -0.4,
        "A regulator order, ban or restriction is mentioned; its effect was not judged.",
        None,
        _pattern(
            r"\b(sebi|rbi|cci|usfda|us fda|irdai|trai|nclt)\b[^.|]{0,60}\b(bans?|banned|bars|"
            r"barred|debars?|debarred|restrains?|restrained|restricts?|restrictions?|prohibits?|"
            r"prohibited|warning letter|import alert)\b|\b(banned|barred|debarred|restrained) by "
            r"(the )?(sebi|rbi|cci|irdai|trai)\b|\border in the matter of\b"
        ),
    ),
    (
        -0.45,
        "A chief executive, finance chief, managing director or auditor resigned.",
        None,
        _pattern(rf"resign[^|]{{0,100}}{_SENIOR_ROLE}|{_SENIOR_ROLE}[^|]{{0,100}}resign"),
    ),
    (
        -0.45,
        "Mentions a strike, shutdown, fire or accident at operations.",
        _pattern(r"\b(strikes?|lock[- ]?outs?)\b|disruption of operations"),
        _pattern(
            r"\b(workers?|employees?|labour|union)\b[^.|]{0,40}\bstrike\b|\bstrike at\b|"
            r"\b(plant|factory|refinery|mine|manufacturing (unit|facility))\b[^.|]{0,50}\b"
            r"(shut ?down|shutdown|halted|halts|closure|fire|explosion|blast)\b|"
            r"\b(fire|explosion|blast)\b[^.|]{0,40}\b(at|in)\b[^.|]{0,40}\b(plant|factory|"
            r"refinery|mine|unit|facility|warehouse)\b"
        ),
    ),
    (
        -0.35,
        "Reports a promoter selling or pledging shares.",
        None,
        _pattern(
            r"\bpromoters?\b[^.|]{0,80}\b(sells?|sold|to sell|offloads?|offloaded|pledges|"
            r"pledged|stake sale)\b|\b(creation of pledge|pledged)\b[^.|]{0,80}\bby (the )?"
            r"promoters?\b"
        ),
    ),
    (
        -0.5,
        "A credit rating was downgraded.",
        None,
        _pattern(r"rating[^.|]{0,80}downgrad|downgrad[^.|]{0,80}rating"),
    ),
    (
        0.4,
        "A credit rating was upgraded.",
        None,
        _pattern(r"rating[^.|]{0,80}\bupgrad|\bupgrad[^.|]{0,80}rating"),
    ),
    (
        0.5,
        ORDER_WIN,
        _pattern(r"(bagging|receiving|awarding)\b.*(order|contract)"),
        _pattern(
            r"\b(bagged|bags|won|wins|secured|secures)\b[^.|]{0,80}\b(order|contract|project)s?\b"
            r"|\bletter of award\b|\border win"
        ),
    ),
    (0.35, "Announced added capacity.", _pattern(r"capacity addition"), None),
    (
        0.35,
        "Received a regulatory approval.",
        None,
        _pattern(
            r"\b(received|receives|granted|secured|gets|wins)\b[^.|]{0,60}\b(usfda|u\.s\. fda|"
            r"us fda|cdsco|dcgi|regulatory|rbi|sebi|cci|irdai|final|tentative)\b[^.|]{0,40}\b"
            r"(approval|nod)\b|\bapproval\b[^.|]{0,30}\bfrom (the )?(usfda|us fda|cdsco|dcgi|"
            r"rbi|irdai)\b"
        ),
    ),
    (
        0.3,
        LICENCE,
        None,
        _pattern(
            r"\b(grant|granted|granting|received|receives|gets|secures)\b[^.|]{0,60}\blicen[cs]e\b"
            r"|\blicen[cs]e\b[^.|]{0,30}\bgranted\b"
        ),
    ),
    (
        0.45,
        BUYBACK,
        None,
        _pattern(
            r"\b(approves?|approved|announces?|announced)\b[^|]{0,80}?\bbuy[- ]?back\b|"
            r"\bbuy[- ]?back\b[^.|]{0,40}\b(approved|announced)\b"
        ),
    ),
    (0.35, BUYBACK_DUE, None, _pattern(_TO_CONSIDER + r"\bbuy[- ]?back\b")),
    (
        0.3,
        SPECIAL_DIVIDEND,
        None,
        _pattern(
            r"\b(declares?|declared|recommends?|recommended|approves?|approved|announces?|"
            r"announced)\b[^|]{0,80}?\bspecial (interim |final )?dividend\b"
        ),
    ),
    (
        0.25,
        DIVIDEND,
        None,
        _pattern(
            r"\b(declares?|declared|recommends?|recommended|approves?|approved|announces?|"
            r"announced)\b[^|]{0,80}?\bdividend\b|\bdividend\b[^.|]{0,40}\b(declared|"
            r"recommended|approved)\b"
        ),
    ),
    (0.25, DIVIDEND_DUE, None, _pattern(_TO_CONSIDER + r"\bdividend\b")),
    # NSE's corporate action feed: "PURPOSE:INTERIM DIVIDEND - RS 3 PER SHARE".
    (0.3, EX_SPECIAL_DIVIDEND, None, _pattern(r"PURPOSE:[^|]*\bspecial[^|]*dividend")),
    (0.25, EX_DIVIDEND, None, _pattern(r"PURPOSE:[^|]*dividend")),
    (0.35, EX_BUYBACK, None, _pattern(r"PURPOSE:[^|]*buy ?back")),
    (
        0.3,
        MERGER,
        _pattern(r"amalgamation|\bmerger"),
        _pattern(
            r"\bscheme of (amalgamation|merger)\b|\bmerger (with|of)\b|\bto merge (with|into)\b|"
            r"\bapprov\w*\b[^.|]{0,60}\b(merger|amalgamation)\b"
        ),
    ),
    (
        0.3,
        ACQUISITION,
        _pattern(r"^acquisition(?! of .to be)"),
        _pattern(r"\b(to acquire|acquires|agreement to acquire|acquisition of)\b"),
    ),
    (0.3, DEMERGER, _pattern(r"demerger"), _pattern(r"\bdemerger\b|\bto demerge\b")),
    (0.25, DISPOSAL, _pattern(r"^sale or disposal"), None),
    (
        0.3,
        LAUNCH,
        None,
        _pattern(
            r"\b(launches|launched|unveils|unveiled|rolls out|rolled out|to launch)\b"
            rf"[^.|]{{0,80}}\b{_PRODUCT}"
        ),
    ),
    (
        0.35,
        SPACE_LAUNCH,
        None,
        _pattern(
            rf"\b{_SPACE}\b[^.|]{{0,100}}\blaunch|\blaunch\w*\b[^.|]{{0,80}}\b(satellite|rocket)"
        ),
    ),
    (
        -0.4,
        SPACE_FAILURE,
        None,
        _pattern(
            rf"\b{_SPACE}\b[^.|]{{0,80}}\b(fail\w*|anomaly|abort\w*)|"
            rf"\b(failed|aborted)\b[^.|]{{0,40}}\b{_SPACE}"
        ),
    ),
    (
        0.3,
        "Reports growth.",
        None,
        _pattern(
            r"\b(revenue|sales|profit|volumes?|disbursements?|production)\b[^.|]{0,50}"
            r"\b(grew|growth|increased?|rose|up by)\b|record (high|quarterly|monthly)"
        ),
    ),
    (
        -0.3,
        "Reports a decline.",
        None,
        _pattern(
            r"\b(revenue|sales|profit|volumes?|disbursements?|production)\b[^.|]{0,50}"
            r"\b(declined?|fell|decreased?|dropped|down by)\b"
        ),
    ),
)


def score_filing(subject: str, description: str) -> dict[str, float]:
    """What one filing or news item says: {sentence: score}. Unknown wording gives nothing."""
    description = _BOILERPLATE.sub(" ", description)
    found: dict[str, float] = {}
    for score, says, in_subject, in_description in _RULES:
        if (in_subject and in_subject.search(subject)) or (
            in_description and in_description.search(description)
        ):
            found[says] = score
    if BUYBACK_DUE in found:
        found.pop(BUYBACK, None)
    if DIVIDEND_DUE in found:
        found.pop(DIVIDEND, None)
        found.pop(SPECIAL_DIVIDEND, None)
    if SPECIAL_DIVIDEND in found:
        found.pop(DIVIDEND, None)
    if EX_SPECIAL_DIVIDEND in found:
        found.pop(EX_DIVIDEND, None)
    if SPACE_FAILURE in found:
        found.pop(SPACE_LAUNCH, None)
    if SPACE_LAUNCH in found or SPACE_FAILURE in found:
        found.pop(LAUNCH, None)
    if _DENIAL.search(description):
        found = {k: v for k, v in found.items() if k not in _DENIABLE}
    if _RELIEF.search(description):
        found = {k: v for k, v in found.items() if "tax demand" not in k}
    if _ADVERSE_ORDER.search(description):  # a demand "order" is not a customer's order
        found.pop(ORDER_WIN, None)
    return found


# ------------------------------------------------------------------ sector news
#
# A government or RBI release rarely names companies. It is attached to a sector only when its
# title has both a sector word and a clear decision (a scheme, a duty or tax change, a ban). The
# score is the smallest that still counts, below nearly every company event, and the pipeline
# caps how many stocks one sector gets, so a broad release cannot flood Agent 2.

SECTOR_SCORE = 0.25
FINANCIALS = "Financial Services"
_SECTORS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (sector, _pattern(rf"\b({words})\b"))
    for sector, words in (
        (
            "Automobile and Auto Components",
            r"automobiles?|vehicles?|auto components?|two[- ]wheelers?|tyres?",
        ),
        ("Healthcare", r"pharma\w*|drugs?|medical devices?|medicines?"),
        ("Power", r"electricity|power sector|power transmission|power generation"),
        ("Oil, Gas & Consumable Fuels", r"crude|petroleum|petrol|diesel|natural gas|coal|ethanol"),
        (
            "Capital Goods",
            r"capital goods|defence equipment|defence manufacturing|electrical equipment|"
            r"solar (modules?|cells?)",
        ),
        ("Metals & Mining", r"steel|alumini?um|copper|minerals?|mining"),
        ("Chemicals", r"chemicals?|fertili[sz]ers?"),
        ("Fast Moving Consumer Goods", r"food processing|edible oils?|sugar"),
        ("Telecommunication", r"telecom\w*|spectrum"),
        ("Textiles", r"textiles?|apparel"),
        ("Consumer Durables", r"white goods|air conditioners?"),
        ("Construction Materials", r"cement"),
        ("Realty", r"real estate|affordable housing"),
    )
)  # fmt: skip
_DECIDES = r"(imposes?|imposed|notifies|notified|extends?|extended|levies|levied)"
_UP = r"(hikes?|hiked|raises?|raised|increases?|increased|imposes?|imposed|levies|levied)"
_DOWN = r"(cuts?|reduces?|reduced|reduction|removes?|removed|exempts?|exempted|abolish\w*|scraps?)"


def _either(verb: str, noun: str) -> re.Pattern[str]:
    return _pattern(rf"\b{verb}\b[^.]{{0,60}}\b{noun}\b|\b{noun}\b[^.]{{0,60}}\b{verb}\b")


# First match wins: (pattern, direction, what was decided). Direction is for the Indian maker.
_DECISIONS: tuple[tuple[re.Pattern[str], int, str], ...] = (
    (_either(_DECIDES, r"(anti[- ]dumping|safeguard) duty"), 1, "a trade-protection duty"),
    (_either(r"(lifts?|lifted|revokes?|revoked)", "ban"), 1, "lifting a ban"),
    (_either(r"(bans?|banned|prohibit\w*)", r"imports?"), 1, "a ban on imports"),
    (_pattern(r"\b(bans|banned|prohibits|prohibited|imposes ban|ban on)\b"), -1, "a ban"),
    (_either(_UP, r"(export duty|windfall tax)"), -1, "a higher export duty or windfall tax"),
    (_either(_DOWN, r"(export duty|windfall tax)"), 1, "a lower export duty or windfall tax"),
    (_either(_UP, r"(import|customs) duty"), 1, "a higher import duty"),
    (_either(_DOWN, r"(import|customs) duty"), -1, "a lower import duty"),
    (_either(_UP, r"(GST|excise duty)"), -1, "a higher tax rate"),
    (_either(_DOWN, r"(GST|excise duty)"), 1, "a lower tax rate"),
    (
        _either(
            r"(approves?|approved|notifies|notified|launches|launched|announces|announced|clears)",
            r"(scheme|PLI|incentives?|subsidy|subsidies)",
        ),
        1,
        "a support scheme",
    ),
)
_REPO_DOWN = _pattern(
    r"\b(reduce|cut|lower)\w*\b[^.]{0,30}\brepo rate\b|"
    r"\brepo rate\b[^.]{0,40}\b(reduced|cut|lowered)\b"
)
_REPO_UP = _pattern(
    r"\b(increase|raise|hike)\w*\b[^.]{0,30}\brepo rate\b|"
    r"\brepo rate\b[^.]{0,40}\b(increased|raised|hiked)\b"
)


def sector_news(publisher: str, title: str, body: str) -> list[tuple[str, float, str]]:
    """[(sector, score, sentence)] for an official release that clearly concerns a sector."""
    if publisher == "RBI":
        text = f"{title}. {body}"
        for pattern, sign, what in ((_REPO_DOWN, 1, "cut"), (_REPO_UP, -1, "raised")):
            if pattern.search(text):
                says = (
                    f"Sector news: RBI {what} the repo rate; "
                    "the effect on this lender was not judged."
                )
                return [(FINANCIALS, sign * SECTOR_SCORE, says)]
    # PIB prints answers to Parliament questions in capitals: they restate old decisions.
    if title.isupper():
        return []
    for pattern, sign, what in _DECISIONS:
        if pattern.search(title):
            says = (
                f"Sector news: {publisher} reports {what}; "
                "the effect on this company was not judged."
            )
            return [
                (sector, sign * SECTOR_SCORE, says)
                for sector, words in _SECTORS
                if words.search(title)
            ]
    return []


# ------------------------------------------------------------------ names in headlines
#
# Papers use short names. Only these are accepted beyond the company's full name: each is one
# company's own brand or symbol and not an ordinary word. Matching is case-sensitive, so "SAIL"
# is not "sail". "Reliance", "Titan", "Trent", "ITC" (also input tax credit), "L&T" and "Adani"
# are left out on purpose.
ALIASES: dict[str, tuple[str, ...]] = {
    "ASIANPAINT": ("Asian Paints",),
    "BHARTIARTL": ("Airtel",),
    "BHEL": ("BHEL",),
    "BIOCON": ("Biocon",),
    "BPCL": ("BPCL",),
    "CIPLA": ("Cipla",),
    "COFORGE": ("Coforge",),
    "DABUR": ("Dabur",),
    "DRREDDY": ("Dr Reddy's", "Dr. Reddy's"),
    "ETERNAL": ("Zomato",),
    "GAIL": ("GAIL",),
    "HAVELLS": ("Havells",),
    "HCLTECH": ("HCLTech", "HCL Tech"),
    "HINDPETRO": ("HPCL",),
    "HINDUNILVR": ("HUL",),
    "INDIGO": ("IndiGo",),
    "INFY": ("Infosys",),
    "IOC": ("IndianOil",),
    "LUPIN": ("Lupin",),
    "M&M": ("M&M", "Mahindra & Mahindra"),
    "MARICO": ("Marico",),
    "MARUTI": ("Maruti Suzuki",),
    "MPHASIS": ("Mphasis",),
    "NTPC": ("NTPC",),
    "NYKAA": ("Nykaa",),
    "ONGC": ("ONGC",),
    "PAYTM": ("Paytm",),
    "POWERGRID": ("Power Grid Corporation", "Power Grid Corp"),
    "SAIL": ("SAIL",),
    "SBIN": ("SBI",),
    "SUNPHARMA": ("Sun Pharma",),
    "SWIGGY": ("Swiggy",),
    "TCS": ("TCS",),
    "VOLTAS": ("Voltas",),
    "WIPRO": ("Wipro",),
}
# Other listed companies whose names begin like an alias or a full name above.
OTHER_COMPANIES = _pattern(
    r"\b(SBI (Life|Cards?|Mutual Fund|MF|Funds?)|IndiGo Paints|Indigo Paints|NTPC Green|"
    r"Airtel Africa|Wipro Enterprises)\b"
)
# Full names that are also ordinary phrases: a headline must add "Limited".
GENERIC_NAMES = frozenset(
    {"indian bank", "central bank of india", "oil india", "indian hotels", "global health"}
)
# Headlines about the market or a share price, not about something a company did.
ROUNDUP = _pattern(
    r"\bstocks? to (watch|buy|sell)\b|buzzing stocks|market wrap|closing bell|opening bell|"
    r"share price (today|live)|\bsensex\b|\bnifty\b|leads (gainers|losers)|"
    r"(straight|consecutive) session|52[- ]week (high|low)"
)
