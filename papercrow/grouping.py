"""Conservative numeric checks. Co-location is necessary, never proof of equivalence."""

import re
import unicodedata

from .locate import sentences

# Normalise OCR spacing for comparison only. Never rewrite the evidence.
NUM = re.compile(r"(?<![a-zA-Z\d])[-−+]?\d+(?:\.\d+)?(?:/\d+)?")
LABEL = re.compile(r"(?:\b(?:fig(?:ure)?|tab(?:le)?|eq)\.?\s*|[图表]\s*)S?\d+[a-z]?", re.I)
PRESSURE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(GPa|MPa|kPa|Pa|吉帕|兆帕|千帕|帕)(?![a-z])")
CONTRAST = re.compile(r"[;；]|\b(?:whereas|while|but|and at)\b|，(?:而|但)", re.I)
FRACTIONS = {
    "half": 2,
    "third": 3,
    "quarter": 4,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
}


def normalize(text):
    s = unicodedata.normalize("NFKC", text).replace("−", "-")
    s = re.sub(r"<sup>\d+(?:,\d+)*</sup>|\[\d+(?:,\d+)*\]", "", s)
    s = LABEL.sub("", s)
    s = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)
    s = re.sub(r"(?<=\d)\s*(\.)\s*(?=\d)", r"\1", s)
    s = re.sub(r"(?<=\d)\s+(?=\d)", "", s)
    # OCR may write a unit as separate glyphs inside a TeX font command.
    s = re.sub(r"(?<=\d)(?:[\s~{$]|\\(?:mathrm|mathbf|text|bf| ))*([GMk]?)\s*P\s*a\b", r"\1Pa", s)
    s = re.sub(r"(?<=\d)\s*/\s*(?=\d)", "/", s)
    s = re.sub(r"(?<=\d)\s*[-–~]\s*(?=\d)", " ", s)
    return s


def quantities(text):
    s = normalize(text)
    values = set(NUM.findall(s))
    for value, unit in PRESSURE.findall(s):
        unit = {"吉帕": "GPa", "兆帕": "MPa", "千帕": "kPa", "帕": "Pa"}.get(unit, unit)
        values.add(value + unit)
    for name, n in FRACTIONS.items():
        if re.search(r"\b(?:one[ -]?)?" + name + r"\b", s, re.I):
            values.add("1/" + str(n))
    for n, word in enumerate("零一二三四五六七八九十"):
        if word + "分之一" in s:
            values.add("1/" + str(n))
    return values


def units(text):
    if "<table" in text.lower():
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", text, re.S | re.I):
            yield re.sub(r"<[^>]*>", "|", row)
    elif re.search(r"(?m)^\s*\|", text):
        yield from (r for r in text.splitlines() if r.strip().startswith("|"))
    else:
        for sentence in sentences(text):
            yield from CONTRAST.split(sentence)


def table_match(text, rows, nums):
    # If a known row label occurs in the claim, match it to its own values.
    labels = [r.strip(" |").split("|")[0].strip() for r in rows]
    named = {
        label
        for label in labels
        if label
        and not label.isnumeric()
        and re.search(r"(?<![\w@])" + re.escape(label) + r"(?![\w@])", text, re.ASCII)
    }
    return any(
        (not named or named == {label}) and nums <= quantities(row) for row, label in zip(rows, labels)
    )


def group_check(text, blocks):
    """Numbers split over source sentences or table rows require a human check."""
    nums = quantities(text)
    if not nums:
        return True
    for b in blocks:
        rows = list(units(b.text))
        if "<table" in b.text.lower() or re.search(r"(?m)^\s*\|", b.text):
            if table_match(text, rows, nums):
                return True
        elif any(nums <= quantities(r) for r in rows):
            return True
    return False
