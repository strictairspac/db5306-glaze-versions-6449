"""Persist, verify and serve segmented precheck evidence.

An execution writes its evidence in bounded segments keyed by run id and
segment index. A retry of the same execution reuses segments that are intact,
rewrites corrupted ones in place, and never repeats rows. Signing and download
are only open once every segment is present and the whole-report digest has
been recomputed from the stored segments.
"""

import hashlib
import json

from sqlalchemy import delete, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.config.settings import engine, segment_bytes
from src.constants.workflow import Status
from src.models.tables import audit, evidence, evidence_segments, runs
from src.utils.encoding import canonical
from src.utils.time import utc_time

from . import domain
from . import evidence as builder


class StaleAttempt(Exception):
    """The run was re-claimed or finished before this attempt could write."""


class EvidenceIncomplete(Exception):
    """Segments are missing, corrupted, or do not reproduce the stored digest."""


def _log(conn, action, run_id):
    conn.execute(audit.insert().values(actor='worker', action=action,
                                       reference=str(run_id), created_at=utc_time()))


class DbStore:
    """Segment store for one execution; loads one existing segment at a time.

    Every write re-checks the attempt token, so a superseded worker cannot add
    or remove segments belonging to a newer attempt of the same execution.
    """

    def __init__(self, run_id, token):
        self.run_id = run_id
        self.token = token

    def indices(self):
        with engine.connect() as conn:
            rows = conn.execute(select(evidence_segments.c.segment_index)
                                .where(evidence_segments.c.run_id == self.run_id)).scalars()
            return list(rows)

    def get(self, index):
        with engine.connect() as conn:
            row = conn.execute(select(evidence_segments).where(
                evidence_segments.c.run_id == self.run_id,
                evidence_segments.c.segment_index == index)).mappings().first()
        return _segment(row) if row else None

    def _claim(self, conn):
        if _claim(conn, self.run_id, self.token) is None:
            raise StaleAttempt()

    def put(self, segment):
        values = {
            'run_id': self.run_id,
            'segment_index': segment.index,
            'kind': segment.kind,
            'section_index': segment.section_index,
            'section_title': segment.section_title,
            'part_index': segment.part_index,
            'row_start': segment.row_start,
            'row_count': segment.row_count,
            'payload': segment.payload,
            'digest': segment.digest,
            'byte_size': segment.byte_size,
            'created_at': utc_time(),
        }
        with engine.begin() as conn:
            self._claim(conn)
            _upsert(conn, values)

    def delete(self, index):
        with engine.begin() as conn:
            self._claim(conn)
            conn.execute(delete(evidence_segments).where(
                evidence_segments.c.run_id == self.run_id,
                evidence_segments.c.segment_index == index))


def _segment(row):
    return builder.Segment(
        index=row['segment_index'],
        kind=row['kind'],
        section_index=row['section_index'],
        section_title=row['section_title'] or '',
        part_index=row['part_index'] or 0,
        row_start=row['row_start'] or 0,
        row_count=row['row_count'],
        payload=row['payload'],
        digest=row['digest'],
        byte_size=row['byte_size'],
    )


def _upsert(conn, values):
    dialect = conn.dialect.name
    updates = {key: value for key, value in values.items()
               if key not in ('run_id', 'segment_index')}
    if dialect == 'mysql':
        statement = mysql_insert(evidence_segments).values(**values)
        conn.execute(statement.on_duplicate_key_update(**updates))
    elif dialect == 'postgresql':
        statement = postgres_insert(evidence_segments).values(**values)
        conn.execute(statement.on_conflict_do_update(
            index_elements=['run_id', 'segment_index'], set_=updates))
    elif dialect == 'sqlite':
        statement = sqlite_insert(evidence_segments).values(**values)
        conn.execute(statement.on_conflict_do_update(
            index_elements=['run_id', 'segment_index'], set_=updates))
    else:
        count = conn.execute(evidence_segments.update().where(
            evidence_segments.c.run_id == values['run_id'],
            evidence_segments.c.segment_index == values['segment_index']).values(**updates)).rowcount
        if not count:
            conn.execute(evidence_segments.insert().values(**values))


def _claim(conn, run_id, token):
    return conn.execute(select(runs.c.id).where(
        runs.c.id == run_id, runs.c.attempt_token == token,
        runs.c.status == Status.RUNNING).with_for_update()).first()


class StoredSegments:
    """Stream stored segments in index order, validating each one's checksum.

    One cursor is used for the whole pass, and rows are checked for exactly the
    expected index, so a missing, duplicated, or out-of-order segment raises
    instead of silently shifting the rebuilt report.
    """

    def __init__(self, run_id, count):
        self.run_id = run_id
        self.count = count
        self.seen = []

    def __iter__(self):
        rows = select(evidence_segments).where(
            evidence_segments.c.run_id == self.run_id
        ).order_by(evidence_segments.c.segment_index).execution_options(stream_results=True)
        with engine.connect() as conn:
            expected = 0
            for row in conn.execute(rows).mappings():
                if row['segment_index'] != expected:
                    return
                segment = _segment(row)
                error = builder.verify_segment(segment)
                if error:
                    raise EvidenceIncomplete(error)
                self.seen.append(row['segment_index'])
                expected += 1
                yield segment


