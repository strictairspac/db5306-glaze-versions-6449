"""Segmented evidence: assemble a report as canonical JSON byte fragments.

The precheck report can be much larger than the worker's available memory, so
it is never materialised as one string. Rows leave the domain stream row by
row, are packed into bounded segments keeping their original order, and the
whole-report SHA-256 is computed over exactly the canonical JSON bytes that a
download reproduces from those segments.

Each segment payload is a standalone JSON array of report rows. A segment is
verified on its own (payload digest and byte size) and the whole report digest
is recomputed from the segments in index order, which is also the "original
method" documented for evidence: canonical UTF-8 JSON with sorted keys and no
extra whitespace, hashed with SHA-256.
"""

import hashlib
from dataclasses import dataclass

from src.utils.encoding import canonical

DEFAULT_SEGMENT_BYTES = 256 * 1024
SECTION_KINDS = {
    "回收低水位依据": "basis",
    "配方读取与回收后复核": "reads",
    "逐版本留存依据": "versions",
    "待核准回收批单": "batches",
}


@dataclass(frozen=True, slots=True)
class Segment:
    index: int
    kind: str
    section_index: int
    section_title: str
    part_index: int
    row_start: int
    row_count: int
    payload: str
    digest: str
    byte_size: int


@dataclass(frozen=True, slots=True)
class BuildOutcome:
    digest: str
    segment_count: int
    byte_size: int
    summary: str | None
    metrics: dict | None
    reused: int
    rewritten: int
    created: int
    removed: int


class MemorySink:
    """In-memory sink used by tests; also the reference behaviour of the DB sink."""

    def __init__(self, segments=None):
        self.segments = dict(segments or {})
        self.puts = []
        self.deletes = []

    def get(self, index):
        return self.segments.get(index)

    def indices(self):
        return list(self.segments)

    def put(self, segment):
        self.segments[segment.index] = segment
        self.puts.append(segment.index)

    def delete(self, index):
        self.segments.pop(index, None)
        self.deletes.append(index)


