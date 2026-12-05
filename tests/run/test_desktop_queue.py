"""Verify queued input recovery and priority delivery with real isolated workers."""

import io
import threading
import time
from copy import deepcopy

import pytest

from vera.desktop.service import DesktopService
from vera.utils.serialize import strip_sensitive


@pytest.fixture
def queued_desktop(tmp_path):
    service = DesktopService(
        tmp_path / "state",
        {
            "model": {
                "model_class": "deterministic",
                "model_name": "fixture",
                "cost_per_call": 0,
                "outputs": [
                    {
                        "role": "assistant",
                        "content": "Done",
                        "extra": {"actions": [{"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT; echo done"}]},
                    }
                ],
            },
            "agent": {
                "system_template": "Use Bash.",
                "instance_template": "{{task}}",
                "mode": "confirm",
                "cost_limit": 0,
            },
        },
    )
    session_id = service.invoke("createSession", {"options": {"cwd": str(tmp_path)}})["sessionId"]
    yield service, session_id
    service.close()


def wait_for(predicate):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.02)
    pytest.fail("Queued desktop worker did not settle.")


def pending(service):
    return next(iter(list(service.sessions.approvals.values())), None)


def test_clear_queue_returns_complete_inputs_and_releases_capacity(queued_desktop):
    service, session_id = queued_desktop
    service.sessions.prompt(session_id, "first")
    wait_for(lambda: pending(service))
    document = {"version": 1, "parts": [{"type": "text", "text": "read "}, {"type": "file", "path": "note.txt"}]}
    images = [{"mimeType": "image/png", "data": "AQID"}]
    service.sessions.prompt(session_id, "read note.txt", document, images)
    for index in range(19):
        service.sessions.prompt(session_id, f"queued {index}")
    with pytest.raises(ValueError, match="full"):
        service.sessions.prompt(session_id, "over capacity")
    cleared = service.invoke("clearQueue", {"sessionId": session_id})
    assert cleared["followUp"] == ["read note.txt", *[f"queued {index}" for index in range(19)]]
    assert cleared["followUpInputs"][0] == {"document": document, "images": images}
    assert cleared["followUpInputs"][1]["document"]["parts"][0]["text"] == "queued 0"
    assert service.invoke("getFollowUpMessages", {"sessionId": session_id}) == []
    service.sessions.prompt(session_id, "accepted again")
    assert service.invoke("getFollowUpMessages", {"sessionId": session_id}) == ["accepted again"]


def test_failed_followup_start_retains_queue_and_does_not_publish_a_user_message(queued_desktop, monkeypatch):
    service, session_id = queued_desktop
    service.sessions.prompt(session_id, "first")
    wait_for(lambda: pending(service))
    service.sessions.prompt(session_id, "retain me")

    def fail_start(*args, **kwargs):
        raise OSError("Simulated worker launch failure")

    with monkeypatch.context() as patch:
        patch.setattr("vera.desktop.sessions.subprocess.Popen", fail_start)
        service.sessions.respond({"sessionId": session_id, "requestId": pending(service)["id"], "answer": "allow"})
        wait_for(lambda: any(row["method"] == "onExtensionNotify" for row in service.events.read(0, 0)["events"]))
    value = service.sessions.get(session_id)
    assert [row["text"] for row in value["messages"] if row["kind"] == "user"] == ["first"]
    assert service.invoke("getFollowUpMessages", {"sessionId": session_id}) == ["retain me"]
    assert any(row["method"] == "onExtensionNotify" for row in service.events.read(0, 0)["events"])
    service.invoke("clearQueue", {"sessionId": session_id})
    service.sessions.prompt(session_id, "retry")
    wait_for(lambda: pending(service))
    service.sessions.respond({"sessionId": session_id, "requestId": pending(service)["id"], "answer": "allow"})
    wait_for(lambda: session_id not in service.sessions.running)


def test_immediate_send_stops_current_worker_and_preserves_fifo_followups(queued_desktop):
    service, session_id = queued_desktop
    service.sessions.prompt(session_id, "first")
    wait_for(lambda: pending(service))
    first_process = service.sessions.running[session_id]
    service.sessions.prompt(session_id, "queued one")
    service.sessions.prompt(session_id, "queued two")
    service.invoke("prompt", {"sessionId": session_id, "text": "urgent", "interrupt": True})
    for expected in ("urgent", "queued one", "queued two"):
        wait_for(
            lambda: (
                pending(service)
                and [row["text"] for row in service.sessions.get(session_id)["messages"] if row["kind"] == "user"][-1]
                == expected
            )
        )
        users = [row["text"] for row in service.sessions.get(session_id)["messages"] if row["kind"] == "user"]
        assert users[-1] == expected
        service.sessions.respond({"sessionId": session_id, "requestId": pending(service)["id"], "answer": "allow"})
        wait_for(lambda: not pending(service))
    wait_for(lambda: session_id not in service.sessions.running)
    assert first_process.poll() is not None
    assert service.invoke("getFollowUpMessages", {"sessionId": session_id}) == []
    assert not service.sessions.interrupted
    assert [row["text"] for row in service.sessions.get(session_id)["messages"] if row["kind"] == "user"] == [
        "first",
        "urgent",
        "queued one",
        "queued two",
    ]


