# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
"""Reading free text: company names as banks spell them, document numbers as people type them, sums."""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import lru_cache
from itertools import combinations

from totalsmatch.money import ZERO

SUBSET_POOL = 16  # up to here every subset is looked at; above it the search is incomplete and says so
_LEGAL = frozenset(
    [
        "ltd",
        "limited",
        "llc",
        "inc",
        "corp",
        "gmbh",
        "ag",
        "kg",
        "ohg",
        "eg",
        "ek",
        "ug",
        "se",
        "srl",
        "spa",
        "sa",
        "sas",
        "sarl",
        "bv",
        "nv",
        "oy",
        "ab",
        "as",
        "aps",
        "plc",
        "co",
        "sl",
        "kft",
        "doo",
        "sp",
        "tov",
        "ооо",
        "тов",
    ]
)
_WIDE = {"ä": "ae", "ö": "oe", "ü": "ue", "å": "aa", "ø": "oe", "æ": "ae", "œ": "oe"}


# ── characters ───────────────────────────────────────────────────────────────────────────────────


def compact(text: str) -> str:
    """Letters and digits of any script, upper case, nothing between them."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).upper() if ch.isalnum())


def _strip(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)).translate(_PLAIN)


_PLAIN = str.maketrans({"ø": "o", "æ": "a", "œ": "o", "ł": "l", "đ": "d", "ı": "i"})


@lru_cache(maxsize=50_000)
def spellings(name: str) -> tuple[tuple[str, ...], ...]:
    """The words of a name in the spellings a bank may use: Müller is MUELLER or MULLER, never Möller."""
    low = unicodedata.normalize("NFC", unicodedata.normalize("NFKC", name).casefold())
    low = re.sub(r"\b(\w)\.(?=\w\b)", r"\1", low)  # S.p.A. is one word
    out = []
    for form in (low, "".join(_WIDE.get(ch, ch) for ch in low)):
        words = tuple(re.findall(r"[^\W_]+", _strip(form)))
        if words and words not in out:
            out.append(words)
    return tuple(out)


def _legal(words: Sequence[str]) -> frozenset[str]:
    return frozenset(w for w in words if w in _LEGAL)


def _core(words: Sequence[str]) -> tuple[str, ...]:
    return tuple(w for w in words if w not in _LEGAL) or tuple(words)


def digits_of(words: Iterable[str]) -> frozenset[str]:
    return frozenset(w for w in words if w.isdigit())


def _joined(words: Sequence[str]) -> str:
    return "".join(_core(words))


@lru_cache(maxsize=100_000)
def same_name(a: str, b: str) -> bool:
    """One name: the same words in the same order, in any spelling of their letters. A legal form may be left out on one
    side; two different ones are two companies. This is equality, not likeness: nothing is cut off, mistyped or moved."""
    return any(_joined(x) == _joined(y) and _forms_agree(x, y) for x in spellings(a) for y in spellings(b))


def _forms_agree(a: Sequence[str], b: Sequence[str]) -> bool:
    la, lb = _legal(a), _legal(b)
    return not la or not lb or la == lb


@lru_cache(maxsize=200_000)
def alike(a: str, b: str) -> bool:
    """Names that may mean one party (cut off, mistyped, in another order, another legal form). It can raise a question;
    it never makes a match."""
    return any(_alike(x, y) for x in spellings(a) for y in spellings(b))


def _alike(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    ca, cb = _core(a), _core(b)
    if digits_of(ca) != digits_of(cb):
        return False
    ja, jb = "".join(ca), "".join(cb)
    short, long = sorted((ja, jb), key=len)
    if len(short) >= 5 and long.startswith(short):
        return True
    if len({w for w in ca if len(w) > 2} & {w for w in cb if len(w) > 2}) and len(short) >= 5:
        return True  # a word in common: Huber A. and Huber Anton
    m = difflib.SequenceMatcher(None, ja, jb, autojunk=False)
    return len(short) >= 5 and m.quick_ratio() >= 0.8 and m.ratio() >= 0.8


class Parties:
    """The customers a bank name is, and the ones it may be, without comparing it with every one of them."""

    def __init__(self, names: Iterable[str]) -> None:
        self.names = list(dict.fromkeys(names))
        self._by_joined: dict[str, set[str]] = defaultdict(set)
        self._by_word: dict[str, set[str]] = defaultdict(set)
        self._by_start: dict[str, set[str]] = defaultdict(set)
        self._by_words: dict[tuple[str, ...], set[str]] = defaultdict(set)
        for n in self.names:
            for words in spellings(n):
                self._by_joined[_joined(words)].add(n)
                self._by_words[_core(words)].add(n)
                self._by_start[_joined(words)[:4]].add(n)
                for w in _core(words):
                    self._by_word[w].add(n)
        self._exact: dict[str, tuple[str | None, bool]] = {}
        self._like: dict[str, list[str]] = {}

    def exact(self, name: str) -> str | None:
        """The one customer with this name."""
        return self._is(name)[0]

    def unclear(self, name: str) -> bool:
        """Several customers have this name, apart from the legal form, and nothing says which."""
        return self._is(name)[1]

    def _is(self, name: str) -> tuple[str | None, bool]:
        if name not in self._exact:
            same = {n for words in spellings(name) for n in self._by_joined.get(_joined(words), ())}
            hits = sorted(n for n in same if same_name(name, n))
            if len(hits) > 1:
                full = [n for n in hits if any(_legal(x) == _legal(y) for x in spellings(name) for y in spellings(n))]
                hits = full if len(full) == 1 else hits
            self._exact[name] = (hits[0] if len(hits) == 1 else None, len(hits) > 1)
        return self._exact[name]

    def like(self, name: str) -> list[str]:
        """Customers the name may mean, at most 20: for questions."""
        if name not in self._like:
            votes: Counter[str] = Counter()
            for words in spellings(name):
                votes.update(n for n in self._by_joined.get(_joined(words), ()) for _ in range(100))
                votes.update(self._by_start.get(_joined(words)[:4], ()))
                for w in _core(words):
                    if len(near := self._by_word.get(w, set())) <= 200:
                        votes.update(near)
            best = sorted(votes, key=lambda n: (-votes[n], n))[:40]
            self._like[name] = [n for n in best if alike(name, n)][:20]
        return self._like[name]

    def mentioned(self, text: str) -> list[str]:
        """Customers whose whole name, two words or more, stands in the text."""
        found: set[str] = set()
        for words in spellings(text):
            core = [w for w in words if w not in _LEGAL]
            for i in range(len(core)):
                for k in range(i + 2, min(len(core), i + 8) + 1):
                    found |= self._by_words.get(tuple(core[i:k]), set())
        return sorted(found)


# ── document numbers ─────────────────────────────────────────────────────────────────────────────


_YMD = re.compile(r"(?<![0-9A-Za-z])((?:19|20)[0-9]{2})([-./]?)([01][0-9])\2([0-3][0-9])(?![0-9])")
_DMY = re.compile(r"(?<![0-9A-Za-z])([0-3]?[0-9])([-./])([01]?[0-9])\2((?:19|20)?[0-9]{2})(?![0-9])")
MARK = "\x1f"  # stands where something was taken out: no number runs across it


def _is_date(y: str, m: str, d: str) -> bool:
    try:
        date(int(y) if len(y) == 4 else 2000 + int(y), int(m), int(d))
    except ValueError:
        return False
    return True


def without_dates(text: str, bare: list[str] | None = None) -> str:
    """The text with calendar dates taken out: 2026-05-01 is not an invoice number. A date written as eight digits
    may be one after all: it is taken out too, and noted in ``bare``."""

    def out(m: re.Match[str]) -> str:
        if not _is_date(m[1], m[3], m[4]):
            return m[0]
        if not m[2] and bare is not None:
            bare.append(m[1] + m[3] + m[4])
        return MARK

    text = _YMD.sub(out, text)
    return _DMY.sub(lambda m: MARK if _is_date(m[4], m[3], m[1]) else m[0], text)


@dataclass
class Named:
    """What a text names: documents by their number, by a part of it, and by the order they belong to."""

    strong: list[str] = field(default_factory=list)
    weak: list[str] = field(default_factory=list)  # a part of the number, or the order's number
    unknown: bool = False  # something like a document number that none of them is

    @property
    def all(self) -> list[str]:
        return [*self.strong, *(r for r in self.weak if r not in self.strong)]


def _tokens(text: str) -> list[re.Match[str]]:
    return list(re.finditer(r"[^\W_]+", text.upper()))


class References:
    """Finds known document numbers in free text. First as they are written, token by token; then, for what is left,
    however they are spaced or prefixed. A number that is there exactly is never taken for another one."""

    def __init__(self, refs: Iterable[str], also: Iterable[tuple[str, str]] = ()) -> None:
        self.by_len: dict[int, dict[str, str | None]] = defaultdict(dict)
        self._typed: dict[tuple[str, ...], str | None] = {}
        self._short: dict[str, str | None] = {}
        prefixes: set[str] = set()
        self._plain: set[int] = set()  # lengths of numbers that are digits and nothing else
        refs = list(refs)
        self._dated = any(MARK in without_dates(r) for r in refs)  # numbers like 2026-06-12: then a date may be a number
        for ref in dict.fromkeys(refs):
            c = compact(ref)
            words = tuple(m[0] for m in _tokens(unicodedata.normalize("NFKC", ref)))
            if len(c) >= 3 and not (c.isdigit() and len(c) < 5):
                self._typed[words] = ref if self._typed.get(words, ref) == ref else None
            for group in re.findall(r"[0-9]+", ref):
                if len(group) >= 4 and not (len(group) == 4 and group[:2] in ("19", "20")):
                    self._short[group] = ref if self._short.get(group, ref) == ref else None
            if prefix := re.match(r"[^0-9]+(?=[0-9])", c):
                prefixes.add(prefix[0])
            elif c.isdigit() and len(c) >= 5 and len(words) == 1:
                self._plain.add(len(c))
            if len(c) < 5:
                continue
            self._add(c, ref)
            tail = re.sub(r"^[^0-9]+", "", c)
            if tail != c and len(tail) >= 6 and tail.isdigit():
                self._add(tail, ref)
        for number, ref in also:  # other numbers people quote for a document: its order's
            if len(number) >= 4:
                self._short[number] = ref if self._short.get(number, ref) == ref else None
        self._longest = max((len(w) for w in self._typed), default=0)
        # one letter needs its dash or nothing before the digits: "A-103", not "a 103"
        parts = [rf"{re.escape(p)}[-/]?" if len(p) == 1 else rf"{re.escape(p)}[-/ .]*" for p in sorted(prefixes)]
        self._numbered = re.compile(rf"(?<![^\W_])(?:{'|'.join(parts)})[0-9]{{2,}}") if parts else None

    def _add(self, form: str, ref: str) -> None:
        known = self.by_len[len(form)].get(form, ref)
        self.by_len[len(form)][form] = ref if known == ref else None  # two documents share this form: no evidence

    def find(self, text: str) -> list[str]:
        return self.scan(text).strong

    def _as_typed(self, text: str, out: Named) -> str:
        """The numbers that stand in the text as they are, longest first; they are taken out of it."""
        at = _tokens(text)
        used: list[tuple[int, int]] = []
        for size in range(min(self._longest, len(at)), 0, -1):
            for i in range(len(at) - size + 1):
                span = (at[i].start(), at[i + size - 1].end())
                ref = self._typed.get(tuple(m[0] for m in at[i : i + size]))
                if ref is None or any(s < span[1] and span[0] < e for s, e in used):
                    continue
                if any(at[k + 1].start() - at[k].end() > 3 for k in range(i, i + size - 1)):
                    continue
                used.append(span)
                c = compact(ref)
                sure = len(c) >= 4 and not _DATE_ONLY.fullmatch(ref.strip())  # F-12 and 12.06.2026 could be anything
                where = out.strong if sure else out.weak
                if ref not in out.all:
                    where.append(ref)
        for s, e in sorted(used, reverse=True):
            text = text[:s] + MARK + text[e:]
        return text

    def scan(self, text: str) -> Named:
        bare: list[str] = []
        out = Named()
        text = self._as_typed(unicodedata.normalize("NFKC", text), out)
        text = without_dates(text, bare)
        dated = self._dated and text.count(MARK) > len(out.all)
        t = "".join(ch for ch in text.upper() if ch.isalnum() or ch == MARK)
        taken = [False] * len(t)
        for n in sorted(self.by_len, reverse=True):
            forms = self.by_len[n]
            for i in range(len(t) - n + 1):
                ref = forms.get(t[i : i + n])
                if ref is None or any(taken[i : i + n]):
                    continue
                after, before = t[i + n : i + n + 1], t[i - 1 : i] if i else ""
                if (after.isdigit() and t[i + n - 1].isdigit()) or (before.isdigit() and t[i].isdigit()):
                    continue
                for k in range(i, i + n):
                    taken[k] = True
                if ref not in out.strong:
                    out.strong.append(ref)
        for m in re.finditer(r"(?<![0-9A-Za-z.,])([0-9]{4,})(?![0-9]|[.,][0-9])", text):
            short = self._short.get(m[1])
            if short is not None and short not in out.all:
                out.weak.append(short)
            elif short is None and not any(taken) and len(m[1]) in self._plain:
                out.unknown = True
        for number in bare:
            ref = self.by_len.get(8, {}).get(number)
            if ref is not None and ref not in out.all:
                out.weak.append(ref)
        if not any(taken):
            out.unknown = out.unknown or bool(self._numbered and self._numbered.search(text.upper()))
        else:
            rest = "".join("|" if used else ch for used, ch in zip(taken, t, strict=True))
            out.unknown = bool(self._numbered and self._numbered.search(rest))
        out.unknown = out.unknown or dated
        return out


_DATE_ONLY = re.compile(r"[0-9]{1,4}[-./][0-9]{1,2}[-./][0-9]{1,4}")


# Words never make a match. They take one away: what a payer or a bank says may mean that the amounts are not all there is.
_QUALIFIED = re.compile(
    r"\b(PART|PARTS|PARTIAL|INSTAL\w*|TEIL\w*|ANZAHL\w*|ABSCHLAG|RATE|RATA|RATEN\w*|ACOMPTE|ACCONTO|ANTICIPO|DEPOSIT|AANBETALING|"
    r"TERMIJN|LESS|MINUS|ABZ\w*|MENO|MOINS|WITHH\w*|RETAIN\w*|RETENTION|RITENUTA|DEDUCT\w*|DISPUT\w*|CLAIM\w*|DAMAGE\w*|REST|BALANCE|"
    r"CREDIT NOTE|GUTSCHRIFT|ЧАСТ\w*)\b",
    re.I,
)
_ON_ACCOUNT = re.compile(
    r"\b(ON\s+ACCOUNT|A\s+CONTO|AKONTO\w*|ACCONTO|ADVANCE|PREPAYMENT|VORAUSZAHLUNG|ANTICIPO|DEPOSIT)\b", re.I
)
_RETURN = re.compile(
    r"\b(RECALL\w*|REVERS\w*|RETURN\w*|STORN\w*|REJECT\w*|BOUNCED|UNPAID|RESPINT\w*|INSOLUT\w*|REFUND\w*|RIMBORS\w*|REPAY\w*|"
    r"(RUECK|RÜCK|RUCK)\w*|R-TRANSACTION|ZWROT\w*|REJET\w*|RETOUR\w*|СТОРНО|ПОВЕРН\w*|ВІДКЛИК\w*)",
    re.I,
)
#: words a payment carries without saying anything
_PLAIN_WORDS = frozenset(
    [
        "INV",
        "INVOICE",
        "INVOICES",
        "RE",
        "RG",
        "RECHNUNG",
        "RECHNUNGSNR",
        "FATTURA",
        "FATT",
        "FT",
        "FACTURE",
        "FAKTURA",
        "FAKTUR",
        "BILL",
        "NO",
        "NR",
        "NUMBER",
        "NUM",
        "REF",
        "REFERENCE",
        "PAYMENT",
        "PAGAMENTO",
        "ZAHLUNG",
        "PAIEMENT",
        "BETALING",
        "PŁATNOŚĆ",
        "SEPA",
        "CREDIT",
        "TRANSFER",
        "THANK",
        "THANKS",
        "YOU",
        "THE",
        "OF",
        "FOR",
        "OUR",
        "YOUR",
        "FROM",
        "AND",
        "DANKE",
        "GRAZIE",
        "MERCI",
        "ORDER",
        "BESTELLUNG",
        "РАХУНОК",
        "СПЛАТА",
        "ОПЛАТА",
        "ЗА",
    ]
)


def says_qualified(text: str) -> bool:
    """A part, less something, withheld, disputed: the payer says that this is not simply the amount due."""
    return bool(_QUALIFIED.search(text))


def says_on_account(text: str) -> bool:
    return bool(_ON_ACCOUNT.search(text))


def says_return(text: str) -> bool:
    return bool(_RETURN.search(text))


def only_numbers(text: str, names: Iterable[str]) -> bool:
    """Whether a text holds nothing but document numbers, the payer's name and the words every payment has."""
    known = {w for n in names for words in spellings(n) for w in words}
    for m in re.finditer(r"[^\W_]+", text):
        w = m[0]
        if w.isdigit() or w.upper() in _PLAIN_WORDS or any(ch.isdigit() for ch in w) or len(w) <= 2:
            continue
        if not any(x in known for words in spellings(w) for x in words):
            return False
    return True


