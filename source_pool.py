"""Run independent source lanes concurrently; each host keeps one serial reader.

Browser instances stay on their creating thread. Databases and result merging
stay on the caller thread. This changes scheduling, never the work set.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from time import monotonic


class SourcePool:
    def __init__(self, client_factory, concurrency=4):
        self.factory = client_factory
        self.slots = BoundedSemaphore(concurrency)
        self.lanes = {}
        self.clients = {}
        self.timings = []

    def submit(self, host, action, *args, **kwargs):
        if host not in self.lanes:
            self.lanes[host] = ThreadPoolExecutor(max_workers=1,
                                                thread_name_prefix='source')
        def run():
            with self.slots:
                if host not in self.clients:
                    self.clients[host] = self.factory()
                start = monotonic()
                try:
                    return action(self.clients[host], *args, **kwargs)
                finally:
                    self.timings.append((host, action.__name__, monotonic() - start))
        return self.lanes[host].submit(run)

    def summary(self):
        result = {}
        for host, _, duration in self.timings:
            row = result.setdefault(host, {'tasks': 0, 'active_seconds': 0})
            row['tasks'] += 1
            row['active_seconds'] += duration
        return {host: dict(row, active_seconds=round(row['active_seconds'], 3))
                for host, row in result.items()}

    def close(self):
        # Close Playwright on its own lane, after its outstanding reads finish.
        futures = [lane.submit(lambda key=host: self.clients[key].close()
                               if key in self.clients else None)
                   for host, lane in self.lanes.items()]
        try:
            for future in futures:
                future.result()
        finally:
            for lane in self.lanes.values():
                lane.shutdown(wait=True)
            self.lanes.clear()
            self.clients.clear()


def checked_results(client, candidates, check):
    """Schedule all candidates, reduce in original order, and retain every error."""
    from urllib.parse import urlsplit
    pool = getattr(client, 'source_pool', None)
    if pool is None:
        for candidate in candidates:
            try:
                result, error = check(client, candidate), None
            except Exception as exc:
                result, error = None, exc
            yield candidate, result, error
        return
    def read(reader, candidate):
        return check(reader, candidate)
    futures = [(candidate, pool.submit(urlsplit(candidate[0]).hostname,
                                      read, candidate)) for candidate in candidates]
    for candidate, future in futures:
        try:
            result, error = future.result(), None
        except Exception as exc:
            result, error = None, exc
        yield candidate, result, error
