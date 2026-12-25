"""A single DOI request. Resolve, read and locate locally, optionally file with explicit consent."""

import sqlite3

import httpx

from . import acquire, filing
from .locate import locate
from .source import KEY, Problem


def deliver(
    desk,
    doi,
    part="main",
    arxiv="",
    si_doi="",
    retry=False,
    via_library=False,
    question="",
    keywords=(),
    at="",
    file_to="",
    confirm_file=False,
):
    if file_to or confirm_file:
        if confirm_file is not True or not file_to:
            raise Problem("filing_requires_confirmation")
        if part != "main" or (file_to != "users/0" and not KEY.fullmatch(file_to)):
            raise Problem("invalid_collection")
    if (
        len(question) > 1200
        or len(at) > 500
        or len(keywords) > 8
        or any(len(w) > 80 or not w.strip() for w in keywords)
    ):
        raise Problem("invalid_request")
    result = acquire.fetch(
        desk, doi, part=part, arxiv=arxiv, si_doi=si_doi, retry=retry, via_library=via_library
    )
    if result["status"] == "in_library":
        options = [i["attachment"] for i in result["files"] if i["role"] == part]
        if len(options) != 1:
            return dict(result, status="check_roles")
        library, key = "users/0", options[0]
    elif result["status"] == "ready":
        library, key = result["library"], result["attachment"]
    else:
        return result
    parent = result["parent"]
    if file_to:
        if library != "local/0":
            result["filing"] = dict(status="already_in_library", collection_verified=False)
        else:
            try:
                result["filing"] = filing.file_once(desk, result, file_to, confirm_file)
            except Problem as error:
                result["filing"] = dict(status="needs_review", error=str(error))
            except (httpx.HTTPError, sqlite3.Error, OSError, ValueError, KeyError):
                result["filing"] = dict(status="needs_review", error="check_prior_save")
    if question.strip():
        try:
            result["reading"] = dict(
                basis="local_excerpts",
                **locate(
                    desk,
                    library,
                    parent,
                    question,
                    attachments=[key],
                    keywords=keywords,
                    limit=2,
                    budget=1700,
                ),
            )
        except Problem as error:
            result["reading"] = dict(status="error", error=str(error))
    if at:
        try:
            result["location"] = desk.read(library=library, parent=parent, attachment=key, at=at)
        except Problem as error:
            result["location"] = dict(status="error", error=str(error))
    return result