# ── sums ─────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Sums:
    """The subsets found, and whether the search saw everything. An incomplete search decides nothing."""

    found: list[tuple[str, ...]]
    complete: bool

    def __iter__(self) -> Iterator[tuple[str, ...]]:
        return iter(self.found)

    @property
    def only(self) -> tuple[str, ...] | None:
        return self.found[0] if self.complete and len(self.found) == 1 else None


def subsets(pool: Sequence[tuple[str, Decimal]], target: Decimal, limit: int = 4, min_size: int = 2) -> Sums:
    """Subsets of the pool that sum to the target exactly, smallest first, at most ``limit``. Up to
    ``SUBSET_POOL`` items every subset is looked at; above, only those of up to three items."""
    pool = sorted((i, v) for i, v in pool if v)  # what is found must not depend on the order of the rows
    if len(pool) <= SUBSET_POOL:
        return Sums(_all_subsets(pool, target, limit, min_size), True)
    out: list[tuple[str, ...]] = []
    if min_size <= 1:
        out += [(i,) for i, v in pool if v == target]
    where: dict[Decimal, list[int]] = defaultdict(list)
    for n, (_, v) in enumerate(pool):
        where[v].append(n)
    if min_size <= 2:
        for a, (i, v) in enumerate(pool):
            out += [(i, pool[b][0]) for b in where.get(target - v, ()) if b > a]
            if len(out) >= limit:
                return Sums(out[:limit], False)
    if len(pool) <= 60:  # more would only find more answers to offer
        for a, b in combinations(range(len(pool)), 2):
            rest = target - pool[a][1] - pool[b][1]
            out += [(pool[a][0], pool[b][0], pool[c][0]) for c in where.get(rest, ()) if c > b]
            if len(out) >= limit:
                break
    return Sums(out[:limit], False)


def _all_subsets(pool: Sequence[tuple[str, Decimal]], target: Decimal, limit: int, min_size: int) -> list[tuple[str, ...]]:
    """Every subset, by meeting in the middle: 2 x 2^(n/2) sums instead of 2^n."""
    half = len(pool) // 2
    low, high = pool[:half], pool[half:]

    def sums(part: Sequence[tuple[str, Decimal]]) -> list[tuple[Decimal, int]]:
        out = [(ZERO, 0)]
        for n, (_, v) in enumerate(part):
            out += [(s + v, m | 1 << n) for s, m in out]
        return out

    left: dict[Decimal, list[int]] = defaultdict(list)
    for s, m in sums(low):
        left[s].append(m)
    hits = [(m, k) for s, k in sums(high) for m in left.get(target - s, ())]
    hits = [(m, k) for m, k in hits if (m | k) and m.bit_count() + k.bit_count() >= min_size]
    hits.sort(key=lambda h: (h[0].bit_count() + h[1].bit_count(), h))
    return [
        tuple(i for part, mask in ((low, m), (high, k)) for n, (i, _) in enumerate(part) if mask >> n & 1)
        for m, k in hits[:limit]
    ]
