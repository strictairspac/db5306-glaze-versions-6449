"""Behavioural checks for segmented precheck evidence.

Run from ``backend`` with ``python -m pytest tests -q``. Uses a local SQLite
file so the full store/verify/download path can be exercised without Docker.
"""

import hashlib
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = ROOT / 'tests' / '.tmp'
TMP.mkdir(exist_ok=True)
os.environ.setdefault('AUTH_KEY', 'test-key')
os.environ.setdefault('DB_DRIVER', 'sqlite')
os.environ.setdefault('DB_HOST', str(TMP / 'evidence.db'))
os.environ.setdefault('REDIS_URL', 'redis://127.0.0.1:1/0')

from sqlalchemy import delete, func, select  # noqa: E402

from src.config.settings import engine  # noqa: E402
from src.models import tables  # noqa: E402
from src.models.migrations import upgrade  # noqa: E402
from src.services import domain, evidence, evidence_store, workflow  # noqa: E402
from src.services.evidence_store import EvidenceIncomplete  # noqa: E402
from src.utils.encoding import canonical  # noqa: E402


@pytest.fixture(autouse=True)
def clean_database():
    upgrade(engine)
    with engine.begin() as conn:
        for table in (tables.evidence_segments, tables.evidence, tables.runs, tables.cases,
                      tables.audit, tables.users):
            conn.execute(delete(table))
    yield


def make_case(payload=None):
    payload = payload or domain.SPEC['sample']
    case = workflow.make_case('测试档案', payload, 'operator')
    return case['id']


def run_once(run_id, token, payload=None):
    evidence_store.execute(run_id, token, payload or domain.SPEC['sample'])


def claim_and_run(case_id, payload=None):
    run = workflow.enqueue(case_id, 'operator')
    job = workflow.claim()
    assert job and job[0] == run['id']
    run_once(job[0], job[1], payload)
    return run['id']


def expected_report(payload=None):
    return canonical(domain.solve(payload or domain.SPEC['sample']))


def download_bytes(evidence_id):
    return b''.join(evidence_store.download_chunks(evidence_id))


def segment_rows(run_id):
    with engine.connect() as conn:
        return conn.execute(select(tables.evidence_segments)
                            .where(tables.evidence_segments.c.run_id == run_id)
                            .order_by(tables.evidence_segments.c.segment_index)).mappings().all()


def test_sample_metrics_match_spec():
    report = domain.solve(domain.SPEC['sample'])
    for label, value in domain.SPEC['expect'].items():
        assert report['metrics'][label] == value


def test_segments_reassemble_to_canonical_report(minimum_segment_bytes):
    case_id = make_case()
    run_id = claim_and_run(case_id)
    row = evidence_store.verified(run_id)
    assert row['segment_count'] + 0 > 1
    payload = download_bytes(row['id'])
    assert payload == expected_report()
    assert hashlib.sha256(payload).hexdigest() == row['digest']
    assert len(payload) == row['byte_size']


@pytest.fixture
def minimum_segment_bytes(monkeypatch):
    """Force many small segments so boundary behaviour is exercised."""
    monkeypatch.setenv('EVIDENCE_SEGMENT_BYTES', '1024')
    import src.config.settings as settings
    monkeypatch.setattr(settings, 'segment_bytes', lambda: 1024)
    import src.services.evidence_store as store
    monkeypatch.setattr(store, 'segment_bytes', lambda: 1024)
    return 1024


def test_segments_keep_original_order_and_cover_every_row(minimum_segment_bytes):
    case_id = make_case()
    run_id = claim_and_run(case_id)
    report = domain.solve(domain.SPEC['sample'])
    manifest = evidence_store.sections(run_id)
    assert [section['title'] for section in manifest] == [s['title'] for s in report['sections']]
    fetched = []
    for section, source in zip(manifest, report['sections']):
        assert section['row_count'] == len(source['rows'])
        rows = []
        expected_start = 0
        for part in section['segments']:
            assert part['row_start'] == expected_start
            body = evidence_store.segment_payload(run_id, part['index'])
            assert body['section_title'] == section['title']
            assert len(body['rows']) == part['row_count']
            expected_start += part['row_count']
            rows.extend(body['rows'])
        assert rows == source['rows']
        fetched.extend(rows)
    assert fetched == [row for section in report['sections'] for row in section['rows']]


