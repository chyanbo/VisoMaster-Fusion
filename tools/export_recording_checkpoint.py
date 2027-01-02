"""Export saved recording fragments with audio, or resume one recording in VisoMaster."""

import argparse
from contextlib import chdir
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import uuid


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.processors.video_utils.recording_checkpoint import (  # noqa: E402
    CheckpointError,
    RecordingCheckpoint,
    _file_hash,
    _resolve_path,
    _write_json_atomic,
)
from app.processors.video_utils.recovery_session import (  # noqa: E402
    has_active_recovery,
    load_session,
    load_snapshot,
    save_session,
)
from app.recording_watchdog import claim_recovery_directory, supervise  # noqa: E402

RECOVERY_ROOT = REPO_ROOT / "temp_files" / "recording_recovery"


def find_checkpoint(value: str) -> Path:
    if re.fullmatch(r"[a-fA-F0-9]{32}", value):
        matches = list(RECOVERY_ROOT.glob(f"*/{value.lower()}.json"))
        if len(matches) != 1:
            raise CheckpointError(
                f"Found {len(matches)} checkpoints for {value}. Supply the full JSON path."
            )
        return matches[0]
    return Path(value).resolve(strict=True)


def _link_or_copy(source: Path, destination: Path) -> None:
    try:
        os.link(source, destination)
    except OSError:
        # exFAT and FAT32 have no hard links, and links cannot cross volumes.
        shutil.copyfile(source, destination)


def _copy_checkpoint(
    manifest: Path, data: dict, target: Path, *, copy_unfinished: bool = True
) -> RecordingCheckpoint:
    """Share committed MP4s where possible and keep the mutable fragment private."""
    source = Path(data["work_directory"])
    if not source.is_absolute():
        raise CheckpointError("Recording work directory must be absolute")
    if not source.is_dir():
        raise CheckpointError(f"Missing recording work directory: {source}")
    old = f"recovery-{manifest.stem}-"
    new = f"recovery-{target.stem}-"
    completed = data["completed"]
    for part in completed:
        if "file" not in part:
            continue
        name = part["file"]
        if (
            Path(name).name != name
            or not name.startswith(old)
            or Path(name).suffix != ".mp4"
        ):
            raise CheckpointError(f"Unexpected recording fragment name: {name}")
        suffix = name[len(old) :]
        index = re.fullmatch(r"(\d{6,})\.mp4", suffix)
        if index and int(index[1]) >= len(completed):
            raise CheckpointError(
                f"Committed fragment overlaps a future segment: {name}"
            )
        path = source / name
        if path.is_symlink() or not path.is_file():
            raise CheckpointError(f"Segment is missing or is a symlink: {path}")
        _link_or_copy(path, target.parent / (new + suffix))
        part["file"] = new + suffix

    if copy_unfinished and len(completed) < len(data["segments"]):
        for extension in (".mp4", ".skips"):
            suffix = f"{len(completed):06d}{extension}"
            path = source / (old + suffix)
            if path.is_symlink():
                raise CheckpointError(f"Recording work file is a symlink: {path}")
            if path.exists():
                shutil.copyfile(path, target.parent / (new + suffix))
    grid = manifest.with_suffix(".fps-grid")
    if target.stem != manifest.stem and grid.is_file():
        shutil.copyfile(grid, target.with_suffix(".fps-grid"))
    data["work_directory"] = str(target.parent)
    target.write_text(json.dumps(data), encoding="utf-8")
    return RecordingCheckpoint.load(target)


def _find_recording(manifest: Path, claimed: bool) -> tuple[dict, dict | None]:
    session = load_session(manifest.parent) or {}
    batch = session.get("kind") == "batch"
    current = session.get("current_recording") if batch else session
    base = session["snapshot"] if session.get("queue_type") == "media" else None

    def matches(record):
        return (
            record
            and record.get("strategy") == "resume"
            and record.get("kind") == "recording"
            and Path(record["checkpoint_path"]).resolve() == manifest
        )

    if current is not None and matches(current):
        if session["status"] == "active" and not claimed:
            raise CheckpointError("This recording is in use by another watchdog.")
        if current["status"] == "completed":
            raise CheckpointError("Recording already completed.")
        return current, base
    for item in session.get("completed", []):
        if item.get("incomplete") and matches(item.get("recording")):
            return item["recording"], base
    failed = manifest.with_name(f"failed-{manifest.stem}.json")
    if failed.is_file():
        record = json.loads(failed.read_text(encoding="utf-8"))
        if matches(record):
            return record, None
    raise CheckpointError(
        "No matching recording settings in session.json or the retained failure record."
    )


