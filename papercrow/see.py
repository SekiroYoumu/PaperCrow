"""Bounded MCP image output. Render the current PDF without user annotations."""

import base64
import re
from collections import OrderedDict
from contextlib import ExitStack, closing
from io import BytesIO
from zipfile import ZipFile

import pypdfium2.raw as raw_pdf
from mcp.types import ImageContent, TextContent
from PIL import Image
from pypdfium2 import PdfiumError

from . import display, pdf, wiley
from .attachment_roles import CONFLICT
from .desk import choose
from .evidence import IMAGE, LABEL, Document, label
from .intent import norm
from .locate import fragments
from .nest import fingerprint
from .reader import compact
from .source import Problem

BODY = re.compile(
    r"^(?:shows?|illustrates?|presents?|demonstrates?|depicts?|summarizes?|and|is|are|was|were|in|for|provides?|displays?|compares?|indicates?|reveals?|describes?|gives?|reports?)\b|^(?:所示|显示|中|给出)",
    re.I,
)


def caption(text):
    text = IMAGE.sub("", text).strip(" #*\n\t\r")
    m = LABEL.match(text)
    if not m:
        return ""
    tail = text[m.end() :].lstrip()
    if m["number"][-1].isalpha() and not tail.startswith((".", ":", "|", "：")):
        return ""
    if not tail or tail.startswith(("(", ")", ",", "，", ";", "–", "-")) or BODY.match(tail):
        return ""
    if re.search(r"\.{4,}\s*\d+$", tail):
        return ""
    if tail.startswith(".") and (not tail[1:].strip() or BODY.match(tail[1:].strip())):
        return ""
    return label(text)


def pages(book):
    for i, page in enumerate(book):
        # PDF text runs may split the prefix and the number across lines.
        # Search caption starts within this PDF only, never inline citations.
        with closing(page.get_textpage()) as source:
            text = source.get_text_range()
            captured = set()
            for match in re.finditer(r"(?m)^[ \t]*(?=(?:supp|fig|table|图|表|附|补))", text, re.I):
                snippet = text[match.end() : match.end() + 1200].replace("\r\n", "\n")
                # Reject wrapped prose such as "as shown in\\nSupplementary Fig. 2."
                before = text[max(0, match.start() - 90) : match.start()].rstrip()
                if re.search(r"(?i)\b(?:see|in|to|as|and|from|of|compare|cf\.)$|[(,]$", before):
                    continue
                tag = caption(snippet)
                if not tag or tag in captured:
                    continue
                captured.add(tag)
                raw = re.split(
                    r"\n\s*\n|\n(?=(?i:(?:supplement\w+\s+)?(?:fig(?:ure)?\.?|table)\s*S?\d))",
                    snippet,
                    1,
                )[0].strip()
                try:
                    rect = source.get_charbox(match.end())
                except (IndexError, RuntimeError):
                    rect = None
                yield i, tag, raw, rect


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


def linked(doc, tag, text):
    if not doc:
        return None
    # Reject mismatched captions, including identical figure numbers on other pages.
    words = norm(text).split()
    matched = [
        b
        for b in doc.blocks
        if b.name == tag
        and caption(b.text) == tag
        and len(words) >= 4
        and norm(IMAGE.sub("", b.text)).startswith(" ".join(words[: min(6, len(words))]))
    ]
    return matched[0] if len(matched) == 1 else None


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
                    raise Problem("invalid_page")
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


