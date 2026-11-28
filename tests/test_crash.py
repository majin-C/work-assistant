"""将 Python 进程直接终止在步骤体内，验证旧结果复用和未知副作用处理。"""

import multiprocessing
import os
import time
from pathlib import Path

from superagent_runtime import Store, run_worker
from superagent_runtime.runtime import Lease, finish_job
from superagent_runtime.store import LostLease
import pytest


def mid_turn(db, trace, crash, replay):
    store = Store(db)

    def drive(ctx):
        def first():
            with Path(trace).open("a", encoding="utf-8") as stream:
                stream.write("first\n")
            return 7

        value = ctx.effect("first", first, replay="never")

        def interrupted():
            if crash:
                os._exit(42)
            return 11

        return value + ctx.effect("second", interrupted, replay=replay)

    run_worker(store, drive, lease_seconds=0.5, once=True)


@pytest.mark.parametrize("replay", ["safe", "never"])
def test_crash_in_step(tmp_path, replay):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    turn = store.submit(sid, "go")
    trace = str(tmp_path / "trace")
    process = multiprocessing.get_context("spawn").Process(
        target=mid_turn, args=(store.path, trace, True, replay)
    )
    process.start()
    process.join(15)
    assert process.exitcode == 42
    time.sleep(0.55)
    mid_turn(store.path, trace, False, replay)
    if replay == "never":
        assert store.events(sid)[-1]["kind"] == "step.uncertain"
        store.resolve(turn, "second", 11)
        mid_turn(store.path, trace, False, replay)
    assert store.events(sid)[-1]["data"]["result"] == 18
    assert Path(trace).read_text(encoding="utf-8") == "first\n"


def test_duplicate_settlement(tmp_path):
    store = Store(tmp_path / "db")
    sid = store.create_session()
    store.submit(sid, "go")
    run_worker(store, lambda ctx: ctx.run_job("k", "job", {}), once=True)
    lease = Lease(store, "jobs", store.claim("jobs", 20, ["job"]), 20)
    finish_job(lease, 5)
    with pytest.raises(LostLease):
        finish_job(lease, 99)
    run_worker(store, lambda ctx: ctx.run_job("k", "job", {}), once=True)
    assert store.events(sid)[-1]["data"]["result"] == 5
    assert sum(e["kind"] == "job.done" for e in store.events(sid)) == 1