def _prepare_resume(
    manifest: Path, directory: Path, output_directory: Path | None, *, dry_run: bool
) -> None:
    from app.processors.video_utils.job_recovery_queue import JobRecoveryQueue

    with (
        claim_recovery_directory(manifest) as checkpoint_claimed,
        claim_recovery_directory(manifest.parent) as claimed,
    ):
        if not checkpoint_claimed:
            raise CheckpointError("Another command is preparing this checkpoint.")
        record, base = _find_recording(manifest, claimed)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        snapshot = record["snapshot"]
        if (
            _resolve_path(data["media"]["path"]) != _resolve_path(record["media"])
            or Path(data["workspace"]["path"]) != Path(snapshot["path"])
            or data["workspace"]["sha256"] != snapshot["sha256"]
        ):
            raise CheckpointError("Checkpoint does not match the saved recording.")
        original = Path(record["output"])
        folder = (output_directory or original.parent).resolve(strict=True)
        if (
            not folder.is_dir()
            or folder.is_relative_to(RECOVERY_ROOT)
            or folder.is_relative_to(manifest.parent)
        ):
            raise CheckpointError(
                f"Choose an output folder outside recovery storage: {folder}"
            )
        target = directory / f"{uuid.uuid4().hex}.json"
        output = folder / f"{original.stem}_resumed_{target.stem[:8]}.mp4"
        if output.exists() or output.is_symlink():
            raise CheckpointError(f"Output already exists: {output}")

        def copy_snapshot(reference: dict, source: str | None = None) -> dict:
            saved = load_snapshot(manifest.parent, reference, media_batch_source=source)
            # K/V maps stored beside the snapshot must outlive the old session.
            moved = {}
            for item in (
                *saved.get("embeddings_data", {}).values(),
                *saved.get("media_batch", {}).get("aged_faces", {}).values(),
            ):
                value = item.get("kv_map")
                if not value:
                    continue
                path = Path(value).resolve()
                if not path.is_relative_to(manifest.parent) or not path.is_file():
                    continue
                private = directory / path.relative_to(manifest.parent)
                if not private.exists():
                    private.parent.mkdir(parents=True, exist_ok=True)
                    _link_or_copy(path, private)
                item["kv_map"] = moved[value] = str(private)

            dest = directory / f"snapshot-{uuid.uuid4().hex}.json"
            _write_json_atomic(dest, saved)
            dependencies = []
            for item in reference.get("dependencies", ()):
                private_path = moved.get(item.get("saved_path", item.get("path")))
                if private_path is not None:
                    item = {**item, "path": private_path}
                    if "saved_path" in item:
                        item["saved_path"] = private_path
                dependencies.append(item)
            return {
                **reference,
                "path": str(dest),
                "sha256": _file_hash(dest),
                "dependencies": dependencies,
            }

        ref = copy_snapshot(snapshot, record["media"] if base else None)
        if base is not None:
            base = ref if base == snapshot else copy_snapshot(base)
        if not dry_run:
            # Recover valid frames in place and record them in the original
            # manifest before sharing the newly committed segment. Any fragment
            # still uncommitted after load has no usable frames.
            data = RecordingCheckpoint.load(manifest).data
        data["workspace"] = {"path": ref["path"], "sha256": ref["sha256"]}
        checkpoint = _copy_checkpoint(manifest, data, target, copy_unfinished=dry_run)
    count = len(checkpoint.data["completed"])
    segments = checkpoint.data["segments"]
    print(
        f"Next frame: {segments[count][0]}"
        if count < len(segments)
        else "All segments saved. Only finalization remains.",
        flush=True,
    )
    print(f"Output: {output}", flush=True)
    resumed = {
        **record,
        "status": "active",
        "snapshot": ref,
        "checkpoint_path": str(target),
        "output": str(output),
    }
    if base is None:
        save_session(directory, resumed)
    else:
        queue = JobRecoveryQueue.create_media(
            directory, [(record["media"], "video")], base
        )
        queue.begin({**resumed, "job_name": "0"})


