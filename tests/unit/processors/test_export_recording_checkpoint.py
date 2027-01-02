from contextlib import nullcontext
from importlib import import_module
import json
from pathlib import Path

import pytest

from app.processors.video_utils import recording_checkpoint
from app.processors.video_utils.job_recovery_queue import JobRecoveryQueue
from app.processors.video_utils.recovery_session import (
    load_session,
    load_snapshot,
    save_session,
    save_snapshot,
)

tool = import_module("tools.export_recording_checkpoint")


@pytest.mark.parametrize("origin", ["job", "media", "cancelled"])
def test_resume_isolates_one_recording(tmp_path, monkeypatch, origin):
    root = tmp_path / "recovery"
    monkeypatch.setattr(tool, "RECOVERY_ROOT", root)
    source = root / "original"
    monkeypatch.setattr(
        tool, "claim_recovery_directory", lambda path: nullcontext(path != source)
    )
    media = tmp_path / "video.mp4"
    media.write_bytes(b"source")
    ref_data = {
        "embeddings_data": {"e": {"kv_map": str(source / "kv" / "e.pt")}},
        "target_faces_data": {"f": {"assigned_merged_embeddings": ["e"]}},
        **({"media_batch": {}} if origin == "media" else {}),
    }
    kv_map = source / "kv" / "e.pt"
    kv_map.parent.mkdir(parents=True)
    kv_map.write_bytes(b"kv")
    ref = save_snapshot(source, ref_data)
    manifest = source / ("a" * 32 + ".json")
    checkpoint = tool.RecordingCheckpoint.create(
        manifest,
        media,
        Path(ref["path"]),
        [(0, 1), (2, 9)],
        work_directory=tmp_path / "work",
    )
    checkpoint.commit_skipped_segment()
    unfinished = checkpoint.fragment_path
    unfinished.write_bytes(b"goodtail")
    monkeypatch.setattr(recording_checkpoint, "_complete_fragment_end", lambda path: 4)
    monkeypatch.setattr(
        recording_checkpoint,
        "_probe_segment",
        lambda path: (2, [{"codec_type": "video"}]),
    )
    checkpoint.fps_grid_path.write_bytes(b"1 digest")
    original = tmp_path / "output.mp4"
    original.write_bytes(b"original")
    record = dict(
        version=1,
        kind="recording",
        status="active",
        strategy="resume",
        checkpoint_path=str(manifest),
        snapshot=ref,
        job_name="1",
        media=str(media),
        output=str(original),
        job_context=origin == "job",
        batch_processing=origin == "media",
    )
    if origin == "cancelled":
        state = {**record, "status": "cancelled"}
    else:
        state = dict(
            version=2,
            kind="batch",
            status="active",
            snapshot=ref,
            current_recording={"job_name": "2", "strategy": "restart"},
            completed=[{"name": "1", "incomplete": True, "recording": record}],
        )
        if origin == "media":
            state["queue_type"] = "media"
    save_session(source, state)
    before = manifest.read_bytes()

    def supervise(
        command, env, directory, can_resume, *, resume_on_start, confirm_on_start
    ):
        assert can_resume() and resume_on_start and not confirm_on_start
        assert env["VISOMASTER_RECOVERY_DIR"] == str(directory)
        if origin == "media":
            queue = JobRecoveryQueue.load(directory)
            assert len(queue.data["jobs"]) == 1
            active = queue.data["current_recording"]
            assert active["job_name"] == "0"
        else:
            active = load_session(directory)
            assert active["kind"] == "recording" and active["status"] == "active"
        copy = tool.RecordingCheckpoint.load(Path(active["checkpoint_path"]))
        assert copy.work_directory == directory
        assert copy.manifest.stem != manifest.stem
        assert copy.fps_grid_path.read_bytes() == b"1 digest"
        assert len(copy.data["completed"]) == 2
        assert (directory / copy.data["completed"][1]["file"]).samefile(unfinished)
        assert copy.data["segments"][2][0] == 4
        assert Path(active["output"]) != original
        # The new session must not depend on files in the old one.
        kv_map.unlink()
        saved = load_snapshot(directory, active["snapshot"])
        assert Path(saved["embeddings_data"]["e"]["kv_map"]) == directory / "kv/e.pt"
        return 42

    monkeypatch.setattr(tool, "supervise", supervise)
    assert tool.resume_checkpoint(manifest, None, dry_run=True) == 0
    assert list(root.iterdir()) == [source]
    assert manifest.read_bytes() == before
    assert unfinished.read_bytes() == b"goodtail"
    assert tool.resume_checkpoint(manifest, None, dry_run=False) == 42
    assert unfinished.read_bytes() == b"good"
    assert len(json.loads(manifest.read_bytes())["completed"]) == 2
    assert load_session(source) == state


def test_reject_running_recording(tmp_path):
    manifest = tmp_path / "recording.json"
    save_session(
        tmp_path,
        dict(
            version=1,
            kind="recording",
            status="active",
            strategy="resume",
            checkpoint_path=str(manifest),
        ),
    )
    with pytest.raises(tool.CheckpointError, match="in use"):
        tool._find_recording(manifest, claimed=False)


def test_checkpoint_cli():
    assert tool._parse_args(["clip.json", "out dir"]).output == Path("out dir")
    assert tool._parse_args(["clip.json", "--preview"]).preview
    assert tool._parse_args(["clip.json", "--resume"]).resume
    with pytest.raises(SystemExit):
        tool._parse_args(["clip.json", "--preview", "--resume"])
    with pytest.raises(SystemExit):
        tool._parse_args(["clip.json"])


@pytest.mark.parametrize("hard_links", [True, False])
def test_copy_shares_committed_mp4_and_keeps_unfinished_fragment_private(
    tmp_path, monkeypatch, hard_links
):
    if not hard_links:

        def unsupported(*_args):
            raise OSError("hard links are not supported")

        monkeypatch.setattr(tool.os, "link", unsupported)
    media = tmp_path / "source.mp4"
    media.write_bytes(b"source")
    workspace = tmp_path / "workspace.json"
    workspace.write_text("{}", encoding="utf-8")
    source = tool.RecordingCheckpoint.create(
        tmp_path / "old.json",
        media,
        workspace,
        [(0, 1), (2, 9)],
        work_directory=tmp_path / "work",
    )
    monkeypatch.setattr(
        recording_checkpoint,
        "_probe_segment",
        lambda path: (2, [{"codec_type": "video"}]),
    )
    committed = source.fragment_path
    committed.write_bytes(b"finished segment")
    source.commit_segment(committed)
    unfinished = source.fragment_path
    unfinished.write_bytes(b"partial fragment")
    monkeypatch.setattr(recording_checkpoint, "_complete_fragment_end", lambda path: 0)

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    data = json.loads(source.manifest.read_text(encoding="utf-8"))
    copied = tool._copy_checkpoint(source.manifest, data, scratch / "new.json")
    shared = scratch / copied.data["completed"][0]["file"]
    assert shared.samefile(committed) is hard_links
    assert shared.read_bytes() == b"finished segment"
    assert not copied.fragment_path.samefile(unfinished)
    copied.fragment_path.write_bytes(b"repaired")
    assert unfinished.read_bytes() == b"partial fragment"
    copied.discard_work_files()
    assert committed.read_bytes() == b"finished segment"
