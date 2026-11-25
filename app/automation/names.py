"""Tidy company and role names, and tell the company from a job link.

Pages give names with noise around them: "Acme Robotics, Inc.", "Senior Data
Engineer - Remote (US) | R-12345", "Globex Corporation | Careers". What a resume,
a file name and the Saved Jobs list need is "Acme Robotics" and "Senior Data
Engineer". `tidy_company` and `tidy_role` take off legal suffixes, work-place
notes (Remote, Hybrid, a location), requisition numbers and site names, and
keep long values short. They only ever remove trailing or bracketed parts, so a
role like "Software Engineer - Backend" keeps its specialty.

`company_from_url` reads the hiring company out of a job link: the board name in
an applicant tracking system's address (boards.greenhouse.io/<company>,
jobs.lever.co/<company>, <company>.wd5.myworkdayjobs.com...), or the company's
own careers site (careers.acme.com). It works when the page itself cannot be
read (a sign-in wall, a bot check), and it helps outvote a wrong reading.

The same rules exist for the web app and the extension in
packages/shared/src/job-names.ts; keep the two in step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

MAX_COMPANY_CHARS = 60
MAX_ROLE_CHARS = 90

_SPACE = re.compile(r"\s+")
# " - ", " – ", " — ", " | ", " · ", " • ", " / " between two parts of a name.
_SEPARATOR = re.compile(r"\s+[-–—|·•/]\s+|\s*[|·•]\s*")
_BRACKETED = re.compile(r"\s*[(\[]([^()\[\]]*)[)\]]")

_REMOTE = re.compile(
    r"^(?:(?:fully|100%|us|usa|u\.s\.|global|worldwide)\s+)?(?:remote|hybrid|on[- ]?site|onsite|in[- ]office|"
    r"work from home|wfh|anywhere|flexible|telecommute|virtual|field[- ]based|home[- ]based)\b",
    re.IGNORECASE,
)
_REMOTE_ANYWHERE = re.compile(
    r"\b(?:remote|hybrid|on[- ]?site|onsite|in[- ]office|work from home|wfh|telecommute)\b", re.IGNORECASE
)
_PLACES = (
    "usa|us|u\\.s\\.|u\\.s\\.a\\.|united states(?: of america)?|america|north america|canada|uk|u\\.k\\.|"
    "united kingdom|england|ireland|india|germany|france|spain|netherlands|poland|portugal|europe|eu|emea|apac|"
    "latam|amer|americas|mexico|brazil|australia|singapore|japan|israel|nationwide|multiple locations|"
    "various locations|new york|nyc|san francisco|sf|bay area|seattle|austin|boston|chicago|los angeles|la|"
    "denver|atlanta|dallas|houston|washington|dc|remote first|remote-first|contract|full[- ]time|part[- ]time|"
    "temporary|temp|internship|w2|1099|c2c|contract to hire|contract-to-hire|permanent"
)
_PLACE = re.compile(rf"^(?:{_PLACES})$", re.IGNORECASE)
# "Austin, TX", "New York, NY 10001", "Toronto, ON", "London, UK"
_CITY_STATE = re.compile(r"^[A-Za-z .'-]{2,40},\s*[A-Z]{2}(?:\s+\d{5})?(?:,\s*[A-Za-z .]{2,30})?$")
_REQUISITION = re.compile(
    r"^(?:#\s*\d[\w-]*|(?:req(?:uisition)?|job|position)?\s*(?:id|no\.?|number|#)?\s*[:#]?\s*"
    r"(?:[A-Z]{1,4}[-_]?)?\d{3,}[\w-]*|\d{3,}|jr\d+|r\d{4,}|req\d+)$",
    re.IGNORECASE,
)
_GENDER_NOTE = re.compile(r"^(?:[mwfdx]\s*/\s*[mwfdx](?:\s*/\s*[mwfdx])?|all genders|w/m/d|m/w/d|f/m/d|h/f)$", re.I)
_SITE_WORDS = re.compile(r"^(?:careers?|jobs?|job board|hiring|we'?re hiring|join us|apply|careers? page|home)$", re.I)

_LEGAL_SUFFIX = re.compile(
    r"(?:,?\s+|,)(?:inc\.?|incorporated|llc\.?|l\.l\.c\.?|ltd\.?|limited|corp\.?|corporation|co\.|gmbh|plc|"
    r"l\.?p\.?|llp|pbc|s\.?a\.?|ag|n\.?v\.?|b\.?v\.?|pte\.?\s*ltd\.?|pty\.?\s*ltd\.?|pvt\.?\s*ltd\.?|"
    r"private limited|s\.?r\.?l\.?|oy|ab|as|sas|s\.a\.s\.)$",
    re.IGNORECASE,
)
_COMPANY_TAIL = re.compile(r"\s+(?:careers?|jobs?|hiring|logo|job board)$", re.IGNORECASE)


def _clean(text: str | None) -> str:
    return _SPACE.sub(" ", (text or "").replace(" ", " ")).strip(" \t-–—|·•,:;")


def _is_noise(part: str) -> bool:
    """A trailing part of a name that is not the name: where, how, or a reference number."""
    text = part.strip(" .,:;")
    if not text:
        return True
    return bool(
        _REMOTE.match(text)
        or _PLACE.match(text)
        or _CITY_STATE.match(text)
        or _REQUISITION.match(text)
        or _GENDER_NOTE.match(text)
        or _SITE_WORDS.match(text)
        or (_REMOTE_ANYWHERE.search(text) and len(text) <= 40)
    )


def _drop_brackets(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        inner = match.group(1)
        if _is_noise(inner):
            return ""
        parts = [piece for piece in re.split(r"[,/;]|\s+-\s+", inner) if piece.strip()]
        return "" if not parts or all(_is_noise(piece) for piece in parts) else match.group(0)

    previous = None
    while previous != text:
        previous, text = text, _BRACKETED.sub(replace, text)
    return text


_TRAILING_REQ = re.compile(
    r"\s+(?:#\s*\d[\w-]*|(?:req(?:uisition)?|job)\s*(?:id|#|no\.?)?\s*[:#]?\s*[\w-]*\d[\w-]*)$", re.I
)


def _drop_trailing_parts(text: str) -> str:
    """Remove trailing " - Remote", " | R-12345", ", Austin, TX"... while something is left."""
    text = _TRAILING_REQ.sub("", text).strip() or text
    parts = _SEPARATOR.split(text)
    while len(parts) > 1 and _is_noise(parts[-1]):
        parts.pop()
    text = parts[0] if len(parts) == 1 else _rejoin(text, parts)
    # ", Remote" / ", Austin, TX" at the end, after a comma.
    while True:
        head, comma, tail = text.rpartition(",")
        if not comma or not head.strip() or not _is_noise(tail):
            break
        if _CITY_STATE.match(f"{head.rpartition(',')[2].strip()},{tail}") and "," in head:
            head = head.rpartition(",")[0]
        text = head.strip()
    return text


def _rejoin(original: str, parts: list[str]) -> str:
    """The original text up to the end of the last part kept (keeps its own separators)."""
    end = 0
    for part in parts:
        end = original.index(part, end) + len(part)
    return original[:end]


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    first = _SEPARATOR.split(text)[0].strip()
    if 2 <= len(first) <= limit:
        return first
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,-–—|") or text[:limit]


def tidy_company(value: str | None) -> str:
    """'Acme Robotics, Inc. | Careers' -> 'Acme Robotics'. Empty in, empty out."""
    text = _clean(value)
    if not text:
        return ""
    text = re.sub(r"^(?:at|@)\s+", "", text, flags=re.IGNORECASE)
    text = _drop_brackets(text)
    text = _drop_trailing_parts(text)
    for _ in range(3):
        before = text
        text = _COMPANY_TAIL.sub("", text).strip(" ,")
        stripped = _LEGAL_SUFFIX.sub("", text).strip(" ,")
        if stripped and len(stripped) >= 2:
            text = stripped
        if text == before:
            break
    return _shorten(_clean(text), MAX_COMPANY_CHARS)


def tidy_role(value: str | None, company: str | None = None) -> str:
    """'Senior Data Engineer - Remote (US) | R-12345' -> 'Senior Data Engineer'."""
    text = _clean(value)
    if not text:
        return ""
    text = re.sub(r"^(?:job application for|apply for|job:|position:|role:)\s+", "", text, flags=re.IGNORECASE)
    name = tidy_company(company) if company else ""
    if name:
        # "Data Engineer at Acme" / "Data Engineer - Acme Inc."
        pattern = re.escape(name).replace(r"\ ", r"\s+")
        text = re.sub(rf"\s*(?:\bat\b|@|[-–—|·,])\s*{pattern}\b.*$", "", text, flags=re.IGNORECASE).strip() or text
    text = _drop_brackets(text)
    text = _drop_trailing_parts(text)
    return _shorten(_clean(text), MAX_ROLE_CHARS)


# ---------------------------------------------------------------------------
# The company from the link
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UrlCompany:
    name: str
    #: How sure: an ATS board slug names the employer; a careers sub-domain usually does.
    trust: float
    #: Where it came from, for the log ("greenhouse", "careers-site"...).
    origin: str


#: Hosts that list other companies' jobs: their own name is never the employer.
_BOARDS = frozenset(
    {
        "linkedin", "indeed", "glassdoor", "ziprecruiter", "monster", "dice", "simplyhired", "careerbuilder",
        "jobright", "hiring", "hiringcafe", "builtin", "builtinnyc", "builtinsf", "wellfound", "angel", "otta",
        "welcometothejungle", "simplify", "levels", "google", "bing", "jobs", "career", "careers", "remoteok",
        "weworkremotely", "remotive", "flexjobs", "workingnomads", "themuse", "handshake", "talent", "adzuna",
        "jooble", "lensa", "jobgether", "ycombinator", "workatastartup", "himalayas", "jobicy", "remote",
        "greenhouse", "lever", "ashbyhq", "myworkdayjobs", "workday", "smartrecruiters", "icims", "workable",
        "bamboohr", "breezy", "recruitee", "jobvite", "rippling", "teamtailor", "personio", "jazzhr",
        "applytojob", "paylocity", "dayforcehcm", "ultipro", "ukg", "successfactors", "taleo", "oraclecloud",
        "adp", "paycom", "pinpointhq", "dover", "gem", "trinethire", "comeet", "eightfold", "phenompeople",
        "avature", "brassring", "jobs2web", "silkroad", "clearcompany", "hirebridge", "isolvedhire",
        "zohorecruit", "freshteam", "polymer", "notion", "github", "medium", "wikipedia",
    }
)  # fmt: skip

_SLUG_STOP = frozenset({"jobs", "job", "careers", "career", "en", "en-us", "us", "apply", "o", "embed", "positions"})
_GENERIC_SUBDOMAINS = frozenset({"www", "careers", "career", "jobs", "job", "apply", "work", "join", "talent", "hire"})
_TWO_PART_SUFFIXES = frozenset({"co.uk", "com.au", "co.in", "co.jp", "com.br", "co.nz", "com.sg", "co.za", "com.mx"})


def _pretty(slug: str) -> str:
    text = unquote(slug).strip()
    text = re.sub(r"(?i)[-_]?(?:careers?|jobs?|hiring|inc|llc|corp)$", "", text) or text
    words = [word for word in re.split(r"[-_.+\s]+", text) if word]
    if not words:
        return ""
    if len(words) == 1 and words[0].isupper() and len(words[0]) <= 5:
        return words[0]  # "IBM", "NASA"
    pretty = " ".join(
        word.upper()
        if len(word) <= 2 and len(words) > 1
        else word
        if (word.isupper() and len(word) <= 4)
        else word[:1].upper() + word[1:]
        for word in words
    )
    return pretty if any(ch.isalpha() for ch in pretty) else ""


def _first_segment(path: str) -> str:
    for segment in path.split("/"):
        if segment and segment.lower() not in _SLUG_STOP:
            return segment
    return ""


def _registrable_label(host: str) -> str:
    """'careers.acme-robotics.co.uk' -> 'acme-robotics'."""
    labels = host.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in _TWO_PART_SUFFIXES:
        return labels[-3]
    return labels[-2] if len(labels) >= 2 else ""


def company_from_url(url: str | None) -> UrlCompany | None:
    """The hiring company a job link names, or None when the link does not tell."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower().removeprefix("www.")
    if parts.scheme not in ("http", "https") or not host:
        return None
    path = parts.path or ""
    labels = host.split(".")
    first = _first_segment(path)

    def board(name: str, origin: str, trust: float = 0.5) -> UrlCompany | None:
        pretty = _pretty(name)
        if not pretty or pretty.lower().replace(" ", "") in _BOARDS:
            return None
        return UrlCompany(pretty, trust, origin)

    # Path-named boards: the first path segment is the company.
    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io", "boards.eu.greenhouse.io",
                "job-boards.eu.greenhouse.io") and first:  # fmt: skip
        return board(first, "greenhouse")
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and first:
        return board(first, "lever")
    if host == "jobs.ashbyhq.com" and first:
        return board(first, "ashby")
    if host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com") and first:
        return board(first, "smartrecruiters")
    if host == "apply.workable.com" and first:
        return board(first, "workable")
    if host == "jobs.jobvite.com" and first:
        return board(first, "jobvite")
    if host in ("ats.rippling.com",) and first:
        return board(first, "rippling")
    if host == "app.dover.com" and "/apply/" in path:
        segments = [segment for segment in path.split("/") if segment]
        index = segments.index("apply") if "apply" in segments else -1
        if 0 <= index < len(segments) - 1:
            return board(segments[index + 1], "dover")
    if host in ("wellfound.com", "angel.co") and path.startswith("/company/"):
        return board(path.split("/")[2] if len(path.split("/")) > 2 else "", "wellfound", 0.45)
    if host.endswith("ycombinator.com") and path.startswith("/companies/"):
        return board(path.split("/")[2] if len(path.split("/")) > 2 else "", "ycombinator", 0.45)

    # Sub-domain-named boards: <company>.<ats>.
    sub_boards = {
        "myworkdayjobs.com": ("workday", 0.35),
        "myworkdaysite.com": ("workday", 0.35),
        "bamboohr.com": ("bamboohr", 0.5),
        "breezy.hr": ("breezy", 0.5),
        "recruitee.com": ("recruitee", 0.5),
        "teamtailor.com": ("teamtailor", 0.5),
        "applytojob.com": ("jazzhr", 0.45),
        "icims.com": ("icims", 0.4),
        "pinpointhq.com": ("pinpoint", 0.5),
        "freshteam.com": ("freshteam", 0.45),
        "zohorecruit.com": ("zoho", 0.4),
        "workable.com": ("workable", 0.5),
        "jobs.personio.de": ("personio", 0.5),
        "jobs.personio.com": ("personio", 0.5),
        "hire.trakstar.com": ("trakstar", 0.45),
        "catsone.com": ("cats", 0.4),
    }
    for suffix, (origin, trust) in sub_boards.items():
        if host.endswith("." + suffix):
            sub = host[: -len(suffix) - 1].split(".")[0]
            if origin == "workday" and len(labels) >= 4:
                sub = labels[0]  # nvidia.wd5.myworkdayjobs.com
            if origin == "icims":
                sub = re.sub(r"^(?:careers|jobs|external|uscareers|careers-|jobs-)-?", "", sub) or sub
            if sub and sub not in _GENERIC_SUBDOMAINS:
                return board(sub, origin, trust)
            return None
    if host.endswith(".greenhouse.io") or host.endswith(".lever.co") or host.endswith(".ashbyhq.com"):
        return None  # an ATS page without a board name in it

    # The company's own careers site: careers.acme.com, jobs.acme.com, acme.com/careers.
    name = _registrable_label(host)
    if not name or name in _BOARDS or len(name) < 2:
        return None
    if any(label in _BOARDS and label not in _GENERIC_SUBDOMAINS for label in labels[:-1]):
        return None
    sub_is_careers = len(labels) >= 3 and labels[0] in _GENERIC_SUBDOMAINS - {"www"}
    path_is_careers = bool(re.search(r"/(?:careers?|jobs?|job-openings|openings|positions|join-us|work-with-us)(?:/|$)",
                                     path, re.IGNORECASE))  # fmt: skip
    if sub_is_careers or path_is_careers:
        return board(name, "careers-site", 0.3)
    return None


def final_names(role: str | None, company: str | None, *urls: str | None) -> tuple[str, str]:
    """The role and company to save: tidied, and the company taken from a job link when the
    page gave none. Returns (role, company); either may be empty."""
    tidy = tidy_company(company)
    if not tidy:
        for url in urls:
            found = company_from_url(url)
            if found is not None:
                tidy = found.name
                break
    return tidy_role(role, tidy or company), tidy
