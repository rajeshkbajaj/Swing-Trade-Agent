import json
import threading

import pytest

import json_store



def test_write_json_creates_parents_and_replaces_existing_file(tmp_path):
    path = tmp_path / "nested" / "state.json"
    json_store.write_json(path, {"a": 1})
    json_store.write_json(path, {"a": 2}, indent=2)
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 2}
    assert [p.name for p in path.parent.iterdir()] == ["state.json"]


def test_failed_serialisation_keeps_old_file_and_leaves_no_temp(tmp_path):
    path = tmp_path / "state.json"
    json_store.write_json(path, {"keep": True})
    with pytest.raises(TypeError):
        json_store.write_json(path, {"bad": object()})
    assert json.loads(path.read_text(encoding="utf-8")) == {"keep": True}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_concurrent_writers_never_leave_a_partial_file(tmp_path):
    path = tmp_path / "state.json"
    payloads = [{"writer": i, "rows": list(range(2000))} for i in range(8)]
    threads = [threading.Thread(target=json_store.write_json, args=(path, p)) for p in payloads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert json.loads(path.read_text(encoding="utf-8")) in payloads
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]
