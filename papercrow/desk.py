"""Public operations shared by the client tests and the stdio service."""

from .evidence import Document, unpack
from .reader import compact
from .source import Problem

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
    ):
        if error := range_error("context", context, 0, 2):
            return error
        if budget is not None:
            if error := range_error("budget", budget, 300, MAX_READ):
                return error
            if evidence_ids is not None:
                return dict(
                    status="error",
                    error="invalid_bundle",
                    parameter="budget",
                    next_step="批量核对请省略 budget。连续阅读请用单个 evidence_id。",
                )
        if evidence_ids is not None:
            if context or parent or attachment or at or evidence_id or not 1 <= len(evidence_ids) <= 24:
                raise Problem("invalid_bundle")
            refs = {eid: unpack(eid) for eid in evidence_ids}
            if len({loc[:2] for loc in refs.values()}) != 1:
                raise Problem("mixed_items")
            lib, item = next(iter(refs.values()))[:2]
            keys = list(dict.fromkeys(loc[2] for loc in refs.values()))
            items = self.originals(lib, item, keys)
            docs = {k: Document(lib, item, choose(items, k)) for k in keys}
            return {"evidence": [docs[loc[2]].resolve(eid).material() for eid, loc in refs.items()]}
        if evidence_id:
            if parent or attachment or at:
                raise Problem("conflicting_location")
            library, parent, attachment, *_ = unpack(evidence_id)
        elif not (parent and attachment and at):
            raise Problem("location_required")
        items = self.originals(library, parent, [attachment])
        doc = Document(library, parent, choose(items, attachment))
        block = doc.resolve(evidence_id) if evidence_id else doc.locate(at)
        if budget is not None:
            return read_page(doc, block, context, budget)
        return doc.excerpt(block, context)
