"""
Tests for src/ingest_queue.py: the single background worker that processes uploaded documents.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from ingest_queue import IngestQueue, Job


def recorder(log):
    def run(job):
        log.append((job.owner, job.key))
    return run


class OrderTests(unittest.TestCase):
    def test_owners_take_turns(self):
        log = []
        queue = IngestQueue(autostart=False)
        for key in ("a1", "a2", "a3"):
            queue.submit(Job("alice", key, recorder(log)))
        queue.submit(Job("bob", "b1", recorder(log)))
        queue.submit(Job("main", "m1", recorder(log)))
        queue.run_until_idle()
        # Bob's and the main database's files do not wait until all of Alice's are done
        self.assertEqual([key for _, key in log], ["a1", "b1", "m1", "a2", "a3"])

    def test_urgent_jobs_go_first_and_are_not_added_twice(self):
        log = []
        queue = IngestQueue(autostart=False)
        queue.submit(Job("alice", "a1", recorder(log)))
        queue.submit(Job("bob", "delete", recorder(log)), urgent=True)
        queue.submit(Job("bob", "delete", recorder(log)), urgent=True)
        queue.run_until_idle()
        self.assertEqual(log, [("bob", "delete"), ("alice", "a1")])

    def test_a_failing_job_does_not_stop_the_others(self):
        log = []

        def broken(job):
            raise RuntimeError("boom")
        queue = IngestQueue(autostart=False)
        queue.submit(Job("alice", "a1", broken))
        queue.submit(Job("alice", "a2", recorder(log)))
        queue.run_until_idle()
        self.assertEqual(log, [("alice", "a2")])


class CancelTests(unittest.TestCase):
    def test_cancel_drops_waiting_jobs(self):
        log = []
        queue = IngestQueue(autostart=False)
        a1 = queue.submit(Job("alice", "a1", recorder(log)))
        queue.submit(Job("alice", "a2", recorder(log)))
        queue.submit(Job("bob", "b1", recorder(log)))
        self.assertEqual(queue.cancel("alice", "a1"), [a1])
        self.assertEqual(a1.state, "dropped")
        self.assertTrue(a1.wait(0))
        self.assertEqual(queue.pending("alice"), 1)
        queue.cancel("alice")
        queue.run_until_idle()
        self.assertEqual(log, [("bob", "b1")])

    def test_cancel_stops_the_running_job_at_its_next_check(self):
        queue = IngestQueue(autostart=False)
        steps = []

        def long_job(job):
            for step in range(5):
                job.check()
                steps.append(step)
                if step == 1:
                    queue.cancel("alice", "a1")  # e.g. the user deletes the document meanwhile
        queue.submit(Job("alice", "a1", long_job))
        queue.run_until_idle()
        self.assertEqual(steps, [0, 1])
        self.assertEqual(queue.pending("alice"), 0)

    def test_jobs_and_progress(self):
        queue = IngestQueue(autostart=False)
        seen = {}

        def run(job):
            job.total, job.done = 10, 4
            seen.update({key: (j.state, j.done, j.total) for key, j in queue.jobs("alice").items()})
        queue.submit(Job("alice", "a1", run))
        queue.submit(Job("alice", "a2", run))
        queue.run_next()
        self.assertEqual(seen, {"a1": ("running", 4, 10), "a2": ("waiting", 0, 0)})


class WorkerThreadTests(unittest.TestCase):
    def test_worker_runs_jobs_in_the_background(self):
        queue = IngestQueue()
        done = threading.Event()
        names = []

        def run(job):
            names.append(threading.current_thread().name)
            done.set()
        job = queue.submit(Job("alice", "a1", run))
        self.assertTrue(done.wait(5))
        self.assertTrue(job.wait(5))
        self.assertTrue(queue.wait_idle(5))
        self.assertEqual(names, ["ingest-worker"])


if __name__ == "__main__":
    unittest.main()
