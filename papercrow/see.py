"""Bounded MCP image output. Render the current PDF without user annotations."""

import base64
import re
from collections import Counter, OrderedDict, defaultdict
from contextlib import ExitStack, closing
from dataclasses import dataclass
from io import BytesIO
from zipfile import ZipFile

import pypdfium2.raw as raw_pdf
from mcp.types import ImageContent, TextContent
from PIL import Image
from pypdfium2 import PdfiumError

from . import display, pdf, wiley
from .attachment_roles import CONFLICT
from .captions import caption, entries, mentions
from .desk import choose
from .evidence import Block, Document, label
from .intent import norm
from .locate import fragments
from .nest import fingerprint
from .reader import compact
from .source import Problem


@dataclass
class Plate:
    page: int | None
    tag: str
    text: str
    rect: tuple | None = None
    block: Block | None = None
    source: str = "pdf_text_block"


class InvalidPage(Problem):
    def __init__(self, pages=None):
        super().__init__("invalid_page")
        self.pages = pages


def _units(text):
    return len(text.encode("utf-16-le")) // 2


def _box(source, pos, *, loose=False):
    # PDFium text offsets count UTF-16 units and can differ from character
    # indices, notably on pages with mathematical symbols or hidden glyphs.
    try:
        index = raw_pdf.FPDFText_GetCharIndexFromTextIndex(source, pos)
        return None if index < 0 else source.get_charbox(index, loose=loose)
    except (IndexError, RuntimeError, PdfiumError):
        return None


def _pdf_caption(source, raw, start, rect):
    """Stop at a new column or paragraph, keeping wrapped lines of the caption."""
    previous = _box(source, start, loose=True) or rect
    for line in re.finditer(r"\r?\n[ \t]*(?=\S)", raw):
        box = _box(source, start + _units(raw[: line.end()]), loose=True)
        if not previous or not box:
            break
        height = max(previous[3] - previous[1], box[3] - box[1], 5)
        gap = previous[3] - box[3]
        if gap > height * 2 or gap < -height or abs(previous[0] - box[0]) > 80:
            raw = raw[: line.start()]
            break
        previous = box
    return raw.strip().replace("\r\n", "\n")


def catalog(book, doc):
    """One attachment only. Merge physical captions with explicit parser page anchors."""
    found = []
    refs = defaultdict(set)
    by_tag = defaultdict(list)
    for n, page in enumerate(book, 1):
        with closing(page), closing(page.get_textpage()) as source:
            raw = source.get_text_range(errors="replace")
            for tag in mentions(raw):
                refs[tag].add(n)
            for tag, text, pos in entries(raw):
                pos = _units(raw[:pos])
                rect = _box(source, pos)
                text = _pdf_caption(source, text, pos, rect)
                if caption(text) != tag or any(p.page == n and p.text == text for p in by_tag[tag]):
                    continue
                plate = Plate(n, tag, text, rect)
                found.append(plate)
                by_tag[tag].append(plate)
    if not doc:
        return found, refs

    # An unpaged cache block may corroborate a unique PDF caption, never choose
    # between duplicates or move a figure onto a page that merely mentions it.
    cached = defaultdict(list)
    for block in doc.blocks:
        heading = re.fullmatch(r"PDF (\d{1,7})", block.heading)
        n = int(heading[1]) if heading else None
        if book and n is not None and not 1 <= n <= len(book):
            continue
        previous = doc.item.text[max(0, block.start - 90) : block.start]
        for tag, text, _ in entries(block.text, previous):
            cached[tag].append(Plate(n, tag, text, block=block, source="page_caption"))
    for tag, candidates in cached.items():
        physical = by_tag[tag]
        for plate in physical:
            possible = [
                c
                for c in candidates
                if (c.page == plate.page or (not c.page and len(physical) == 1))
                and _matches(plate.text, c.text)
            ]
            if len(possible) == 1:
                match = possible[0]
                plate.block = match.block
                if tag.startswith("Fig") and len(match.text) > len(plate.text):
                    plate.text = match.text
                    plate.source = "matched_cache"
        for c in candidates:
            if not physical or (c.page and not any(p.page == c.page for p in physical)):
                found.append(c)
    found.sort(key=lambda p: p.page or len(book) + 1)
    return found, refs


