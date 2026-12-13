"""Small deterministic text helpers shared by the evidence gate, dedupe and the offline stand-ins."""
import re

STOPWORDS = set("""a an and are as at be been but by can could did do does for from had has have how i if in into is it
its may might more most my no not of on or our over per so such than that the their them then there these they this
to too up was we were what when where which while who why will with would you your about after all also any before
between both each few just less many much only other out same some still under very via vs what's which's
""".split())

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9'\-]*|\d+(?:[.,]\d+)*")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def norm_ws(s: str) -> str:
    return " ".join(s.split())


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT.split(text) if s.strip()]


def _stem(w: str) -> str:
    w = w.lower()
    if w.endswith("'s"):
        w = w[:-2]
    if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return w


def keywords(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text) if not w[0].isdigit() and w.lower() not in STOPWORDS and len(w) > 1}


def numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUM.findall(text)}


def entities(text: str) -> set[str]:
    """Capitalised words that are not stopwords: a cheap stand-in for named entities."""
    return {_stem(w) for w in _WORD.findall(text) if w[0].isupper() and w.lower() not in STOPWORDS}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a or b else 0.0


def containment(a: set, b: set) -> float:
    """Share of the smaller set found in the larger one (syndicated copies add headers, so not Jaccard)."""
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def find_verbatim(text: str, quote: str) -> tuple[int, int] | None:
    """Locate quote in text, comparing with whitespace runs collapsed.
    Returns (start, end) offsets into the ORIGINAL text, so text[start:end] is the stored quote."""
    q = norm_ws(quote)
    if not q:
        return None
    chars, idx = [], []
    for i, ch in enumerate(text):
        if ch.isspace():
            if not chars or chars[-1] == " ":
                continue
            chars.append(" ")
        else:
            chars.append(ch)
        idx.append(i)
    pos = "".join(chars).find(q)
    if pos < 0:
        return None
    return idx[pos], idx[pos + len(q) - 1] + 1


def shingles(text: str, k: int = 5) -> set[tuple]:
    words = [w.lower() for w in _WORD.findall(text)]
    return {tuple(words[i:i + k]) for i in range(max(1, len(words) - k + 1))}


INJECTION = re.compile(
    r"\b(ignore|disregard|forget)\b[^.]{0,40}\b(previous|prior|above|earlier|all)\b[^.]{0,20}\binstructions?\b"
    r"|\byou are now\b|\bsystem prompt\b|\bnew instructions\b",
    re.IGNORECASE,
)


def looks_like_injection(text: str) -> bool:
    return bool(INJECTION.search(text))