def test_retry_reuses_intact_segments_and_rewrites_corrupt_ones(minimum_segment_bytes,
                                                                monkeypatch):
    case_id = make_case()
    run_id = claim_and_run(case_id)
    before = {row['segment_index']: dict(row) for row in segment_rows(run_id)}
    assert len(before) > 3
    # Simulate a corrupted middle segment and a crash: state back to writing.
    bad = sorted(before)[2]
    with engine.begin() as conn:
        conn.execute(tables.evidence_segments.update()
                     .where(tables.evidence_segments.c.run_id == run_id,
                            tables.evidence_segments.c.segment_index == bad)
                     .values(payload='[{"损坏":true}]',
                             digest=hashlib.sha256(b'[{"\xe6\x8d\x9f\xe5\x9d\x8f":true}]').hexdigest(),
                             byte_size=18))
        conn.execute(tables.evidence.update().where(tables.evidence.c.run_id == run_id)
                     .values(state='writing'))
        conn.execute(tables.runs.update().where(tables.runs.c.id == run_id)
                     .values(status='queued', attempt_token=None))
    job = workflow.claim()
    outcome = evidence.build_segments(domain.stream_evidence(domain.SPEC['sample']),
                                      evidence_store.DbStore(run_id, job[1]), target_bytes=1024)
    assert outcome.rewritten == 1
    assert outcome.reused == outcome.segment_count - 1
    evidence_store.execute(run_id, job[1], domain.SPEC['sample'])
    after = segment_rows(run_id)
    assert len(after) == len(before)
    assert [row['segment_index'] for row in after] == sorted(before)
    row = evidence_store.verified(run_id)
    assert download_bytes(row['id']) == expected_report()


def test_retry_does_not_record_duplicate_versions_or_new_evidence_row(minimum_segment_bytes):
    case_id = make_case()
    run_id = claim_and_run(case_id)
    count_before = len(segment_rows(run_id))
    with engine.connect() as conn:
        evidence_before = conn.execute(select(func.count()).select_from(tables.evidence)
                                       .where(tables.evidence.c.run_id == run_id)).scalar_one()
        versions_before = conn.execute(select(func.count()).select_from(tables.evidence_segments)
                                       .where(tables.evidence_segments.c.run_id == run_id,
                                              tables.evidence_segments.c.section_title ==
                                              '逐版本留存依据')).scalar_one()
    with engine.begin() as conn:
        conn.execute(tables.evidence.update().where(tables.evidence.c.run_id == run_id)
                     .values(state='writing'))
        conn.execute(tables.runs.update().where(tables.runs.c.id == run_id)
                     .values(status='queued', attempt_token=None))
    job = workflow.claim()
    evidence_store.execute(run_id, job[1], domain.SPEC['sample'])
    assert len(segment_rows(run_id)) == count_before
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(tables.evidence)
                            .where(tables.evidence.c.run_id == run_id)).scalar_one() == evidence_before
        assert conn.execute(select(func.count()).select_from(tables.evidence_segments)
                            .where(tables.evidence_segments.c.run_id == run_id,
                                   tables.evidence_segments.c.section_title ==
                                   '逐版本留存依据')).scalar_one() == versions_before


