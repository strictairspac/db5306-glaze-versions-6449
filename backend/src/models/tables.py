from sqlalchemy import (JSON, BigInteger, Column, ForeignKey, Index,
                        Integer, LargeBinary, MetaData, String, Table, Text,
                        UniqueConstraint)
from sqlalchemy.dialects.mysql import LONGTEXT

schema = MetaData()

# MySQL stores JSON/TEXT inline up to 64 KiB; evidence segments are therefore
# bounded and use LONGTEXT so a segment cannot be silently truncated.
segment_payload = Text().with_variant(LONGTEXT(), 'mysql')

users = Table('accounts', schema,
    Column('id', Integer, primary_key=True),
    Column('username', String(40), nullable=False, unique=True),
    Column('password_hash', String(200), nullable=False),
    Column('role', String(20), nullable=False))
cases = Table('business_cases', schema,
    Column('id', Integer, primary_key=True),
    Column('slug', String(64), nullable=False, unique=True),
    Column('title', String(120), nullable=False),
    Column('payload', JSON, nullable=False),
    Column('author', String(40), nullable=False),
    Column('created_at', String(32), nullable=False))
runs = Table('business_runs', schema,
    Column('id', Integer, primary_key=True),
    Column('case_id', ForeignKey('business_cases.id'), nullable=False, index=True),
    Column('status', String(20), nullable=False, index=True),
    Column('owner', String(40), nullable=False),
    Column('attempt_token', String(36)),
    Column('started_at', String(32)),
    Column('finished_at', String(32)),
    Column('created_at', String(32), nullable=False),
    Column('error', Text))
evidence = Table('business_evidence', schema,
    Column('id', Integer, primary_key=True),
    Column('run_id', ForeignKey('business_runs.id'), nullable=False, unique=True),
    # Legacy evidence (written before segmentation) keeps its whole report here.
    Column('report', JSON, nullable=True),
    Column('digest', String(64), nullable=False),
    Column('summary', Text),
    Column('metrics', JSON),
    Column('segment_count', Integer),
    Column('byte_size', BigInteger),
    Column('state', String(16)),
    Column('reviewer', String(40)),
    Column('review_note', String(500)),
    Column('reviewed_at', String(32)))
evidence_segments = Table('business_evidence_segments', schema,
    Column('id', Integer, primary_key=True),
    Column('run_id', ForeignKey('business_runs.id'), nullable=False),
    Column('segment_index', Integer, nullable=False),
    Column('kind', String(16), nullable=False),
    Column('section_index', Integer),
    Column('section_title', String(64)),
    Column('part_index', Integer),
    Column('row_start', Integer),
    Column('row_count', Integer, nullable=False),
    Column('payload', segment_payload, nullable=False),
    Column('digest', String(64), nullable=False),
    Column('byte_size', Integer, nullable=False),
    Column('created_at', String(32), nullable=False),
    UniqueConstraint('run_id', 'segment_index', name='uq_evidence_segment_index'))
Index('ix_evidence_segments_run', evidence_segments.c.run_id)
audit = Table('audit_events', schema,
    Column('id', Integer, primary_key=True),
    Column('actor', String(40), nullable=False),
    Column('action', String(32), nullable=False),
    Column('reference', String(50), nullable=False),
    Column('created_at', String(32), nullable=False))