def _digest_over(metrics, summary, segments):
    digest = hashlib.sha256()
    byte_size = 0
    for chunk in builder.assembled_chunks(metrics, summary, segments):
        digest.update(chunk)
        byte_size += len(chunk)
    return digest.hexdigest(), byte_size


def begin_attempt(run_id, token):
    """Prepare the evidence row; return True when this attempt should rebuild."""
    with engine.begin() as conn:
        if _claim(conn, run_id, token) is None:
            raise StaleAttempt()
        row = conn.execute(select(evidence.c.id, evidence.c.state)
                           .where(evidence.c.run_id == run_id)).mappings().first()
        if row is None:
            conn.execute(evidence.insert().values(
                run_id=run_id, report=None, digest='', state='writing',
                segment_count=0, byte_size=0, summary=None, metrics=None))
            return True
        if row['state'] == 'complete':
            return False
        # A crashed or failed attempt keeps its segments. The retry reuses the
        # intact ones and rewrites the rest; metadata is refreshed at the end.
        conn.execute(evidence.update().where(evidence.c.id == row['id']).values(
            state='writing', digest='', segment_count=0, byte_size=0))
        return True


def execute(run_id, token, payload):
    if not begin_attempt(run_id, token):
        complete(run_id, token)
        return
    store = DbStore(run_id, token)
    outcome = builder.build_segments(domain.stream_evidence(payload), store,
                                     target_bytes=segment_bytes())
    # Re-read the stored segments and recompute the whole digest before the
    # evidence becomes signable/downloadable.
    digest, byte_size = _digest_over(
        outcome.metrics, outcome.summary,
        StoredSegments(run_id, outcome.segment_count))
    if digest != outcome.digest or byte_size != outcome.byte_size:
        raise EvidenceIncomplete('证据段复核与整份报告不一致')
    with engine.begin() as conn:
        if _claim(conn, run_id, token) is None:
            raise StaleAttempt()
        conn.execute(evidence.update().where(evidence.c.run_id == run_id).values(
            digest=digest, summary=outcome.summary, metrics=outcome.metrics,
            segment_count=outcome.segment_count, byte_size=outcome.byte_size,
            state='complete'))
        conn.execute(runs.update().where(runs.c.id == run_id).values(
            status=Status.COMPLETE, finished_at=utc_time(), error=None))
        _log(conn, Status.COMPLETE.value, run_id)


def complete(run_id, token):
    with engine.begin() as conn:
        if _claim(conn, run_id, token) is None:
            raise StaleAttempt()
        conn.execute(runs.update().where(runs.c.id == run_id).values(
            status=Status.COMPLETE, finished_at=utc_time(), error=None))
        _log(conn, Status.COMPLETE.value, run_id)


def fail(run_id, token, error):
    with engine.begin() as conn:
        count = conn.execute(runs.update().where(
            runs.c.id == run_id, runs.c.attempt_token == token,
            runs.c.status == Status.RUNNING).values(
            status=Status.FAILED, finished_at=utc_time(), error=error)).rowcount
        if count:
            conn.execute(evidence.update().where(
                evidence.c.run_id == run_id,
                evidence.c.state == 'writing').values(state='failed'))
            _log(conn, Status.FAILED.value, run_id)


def _state(row):
    if row['state']:
        return row['state']
    # Pre-segmentation rows hold the whole report and no state; they stay open.
    return 'legacy' if row['report'] is not None else 'failed'


def _summary_row(row):
    return {
        'id': row['id'],
        'run_id': row['run_id'],
        'digest': row['digest'],
        'summary': row['summary'],
        'segment_count': row['segment_count'],
        'byte_size': row['byte_size'],
        'state': _state(row),
        'legacy': _state(row) == 'legacy',
        'reviewer': row['reviewer'],
        'review_note': row['review_note'],
        'reviewed_at': row['reviewed_at'],
    }


SUMMARY_COLUMNS = [evidence.c.id, evidence.c.run_id, evidence.c.digest,
                   evidence.c.summary, evidence.c.segment_count, evidence.c.byte_size,
                   evidence.c.state, evidence.c.report, evidence.c.reviewer,
                   evidence.c.review_note, evidence.c.reviewed_at]


def listing():
    with engine.connect() as conn:
        rows = conn.execute(select(*SUMMARY_COLUMNS).order_by(evidence.c.id.desc())
                            .limit(100)).mappings().all()
        items = []
        for row in rows:
            if _state(row) in ('writing', 'failed'):
                continue
            item = _summary_row(row)
            if item['legacy']:
                # Old evidence is small (one JSON column) and opens as stored.
                item['sections'] = []
                item['report'] = row['report']
            else:
                item['sections'] = _sections(conn, row['id'])
            items.append(item)
    return items