def test_resume_after_partial_build_keeps_every_row_once(minimum_segment_bytes):
    """A crash mid-build leaves a prefix; the retry fills only the missing tail."""
    case_id = make_case()
    run_id = claim_and_run(case_id)
    before = segment_rows(run_id)
    assert len(before) > 3
    keep = before[: len(before) // 2]
    report_rows = [row for section in domain.solve(domain.SPEC['sample'])['sections']
                   for row in section['rows']]
    with engine.begin() as conn:
        conn.execute(delete(tables.evidence_segments).where(
            tables.evidence_segments.c.run_id == run_id,
            tables.evidence_segments.c.segment_index >= keep[-1]['segment_index'] + 1))
        conn.execute(tables.evidence.update().where(tables.evidence.c.run_id == run_id)
                     .values(state='writing'))
        conn.execute(tables.runs.update().where(tables.runs.c.id == run_id)
                     .values(status='queued', attempt_token=None))
    job = workflow.claim()
    outcome = evidence.build_segments(domain.stream_evidence(domain.SPEC['sample']),
                                      evidence_store.DbStore(run_id, job[1]), target_bytes=1024)
    assert outcome.reused == len(keep)
    assert outcome.created == outcome.segment_count - len(keep)
    evidence_store.execute(run_id, job[1], domain.SPEC['sample'])
    row = evidence_store.verified(run_id)
    assert row['segment_count'] == len(before)
    segments = segment_rows(run_id)
    persisted = [item for segment in segments for item in json.loads(segment['payload'])]
    assert persisted == report_rows


def test_superseded_attempt_cannot_write_segments(minimum_segment_bytes):
    case_id = make_case()
    run_id = claim_and_run(case_id)
    with engine.begin() as conn:
        conn.execute(tables.runs.update().where(tables.runs.c.id == run_id)
                     .values(status='queued', attempt_token=None))
    old = workflow.claim()
    with engine.begin() as conn:
        conn.execute(tables.runs.update().where(tables.runs.c.id == run_id)
                     .values(status='queued', attempt_token=None))
    fresh = workflow.claim()
    assert fresh[1] != old[1]
    stale = evidence_store.DbStore(run_id, old[1])
    segment = evidence.Segment(index=99, kind='reads', section_index=1, section_title='x',
                                part_index=0, row_start=0, row_count=0, payload='[]',
                                digest=hashlib.sha256(b'[]').hexdigest(), byte_size=2)
    with pytest.raises(evidence_store.StaleAttempt):
        stale.put(segment)
    with pytest.raises(evidence_store.StaleAttempt):
        stale.delete(0)
    assert evidence_store.DbStore(run_id, fresh[1]).get(99) is None


def test_concurrent_same_case_runs_keep_segments_separate():
    case_id = make_case()
    first = workflow.enqueue(case_id, 'operator')['id']
    second = workflow.enqueue(case_id, 'operator')['id']
    assert first != second
    tokens = {}
    for _ in range(2):
        job = workflow.claim()
        tokens[job[0]] = job[1]
    for run_id, token in tokens.items():
        evidence_store.execute(run_id, token, domain.SPEC['sample'])
    assert set(tokens) == {first, second}
    for run_id in (first, second):
        with engine.connect() as conn:
            ev = conn.execute(select(tables.evidence).where(tables.evidence.c.run_id == run_id)).mappings().one()
        assert len(segment_rows(run_id)) == ev['segment_count']
        assert download_bytes(ev['id']) == expected_report()


def test_missing_segment_blocks_download_and_signing(minimum_segment_bytes):
    case_id = make_case()
    run_id = claim_and_run(case_id)
    with engine.connect() as conn:
        ev = conn.execute(select(tables.evidence).where(tables.evidence.c.run_id == run_id)).mappings().one()
    victim = segment_rows(run_id)[1]['segment_index']
    with engine.begin() as conn:
        conn.execute(delete(tables.evidence_segments)
                     .where(tables.evidence_segments.c.run_id == run_id,
                            tables.evidence_segments.c.segment_index == victim))
    with pytest.raises(EvidenceIncomplete, match='缺段'):
        evidence_store.verified(ev['id'])
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as excinfo:
        workflow.review(ev['id'], '复核通过', 'reviewer')
    assert excinfo.value.status_code == 409
    from src.controllers import workflow as views
    with pytest.raises(HTTPException) as excinfo:
        views.download(ev['id'])
    assert excinfo.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        views.download(999999)
    assert missing.value.status_code == 404


def test_tampered_segment_is_rejected_by_viewer(minimum_segment_bytes):
    case_id = make_case()
    run_id = claim_and_run(case_id)
    with engine.connect() as conn:
        ev = conn.execute(select(tables.evidence).where(tables.evidence.c.run_id == run_id)).mappings().one()
    target = next(row for row in segment_rows(run_id) if '"是"' in row['payload'])
    tampered = target['payload'].replace('"是"', '"否"')
    with engine.begin() as conn:
        conn.execute(tables.evidence_segments.update()
                     .where(tables.evidence_segments.c.run_id == run_id,
                            tables.evidence_segments.c.segment_index == target['segment_index'])
                     .values(payload=tampered))
    with pytest.raises(EvidenceIncomplete):
        evidence_store.verified(ev['id'])
    with pytest.raises(EvidenceIncomplete):
        evidence_store.segment_payload(ev['id'], target['segment_index'])
    from src.controllers import workflow as views
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as excinfo:
        views.download(ev['id'])
    assert excinfo.value.status_code == 409
    with pytest.raises(HTTPException) as excinfo:
        views.segment(ev['id'], target['segment_index'])
    assert excinfo.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        views.segment(999999, 0)
    assert missing.value.status_code == 404


def test_signing_requires_complete_evidence_and_is_once():
    case_id = make_case()
    run_id = claim_and_run(case_id)
    with engine.connect() as conn:
        ev = conn.execute(select(tables.evidence).where(tables.evidence.c.run_id == run_id)).mappings().one()
    signed = workflow.review(ev['id'], '逐段核对通过', 'reviewer')
    assert signed['reviewer'] == 'reviewer'
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as excinfo:
        workflow.review(ev['id'], '再次签署', 'reviewer')
    assert excinfo.value.status_code == 409


def test_legacy_evidence_opens_and_downloads_unchanged():
    report = domain.solve(domain.SPEC['sample'])
    blob = canonical(report)
    with engine.begin() as conn:
        case_id = conn.execute(tables.cases.insert().values(
            slug='legacy', title='旧证据', payload=domain.SPEC['sample'],
            author='operator', created_at='2026-01-01T00:00:00+00:00')).inserted_primary_key[0]
        run_id = conn.execute(tables.runs.insert().values(
            case_id=case_id, status='complete', owner='operator',
            created_at='2026-01-01T00:00:00+00:00')).inserted_primary_key[0]
        evidence_id = conn.execute(tables.evidence.insert().values(
            run_id=run_id, report=report, digest=hashlib.sha256(blob).hexdigest(),
        )).inserted_primary_key[0]
    from src.controllers import workflow as views
    assert evidence_store.verified(evidence_id)['report'] is not None
    assert download_bytes(evidence_id) == blob
    assert views.download(evidence_id).body == blob
    listed = evidence_store.listing()
    assert listed and listed[0]['legacy'] is True
    detail = evidence_store.detail(evidence_id)
    assert detail['state'] == 'legacy'


def test_report_order_of_input_rows_does_not_change_evidence():
    payload = json.loads(json.dumps(domain.SPEC['sample']))
    payload['versions'] = list(reversed(payload['versions']))
    payload['snapshots'] = list(reversed(payload['snapshots']))
    first = canonical(domain.solve(domain.SPEC['sample']))
    assert canonical(domain.solve(payload)) == first


def test_failed_attempt_does_not_publish_partial_evidence():
    case_id = make_case()
    run = workflow.enqueue(case_id, 'operator')
    job = workflow.claim()
    assert job[0] == run['id']
    with engine.begin() as conn:
        conn.execute(tables.evidence.insert().values(
            run_id=run['id'], report=None, digest='', state='writing',
            segment_count=0, byte_size=0))
    evidence_store.fail(job[0], job[1], '输入有误')
    with engine.connect() as conn:
        run_row = conn.execute(select(tables.runs).where(tables.runs.c.id == run['id'])).mappings().one()
    assert run_row['status'] == 'failed'
    assert evidence_store.listing() == []
    retried = workflow.retry(run['id'], 'operator')
    assert retried['status'] == 'queued'
    job = workflow.claim()
    evidence_store.execute(job[0], job[1], domain.SPEC['sample'])
    with engine.connect() as conn:
        ev = conn.execute(select(tables.evidence).where(tables.evidence.c.run_id == run['id'])).mappings().one()
    assert ev['state'] == 'complete'
    assert download_bytes(ev['id']) == expected_report()


def test_empty_ledger_returns_complete_evidence():
    payload = {'head_seq': 0, 'snapshots': [], 'versions': []}
    case_id = make_case(payload)
    run_id = claim_and_run(case_id, payload)
    with engine.connect() as conn:
        ev = conn.execute(select(tables.evidence).where(tables.evidence.c.run_id == run_id)).mappings().one()
    assert ev['state'] == 'complete'
    assert download_bytes(ev['id']) == expected_report(payload)
    assert [section['title'] for section in evidence_store.sections(ev['id'])] == \
        ['回收低水位依据', '配方读取与回收后复核', '逐版本留存依据', '待核准回收批单']


def test_stale_attempt_cannot_overwrite_completed_evidence():
    case_id = make_case()
    run = workflow.enqueue(case_id, 'operator')
    job = workflow.claim()
    evidence_store.execute(job[0], job[1], domain.SPEC['sample'])
    with pytest.raises(evidence_store.StaleAttempt):
        evidence_store.execute(job[0], 'old-token', domain.SPEC['sample'])
    assert download_bytes(evidence_store.detail(job[0])['id']) == expected_report()


def test_large_report_is_built_in_small_segments_with_flat_memory(monkeypatch):
    """A report far larger than the segment budget still round-trips exactly.

    The input stays below the 512 KiB submission limit; the report grows from
    the snapshot x formula read matrix, as it does in production.
    """
    monkeypatch.setenv('EVIDENCE_SEGMENT_BYTES', '2048')
    import src.config.settings as settings
    monkeypatch.setattr(settings, 'segment_bytes', lambda: 2048)
    import src.services.evidence_store as store
    monkeypatch.setattr(store, 'segment_bytes', lambda: 2048)
    versions = []
    for formula in range(400):
        for step in range(1, 9):
            versions.append({'formula_id': f'GL-{formula:03d}', 'commit_seq': step * 2,
                             'operation': '写入', 'recipe': f'釉 {formula}-{step}'})
    snapshots = [{'snapshot_id': f'快照-{n:02d}', 'read_seq': n} for n in range(1, 61)]
    payload = {'head_seq': 100, 'snapshots': snapshots, 'versions': versions}
    assert len(canonical(payload)) < 512 * 1024
    case_id = make_case(payload)
    run_id = claim_and_run(case_id, payload)
    with engine.connect() as conn:
        ev = conn.execute(select(tables.evidence).where(tables.evidence.c.run_id == run_id)).mappings().one()
    assert ev['byte_size'] > 3 * 1024 * 1024
    assert ev['segment_count'] > 1000
    biggest = max(row['byte_size'] for row in segment_rows(run_id))
    assert biggest <= 2048 + 1024
    assert download_bytes(ev['id']) == expected_report(payload)
    manifest = evidence_store.sections(ev['id'])
    assert [s['title'] for s in manifest] == ['回收低水位依据', '配方读取与回收后复核',
                                              '逐版本留存依据', '待核准回收批单']
    assert sum(s['row_count'] for s in manifest) == sum(
        len(section['rows']) for section in domain.solve(payload)['sections'])


def test_upgrade_adds_segmented_columns_to_first_release_schema():
    """Simulate the published first-release table and upgrade it in place."""
    from sqlalchemy import create_engine, inspect, text
    from src.models import tables
    from src.models.migrations import upgrade
    path = TMP / 'legacy-schema.db'
    if path.exists():
        path.unlink()
    legacy = create_engine(f'sqlite:///{path}')
    with legacy.begin() as conn:
        conn.execute(text('CREATE TABLE business_evidence (id INTEGER PRIMARY KEY, '
                          'run_id INTEGER NOT NULL UNIQUE, report JSON NOT NULL, '
                          'digest VARCHAR(64) NOT NULL, reviewer VARCHAR(40), '
                          'review_note VARCHAR(500), reviewed_at VARCHAR(32))'))
    upgrade(legacy)
    columns = {column['name']: column for column in inspect(legacy).get_columns('business_evidence')}
    for added in ('summary', 'metrics', 'segment_count', 'byte_size', 'state'):
        assert added in columns, added
    assert 'business_evidence_segments' in inspect(legacy).get_table_names()
    # Idempotent: running again leaves the schema as is.
    upgrade(legacy)
    legacy.dispose()
