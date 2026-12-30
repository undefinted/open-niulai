import json
from decimal import Decimal
from pathlib import Path

import pytest

from scripts import seedance_adapter as adapter


@pytest.fixture
def project(tmp_path, monkeypatch):
    frame = tmp_path / "assets" / "first-frame.png"
    frame.parent.mkdir()
    frame.write_bytes(b"fixture")
    folder = tmp_path / "video" / "seedance"
    folder.mkdir(parents=True)
    job = {"status": "prepared", "input_image": "assets/first-frame.png",
           "duration_seconds": 7, "prompt": "原声 🌍 Bonjour " * 150}
    (folder / "video-job.json").write_text(json.dumps(job))
    monkeypatch.setattr(adapter.shutil, "which", lambda _: "ffprobe")
    monkeypatch.setenv("DEFTROUTER_API_KEY", "sample")
    return tmp_path


def test_preview_is_offline_and_preserves_prompt(project, monkeypatch):
    monkeypatch.delenv("DEFTROUTER_API_KEY")
    monkeypatch.setattr(adapter, "request", lambda *a, **k: pytest.fail("network"))
    result = adapter.generate(project)
    assert result["mode"] == "dry-run"
    assert result["request"]["prompt"] == "原声 🌍 Bonjour " * 150
    assert result["request"]["duration"] == 7
    assert not (project / "video/seedance/deftrouter-task.json").exists()
    assert "base64" not in json.dumps(result)


@pytest.mark.parametrize("price", [Decimal("1.01"), Decimal("NaN"), None, True, 0])
def test_invalid_or_excess_quote_never_creates(project, monkeypatch, price):
    calls = []

    def quote(method, path, **kwargs):
        calls.append(path)
        return {"usd": price}

    monkeypatch.setattr(adapter, "request", quote)
    with pytest.raises(ValueError):
        adapter.generate(project, submit=True, max_usd="1")
    assert calls == ["/v1/videos/quote"]


def test_interrupted_create_requires_recovery_by_id(project, monkeypatch):
    state = project / "video/seedance/deftrouter-task.json"
    bodies = []

    def interrupt(method, path, **kwargs):
        if path.endswith("/quote"):
            bodies.append(kwargs["body"])
            return {"usd": Decimal("0.25")}
        assert kwargs["body"] == bodies[0]
        assert json.loads(state.read_text())["request_id"] == kwargs["request_id"]
        raise TimeoutError

    monkeypatch.setattr(adapter, "request", interrupt)
    with pytest.raises(TimeoutError):
        adapter.generate(project, submit=True, max_usd="1")
    with pytest.raises(ValueError, match="resume-task"):
        adapter.generate(project, submit=True, max_usd="1")
    assert len(bodies) == 1


def test_resume_after_poll_timeout_does_not_submit_twice(project, monkeypatch):
    state = project / "video/seedance/deftrouter-task.json"
    calls = []

    def send(method, path, **kwargs):
        calls.append((method, path))
        if path.endswith("/quote"):
            return {"usd": Decimal("0.50")}
        if method == "POST":
            return {"id": "video_123"}
        assert json.loads(state.read_text())["task_id"] == "video_123"
        if len(calls) == 3:
            raise TimeoutError
        if path.endswith("/content"):
            kwargs["output"].write_bytes(b"clip")
            return
        return {"status": "completed", "url": "not-for-storage"}

    monkeypatch.setattr(adapter, "request", send)
    with pytest.raises(TimeoutError):
        adapter.generate(project, submit=True, max_usd="0.5")
    monkeypatch.setattr(adapter, "validate_video", lambda p: {"duration": 7} if p.read_bytes() == b"clip" else pytest.fail())
    result = adapter.generate(project, submit=True)
    assert result["task_id"] == "video_123"
    assert (project / "assets/generated-video-seedance.mp4").read_bytes() == b"clip"
    assert "not-for-storage" not in state.read_text()
    assert "sample" not in state.read_text()
    assert [method for method, _ in calls] == ["POST", "POST", "GET", "GET", "GET"]
    assert calls[-1][1] == "/v1/videos/video_123/content"
    with pytest.raises(ValueError, match="different"):
        adapter.generate(project, resume_task="other")


def test_explicit_resume_only_reads_and_rejects_broken_media(project, monkeypatch):
    def send(method, path, **kwargs):
        assert method == "GET"
        if path.endswith("/content"):
            kwargs["output"].write_bytes(b"broken")
            return
        return {"status": "completed"}

    def reject(_):
        raise ValueError("bad video")

    monkeypatch.setattr(adapter, "request", send)
    monkeypatch.setattr(adapter, "validate_video", reject)
    with pytest.raises(ValueError, match="bad video"):
        adapter.generate(project, resume_task="video_123")
    assert not (project / "assets/generated-video-seedance.mp4").exists()


def test_poll_is_bounded_and_never_recreates(project, monkeypatch):
    calls = []

    def pending(method, path, **kwargs):
        assert method == "GET"
        calls.append(path)
        return {"status": "in_progress"}

    monkeypatch.setattr(adapter, "request", pending)
    monkeypatch.setattr(adapter.time, "sleep", lambda _: None)
    with pytest.raises(ValueError, match="timed out"):
        adapter.generate(project, resume_task="video_123")
    assert calls == ["/v1/videos/video_123"] * 60


def test_bad_budget_or_id_stops_locally(project, monkeypatch):
    monkeypatch.setattr(adapter, "request", lambda *a, **k: pytest.fail("network"))
    for limit in (None, "-1", "NaN", "invalid"):
        with pytest.raises(ValueError, match="max-usd"):
            adapter.generate(project, submit=True, max_usd=limit)
    with pytest.raises(ValueError, match="video ID"):
        adapter.generate(project, resume_task="../unrelated")
