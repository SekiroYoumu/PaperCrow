"""Public operations shared by the client tests and the stdio service."""

from .evidence import EVIDENCE, Document, unpack
from .reader import compact
from .source import KEY, Problem

MAX_READ = 12_000


def range_error(parameter, value, minimum, maximum=None):
    """Return a small patch to the caller's arguments without echoing private input."""
    if value < minimum or maximum is not None and value > maximum:
        retry = minimum if value < minimum else maximum
        return dict(
            status="error",
            error="invalid_" + parameter,
            parameter=parameter,
            min=minimum,
            **({"max": maximum} if maximum is not None else {}),
            retry_with={parameter: retry},
        )


def read_page(doc, anchor, context, budget):
    """Keep the anchor and its requested lead-in together. Never split an evidence span."""
    start = max(0, anchor.number - context - 1)
    rows = []
    page = None
    for i in range(start, len(doc.blocks)):
        block = doc.blocks[i]
        rows.append(dict(block.material(), relative=block.number - anchor.number))
        if block.number < anchor.number:
            continue
        candidate = dict(evidence=rows.copy())
        if i + 1 < len(doc.blocks):
            # Omit context on the next page so the first unseen block becomes the new anchor.
            candidate.update(
                stop="budget", resume=dict(evidence_id=doc.blocks[i + 1].eid, budget=budget)
            )
        size = len(compact(candidate))
        if size > budget:
            if page is not None:
                break
            # The echoed budget itself may need more digits after a retry.
            if "resume" in candidate:
                base = size - len(str(budget))
                while base + len(str(size)) > size:
                    size = base + len(str(size))
            retry = dict(evidence_id=anchor.eid)
            result = dict(status="needs_budget", minimum_budget=size, resume=retry)
            if size <= MAX_READ:
                retry.update(context=context, budget=size)
            else:
                result["next_step"] = "连读超过上限，按 resume 单独展开当前原文。"
            return result
        page = candidate
    return page


def choose(items, key):
    for item in items:
        if item.key == key:
            return item
    raise Problem("attachment_not_in_item")


def read_error(code, args):
    """Offer complete replacement calls, never a guess at an attachment or span."""
    result = dict(status="error", error=code)
    if code in (
        "evidence_changed",
        "invalid_evidence",
        "attachment_not_in_item",
        "invalid_scope",
        "location_not_found",
    ):
        result["next_step"] = (
            "请用 inspect 查附件键，用 locate 重新取得 hits[].read。不要沿用失效的位置。"
        )
        parent = args.get("parent")
        if isinstance(parent, str) and KEY.fullmatch(parent):
            result["inspect"] = dict(parent=parent, library=args.get("library", "users/0"))
        return result
    if code not in (
        "mixed_items",
        "invalid_bundle",
        "conflicting_location",
        "location_required",
        "invalid_item",
    ):
        return result
    ids = args.get("evidence_ids")
    single = args.get("evidence_id")
    if isinstance(single, str) and EVIDENCE.fullmatch(single):
        result["read"] = dict(evidence_id=single)
    if (
        isinstance(ids, list)
        and 1 <= len(ids) <= 24
        and all(isinstance(i, str) and EVIDENCE.fullmatch(i) for i in ids)
    ):
        groups = {}
        for eid in ids:
            groups.setdefault(unpack(eid)[:2], []).append(eid)
        result["batches"] = [dict(evidence_ids=list(dict.fromkeys(g))) for g in groups.values()]
    result["next_step"] = (
        "三选一：evidence_id、同篇 evidence_ids (1–24)、parent + attachment + at。"
        "用返回的 read 或 batches 逐条替换原请求。缺少定位请用 locate 取 hits[].id，附件键用 inspect 查。"
    )
    return result


def read_conflicts(args):
    """Check mutually exclusive locations before reading files, including on schema errors."""
    batch = args.get("evidence_ids")
    fields = [k for k in ("parent", "attachment", "at") if args.get(k)]
    if batch is not None:
        if args.get("evidence_id"):
            fields.append("evidence_id")
        if not isinstance(batch, list) or not 1 <= len(batch) <= 24:
            fields.append("evidence_ids")
        code = "invalid_bundle"
    elif args.get("evidence_id"):
        code = "conflicting_location"
    else:
        if len(fields) != 3:
            return dict(
                read_error("location_required", args),
                missing=[k for k in ("parent", "attachment", "at") if k not in fields],
            )
        return
    if fields:
        return dict(read_error(code, args), conflicts=fields)