def resume_checkpoint(
    manifest: Path, output_directory: Path | None, *, dry_run: bool
) -> int:
    RECOVERY_ROOT.mkdir(parents=True, exist_ok=True)
    if dry_run:
        with TemporaryDirectory(dir=RECOVERY_ROOT, prefix=".preview-") as scratch:
            _prepare_resume(manifest, Path(scratch), output_directory, dry_run=True)
        return 0

    directory = RECOVERY_ROOT / uuid.uuid4().hex
    with claim_recovery_directory(directory) as claimed:
        if not claimed:
            raise CheckpointError("Could not claim a private recovery directory.")
        directory.mkdir()
        try:
            _prepare_resume(manifest, directory, output_directory, dry_run=False)
        except BaseException:
            shutil.rmtree(directory)
            raise
        environment = dict(
            os.environ,
            VISOMASTER_WATCHDOG_CHILD="1",
            VISOMASTER_RECOVERY_DIR=str(directory),
        )
        with chdir(REPO_ROOT):
            return supervise(
                [sys.executable, str(REPO_ROOT / "main.py")],
                environment,
                directory,
                lambda: has_active_recovery(directory),
                resume_on_start=True,
                # --resume already is the user's confirmation.
                confirm_on_start=False,
            )


def export_checkpoint(manifest: Path, output_directory: Path) -> None:
    from app.helpers.miscellaneous import get_output_file_path

    if not output_directory.is_dir():
        raise CheckpointError(f"Output directory does not exist: {output_directory}")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    output = Path(get_output_file_path(data["media"]["path"], str(output_directory)))
    if output.exists() or output.is_symlink():
        raise CheckpointError(f"Output already exists: {output}")
    for executable in ("ffmpeg", "ffprobe"):
        if shutil.which(executable) is None:
            raise CheckpointError(f"{executable} was not found on PATH.")

    work_directory = Path(data["work_directory"])
    # Loading can truncate the private unfinished fragment and update the JSON.
    with TemporaryDirectory(dir=work_directory, prefix=".export-") as scratch:
        checkpoint = _copy_checkpoint(manifest, data, Path(scratch) / manifest.name)
        completed = checkpoint.data["completed"]
        segments = checkpoint.data["segments"]
        first_video_part = next((part for part in completed if "file" in part), None)
        if first_video_part is None:
            raise CheckpointError("No recoverable video frames.")

        fps = float(Fraction(first_video_part["streams"][0]["r_frame_rate"]))
        partial = len(completed) < len(segments)
        skipped = sum(len(part.get("skipped_frames", ())) for part in completed)
        print(f"Output FPS: {fps:g}. Recorded skips: {skipped}.", flush=True)
        if partial:
            next_frame = segments[len(completed)][0]
            print(
                f"Exporting saved frames only. Next unsaved frame: {next_frame}.",
                flush=True,
            )
        checkpoint.finalize(output, fps, allow_partial=partial, overwrite=False)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export saved frames with audio, preview recovery, or resume one video.",
        epilog=(
            "Examples:\n"
            '  %(prog)s ID "D:\\Videos"\n'
            "  %(prog)s ID --preview\n"
            "  %(prog)s ID --resume"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("checkpoint", help="32-character ID or checkpoint JSON path")
    parser.add_argument(
        "output",
        nargs="?",
        type=Path,
        metavar="DIR",
        help="existing output folder (required for export, otherwise defaults to the saved folder)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--preview",
        action="store_true",
        help="check recovery and show the next frame without launching VisoMaster",
    )
    mode.add_argument(
        "--resume",
        action="store_true",
        help="repair the unfinished fragment in place and continue in VisoMaster",
    )
    args = parser.parse_intermixed_args(argv)
    if not (args.preview or args.resume or args.output):
        parser.error("provide an export directory, --preview or --resume")
    return args


def main() -> int:
    args = _parse_args(sys.argv[1:])
    try:
        manifest = find_checkpoint(args.checkpoint)
        if args.resume or args.preview:
            return resume_checkpoint(manifest, args.output, dry_run=args.preview)
        export_checkpoint(manifest, args.output.resolve())
    except (
        CheckpointError,
        AttributeError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
    ) as error:
        print(f"Recording operation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