def test_image_only_followup_does_not_stall_later_messages(queued_desktop, monkeypatch):
    """Empty text with an image must dispatch a task and advance the same FIFO."""
    service, session_id = queued_desktop
    config = service.sessions.config(service.sessions.get(session_id))
    value = service.sessions.get(session_id)
    value["meta"]["model"] = {"provider": "fixture", "modelId": "image-model"}
    service.store.save("session", session_id, value)
    monkeypatch.setattr(service.sessions, "config", lambda _: deepcopy(config))
    monkeypatch.setattr(service.providers, "definition", lambda _: {"imageInput": True})
    # The real deterministic worker has no provider credentials to restore.
    monkeypatch.setattr(
        "vera.desktop.sessions.strip_sensitive",
        lambda payload: strip_sensitive(
            {name: item for name, item in payload.items() if name not in {"desktop_provider_ref", "desktop_state_dir"}}
        ),
    )
    image = {"mimeType": "image/png", "data": "AQID"}
    service.sessions.prompt(session_id, "first")
    wait_for(lambda: pending(service))
    service.sessions.prompt(session_id, "", images=[image])
    service.sessions.prompt(session_id, "after image")
    for _ in range(3):
        approval = wait_for(lambda: pending(service))
        service.sessions.respond({"sessionId": session_id, "requestId": approval["id"], "answer": "allow"})
        wait_for(lambda: not pending(service))
    wait_for(lambda: session_id not in service.sessions.running)
    users = [row for row in service.sessions.get(session_id)["messages"] if row["kind"] == "user"]
    assert [row["text"] for row in users] == ["first", "", "after image"]
    assert users[1]["images"] == [image]
    assert service.invoke("getFollowUpMessages", {"sessionId": session_id}) == []


def install_skill(service, name):
    """Create a real selected skill with a unique instruction in the private test store."""
    path = service.store.directory / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: Queue fixture\n---\nINSTRUCTION_{name}\n", encoding="utf-8")
    return {"type": "skill", "id": name, "label": name}


def test_skill_only_followup_is_consumed_and_later_task_runs(queued_desktop):
    service, session_id = queued_desktop
    skill = install_skill(service, "queue-skill")
    service.sessions.prompt(session_id, "first")
    first = wait_for(lambda: pending(service))
    service.sessions.prompt(session_id, "queue-skill", {"version": 1, "parts": [skill]})
    service.sessions.prompt(session_id, "next task")
    service.sessions.respond({"sessionId": session_id, "requestId": first["id"], "answer": "allow"})
    approval = wait_for(
        lambda: pending(service) if pending(service) and pending(service)["id"] != first["id"] else None
    )
    assert service.invoke("getFollowUpMessages", {"sessionId": session_id}) == []
    service.sessions.respond({"sessionId": session_id, "requestId": approval["id"], "answer": "allow"})
    wait_for(lambda: not service.sessions.baseline(session_id)["transcript"]["agentActive"])
    value = service.sessions.get(session_id)
    assert [row["text"] for row in value["messages"] if row["kind"] == "user"] == ["first", "next task"]
    assert "INSTRUCTION_queue-skill" in str(value["runtimeMessages"])


def test_all_explicit_skill_references_reach_the_model(queued_desktop):
    service, session_id = queued_desktop
    first = install_skill(service, "first-skill")
    second = install_skill(service, "second-skill")
    document = {"version": 1, "parts": [first, {"type": "text", "text": "Do this task"}, second, first]}
    service.sessions.prompt(session_id, "Do this task", document)
    approval = wait_for(lambda: pending(service))
    service.sessions.respond({"sessionId": session_id, "requestId": approval["id"], "answer": "allow"})
    wait_for(lambda: not service.sessions.baseline(session_id)["transcript"]["agentActive"])
    history = str(service.sessions.get(session_id)["runtimeMessages"])
    assert history.count("INSTRUCTION_first-skill") == 1
    assert history.count("INSTRUCTION_second-skill") == 1


