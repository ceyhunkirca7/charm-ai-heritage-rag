"""
ingest_queue.py — one background worker that turns uploaded documents into searchable chunks

Computing embeddings keeps every CPU core busy, so documents are processed one at a time by a
single worker thread, whoever uploaded them. Waiting work is served round-robin by owner (the
main database is one owner, each user's or guest's workspace another), so one person's large
upload does not hold everyone else's documents back until it is finished. Urgent jobs, such as
deleting the workspace of an account that is gone, go before everything else.

A job is a function run(job). It reports progress in job.done / job.total and calls job.check()
between steps, so that cancel() can stop it part-way (check() raises JobCancelled).
"""
import threading
import traceback
from collections import OrderedDict, deque


class JobCancelled(Exception):
    """Raised by Job.check() inside a job that was cancelled."""


class Job:
    def __init__(self, owner, key, run, label=""):
        self.owner = owner          # whose work this is (an account id, or the main database)
        self.key = key              # what it is about, e.g. a document id
        self.run = run
        self.label = label or key   # shown in log messages
        self.done = 0               # progress, e.g. chunks stored so far
        self.total = 0
        self.state = "waiting"      # waiting -> running -> finished; or dropped (cancelled while waiting)
        self._cancelled = threading.Event()
        self._finished = threading.Event()

    @property
    def cancelled(self):
        return self._cancelled.is_set()

    def check(self):
        """Stops the job here if it was cancelled."""
        if self._cancelled.is_set():
            raise JobCancelled()

    def wait(self, timeout=None):
        """Waits until the job has finished or was dropped; False on timeout."""
        return self._finished.wait(timeout)


class IngestQueue:
    def __init__(self, autostart=True):
        # autostart=False: no worker thread; the tests run jobs themselves with run_next()
        self._cond = threading.Condition()
        self._urgent = deque()
        self._waiting = OrderedDict()   # owner -> deque of jobs; the owner served next comes first
        self._running = None
        self._thread = None
        self._autostart = autostart

    # ── Adding and cancelling work ─────────────────────────────────────────
    def submit(self, job, urgent=False):
        """Adds a job. An urgent job that is already waiting (same owner and key) is not added twice."""
        with self._cond:
            if urgent:
                for waiting in self._urgent:
                    if waiting.owner == job.owner and waiting.key == job.key:
                        return waiting
                self._urgent.append(job)
            else:
                self._waiting.setdefault(job.owner, deque()).append(job)
            if self._autostart:
                self._start_worker()
            self._cond.notify_all()
        return job

    def cancel(self, owner, key=None):
        """Drops the owner's waiting jobs (only the one with this key, if given) and asks the
        running one to stop at its next check. Urgent jobs are never cancelled.
        Returns the jobs that were dropped or asked to stop."""
        affected = []
        with self._cond:
            jobs = self._waiting.get(owner)
            if jobs:
                keep = deque(job for job in jobs if key is not None and job.key != key)
                affected = [job for job in jobs if job not in keep]
                if keep:
                    self._waiting[owner] = keep   # keeps the owner's place in the round
                else:
                    del self._waiting[owner]
                for job in affected:
                    job.state = "dropped"
                    job._cancelled.set()
                    job._finished.set()
            running = self._running
            if running is not None and running.owner == owner and (key is None or running.key == key):
                running._cancelled.set()
                affected.append(running)
            self._cond.notify_all()
        return affected

    # ── Looking at the work ────────────────────────────────────────────────
    def _owned(self, owner):
        """The owner's running job, then its urgent and other waiting jobs (the caller holds the lock)."""
        running = [self._running] if self._running is not None and self._running.owner == owner else []
        return running + [job for job in self._urgent if job.owner == owner] + list(self._waiting.get(owner, ()))

    def jobs(self, owner):
        """The owner's running and waiting jobs, by key."""
        with self._cond:
            found = {}
            for job in self._owned(owner):
                found.setdefault(job.key, job)
            return found

    def pending(self, owner):
        """How many of the owner's jobs are waiting or running."""
        with self._cond:
            return len(self._owned(owner))

    def wait_idle(self, timeout=None):
        """Waits until nothing is waiting or running; False on timeout."""
        with self._cond:
            return self._cond.wait_for(
                lambda: self._running is None and not self._urgent and not self._waiting, timeout)

    # ── Running the work ───────────────────────────────────────────────────
    def run_next(self):
        """Runs the next job in the calling thread. False when there is none (for tests)."""
        with self._cond:
            job = self._take()
        if job is None:
            return False
        self._execute(job)
        return True

    def run_until_idle(self):
        while self.run_next():
            pass

    def _start_worker(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._work, name="ingest-worker", daemon=True)
            self._thread.start()

    def _take(self):
        """The next job (the caller holds the lock): urgent ones first, then owners in turn."""
        if self._urgent:
            job = self._urgent.popleft()
        elif self._waiting:
            owner = next(iter(self._waiting))
            jobs = self._waiting.pop(owner)
            job = jobs.popleft()
            if jobs:
                self._waiting[owner] = jobs   # the owner goes to the back of the line
        else:
            return None
        job.state = "running"
        self._running = job
        return job

    def _execute(self, job):
        try:
            job.run(job)
        except JobCancelled:
            pass
        except Exception:
            print(f"[ingest] Job '{job.label}' failed:")
            traceback.print_exc()
        finally:
            with self._cond:
                self._running = None
                job.state = "finished"
                job._finished.set()
                self._cond.notify_all()

    def _work(self):
        while True:
            with self._cond:
                job = self._take()
                while job is None:
                    self._cond.wait()
                    job = self._take()
            self._execute(job)
