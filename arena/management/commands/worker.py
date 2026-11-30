import logging
import signal
from threading import Event
from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from arena.duels import maintain_rooms
from arena.jobs import work_one


def run(stop):
    while not stop.is_set():
        try:
            if not work_one():
                stop.wait(0.7)
        except Exception:
            logging.exception("Worker iteration failed")
            stop.wait(2)
        finally:
            close_old_connections()


class Command(BaseCommand):
    help = "Generate queued study cards and duel questions."

    def add_arguments(self, parser):
        parser.add_argument("--threads", type=int, default=3)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **opts):
        if opts["once"]:
            work_one()
            maintain_rooms()
            return
        stop = Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        with ThreadPoolExecutor(max_workers=opts["threads"]) as pool:
            for _ in range(opts["threads"]):
                pool.submit(run, stop)
            try:
                while not stop.is_set():
                    try:
                        maintain_rooms()
                    except Exception:
                        logging.exception("Match housekeeping failed")
                    finally:
                        close_old_connections()
                    stop.wait(1)
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