def raster(page, box, edge):
    width, height = page.get_size()
    x, y, right, top = box if box is not None else (0, 0, width, height)
    if right <= x or top <= y:
        raise Problem("empty_region")
    scale = min(5, edge / max(right - x, top - y))
    if width * scale > 64000 or height * scale > 64000:
        raise Problem("request_smaller_edge")
    with closing(
        page.render(
            scale=scale,
            crop=(x, y, width - right, height - top),
            draw_annots=False,
            may_draw_forms=False,
        )
    ) as bitmap:
        image = bitmap.to_pil().convert("RGB")
    stream = BytesIO()
    image.save(stream, "PNG", compress_level=2)
    mime = "image/png"
    if stream.tell() > 4_000_000:
        stream = BytesIO()
        image.save(stream, "JPEG", quality=94)
        mime = "image/jpeg"
    data = stream.getvalue()
    return dict(width=image.width, height=image.height, bytes=len(data)), ImageContent(
        type="image", mimeType=mime, data=base64.b64encode(data).decode("ascii")
    )


def graphic(page, rect):
    """Isolate a single large image just above a caption, otherwise show the page."""
    if not rect or page.get_rotation() or page.get_bbox()[:2] != (0, 0):
        return None
    boxes = [
        obj.get_bounds() for obj in page.get_objects(filter=[raw_pdf.FPDF_PAGEOBJ_IMAGE], max_depth=1)
    ]
    nearby = [
        b
        for b in boxes
        if b[2] - b[0] > 90 and b[3] - b[1] > 55 and -2 <= b[1] - rect[3] <= 32 and b[2] > rect[0] - 15
    ]
    if len(nearby) != 1:
        return None
    x, y, right, top = nearby[0]
    if any(
        b != nearby[0] and b[2] - b[0] > 50 and b[3] - b[1] > 35 and b[3] > y - 8 and b[1] < top + 8
        for b in boxes
    ):
        return None
    width, height = page.get_size()
    return max(0, x - 4), max(0, y - 4), min(width, right + 4), min(height, top + 4)


def source_doc(library, parent, item):
    try:
        return Document(library, parent, item)
    except Problem:
        return None


def _matches(text, cached):
    a, b = norm(text).split(), norm(cached).split()
    n = min(len(a), len(b))
    return a == b or (n >= 4 and a[:n] == b[:n])


def label_gaps(found, refs):
    """Report suspicious internal jumps. Keep main, SI, panels and tables separate."""
    groups = defaultdict(lambda: defaultdict(set))
    counts = Counter()
    result = []
    for plate in found:
        match = re.fullmatch(r"(Fig S?|Table S?)(\d{1,4})", plate.tag)
        if plate.page and match:
            groups[match[1]][int(match[2])].add(plate.page)
            counts[plate.tag] += 1
    for prefix, pages in groups.items():
        last = None
        for number in sorted(pages):
            if last is not None and number > last + 1:
                # Never expand a malformed label into thousands of missing rows.
                tag = prefix + str(last + 1)
                left, right = max(pages[last]), min(pages[number])
                candidates = list(range(left, right + 1)) if 0 <= right - left < 8 else [left, right]
                gap = dict(
                    reason="missing_label",
                    at=tag,
                    candidate_pages=candidates,
                )
                if number > last + 2:
                    gap["through"] = prefix + str(number - 1)
                if refs.get(tag):
                    gap["mentioned_on"] = sorted(refs[tag])[:8]
                result.append(gap)
            if counts[prefix + str(number)] > 1:
                result.append(
                    dict(
                        reason="duplicate_label",
                        at=prefix + str(number),
                        choose_pages=sorted(pages[number])[:16],
                    )
                )
            last = number
    return result[:16]


def table_row(doc, block, row):
    """Only return a unique, literal row in this table. Ambiguity needs pixels."""
    body = block.text
    neighbor = doc.blocks[block.number].text if block.number < len(doc.blocks) else ""
    if (
        not row.strip()
        or re.search(r"rowspan|colspan|continued|续表|[*†‡]|<sup|footnote", body, re.I)
        or re.match(r"(?i)^\s*(?:[*†‡]|[a-z][).]\s|notes?\b|<sup|注[：:]|续表|\||<tr)", neighbor)
        or not ("</table>" in body.lower() or body.count("|") > 5)
    ):
        return
    matches = [text for text, raw in fragments(doc, block) if row.strip().casefold() in raw.casefold()]
    if len(matches) == 1 and len(matches[0]) <= 2500:
        return matches[0]


