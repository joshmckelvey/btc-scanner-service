"""Business / account ownership matching.

Two signals, either is enough:
  1. The reader's semantic judgement from what is printed for that account (DBA lines, sole prop).
  2. A normalized fuzzy comparison that ignores punctuation, case, legal suffixes and small words.
A genuinely different entity fails both.
"""
from __future__ import annotations

import re

from rapidfuzz import fuzz

from .config import settings

_SUFFIXES = {
    "llc", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "lp", "llp",
    "pllc", "pc", "plc", "dba", "the", "of", "and",
}


def normalize(name: str) -> str:
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[’'`]", "", s)           # Joe's -> joes
    s = re.sub(r"\bl\s*\.?\s*l\s*\.?\s*c\b", " llc ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    tokens = [t for t in s.split() if t not in _SUFFIXES]
    return " ".join(tokens)


def _squash(name: str) -> str:
    """Letters and digits only, legal suffix dropped: 'JOESPIZZAOFBROOKLYN LLC' == "Joe's Pizza of Brooklyn, L.L.C."."""
    s = re.sub(r"[^a-z0-9]+", "", (name or "").lower().replace("&", "and"))
    return re.sub(r"(llc|inc|incorporated|corp|corporation|company|ltd|limited|llp|lp|pllc)$", "", s)


def name_score(a: str, b: str) -> int:
    na, nb = normalize(a), normalize(b)
    if not na or not nb:
        return 0
    if na == nb or na.replace(" ", "") == nb.replace(" ", "") or _squash(a) == _squash(b):   # spacing is not a difference
        return 100
    # token_sort handles word order; partial handles "JOHN SMITH DBA SMITH PLUMBING" vs "Smith Plumbing"
    score = max(fuzz.token_sort_ratio(na, nb), fuzz.ratio(na, nb))
    shorter, longer = sorted((na, nb), key=len)
    if len(shorter.split()) >= 2 and f" {shorter} " in f" {longer} ":
        score = max(score, 95)
    return int(score)


_ENTITY_WORDS = {"llc", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "lp", "llp", "pllc",
                 "pc", "plc", "management", "holdings", "enterprises", "enterprise", "group", "services", "partners",
                 "associates", "trust", "properties", "investments", "ventures", "capital", "solutions"}
_GENERIC = set("""
trucking truck trucks transport transportation transit logistics dispatching dispatch freight hauling carriers carrier delivery express
construction contracting contractor contractors subcontractors subcontractor builders builder building buildings remodeling renovation
roofing plumbing electric electrical painting flooring concrete steel masonry paving landscaping lawn cleaning janitorial maintenance
services service solutions enterprise enterprises group holdings management properties property realty real estate investments
auto automotive repair body tire tires motors towing cafe restaurant grill pizza kitchen catering bakery foods food market
salon spa beauty barber massage nails tax taxes accounting bookkeeping consulting consultants insurance financial finance capital
tools power equipment supply supplies sales shop store retail wholesale trading imports exports home care health medical dental
center centre clinic diagnostics sleep therapy wellness fitness coast city county state universal american national united global
international north south east west northern southern eastern western central sons brothers bros family associates partners company
more design designs studio media marketing tech technology technologies systems security staffing travel farm farms ranch
first best quality premier elite pro professional general custom mobile and
""".split())


def shared_name_word(holders: list[str], targets: list[str], threshold: int = 85, allow_generic: bool = False):
    """A word the bank's printed name and the application name have in common, or a close misspelling of one.

    Counted: real name words of four letters or more. Not counted: legal suffixes, single letters and
    initials, numbers, mailing addresses and, unless allow_generic, industry words like "trucking".
    A close misspelling needs a word of six letters or more; shorter words must match exactly.
    """
    best = None
    for holder in owner_lines(holders, strict=True):
        for h in normalize(holder).split():
            for target in targets:
                for t in normalize(target).split():
                    if min(len(h), len(t)) < 4 or h.isdigit() or t.isdigit():
                        continue
                    if not allow_generic and (h in _GENERIC or t in _GENERIC):
                        continue
                    score = 100 if h == t else (int(fuzz.ratio(h, t)) if min(len(h), len(t)) >= 6 else 0)
                    if score >= threshold and (best is None or score > best[2]):
                        best = (h, t, score)
    return best


def _raw_tokens(name: str) -> list[str]:
    s = re.sub(r"[’'`]", "", (name or "").lower())
    return [t for t in re.sub(r"[^a-z0-9 ]+", " ", s).split() if t]


def personal_name_in_business(holder: str, business: str) -> str | None:
    """A sole proprietor's own name on the account, with that surname in the business name
    ("ANDY MAHARAJ" for "Maharaj Trucking"). Never applies when the holder is itself a company."""
    h = _raw_tokens(holder)
    if not (2 <= len(h) <= 4) or any(t in _ENTITY_WORDS or t.isdigit() for t in h):
        return None
    b = set(_raw_tokens(business))
    for t in h:
        if len(t) >= 4 and t in b and t not in _GENERIC and t not in _SUFFIXES:
            return t
    return None


def account_matches(account: dict, application: dict, threshold: int = 85) -> dict:
    targets = [application.get("business_name") or "", application.get("dba_name") or ""]
    targets = [t for t in targets if t.strip()]
    holders = account.get("holder_names") or []
    best = 0
    for h in holders:
        for part in re.split(r"\bd/?b/?a\b", h, flags=re.I) + [h]:
            for t in targets:
                best = max(best, name_score(part, t))
    reader = (account.get("ownership") or {}).get("matches_business", "unclear")
    relationship = (account.get("ownership") or {}).get("relationship", "unclear")
    evidence = (account.get("ownership") or {}).get("evidence", "")

    owner_hit = max((name_score(h, o) for h in holders for o in (application.get("owner_names") or []) if o.strip()), default=0)
    surname = next((t for h in holders for b in targets for t in [personal_name_in_business(h, b)] if t), None)
    word = shared_name_word(holders, targets, threshold, settings.name_word_match_generic) if settings.name_word_match else None
    if best >= threshold:
        matched, how = True, f"name match ({best}/100)"
    elif owner_hit >= threshold:
        matched, how, relationship = True, "account is in the name of the owner listed on the application (sole proprietor)", "sole_proprietor"
    elif surname:
        matched, how, relationship = True, (f"account is in an individual's name and that surname ('{surname.title()}') "
                                            "is in the business name (sole proprietor)"), "sole_proprietor"
    elif word:
        matched, how = True, (f"shared name word ('{word[0]}' on the statements, '{word[1]}' on the application, {word[2]}/100); "
                              "accepted under the name policy")
    elif reader == "yes" and relationship in ("same_entity", "dba", "sole_proprietor"):
        matched, how = True, f"documented {relationship.replace('_', ' ')}: {evidence}"
    else:
        matched, how = False, (evidence or "printed owner does not match the application")
    inexact = matched and ((how.startswith("name match") and best < 100) or how.startswith("shared name word"))
    return {"matched": matched, "score": best, "reader": reader, "relationship": relationship, "how": how, "inexact": inexact}


def owner_lines(holders: list[str], strict: bool = False) -> list[str]:
    """Owner names only: the reader sometimes records the mailing address under the account title."""
    out = []
    for h in holders or []:
        t = (h or "").strip()
        if not t or re.match(r"^\d", t) or re.search(r"\b\d{5}(-\d{4})?\b", t) or re.match(r"(?i)^(po box|p\.o\. box)\b", t):
            continue
        out.append(re.sub(r"(?i)^joint owners?:\s*", "", t))
    return out if (out or strict) else list(holders or [])