def gallery(desk, library, parent, attachment=None, offset=0, limit=4):
    if not 1 <= limit <= 8 or offset < 0:
        raise Problem("invalid_page")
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
                        meta, image = drawing(item, entry, 300)
                        rows.append(
                            dict(
                                attachment=item.key,
                                role=item.role,
                                at=tag,
                                version=item.stamp,
                                preview=entry["caption"][:74],
                                view="graphic",
                                **meta,
                            )
                        )
                        images.append(image)
                if fingerprint(item) != item.stamp:
                    raise Problem("evidence_changed")
                continue
            with pdf_open(item) as book:
                version = fingerprint(item)
                found = list(pages(book))
                if not found:
                    gaps.append(dict(attachment=item.key, reason="no_labels", pages=len(book)))
                for n, tag, text, rect in found:
                    count += 1
                    if not offset < count <= offset + limit:
                        continue
                    page = book[n]
                    crop = graphic(page, rect) if tag.startswith("Fig") else None
                    meta, image = raster(page, crop, 300)
                    rows.append(
                        dict(
                            attachment=item.key,
                            role=role(item, [x[1] for x in found]),
                            at=tag,
                            page=n + 1,
                            version=version,
                            preview=text[:74],
                            view="graphic" if crop else "page",
                            **meta,
                        )
                    )
                    images.append(image)
                if fingerprint(item) != version:
                    raise Problem("evidence_changed")
        except Problem as e:
            if str(e) == "evidence_changed":
                raise
            gaps.append(dict(attachment=item.key, reason=str(e)))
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
    if not (at or page) or not 400 <= edge <= 2500 or (page is not None and page < 1):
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

    gaps = []
    for item in items:
        try:
            if not tag and not region and not following and not item.docx:
                meta, images = page_view(parent, item, page, edge, version)
            else:
                meta, images = _figure(
                    library, parent, item, tag, page, version, region, edge, row, following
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
                raise Problem(code) from None
            gaps.append(dict(attachment=item.key, reason=code))
            continue
        meta.update(parent=parent, attachment=item.key, role=item.role)
        if gaps:
            meta["gaps"] = gaps
        return meta, images
    # Prefer the failure of the matching file over errors from other versions.
    for failure in ("locked_or_empty", "invalid_pdf", "evidence_changed"):
        if any(g["reason"] == failure for g in gaps):
            raise Problem(failure)
    raise Problem("pdf_unavailable")


def _figure(library, parent, item, tag, page, version, region, edge, row, following):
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
        try:
            book = stack.enter_context(pdf_open(item))
        except Problem as exc:
            if not doc or not tag or version is not None or page:
                raise
            b = doc.locate(tag)
            if caption(b.text) != tag:
                raise Problem("location_not_found")
            return dict(view="caption_only", id=b.eid, caption=b.text, reason=str(exc)), []
        if page and page > len(book):
            raise Problem("invalid_page")
        tags = {tag}
        if tag:
            kind, num = tag.split()
            number = num.rstrip("abcdefghijklmnopqrstuvwxyz")
            tags.add(kind + " " + number)
            if item.role == "supplement":
                tags.add(kind + " " + (number[1:] if number.startswith("S") else "S" + number))
        matches = (
            [v for v in pages(book) if v[1] in tags and (not page or page == v[0] + 1)] if tag else []
        )
        meta = dict(parent=parent, attachment=attachment, version=stamp, pages=len(book), at=tag)
        # Some local parsers recover a standalone caption absent from PDF text.
        # Only use an explicit PDF page heading; never guess from a mention.
        if tag and not matches and doc and not page:
            candidates = [b for b in doc.blocks if caption(b.text) in tags]
            for block in candidates:
                m = re.fullmatch(r"PDF (\d+)", block.heading)
                if m and 1 <= int(m[1]) <= len(book):
                    matches.append((int(m[1]) - 1, caption(block.text), block.text, None))
            if not matches and candidates:
                if len(candidates) == 1:
                    b = candidates[0]
                    return dict(**meta, view="caption_only", caption=b.text, id=b.eid, retry="page"), []
                return dict(
                    **meta,
                    view="ambiguous_label",
                    choices=[dict(id=b.eid, preview=b.text[:100]) for b in candidates[:12]],
                ), []
        choices = sorted({m[0] + 1 for m in matches})
        if len(choices) > 1:
            return dict(
                **meta,
                view="ambiguous_label",
                choose_pages=choices,
                choices=[dict(page=m[0] + 1, preview=m[2][:100]) for m in matches[:16]],
            ), []
        if not matches and not page:
            return dict(**meta, view="label_not_located", retry="page"), []
        page = page or matches[0][0] + 1
        source = book[page - 1]
        crop = None
        if len(matches) == 1:
            _, actual, text, rect = matches[0]
            if actual != tag:
                meta.update(requested=tag, at=actual)
                tag = actual
            match = linked(doc, tag, text)
            meta["caption"] = text
            meta["caption_source"] = "pdf_text_block" if rect else "page_caption"
            if match:
                meta["id"] = match.eid
                cached = IMAGE.sub("", match.text).strip()
                if len(cached) > len(text) and tag.startswith("Fig"):
                    meta.update(caption=cached, caption_source="matched_cache")
            if tag.startswith("Fig") and not item.role == "supplement" and not tag.startswith("Fig S"):
                crop = graphic(source, rect)
            if doc:
                kind, num = tag.split()
                prefix = r"(?:fig(?:ure)?\.?|图)" if kind == "Fig" else r"(?:table|表)"
                ref = re.compile(prefix + r"\s*" + num + r"(?!\d)", re.I)
                meta["discussion"] = [
                    dict(id=b.eid, block=b.number)
                    for b in doc.blocks
                    if b is not match and ref.search(b.text) and not caption(b.text) == tag
                ][:5]
            if row and match and tag.startswith("Table") and not following:
                selected = table_row(doc, match, row)
                if selected and fingerprint(item) == stamp:
                    return dict(**meta, view="row", page=page, row=selected), []
                meta["warning"] = "row_needs_page_review"
        elif tag:
            meta["warning"] = "label_not_verified_on_page"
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
    except Exception:
        code = "render_unavailable"
    return [TextContent(type="text", text=compact(dict(status="error", error=code)))]