def role(item, labels):
    if item.role == "candidate" and labels:
        if all(re.search(r" S\d", t) for t in labels):
            return "supplement_likely"
        if all(not re.search(r" S\d", t) for t in labels):
            return "main_possible"
    return item.role


def pdf_open(item):
    if not item.pdf or not item.pdf.is_file() or item.pdf.suffix.lower() != ".pdf":
        raise Problem("pdf_unavailable")
    return pdf.document(item.pdf)


def check_region(region):
    if len(region) != 4 or not (0 <= region[0] < region[2] <= 1 and 0 <= region[1] < region[3] <= 1):
        raise Problem("invalid_region")


def drawing(item, entry, edge, region=None):
    with ZipFile(item.docx) as archive:
        data = archive.read(entry["member"])
    with Image.open(BytesIO(data), formats=["PNG"]) as im:
        if region:
            check_region(region)
            box = tuple(round(t * (im.height if n % 2 else im.width)) for n, t in enumerate(region))
            if box[0] >= box[2] or box[1] >= box[3]:
                raise Problem("empty_region")
            im = im.crop(box)
        if region or max(im.size) > edge:
            im.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            buf = BytesIO()
            im.save(buf, format="PNG")
            data = buf.getvalue()
        if len(data) > 8_000_000:
            raise Problem("request_smaller_edge")
        meta = dict(width=im.width, height=im.height, bytes=len(data))
    return meta, ImageContent(
        type="image", mimeType="image/png", data=base64.b64encode(data).decode("ascii")
    )


# Share only the rendered pixels across connections. Resolve live membership and
# hash the current file before every lookup, including after a PDF replacement.
_pages = OrderedDict()


def page_view(parent, item, page, edge, version=None):
    if not item.pdf:
        raise Problem("pdf_unavailable")
    stamp = fingerprint(item)
    if version is not None and stamp != version:
        raise Problem("evidence_changed")
    key = stamp, page, edge
    with pdf.LOCK:
        if key not in _pages:
            with pdf_open(item) as book:
                if page > len(book):
                    raise InvalidPage(len(book))
                meta, image = raster(book[page - 1], None, edge)
                if fingerprint(item) != stamp:
                    raise Problem("evidence_changed")
                _pages[key] = dict(meta, pages=len(book)), image
            if len(_pages) > 4:
                _pages.popitem(last=False)
        _pages.move_to_end(key)
        meta, image = _pages[key]
    return dict(
        parent=parent,
        attachment=item.key,
        role=item.role,
        page=page,
        at="",
        view="page",
        version=stamp,
        **meta,
    ), [image.model_copy()]


def first_page(desk, parent, item):
    return page_view(parent, item, 1, 1600)


