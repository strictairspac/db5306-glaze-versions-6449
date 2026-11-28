"""Small, idempotent schema upgrades for existing demo databases.

The first release stored one whole report in ``business_evidence.report``.
Segmented evidence needs that column to be nullable plus a few metadata
columns. ``MetaData.create_all`` does not alter existing tables, so the
published deployment is upgraded in place here.
"""

import logging

from sqlalchemy import inspect, text

from src.models.tables import evidence, evidence_segments, schema

LOG = logging.getLogger(__name__)

# Columns added after the first release, as dialect-specific DDL.
ADDITIONS = {
    'mysql': {
        'summary': 'TEXT NULL',
        'metrics': 'JSON NULL',
        'segment_count': 'INT NULL',
        'byte_size': 'BIGINT NULL',
        'state': 'VARCHAR(16) NULL',
    },
    'sqlite': {
        'summary': 'TEXT NULL',
        'metrics': 'JSON NULL',
        'segment_count': 'INTEGER NULL',
        'byte_size': 'BIGINT NULL',
        'state': 'VARCHAR(16) NULL',
    },
    'postgresql': {
        'summary': 'TEXT NULL',
        'metrics': 'JSON NULL',
        'segment_count': 'INTEGER NULL',
        'byte_size': 'BIGINT NULL',
        'state': 'VARCHAR(16) NULL',
    },
}
REPORT_NULLABLE = {'mysql': 'JSON NULL', 'postgresql': 'JSON NULL',
                   'sqlite': 'JSON NULL'}


def _column_names(conn, table):
    return {column['name'] for column in inspect(conn).get_columns(table)}


def _add_missing_columns(conn, dialect):
    # MariaDB drivers report "mariadb"; its DDL matches MySQL's.
    family = 'mysql' if dialect in ('mysql', 'mariadb') else dialect
    additions = ADDITIONS.get(family)
    if additions is None:
        LOG.warning('No in-place upgrade for dialect %s; create a fresh database', dialect)
        return
    existing = _column_names(conn, evidence.name)
    for name, ddl in additions.items():
        if name not in existing:
            conn.execute(text(f'ALTER TABLE {evidence.name} ADD COLUMN {name} {ddl}'))
    # Existing databases declare report NOT NULL; segmented rows leave it empty.
    columns = {column['name']: column for column in inspect(conn).get_columns(evidence.name)}
    report = columns.get('report')
    if report is not None and not report.get('nullable', True):
        if family == 'mysql':
            conn.execute(text(f'ALTER TABLE {evidence.name} MODIFY report {REPORT_NULLABLE[family]}'))
        elif family == 'postgresql':
            conn.execute(text(f'ALTER TABLE {evidence.name} ALTER COLUMN report DROP NOT NULL'))
        else:
            LOG.warning('business_evidence.report stays NOT NULL on %s; legacy-only evidence', dialect)


def upgrade(engine):
    schema.create_all(engine)
    dialect = engine.dialect.name
    with engine.begin() as conn:
        _add_missing_columns(conn, dialect)
    return {'evidence_segments': evidence_segments.name, 'dialect': dialect}
