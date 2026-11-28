"""Evidence responses built from stored segments.

Evidence can exceed the worker's available memory, so the API never loads a
whole report at once: the detail view exposes metrics plus a section/segment
index, each segment is fetched and checksum-verified on its own in its
original order, and the download streams the canonical bytes as stored.
"""

from fastapi import HTTPException
from starlette.responses import Response, StreamingResponse

from src.services import evidence_store
from src.utils.encoding import canonical


def _failure(exc):
    if str(exc) == '找不到该证据':
        return HTTPException(404, str(exc))
    return HTTPException(409, f'证据核对未通过：{exc}')


def _verified(identity):
    try:
        return evidence_store.verified(identity)
    except evidence_store.EvidenceIncomplete as exc:
        raise _failure(exc) from None


def listing():
    return evidence_store.listing()


def detail(identity):
    try:
        item = evidence_store.detail(identity)
        item['sections'] = evidence_store.sections(identity)
        return item
    except evidence_store.EvidenceIncomplete as exc:
        raise HTTPException(404, str(exc)) from None


def segment(identity, index):
    try:
        return evidence_store.segment_payload(identity, index)
    except evidence_store.EvidenceIncomplete as exc:
        raise _failure(exc) from None


def download(identity):
    row = _verified(identity)
    filename = f'attachment; filename="evidence-{identity}.json"'
    if row['report'] is not None:
        return Response(canonical(row['report']), media_type='application/json',
                        headers={'Content-Disposition': filename,
                                 'X-Evidence-Digest': row['digest']})

    def body():
        yield from evidence_store.download_chunks(identity)

    return StreamingResponse(body(), media_type='application/json', headers={
        'Content-Disposition': filename,
        'X-Evidence-Digest': row['digest'],
        'X-Evidence-Segments': str(row['segment_count']),
    })
