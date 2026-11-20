from abt.runtime.state import _background_tasks_reducer


def test_background_tasks_reducer_merges_by_task_id():
    current = {"task-1": {"status": "running"}}
    update = {"task-2": {"status": "running"}}
    merged = _background_tasks_reducer(current, update)
    assert merged == {"task-1": {"status": "running"}, "task-2": {"status": "running"}}


def test_background_tasks_reducer_overwrites_same_task_id():
    current = {"task-1": {"status": "running"}}
    update = {"task-1": {"status": "success", "result": "done"}}
    merged = _background_tasks_reducer(current, update)
    assert merged == {"task-1": {"status": "success", "result": "done"}}