def build_segments(events, store=None, target_bytes=DEFAULT_SEGMENT_BYTES):
    """Consume the domain event stream and persist canonical report segments.

    ``store`` holds the segments of one execution (``get``/``indices``/
    ``put``/``delete``). A segment is compared with the one already stored at
    the same index: an intact segment whose bytes match is reused untouched,
    while a corrupted or stale one is overwritten in place. Segments are keyed
    by index, so a retry never appends duplicate rows, and only one existing
    segment is loaded at a time, keeping memory bounded by the segment size.
    """
    store = store if store is not None else MemorySink()
    target_bytes = max(256, int(target_bytes))

    metrics = None
    summary = None
    hasher = None
    assembled_bytes = 0
    segment_index = 0
    reused = rewritten = created = removed = 0
    seen = set()

    buffer = []
    buffer_len = 0
    section_index = -1
    section_title = None
    part_index = 0
    row_start = 0
    section_has_segment = False
    section_has_row = False

    def feed(chunk):
        nonlocal assembled_bytes
        hasher.update(chunk)
        assembled_bytes += len(chunk)

    def flush(force_empty=False):
        nonlocal buffer, buffer_len, segment_index, part_index, row_start
        nonlocal section_has_segment, reused, rewritten, created
        if not buffer and not force_empty:
            return
        payload_bytes = b'[' + b','.join(buffer) + b']'
        payload = payload_bytes.decode('utf-8')
        digest = hashlib.sha256(payload_bytes).hexdigest()
        segment = Segment(
            index=segment_index,
            kind=SECTION_KINDS.get(section_title, 'section'),
            section_index=section_index,
            section_title=section_title or '',
            part_index=part_index,
            row_start=row_start,
            row_count=len(buffer),
            payload=payload,
            digest=digest,
            byte_size=len(payload_bytes),
        )
        prior = store.get(segment_index)
        if prior is not None and prior.payload == payload and prior.digest == digest:
            reused += 1
        else:
            store.put(segment)
            if prior is None:
                created += 1
            else:
                rewritten += 1
        seen.add(segment_index)
        segment_index += 1
        part_index += 1
        row_start += len(buffer)
        buffer = []
        buffer_len = 0
        section_has_segment = True

    def open_section(title):
        nonlocal section_index, section_title, part_index, row_start
        nonlocal section_has_segment, section_has_row, hasher
        if hasher is None:
            hasher = hashlib.sha256()
            feed(b'{"metrics":' + canonical(metrics) + b',"sections":[')
        elif section_index >= 0:
            feed(b',')
        section_index += 1
        section_title = title
        part_index = 0
        row_start = 0
        section_has_segment = False
        section_has_row = False
        feed(b'{"rows":[')

    def close_section():
        if section_index < 0:
            return
        flush(force_empty=not section_has_segment)
        feed(b'],"title":' + canonical(section_title) + b'}')

    for event in events:
        kind = event[0]
        if kind == 'metrics':
            metrics = event[1]
        elif kind == 'summary':
            summary = event[1]
        elif kind == 'section':
            close_section()
            open_section(event[1])
        elif kind == 'row':
            row_bytes = canonical(event[1])
            if section_has_row:
                feed(b',')
            feed(row_bytes)
            section_has_row = True
            buffer.append(row_bytes)
            buffer_len += len(row_bytes) + 1
            if buffer_len >= target_bytes:
                flush()
        else:
            raise ValueError(f'未知的报告事件：{kind}')

    if hasher is None:
        hasher = hashlib.sha256()
        feed(b'{"metrics":' + canonical(metrics) + b',"sections":[')
    else:
        close_section()
    feed(b'],"summary":' + canonical(summary) + b'}')

    for stale in sorted(index for index in store.indices() if index not in seen):
        store.delete(stale)
        removed += 1

    return BuildOutcome(
        digest=hasher.hexdigest(),
        segment_count=segment_index,
        byte_size=assembled_bytes,
        summary=summary,
        metrics=metrics,
        reused=reused,
        rewritten=rewritten,
        created=created,
        removed=removed,
    )


def assembled_chunks(metrics, summary, segments):
    """Rebuild the canonical report byte stream from ordered segments."""
    segments = sorted(segments, key=lambda segment: segment.index)
    yield b'{"metrics":' + canonical(metrics) + b',"sections":['
    open_section = False
    current_section = None
    section_title = None
    first_row = True
    for segment in segments:
        if segment.section_index != current_section:
            if open_section:
                yield b'],"title":' + canonical(section_title) + b'}'
                yield b','
            current_section = segment.section_index
            section_title = segment.section_title
            first_row = True
            open_section = True
            yield b'{"rows":['
        payload = segment.payload.encode('utf-8')
        if not (payload.startswith(b'[') and payload.endswith(b']')):
            raise ValueError(f'证据段 {segment.index} 不是 JSON 数组')
        inner = payload[1:-1]
        if inner:
            if not first_row:
                yield b','
            first_row = False
            yield inner
    if open_section:
        yield b'],"title":' + canonical(section_title) + b'}'
    yield b'],"summary":' + canonical(summary) + b'}'


def report_bytes(metrics, summary, segments):
    return b''.join(assembled_chunks(metrics, summary, segments))


def report_digest(metrics, summary, segments):
    digest = hashlib.sha256()
    for chunk in assembled_chunks(metrics, summary, segments):
        digest.update(chunk)
    return digest.hexdigest()


def verify_segment(segment):
    """Return None when the segment payload matches its recorded digest."""
    if not isinstance(segment.payload, str):
        return '证据段内容缺失'
    payload = segment.payload.encode('utf-8')
    if len(payload) != segment.byte_size:
        return f'证据段 {segment.index} 字节数与存证不符'
    if hashlib.sha256(payload).hexdigest() != segment.digest:
        return f'证据段 {segment.index} 校验码不符'
    return None
