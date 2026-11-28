import os
from sqlalchemy import URL, create_engine
from redis import Redis

DRIVER = os.getenv('DB_DRIVER', 'postgresql+psycopg')
IS_MYSQL = DRIVER.startswith('mysql')
DATABASE = os.getenv('DB_NAME', 'workflow')
if DRIVER.startswith('sqlite'):
    # Local/test use only: DB_HOST is a file path such as /tmp/workflow.db.
    URL = f"sqlite:///{os.getenv('DB_HOST', ':memory:')}"
    engine = create_engine(URL, pool_pre_ping=True,
                           connect_args={'check_same_thread': False} if ':memory:' in URL else {})
else:
    try:
        port = int(os.getenv('DB_PORT', '3306'))
    except ValueError:
        port = 3306
    URL = URL.create(DRIVER, username=os.getenv('DB_USER', 'app'),
                     password=os.getenv('DB_PASSWORD', 'local-db-demo'),
                     host=os.getenv('DB_HOST', 'db'), port=port, database=DATABASE,
                     query={'charset': 'utf8mb4'} if IS_MYSQL else {})
    engine = create_engine(URL, pool_pre_ping=True)
cache = Redis.from_url(os.getenv('REDIS_URL', 'redis://redis:6379/0'), socket_timeout=3)
AUTH_KEY = os.getenv('AUTH_KEY', 'dev-insecure-key')
ARTIFACTS = os.getenv('ARTIFACTS_DIR', '/work')


def segment_bytes():
    """Upper bound for one evidence segment payload, chosen to fit memory."""
    try:
        value = int(os.getenv('EVIDENCE_SEGMENT_BYTES', '262144'))
    except ValueError:
        value = 262144
    return min(max(value, 1024), 4 * 1024 * 1024)
