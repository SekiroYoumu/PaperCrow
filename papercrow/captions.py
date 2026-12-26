"""Classify figure/table labels consistently in PDF text and local index blocks."""

import re

IMAGE = re.compile(r"!\[[^\]\n]*\]\((images/[^()\n]+)\)")
_LABEL = (
    r"(?P<extra>supplementary\s+|supplemental\s+|suppl\.?\s+|补充|附)?"
    r"(?P<kind>fig(?:ure)?\.?|table|图|表)\s*(?P<number>(?:S\s*)?\d+[a-z]?)"
)
LABEL = re.compile("^" + _LABEL + r"(?!\w)", re.I)

# Published captions usually delimit the number, or put a noun phrase on the
# next line. A line break in a citation is not evidence that a figure lives here.
_PROSE = re.compile(
    r"^(?:(?:also|clearly|further|here|again|schematically)\s+)*"
    r"(?:and|or|in|of|for|from|to|with|is|are|was|were|has|have|can|may|will|"
    r"shows?|illustrates?|presents?|represents?|demonstrates?|depicts?|summari[sz]es?|"
    r"provides?|displays?|compares?|indicates?|reveals?|describes?|gives?|reports?|"
    r"contains?|plots?|highlights?|suggests?|confirms?|corresponds?|exhibits?)\b"
    r"|^(?:所示|显示|中|为|给出|展示|表明|可以|可知)",
    re.I,
)
_WRAPPED = re.compile(r"\b(?:see|in|to|as|and|from|of|compare|cf\.)$|[(,]$", re.I)
# At paragraph boundaries a neighbouring column may end on a bare preposition.
# Only explicit reference phrases establish continuity across indexed blocks.
_CROSS_BLOCK = re.compile(
    r"\b(?:see|cf\.|shown in|reported in|seen in|presented in|summari[sz]ed in|refer to|compare with)$", re.I
)
_START = re.compile(
    r"^[ \t#*]*(?:" + IMAGE.pattern + r"[ \t#*]*)?(?=" + _LABEL + r"(?!\w))", re.M | re.I
)
_END = re.compile(
    r"\r?\n[ \t]*\r?\n|^[ \t]*(?:#{1,6} |<!--\s*page|©|"
    r"[^\r\n]{0,90}\bdownloaded from https?://|"
    r"[^\r\n]{0,90}\b\d+\s*\((?:19|20)\d\d\)\s*\d+(?:[–-]\d+)?[ \t]*\r?$|"
    r"\d{1,4}[ \t]*\r?$)",
    re.M | re.I,
)
# Latin word boundaries keep "config2" out. Chinese prose often joins a
# reference directly to its neighbours, as in 如图3所示.
_REFERENCE = re.compile(r"(?<![a-z0-9_])" + _LABEL + r"(?![a-z0-9_])", re.I)


def label(value: str) -> str:
    """Parse a label for lookup or citation, without assuming it begins a caption."""
    m = LABEL.match(value.strip(" #*\t"))
    if not m:
        return ""
    kind = "Fig" if m["kind"].lower().startswith(("f", "图")) else "Table"
    number = "".join(m["number"].lower().split())
    if m["extra"] and not number.startswith("s"):
        number = "s" + number
    return kind + " " + ("S" + number[1:] if number.startswith("s") else number)


def caption(text: str, previous: str = "") -> str:
    """Return the normalized label of a caption at the start, else an empty string."""
    if previous and _CROSS_BLOCK.search(previous[-90:].rstrip()):
        return ""
    text = IMAGE.sub("", text).strip(" #*\n\t\r")
    match = LABEL.match(text)
    if not match:
        return ""
    tail = text[match.end() :].lstrip(" *\t\r\n")
    if not tail or tail.startswith(("(", ")", ",", "，", ";", "–", "-")):
        return ""
    if re.search(r"\.{4,}\s*\d+$", tail):
        return ""
    if tail.startswith((".", ":", "|", "：", "。", "｜", "—")):
        if not tail[1:].strip(" *\t\r\n"):
            return ""
    elif match["number"][-1].isalpha() or _PROSE.match(tail):
        return ""
    elif tail[0].isascii() and tail[0].islower():
        return ""
    return label(text)


def entries(text: str, previous: str = ""):
    """Yield (label, caption text, exact starting offset) for one block or PDF page."""
    starts = [m.end() for m in _START.finditer(text)]
    for start, stop in zip(starts, starts[1:] + [len(text)]):
        # Keep the original offsets, including CRLF, for PDFium char coordinates.
        before = text[max(0, start - 90) : start].rstrip()
        if _WRAPPED.search(before) or not before and _CROSS_BLOCK.search(previous[-90:].rstrip()):
            continue
        match = LABEL.match(text[start : start + 100])
        if not match:
            continue
        end = _END.search(text, start + match.end(), stop)
        raw = text[start : end.start() if end else stop].strip()
        tag = caption(raw)
        if tag:
            yield tag, raw, start


def mentions(text: str) -> tuple[str, ...]:
    """Return distinct cited figure/table numbers, grouping subpanels under the figure."""
    # Do not interpret the plural suffix in "Figures 3 and 4" as an SI prefix.
    text = re.sub(r"(?i)\b(fig(?:ure)?|table)s\.?(?=\s+\d)", r"\1", text)
    return tuple(
        dict.fromkeys(
            label(m[0]).rstrip("abcdefghijklmnopqrstuvwxyz") for m in _REFERENCE.finditer(text)
        )
    )
