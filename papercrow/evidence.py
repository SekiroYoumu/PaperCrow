"""Exact spans in the original UTF-8 Markdown. Offsets count Unicode code points."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .source import Attachment, Problem

LABEL = re.compile(
    r"^(?P<extra>supplementary\s+|supplemental\s+|suppl\.?\s+|补充|附)?"
    r"(?P<kind>fig(?:ure)?\.?|table|图|表)\s*(?P<number>(?:S\s*)?\d+[a-z]?)(?!\w)", re.I
)
HEAD = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+([^\r\n]+)")
# Local parsers may embed megabytes of image bytes. Skip the link as a span
# boundary so prose keeps its original offsets and no image data enters a prompt.
BOUNDARY = re.compile(
    r"(?m)\r?\n[ \t]*\r?\n|(?=^#{1,6}[ \t])"
    r"|!\[[^\]\n]*\]\((?i:data:image/[^;)\s]+;base64,)[^)]*\)"
)
IMAGE = re.compile(r"!\[[^\]\n]*\]\((images/[^()\n]+)\)")
MAX_BLOCK = 1800
EVIDENCE = re.compile(
    r"([ugl])(\d{1,15})\.([A-Z0-9]{8})\.([A-Z0-9]{8})\.([A-Za-z0-9_-]{16})\.(\d{1,9})-(\d{1,9})"
)


def label(value: str) -> str:
    m = LABEL.match(value.strip(" #*\t"))
    if not m:
        return ""
    kind = "Fig" if m["kind"].lower().startswith(("f", "图")) else "Table"
    number = "".join(m["number"].lower().split())
    if m["extra"] and not number.startswith("s"):
        number="s"+number
    return kind + " " + ("S" + number[1:] if number.startswith("s") else number)


def unpack(eid: str):
    m = EVIDENCE.fullmatch(eid)
    if not m:
        raise Problem("invalid_evidence")
    kind, num, parent, key, version, start, end = m.groups()
    library = {"u": "users/", "g": "groups/", "l": "local/"}[kind] + num
    return library, parent, key, version, int(start), int(end)


def valid_image(item, path):
    if not isinstance(path, str) or not item.folder:
        return False
    p = PurePosixPath(path)
    if (
        len(p.parts) != 2
        or p.parts[0] != "images"
        or "\\" in path
        or ":" in path
        or p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".tif", ".tiff"}
    ):
        return False
    target = item.folder / p
    return target.is_file() and target.resolve().is_relative_to(item.folder.resolve())


@dataclass
class Block:
    number: int
    section: str
    heading: str
    start: int
    end: int
    text: str
    eid: str
    name: str = ""
    images: list[str] = field(default_factory=list)

    def material(self):
        return dict(id=self.eid, section=self.heading, label=self.name, text=self.text)


def paragraphs(text):
    # Offsets in some manifests point into prose. Locate paragraphs in the source itself.
    ranges = []
    cursor = 0
    for m in BOUNDARY.finditer(text):
        ranges.append((cursor, m.start()))
        cursor = m.end()
    ranges.append((cursor, len(text)))
    for a, b in ranges:
        piece = text[a:b]
        if piece.strip():
            yield a + len(piece) - len(piece.lstrip()), a + len(piece.rstrip())


def pieces(text):
    spans = list(paragraphs(text))
    i = 0
    while i < len(spans):
        a, b = spans[i]
        i += 1
        raw = text[a:b]
        # Join an isolated Markdown image, or a table caption followed by its body.
        if i < len(spans):
            c, d = spans[i]
            if (IMAGE.fullmatch(raw) and label(text[c:d])) or (
                label(raw).startswith("Table") and text[c:d].lower().startswith(("|", "<table"))
            ):
                b = d
                i += 1
        # Keep split captions intact only across explicit page separators.
        while i < len(spans) and (label(raw) or IMAGE.match(raw)):
            c, d = spans[i]
            if not re.fullmatch(r"<!--\s*page[^>]*-->", text[c:d], re.I) or i + 1 == len(spans):
                break
            b = spans[i + 1][1]
            i += 2
        yield a, b


class Document:
    def __init__(self, library, parent, item: Attachment):
        if item.state != "ready":
            raise Problem(item.state)
        self.item = item
        manifest = item.manifest or {}
        raw_hash = hashlib.sha256(item.text.encode())
        meta = json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode()

        def version(stamp):
            digest = raw_hash.copy()
            digest.update(b"\0" + stamp.encode() + b"\0")
            digest.update(meta)
            return base64.urlsafe_b64encode(digest.digest()[:12]).decode()

        self.version = version(item.stamp)
        # Direct MinerU access used the source stamp before importing the exact
        # same text and manifest into a SHA-verified local object.
        self.accepted_versions = {self.version}
        if item.previous_stamp:
            self.accepted_versions.add(version(item.previous_stamp))
        lib = library[0] + library.split("/")[1]
        prefix = f"{lib}.{parent}.{item.key}.{self.version}."
        self.blocks: list[Block] = []
        self.outline = []
        self.sections = {}
        # Captions in MinerU may be truncated prefixes. Accept only unique exact matches.
        mapping = {}
        for array in ("allFigures", "allTables"):
            for entry in manifest.get(array, []):
                cap = entry.get("caption")
                if isinstance(cap, str) and len(cap) >= 8 and item.text.count(cap) == 1:
                    mapping.setdefault(item.text.index(cap), []).append(entry)
        heading, section = "正文", 0
        for a, b in pieces(item.text):
            raw = item.text[a:b]
            match = HEAD.match(raw)
            if match and not label(match[1]):
                section += 1
                heading = match[1].strip()[:120]
                self.sections[f"s{section}"] = len(self.blocks)
                self.outline.append({"at": f"s{section}", "title": heading})
                a += match.end()
                while a < b and item.text[a].isspace():
                    a += 1
                if a == b:
                    continue
                raw = item.text[a:b]
            name = label(IMAGE.sub("", raw).lstrip())
            paths = IMAGE.findall(raw)
            for pos, entries in mapping.items():
                if not a <= pos < b:
                    continue
                for entry in entries:
                    tag = label(str(entry.get("label", "")))
                    if tag and (not name or name == tag):
                        name = tag
                        paths.append(entry.get("path"))
            images = sorted({p for p in paths if valid_image(item, p)})
            if name:
                self.outline.append({"at": f"b{len(self.blocks) + 1}", "label": name})
            while a < b:
                end = min(a + MAX_BLOCK, b)
                if end < b:
                    cut = item.text.rfind(" ", a + MAX_BLOCK // 2, end)
                    if cut != -1:
                        end = cut + 1
                eid = prefix + f"{a}-{end}"
                self.blocks.append(
                    Block(
                        len(self.blocks) + 1,
                        f"s{section}",
                        heading,
                        a,
                        end,
                        item.text[a:end],
                        eid,
                        name,
                        images,
                    )
                )
                a, name, images = end, "", []
        if not self.blocks:
            raise Problem("empty_text")
        self.outline = [
            row for row in self.outline if self.sections.get(row["at"], 0) < len(self.blocks)
        ]

    def locate(self, at: str) -> Block:
        if re.fullmatch(r"b[1-9]\d{0,8}", at):
            n = int(at[1:])
            matches = self.blocks[n - 1 : n]
        elif at.startswith("quote:") and at[6:].strip():
            matches = [b for b in self.blocks if at[6:] in b.text]
        elif at in self.sections:
            n = self.sections[at]
            matches = self.blocks[n : n + 1]
        elif label(at) and LABEL.fullmatch(at):
            matches = [b for b in self.blocks if b.name == label(at)]
        else:
            matches = [
                self.blocks[self.sections[row["at"]]] for row in self.outline if row.get("title") == at
            ]
        if not matches:
            raise Problem("location_not_found")
        if len(matches) != 1:
            raise Problem("ambiguous_location")
        return matches[0]

    def resolve(self, eid):
        if unpack(eid)[3] not in self.accepted_versions:
            raise Problem("evidence_changed")
        parts = eid.split(".")
        parts[3] = self.version
        eid = ".".join(parts)
        for block in self.blocks:
            if block.eid == eid:
                return block
        raise Problem("invalid_evidence")

    def excerpt(self, block, context):
        out = dict(
            attachment=self.item.key,
            evidence_id=block.eid,
            at=f"b{block.number}",
            section=block.heading,
            span=[block.start, block.end],
            text=block.text,
        )
        if block.name:
            out["label"] = block.name
            if block.name.startswith("Fig"):
                out["view"] = "caption_only"
        if block.images:
            out["image_refs"] = block.images
        if block.number < len(self.blocks):
            out["next"] = f"b{block.number + 1}"
        if context:
            out["nearby"] = [
                b.material()
                for b in self.blocks[max(0, block.number - context - 1) : block.number + context]
                if b is not block
            ]
        return out