def gallery(
    desk, library, parent, attachment=None, offset=0, limit=4, thumbnails=True, full_caption=False
):
    maximum = 8 if thumbnails else 32
    if not 1 <= limit <= maximum:
        raise Problem("invalid_limit")
    if offset < 0:
        raise Problem("invalid_offset")

    def describe(text):
        preview = " ".join(text.split())
        if full_caption:
            return dict(caption=text)
        return dict(preview=preview[:110].rstrip() + ("…" if len(preview) > 110 else ""))

    items = desk.originals(library, parent, [attachment] if attachment else None)
    if attachment:
        items = [choose(items, attachment)]
    rows, images, gaps = [], [], []
    count = 0
    for item in items:
        try:
            if item.docx:
                if item.state != "ready":
                    raise Problem(item.state)
                for tag, entry in item.manifest["figures"].items():
                    count += 1
                    if offset < count <= offset + limit:
                        row = dict(
                            attachment=item.key,
                            role=item.role,
                            at=tag,
                            version=item.stamp,
                            view="directory",
                            **describe(entry["caption"]),
                        )
                        if thumbnails:
                            meta, image = drawing(item, entry, 300)
                            row.update(view="graphic", image_index=len(images), **meta)
                            images.append(image)
                        rows.append(row)
                if fingerprint(item) != item.stamp:
                    raise Problem("evidence_changed")
                continue
            version = fingerprint(item)
            with pdf_open(item) as book:
                found, refs = catalog(book, source_doc(library, parent, item))
                if not found:
                    gaps.append(dict(attachment=item.key, reason="no_labels", pages=len(book)))
                for gap in label_gaps(found, refs):
                    gaps.append(dict(attachment=item.key, version=version, **gap))
                kind = role(item, [p.tag for p in found])
                # Ownership is determined from the whole directory, not session
                # history. A later slice can point back to an earlier thumbnail.
                owners = {}
                selected = {p.page for i, p in enumerate(found, count) if offset <= i < offset + limit}
                for plate in found:
                    count += 1
                    if count > offset + limit or plate.page not in selected:
                        continue
                    row = dict(
                        attachment=item.key,
                        role=kind,
                        at=plate.tag,
                        version=version,
                        page=plate.page,
                        view="directory",
                        **describe(plate.text),
                    )
                    if not plate.page:
                        row.update(view="caption_only", id=plate.block.eid)
                    elif thumbnails:
                        with closing(book[plate.page - 1]) as page:
                            crop = graphic(page, plate.rect) if plate.tag.startswith("Fig") else None
                            row["view"] = "graphic" if crop else "page"
                            owner, index = owners.setdefault(
                                (plate.page, crop), (count - 1, len(images))
                            )
                            if owner < offset:
                                row["thumbnail_offset"] = owner
                            elif owner == count - 1:
                                meta, image = raster(page, crop, 300)
                                row.update(image_index=len(images), **meta)
                                images.append(image)
                            else:
                                row["image_index"] = index
                    if count > offset:
                        rows.append(row)
                if fingerprint(item) != version:
                    raise Problem("evidence_changed")
        except (Problem, OSError, PdfiumError) as e:
            if str(e) == "evidence_changed":
                raise
            reason = str(e) if isinstance(e, Problem) else "render_unavailable"
            gaps.append(dict(attachment=item.key, reason=reason))
    result = dict(items=rows, gaps=gaps, next=offset + limit if offset + limit < count else None)
    staged = wiley.related(desk.source, library, parent)
    if staged:
        result["staged"] = staged
    return result, images


def figure(
    desk,
    library,
    parent,
    attachment=None,
    at=None,
    page=None,
    version=None,
    region=None,
    edge=1600,
    row=None,
    following=False,
):
    if page is not None and page < 1:
        raise InvalidPage()
    if not 400 <= edge <= 2500:
        raise Problem("invalid_edge")
    if not (at or page):
        raise Problem("invalid_request")
    tag = label(at or "")
    if at and not tag:
        raise Problem("invalid_label")
    # Page requests need only Zotero membership. Do not consult a text cache
    # or an external parser's index just to see an unparsed original.
    get = desk.originals if tag else getattr(desk.source, "members", desk.originals)
    if attachment is not None:
        items = [choose(get(library, parent, [attachment]), attachment)]
    else:
        roles = ("supplement",) if " S" in tag else ("main", "duplicate", "candidate")
        items = [i for i in get(library, parent, None) if i.role in roles and i.why != CONFLICT]
        items.sort(key=lambda i: roles.index(i.role))

    gaps, results = [], []
    choose_si = len(items) > 1 and " S" in tag
    for item in items:
        try:
            if not tag and not region and not following and not item.docx:
                meta, images = page_view(parent, item, page, edge, version)
            else:
                meta, images = _figure(
                    library,
                    parent,
                    item,
                    tag,
                    page,
                    version,
                    region,
                    edge,
                    row,
                    following,
                    probe=choose_si,
                )
        except (Problem, OSError, PdfiumError) as exc:
            if isinstance(exc, Problem):
                code = str(exc)
            else:
                code = "pdf_unavailable" if isinstance(exc, OSError) else "invalid_pdf"
            # A bad page number, ambiguous label or invalid crop isn't a reason
            # to silently use another edition. A pinned version must still match.
            if attachment is not None or not (
                code in ("pdf_unavailable", "invalid_pdf", "locked_or_empty")
                or (version is not None and code == "evidence_changed")
            ):
                if isinstance(exc, Problem):
                    raise
                raise Problem(code) from None
            gaps.append(dict(attachment=item.key, reason=code))
            continue
        meta.update(parent=parent, attachment=item.key, role=item.role)
        if choose_si:
            results.append((meta, images))
            continue
        if gaps:
            meta["gaps"] = gaps
        return meta, images
    if results:
        hits = [
            (m, im)
            for m, im in results
            if m["view"] != "label_not_located" and m.get("warning") != "label_not_verified_on_page"
        ]
        if len(hits) > 1:
            return dict(
                parent=parent,
                at=tag,
                view="ambiguous_label",
                retry="attachment",
                choices=[
                    {
                        k: m[k]
                        for k in ("attachment", "role", "page", "version", "choose_pages")
                        if k in m
                    }
                    for m, _ in hits[:16]
                ],
            ), []
        selected, images = (hits or results)[0]
        if selected["view"] == "located":
            # Reopen precisely the matched version after disambiguation, without
            # rasterizing a stack of unselected supplements.
            return figure(
                desk,
                library,
                parent,
                attachment=selected["attachment"],
                at=at,
                page=page,
                version=selected["version"],
                region=region,
                edge=edge,
                row=row,
                following=following,
            )
        return selected, images
    # Prefer the failure of the matching file over errors from other versions.
    for failure in ("locked_or_empty", "invalid_pdf", "evidence_changed"):
        if any(g["reason"] == failure for g in gaps):
            raise Problem(failure)
    raise Problem("pdf_unavailable")


