"""Public operations shared by the client tests and the stdio service."""

from .evidence import Document, unpack
from .source import Problem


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
        if offset < 0 or not 1 <= limit <= 30:
            raise Problem("invalid_page")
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
    ):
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
        if not 0 <= context <= 2:
            raise Problem("invalid_context")
        if evidence_id:
            if parent or attachment or at:
                raise Problem("conflicting_location")
            library, parent, attachment, *_ = unpack(evidence_id)
        elif not (parent and attachment and at):
            raise Problem("location_required")
        items = self.originals(library, parent, [attachment])
        doc = Document(library, parent, choose(items, attachment))
        block = doc.resolve(evidence_id) if evidence_id else doc.locate(at)
        return doc.excerpt(block, context)