def bundle(rows, budget, offset, info):
    """Offset counts unique spans, including context. Keep the original versioned IDs on retries."""
    if not 0 <= offset < len(rows):
        return dict(status="error", error="invalid_offset", retry_with=dict(offset=0))
    page = dict(info, evidence=[])
    if budget is None:
        page["evidence"] = rows[offset:]
        return page
    for i in range(offset, len(rows)):
        candidate = dict(info, evidence=page["evidence"] + [rows[i]])
        if i + 1 < len(rows):
            candidate.update(stop="budget", retry_with=dict(offset=i + 1))
        size = len(compact(candidate))
        if size > budget:
            if page["evidence"]:
                break
            result = dict(status="needs_budget", minimum_budget=size)
            if size <= MAX_READ:
                result["retry_with"] = dict(budget=size)
            else:
                result["read"] = dict(evidence_id=rows[i]["id"])
                if i + 1 < len(rows):
                    result["retry_with"] = dict(offset=i + 1)
            return result
        page = candidate
    return page


class Desk:
    def __init__(self, source, reader=None):
        self.source = source
        self.reader = reader
        self.originals = getattr(source, "originals", source.fetch)

    def inspect(self, library, parent, attachment=None, offset=0, limit=10):
        if error := range_error("offset", offset, 0) or range_error("limit", limit, 1, 30):
            return error
        items = self.originals(library, parent, [attachment] if attachment else None)
        if attachment:
            doc = Document(library, parent, choose(items, attachment))
            rows = doc.outline[offset : offset + limit]
            return dict(
                attachment=attachment,
                blocks=len(doc.blocks),
                entries=rows,
                next=offset + limit if offset + limit < len(doc.outline) else None,
            )
        candidates = [i.key for i in items if i.role in ("candidate", "main")]
        scope = [i.key for i in items if i.role in ("main", "supplement")]
        if len(candidates) != 1 or candidates[0] not in scope:
            scope = None
        from .wiley import related

        staged = related(self.source, library, parent)
        return dict(
            attachments=[dict(key=i.key, role=i.role, why=i.why, cache=i.state) for i in items],
            suggested_scope=scope,
            **({"staged": staged} if staged else {}),
        )

    def read(
        self,
        evidence_id=None,
        library="users/0",
        parent=None,
        attachment=None,
        at=None,
        context=0,
        evidence_ids=None,
        budget=None,
        detail="text",
        offset=0,
    ):
        if error := range_error("context", context, 0, 2):
            return error
        if budget is not None:
            if error := range_error("budget", budget, 300, MAX_READ):
                return error
        if error := read_conflicts(locals()):
            return error
        if detail not in ("text", "evidence"):
            return dict(status="error", error="invalid_detail", retry_with=dict(detail="text"))
        if offset and evidence_ids is None and detail == "text":
            return dict(status="error", error="invalid_offset", retry_with=dict(offset=0))
        if evidence_ids is not None:
            refs = {eid: unpack(eid) for eid in evidence_ids}
            if len({loc[:2] for loc in refs.values()}) != 1:
                raise Problem("mixed_items")
            library, parent = next(iter(refs.values()))[:2]
            locations = [(loc[2], eid) for eid, loc in refs.items()]
        else:
            if evidence_id:
                library, parent, attachment, *_ = unpack(evidence_id)
            locations = [(attachment, evidence_id)]
        keys = list(dict.fromkeys(key for key, _ in locations))
        expanded = detail == "evidence"
        items = self.originals(library, parent, keys)
        docs = {k: Document(library, parent, choose(items, k)) for k in keys}
        anchors = [
            (docs[k], docs[k].resolve(eid) if eid else docs[k].locate(at)) for k, eid in locations
        ]
        if not expanded and evidence_ids is None:
            doc, block = anchors[0]
            if budget is not None:
                return read_page(doc, block, context, budget)
            return doc.excerpt(block, context)

        spans = {}
        for doc, anchor in anchors:
            for block in doc.blocks[max(0, anchor.number - context - 1) : anchor.number + context]:
                spans[block.eid] = doc, block
        if expanded:
            from .related import expand

            return expand(self, library, parent, items, docs, anchors, spans, budget or 6000, offset)
        rows = [block.material() for _, block in spans.values()]
        if context:
            targets = {b.eid for _, b in anchors}
            for row in rows:
                row["anchor"] = row["id"] in targets
        return bundle(rows, budget or (MAX_READ if context else None), offset, {})