def test_interrupt_keeps_completed_tools_in_the_next_workers_history(queued_desktop):
    service, session_id = queued_desktop
    service.sessions.base_config["model"]["outputs"] = [
        {
            "role": "assistant",
            "content": "Write marker",
            "extra": {"actions": [{"command": "echo persisted > marker.txt"}]},
        },
        {"role": "assistant", "content": "Next operation", "extra": {"actions": [{"command": "echo not-approved"}]}},
    ]
    service.sessions.prompt(session_id, "original task")
    first = wait_for(lambda: pending(service))
    service.sessions.respond({"sessionId": session_id, "requestId": first["id"], "answer": "allow"})
    wait_for(lambda: pending(service) and pending(service)["id"] != first["id"])
    service.sessions.base_config["model"]["outputs"] = [
        {
            "role": "assistant",
            "content": "Done",
            "extra": {"actions": [{"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"}]},
        },
    ]
    service.sessions.prompt(session_id, "urgent follow-up", interrupt=True)
    approval = wait_for(
        lambda: (
            pending(service)
            if pending(service) and service.sessions.get(session_id)["messages"][-1].get("text") == "Done"
            else None
        )
    )
    history = str(service.sessions.get(session_id)["runtimeMessages"])
    assert "original task" in history and "urgent follow-up" in history
    assert "echo persisted > marker.txt" in history
    assert "<output>" in history and "<returncode>0</returncode>" in history
    assert "not-approved" not in history
    service.sessions.respond({"sessionId": session_id, "requestId": approval["id"], "answer": "allow"})
    wait_for(lambda: not service.sessions.baseline(session_id)["transcript"]["agentActive"])


def test_slow_request_pipe_does_not_block_prompt_or_session_access(queued_desktop, monkeypatch):
    service, session_id = queued_desktop
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()

    class SlowInput:
        def write(self, _):
            entered.set()
            assert release.wait(10)

        def flush(self):
            pass

    class Worker:
        stdin = SlowInput()
        stdout = io.StringIO("")

        def poll(self):
            return 0

        def wait(self, timeout):
            return 0

    monkeypatch.setattr("vera.desktop.sessions.subprocess.Popen", lambda *args, **kwargs: Worker())

    def prompt():
        service.sessions.prompt(session_id, "large request")
        returned.set()

    sender = threading.Thread(target=prompt)
    sender.start()
    try:
        assert entered.wait(5)
        assert returned.wait(2), "Request writing blocked prompt while holding the session lock."
        assert service.sessions.baseline(session_id)["transcript"]["agentActive"]
        service.sessions.abort(session_id)
    finally:
        release.set()
        sender.join(timeout=10)
    wait_for(lambda: not service.sessions.baseline(session_id)["transcript"]["agentActive"])
    assert "large request" in str(service.sessions.get(session_id)["runtimeMessages"])


@pytest.mark.parametrize("pipe_error", [BrokenPipeError, ConnectionResetError])
def test_queued_request_pipe_failure_preserves_complete_input(queued_desktop, monkeypatch, pipe_error):
    service, session_id = queued_desktop
    service.sessions.prompt(session_id, "first")
    first = wait_for(lambda: pending(service))
    document = {"version": 1, "parts": [{"type": "text", "text": "recover this"}]}
    images = [{"mimeType": "image/png", "data": "AQID"}]
    service.sessions.prompt(session_id, "recover this", document, images)
    # Validate only the delivery boundary; the real first worker remains intact.
    config = service.sessions.config(service.sessions.get(session_id))
    monkeypatch.setattr(service.sessions, "config", lambda _: deepcopy(config))
    monkeypatch.setattr(service.providers, "definition", lambda _: {"imageInput": True})
    value = service.sessions.get(session_id)
    value["meta"]["model"] = {"provider": "fixture", "modelId": "images"}
    service.store.save("session", session_id, value)

    class Input:
        def write(self, _):
            raise pipe_error("worker exited before reading")

    class Worker:
        stdin = Input()
        stdout = io.StringIO("")

        def poll(self):
            return 1

    monkeypatch.setattr("vera.desktop.sessions.subprocess.Popen", lambda *args, **kwargs: Worker())
    service.sessions.respond({"sessionId": session_id, "requestId": first["id"], "answer": "allow"})
    wait_for(lambda: not service.sessions.baseline(session_id)["transcript"]["agentActive"])
    recovered = service.invoke("clearQueue", {"sessionId": session_id})
    assert recovered["followUp"] == ["recover this"]
    assert recovered["followUpInputs"] == [{"document": document, "images": images}]
    assert any(row["method"] == "onExtensionNotify" for row in service.events.read(0, 0)["events"])


def test_interrupt_during_queued_delivery_starts_urgent_before_restored_input(queued_desktop, monkeypatch):
    service, key = queued_desktop
    previous = {"text": "old queued task", "document": None, "images": None}
    urgent = {"text": "urgent", "document": None, "images": None}
    value = service.sessions.get(key)
    value["queue"] = [urgent]
    service.store.save("session", key, value)
    service.sessions.interrupted.add(key)

    class Input:
        def write(self, _):
            raise BrokenPipeError("interrupted while delivering queued task")

    class Worker:
        stdin = Input()
        stdout = io.StringIO("")

    dispatched = []

    def dispatch(session_id, **input_value):
        dispatched.append(input_value["text"])
        current = service.sessions.get(session_id)
        current["queue"] = current["queue"][1:]
        service.store.save("session", session_id, current)

    monkeypatch.setattr(service.sessions, "prompt", dispatch)
    process = Worker()
    service.sessions.running[key] = process
    service.sessions._watch(
        key, process, service.store.directory / "request", request={"task": previous["text"]}, queued_input=previous
    )
    assert dispatched == ["urgent", "old queued task"]
    assert not service.sessions.interrupted