def _row(conn, identity):
    return conn.execute(select(*SUMMARY_COLUMNS, evidence.c.metrics)
                        .where(evidence.c.id == identity)).mappings().first()


def detail(identity):
    with engine.connect() as conn:
        row = _row(conn, identity)
    if row is None:
        raise EvidenceIncomplete('找不到该证据')
    if _state(row) in ('writing', 'failed'):
        # Unfinished evidence is not published; only the run page shows it.
        raise EvidenceIncomplete('证据尚未完整核对，暂不能查阅')
    item = _summary_row(row)
    item['metrics'] = row['metrics']
    if item['legacy']:
        # Old evidence predates segmentation; its small report opens as stored.
        item['report'] = row['report']
    return item


def sections(identity):
    with engine.connect() as conn:
        return _sections(conn, identity)


def _sections(conn, identity):
    run_id = _run_id(conn, identity)
    rows = conn.execute(select(
        evidence_segments.c.section_index, evidence_segments.c.section_title,
        evidence_segments.c.segment_index, evidence_segments.c.part_index,
        evidence_segments.c.row_start, evidence_segments.c.row_count,
        evidence_segments.c.byte_size, evidence_segments.c.digest)
        .where(evidence_segments.c.run_id == run_id)
        .order_by(evidence_segments.c.segment_index)).mappings().all()
    grouped = []
    for row in rows:
        index = row['section_index']
        if not grouped or grouped[-1]['index'] != index:
            grouped.append({'index': index, 'title': row['section_title'],
                            'row_count': 0, 'segments': []})
        section = grouped[-1]
        section['row_count'] += row['row_count']
        section['segments'].append({
            'index': row['segment_index'],
            'part': row['part_index'],
            'row_start': row['row_start'],
            'row_count': row['row_count'],
            'byte_size': row['byte_size'],
            'digest': row['digest'],
        })
    return grouped


def _run_id(conn, identity):
    row = conn.execute(select(evidence.c.run_id).where(evidence.c.id == identity)).first()
    if row is None:
        raise EvidenceIncomplete('找不到该证据')
    return row[0]


def segment_payload(identity, index):
    with engine.connect() as conn:
        evidence_row = _row(conn, identity)
        if evidence_row is None:
            raise EvidenceIncomplete('找不到该证据')
        if _state(evidence_row) not in ('complete', 'legacy'):
            raise EvidenceIncomplete('证据尚未完整核对，暂不能查阅')
        run_id = evidence_row['run_id']
        row = conn.execute(select(evidence_segments).where(
            evidence_segments.c.run_id == run_id,
            evidence_segments.c.segment_index == index)).mappings().first()
    if row is None:
        raise EvidenceIncomplete(f'证据段 {index} 不存在')
    segment = _segment(row)
    error = builder.verify_segment(segment)
    if error:
        raise EvidenceIncomplete(error)
    return {
        'index': segment.index,
        'kind': segment.kind,
        'section_index': segment.section_index,
        'section_title': segment.section_title,
        'part': segment.part_index,
        'row_start': segment.row_start,
        'row_count': segment.row_count,
        'byte_size': segment.byte_size,
        'digest': segment.digest,
        'rows': json.loads(segment.payload),
    }


def verified(identity):
    """Return the evidence row after confirming the whole report is intact."""
    with engine.connect() as conn:
        row = _row(conn, identity)
    if row is None:
        raise EvidenceIncomplete('找不到该证据')
    state = _state(row)
    if state == 'legacy':
        payload = canonical(row['report'])
        if hashlib.sha256(payload).hexdigest() != row['digest']:
            raise EvidenceIncomplete('旧证据校验码与内容不符')
        return row
    if state != 'complete':
        raise EvidenceIncomplete('证据尚未完整核对，暂不能签署或下载')
    if not row['segment_count']:
        raise EvidenceIncomplete('证据没有分段存证，无法核对')
    segments = StoredSegments(row['run_id'], row['segment_count'])
    digest, byte_size = _digest_over(row['metrics'], row['summary'], segments)
    if len(segments.seen) != row['segment_count']:
        raise EvidenceIncomplete(
            f"证据缺段：应有 {row['segment_count']} 段，实存 {len(segments.seen)} 段")
    if digest != row['digest'] or byte_size != row['byte_size']:
        raise EvidenceIncomplete('证据校验码与分段内容不符')
    return row


def download_chunks(identity):
    """Yield the canonical report bytes in order; call verified() first."""
    with engine.connect() as conn:
        row = _row(conn, identity)
    if row is None:
        raise EvidenceIncomplete('找不到该证据')
    if row['report'] is not None:
        yield canonical(row['report'])
        return
    yield from builder.assembled_chunks(
        row['metrics'], row['summary'],
        StoredSegments(row['run_id'], row['segment_count']))
