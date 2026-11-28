import logging
from pathlib import Path
from threading import Event, Thread
from time import sleep

from src.config.settings import ARTIFACTS, cache
from src.services import evidence_store
from src.services.workflow import claim

HEARTBEAT = Path(ARTIFACTS) / 'worker-heartbeat'


def heartbeat(stop):
    while not stop.is_set():
        HEARTBEAT.touch()
        stop.wait(2)


def work():
    HEARTBEAT.unlink(missing_ok=True)
    while True:
        try:
            job = claim()
            HEARTBEAT.touch()
            if not job:
                cache.brpop('worker:wake', timeout=1)
                continue
            run_id, token, payload = job
            stop = Event()
            thread = Thread(target=heartbeat, args=(stop,), daemon=True)
            thread.start()
            try:
                evidence_store.execute(run_id, token, payload)
            except evidence_store.StaleAttempt:
                # Another attempt owns this run now; it stores the evidence.
                logging.info('Attempt superseded: %s', run_id)
            except evidence_store.EvidenceIncomplete as exc:
                evidence_store.fail(run_id, token, f'证据分段存证未通过：{exc}'[:500])
            except (ValueError, KeyError, TypeError) as exc:
                evidence_store.fail(run_id, token, str(exc)[:500])
            except Exception:
                logging.exception('Domain run failed: %s', run_id)
                evidence_store.fail(run_id, token, '后台执行失败，请检查输入或查看 worker 日志。')
            finally:
                stop.set()
                thread.join()
        except Exception:
            logging.exception('Worker loop failure')
            sleep(2)


if __name__ == '__main__':
    work()
