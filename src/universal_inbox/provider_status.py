"""Read known provider records without changing their delivery receipts."""

import sqlite3
from threading import Event, Thread
from time import time


class ProviderMonitor:
    def __init__(self, store, connector):
        self.store = store
        self.connector = connector
        self.stop = Event()

    def check_due(self, provider, now):
        due = self.store.provider_due(provider, now)
        if due is None:
            return
        item, baseline, previous = due
        with self.store.item_operation(item["id"]) as admitted:
            if admitted:
                self._check_item(provider, now, item, baseline, previous)

    def _check_item(self, provider, now, item, baseline, previous):
        observed = None
        with self.connector(provider) as service:
            if service is None:
                state = "disconnected"
            elif provider == "nextcloud":
                state, baseline, observed = service.observe(item, baseline, previous)
            else:
                job = self.store.paperless_job(item["id"])
                if job and job["state"] == "queued":
                    job = service.status(self.store, item, bounded=True)
                state = "pending"
                if job and job["state"] == "archived":
                    state, observed = service.observe_document(job["document_id"])
                    if observed is not None:
                        if observed.get("tags_unavailable"):
                            observed["tags"] = list(dict.fromkeys(observed["tags"] + (previous or {}).get("tags", [])))[:24]
                        if baseline is None:
                            baseline = observed.copy()
                        elif baseline.get("tags_unavailable") and not observed.get("tags_unavailable"):
                            baseline = {"title": baseline["title"], "tags": observed["tags"]}
                        if (observed["title"] != baseline["title"] or
                                (not observed.get("tags_unavailable") and not baseline.get("tags_unavailable")
                                 and set(observed["tags"]) != set(baseline["tags"]))):
                            state = "changed"
        if not self.stop.is_set():
            delay = 120 if state in ("current", "changed", "moved") else 30
            if state == "pending":
                delay = 5
            if state in ("conflict", "missing"):
                delay = 300
            self.store.record_provider_check(item["id"], provider, state, now, delay, baseline, observed)

    def run(self, provider):
        while not self.stop.is_set():
            try:
                self.check_due(provider, time())
            except (sqlite3.Error, OSError):
                # The pending entry remains due after a local storage error.
                pass
            self.stop.wait(2)

    def start(self, providers):
        workers = [Thread(target=self.run, args=(provider,), name=f"{provider}-readback") for provider in providers]
        for worker in workers:
            worker.start()

        def close():
            self.stop.set()
            for worker in workers:
                worker.join()

        return close