def _figure(library, parent, item, tag, page, version, region, edge, row, following, *, probe=False):
    attachment = item.key
    doc = source_doc(library, parent, item) if tag else None
    if item.docx:
        if item.state != "ready":
            raise Problem(item.state)
        if version is not None and version != item.stamp:
            raise Problem("evidence_changed")
        if page or following or row:
            raise Problem("docx_figure_label_required")
        source = item.manifest
        entries = source["figures"]
        requested = tag
        # The publisher stores panels together. Keep the full image and its
        # labels unless the reader explicitly chooses a crop.
        if tag not in entries and re.fullmatch(r"Fig S\d+[a-z]", tag):
            tag = tag[:-1]
        if tag not in entries:
            return dict(view="label_not_located", labels=list(entries)), []
        if probe:
            return dict(view="located", version=item.stamp, at=tag), []
        entry = entries[tag]
        info, image = drawing(item, entry, edge, region)
        if fingerprint(item) != item.stamp:
            raise Problem("evidence_changed")
        block = doc.locate("quote:" + entry["caption"])
        return dict(
            parent=parent,
            attachment=attachment,
            version=item.stamp,
            at=tag,
            **({"requested": requested, "panel": "combined_figure"} if tag != requested else {}),
            view="region" if region else "graphic",
            caption_source="docx_adjacent_paragraph",
            id=block.eid,
            filename=source["filename"],
            source=source["source"],
            article=source["page"],
            **entry,
            **info,
        ), [image]
    with ExitStack() as stack:
        stamp = fingerprint(item) if item.pdf else None
        if version is not None and stamp is not None and version != stamp:
            raise Problem("evidence_changed")
        if tag and not item.pdf and doc and not page and version is None:
            candidates = [p for p in catalog([], doc)[0] if p.tag == tag]
            if len(candidates) == 1:
                p = candidates[0]
                return dict(
                    view="caption_only", id=p.block.eid, caption=p.text, reason="pdf_unavailable"
                ), []
            if len(candidates) > 1:
                return dict(
                    view="ambiguous_label",
                    choices=[dict(id=p.block.eid, preview=p.text[:100]) for p in candidates[:12]],
                ), []
            raise Problem("location_not_found")
        book = stack.enter_context(pdf_open(item))
        if page and page > len(book):
            raise InvalidPage(len(book))
        tags = {tag}
        if tag:
            kind, num = tag.split()
            number = num.rstrip("abcdefghijklmnopqrstuvwxyz")
            tags.add(kind + " " + number)
            if item.role == "supplement":
                tags.add(kind + " " + (number[1:] if number.startswith("S") else "S" + number))
        found, refs = catalog(book, doc) if tag else ([], {})
        matches = [p for p in found if p.tag in tags]
        if any(p.tag == tag for p in matches):
            matches = [p for p in matches if p.tag == tag]
        meta = dict(parent=parent, attachment=attachment, version=stamp, pages=len(book), at=tag)
        choices = sorted({p.page for p in matches if p.page})
        if page:
            matches = [p for p in matches if p.page == page]
            if len(matches) > 1:
                # A page choice cannot disambiguate two labels printed on the
                # same sheet. Show the sheet without attributing either caption.
                meta["warning"] = "ambiguous_label_on_page"
                matches = []
        if len(matches) > 1:
            return dict(
                **meta,
                view="ambiguous_label",
                choose_pages=choices,
                choices=[
                    dict(page=p.page, preview=p.text[:100], **({"id": p.block.eid} if p.block else {}))
                    for p in matches[:16]
                ],
            ), []
        if matches and not matches[0].page:
            p = matches[0]
            return dict(**meta, view="caption_only", caption=p.text, id=p.block.eid, retry="page"), []
        if tag and not matches:
            if choices:
                meta["choose_pages"] = choices
            if refs.get(tag):
                meta["mentioned_on"] = sorted(refs[tag] - set(choices))[:8]
        if not matches and (not page or probe):
            return dict(**meta, view="label_not_located", retry="page"), []
        page = page or matches[0].page
        if probe:
            return dict(**meta, view="located", page=page), []
        source = book[page - 1]
        crop = None
        if len(matches) == 1:
            plate = matches[0]
            actual, text, rect = plate.tag, plate.text, plate.rect
            if actual != tag:
                meta.update(requested=tag, at=actual)
                tag = actual
            match = plate.block
            meta["caption"] = text
            meta["caption_source"] = plate.source
            if match:
                meta["id"] = match.eid
            if tag.startswith("Fig") and not item.role == "supplement" and not tag.startswith("Fig S"):
                crop = graphic(source, rect)
            if doc:
                base = tag.rstrip("abcdefghijklmnopqrstuvwxyz")
                meta["discussion"] = [
                    dict(id=b.eid, block=b.number)
                    for b in doc.blocks
                    if b is not match and base in mentions(b.text) and not caption(b.text)
                ][:5]
            if row and match and tag.startswith("Table") and not following:
                selected = table_row(doc, match, row)
                if selected and fingerprint(item) == stamp:
                    return dict(**meta, view="row", page=page, row=selected), []
                meta["warning"] = "row_needs_page_review"
        elif tag:
            meta.setdefault("warning", "label_not_verified_on_page")
        if following:
            crop = None
        if region:
            check_region(region)
            x, y, right, top = crop or (0, 0, *source.get_size())
            crop = (
                x + region[0] * (right - x),
                top - region[3] * (top - y),
                x + region[2] * (right - x),
                top - region[1] * (top - y),
            )
        info, image = raster(source, crop, edge)
        images = [image]
        meta.update(page=page, view="region" if region else "graphic" if crop else "page", **info)
        if following and page < len(book):
            info, img = raster(book[page], None, edge)
            meta["following"] = dict(page=page + 1, **info)
            images.append(img)
        if fingerprint(item) != stamp:
            raise Problem("evidence_changed")
        return meta, images


def deliver(operation, desk, **kw):
    try:
        with pdf.LOCK:
            meta, images = operation(desk, **kw)
        if operation is figure and images and getattr(desk.source, "settings", {}).get("display"):
            try:
                meta["display"] = display.prepare(desk.source, meta, images)
            except OSError:
                meta["display_error"] = "local_cache_unavailable"
        return [TextContent(type="text", text=compact(meta)), *images]
    except Problem as e:
        code = str(e)
        ranges = {
            "invalid_limit": ("limit", 1, 8 if kw.get("thumbnails", True) else 32),
            "invalid_offset": ("offset", 0, None),
            "invalid_page": ("page", 1, getattr(e, "pages", None)),
            "invalid_edge": ("edge", 400, 2500),
        }
        if code in ranges:
            parameter, minimum, maximum = ranges[code]
            error = dict(status="error", error=code, parameter=parameter, min=minimum)
            if maximum:
                error["max"] = maximum
            retry = minimum if (kw.get(parameter) or 0) < minimum else maximum or minimum
            error["retry_with"] = {parameter: retry}
            return [TextContent(type="text", text=compact(error))]
    except Exception:
        code = "render_unavailable"
    return [TextContent(type="text", text=compact(dict(status="error", error=code)))]
