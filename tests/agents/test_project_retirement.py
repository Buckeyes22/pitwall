"""Inert retirement races/crashes; no native actors, providers or credentials."""

import copy
from concurrent.futures import ThreadPoolExecutor

import pytest

from pitwall.agents import project_retirement
from pitwall.agents.mcp_server import ToolError
from pitwall.agents.project_control import digest, read
from pitwall.agents.run_store import atomic_write_json, state_root
from tests.agents.test_project_control import call
from tests.agents.test_project_dispatch import issue_once, prepare
from tests.agents.test_project_dispatch import scoped as scoped_fixture

scoped = scoped_fixture


def root(scoped):
    return state_root(scoped[0].env) / "controllers" / digest("project-a")


def request(scoped):
    return {
        "admission": {**scoped[2], "request_hash": scoped[3]["request_hash"]},
        "new_owner": "recovery-owner",
        "checkpoint_hash": "c" * 64,
        "run_revision": 61,
        "mission_revision": 31,
    }


def retire(scoped):
    return call(scoped[0], "retire_unissued_dispatch", request=request(scoped))


def test_retirement_preserves_admission_fences_old_key_and_advances_once(scoped):
    prepare(scoped)
    admission_path = root(scoped) / (digest("build-1") + "-admission.json")
    original = admission_path.read_bytes()
    proof = retire(scoped)
    assert retire(scoped) == proof
    assert proof["proof"]["new_epoch"] == 2
    assert proof["proof"]["old_owner"] == "owner-1"
    assert read(root(scoped) / "owner.json")["owner"] == "recovery-owner"
    assert admission_path.read_bytes() == original
    with pytest.raises(ToolError, match="retired"):
        issue_once(scoped)
    with pytest.raises(ToolError, match="retired"):
        call(scoped[0], "prepare_dispatch", owner="recovery-owner", epoch=2, request=scoped[2])
    assert scoped[4] == []


@pytest.mark.parametrize("reserved", ["issued", "uncertain", "malformed", "dangling"])
def test_any_reservation_refuses_before_owner_or_intent_changes(scoped, reserved):
    prepare(scoped)
    if reserved == "issued":
        issue_once(scoped)
    else:
        record = root(scoped) / (digest("build-1") + ".json")
        if reserved == "dangling":
            record.symlink_to(root(scoped) / "missing")
        elif reserved == "malformed":
            record.write_text("{")
        else:
            atomic_write_json(record, {"kind": "dispatch", "dispatch_id": "lost-ack"})
    owner = (root(scoped) / "owner.json").read_bytes()
    with pytest.raises(ToolError, match="issued or uncertain"):
        retire(scoped)
    assert (root(scoped) / "owner.json").read_bytes() == owner
    assert not project_retirement.fenced(root(scoped), "build-1")


@pytest.mark.parametrize("boundary", ["intent", "owner", "proof"])
def test_crash_retry_finishes_same_fence_without_second_epoch(scoped, monkeypatch, boundary):
    prepare(scoped)
    publish = project_retirement.publish
    write = project_retirement.atomic_write_json
    crashed = False

    def stop_after_publish(path, value):
        nonlocal crashed
        publish(path, value)
        if not crashed and (
            (boundary == "intent" and "retire-intent" in path.name)
            or (boundary == "proof" and "-retired" in path.name)
        ):
            crashed = True
            raise RuntimeError("inert crash")

    def stop_after_owner(path, value):
        nonlocal crashed
        write(path, value)
        if boundary == "owner" and not crashed:
            crashed = True
            raise RuntimeError("inert crash")

    monkeypatch.setattr(project_retirement, "publish", stop_after_publish)
    monkeypatch.setattr(project_retirement, "atomic_write_json", stop_after_owner)
    with pytest.raises(RuntimeError, match="inert crash"):
        retire(scoped)
    with pytest.raises(ToolError, match="retired"):
        issue_once(scoped)
    if boundary != "proof":
        with pytest.raises(ToolError, match="unfinished"):
            call(
                scoped[0],
                "acquire",
                owner="bypass",
                epoch=read(root(scoped) / "owner.json")["epoch"],
            )
    result = retire(scoped)
    assert result["proof"]["new_epoch"] == 2
    assert retire(scoped) == result
    assert read(root(scoped) / "owner.json")["epoch"] == 2
    assert scoped[4] == []


@pytest.mark.parametrize("field", ["new_owner", "checkpoint_hash", "run_revision", "admission"])
def test_conflicting_retirement_retry_refuses(scoped, field):
    prepare(scoped)
    retire(scoped)
    changed = copy.deepcopy(request(scoped))
    if field == "run_revision":
        changed[field] += 1
    elif field == "admission":
        changed[field]["intent"]["decision_hash"] = "e" * 64
    else:
        changed[field] = "f" * 64
    with pytest.raises(ToolError):
        call(scoped[0], "retire_unissued_dispatch", request=changed)
    assert read(root(scoped) / "owner.json")["epoch"] == 2


def test_issue_retire_race_cannot_both_launch_and_retire(scoped):
    prepare(scoped)

    def outcome(fn):
        try:
            return fn(scoped)
        except ToolError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        issued = pool.submit(outcome, issue_once)
        retired = pool.submit(outcome, retire)
        issued, retired = issued.result(), retired.result()
    assert (issued is None) != (retired is None)
    assert len(scoped[4]) == int(issued is not None)
