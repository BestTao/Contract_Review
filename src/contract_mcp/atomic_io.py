import json
import os
import shutil
from pathlib import Path
from typing import Mapping
from uuid import uuid4


def atomic_write_text(path: Path, content: str, *, validate_json: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Short temp names: do not embed path.name (can exceed Linux NAME_MAX).
    temporary = path.with_name(f".tmp_{uuid4().hex}")
    try:
        _write_temp_file(temporary, content)
        if validate_json:
            json.loads(temporary.read_text(encoding="utf-8"))
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: object) -> None:
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2),
        validate_json=True,
    )


def atomic_write_new_bundle(output_dir: Path, files: Mapping[str, str]) -> None:
    output_dir.mkdir(parents=True, exist_ok=False)
    temporaries: list[tuple[Path, Path]] = []
    committed: list[Path] = []
    try:
        for name, content in files.items():
            destination = output_dir / name
            temporary = output_dir / f".tmp_{uuid4().hex}"
            _write_temp_file(temporary, content)
            if destination.suffix.lower() == ".json":
                json.loads(temporary.read_text(encoding="utf-8"))
            temporaries.append((temporary, destination))
        for temporary, destination in temporaries:
            os.replace(temporary, destination)
            committed.append(destination)
        _fsync_directory(output_dir)
    except Exception:
        for temporary, _destination in temporaries:
            temporary.unlink(missing_ok=True)
        for destination in committed:
            destination.unlink(missing_ok=True)
        shutil.rmtree(output_dir, ignore_errors=True)
        raise


def _write_temp_file(path: Path, content: str) -> None:
    with path.open("x", encoding="utf-8", newline="") as file_obj:
        file_obj.write(content)
        file_obj.flush()
        os.fsync(file_obj.fileno())


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
