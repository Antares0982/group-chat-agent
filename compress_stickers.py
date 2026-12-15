"""Compress images and directories, updating converted filenames."""

import argparse
import json
import os
import tempfile
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

from PIL import Image

from group_chat.compression import FORMATS, compress_bytes
from group_chat.stickers import unique_names

EXTENSIONS = {*FORMATS.values(), ".jpeg"}
STICKER_ROOT = Path(__file__).parent / "group_chat/assets/stickers"
IMAGE_ERRORS = (
    OSError,
    ValueError,
    Image.DecompressionBombError,
    Image.DecompressionBombWarning,
)


def write_atomic(path, data, mode, replace=True):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".sticker-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.chmod(temporary, mode)
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def prepare_image(path):
    path = path.absolute()
    try:
        if (
            any(part.is_symlink() for part in (path, *path.parents))
            or not path.is_file()
        ):
            raise ValueError("Expected a regular image file")
        original = path.read_bytes()
        data, format, old_size, size = compress_bytes(original)
    except IMAGE_ERRORS as error:
        # Raising out of Executor.map would discard the remaining results.
        return error
    return len(original), data != original, data, format, old_size, size


def compress_image(path, prepared=None):
    if prepared is None:
        prepared = prepare_image(path)
    if isinstance(prepared, Exception):
        raise prepared
    before, changed, data, format, old_size, size = prepared
    path = Path(os.path.abspath(path))
    suffix = FORMATS[format]
    target = (
        path
        if path.suffix.lower() in ({".jpg", ".jpeg"} if format == "JPEG" else {suffix})
        else path.with_suffix(suffix)
    )
    config = None
    mapping = None
    if target != path:
        if target.exists() or target.is_symlink():
            raise ValueError(f"Converted file already exists: {target}")
        root = STICKER_ROOT.absolute()
        if path.is_relative_to(root):
            root = root / path.relative_to(root).parts[0]
            config = root / "sticker_config.json"
            if config.is_symlink():
                raise ValueError("Expected a regular sticker configuration")
            mapping = json.loads(config.read_text(), object_pairs_hook=unique_names)
            if not isinstance(mapping, dict):
                raise ValueError("Invalid sticker configuration")
            old_name, new_name = (
                path.relative_to(root).as_posix(),
                target.relative_to(root).as_posix(),
            )
            mapping = {
                key: new_name if value == old_name else value
                for key, value in mapping.items()
            }
    if changed or target != path:
        write_atomic(target, data, path.stat().st_mode & 0o777, replace=target == path)
        if target != path:
            if config is not None:
                write_atomic(
                    config,
                    (json.dumps(mapping, ensure_ascii=False, indent=2) + "\n").encode(),
                    config.stat().st_mode & 0o777,
                )
            path.unlink()
    return target, before, len(data), old_size, size


def prepare_images(paths, jobs):
    if jobs <= 1:
        yield from map(prepare_image, paths)
        return
    # Isolate Pillow's warning filters and bound the number of buffered images.
    with ProcessPoolExecutor(jobs, mp_context=get_context("spawn")) as pool:
        yield from pool.map(prepare_image, paths, buffersize=2 * jobs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path, default=[STICKER_ROOT])
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=min(4, os.process_cpu_count() or 1),
        help="parallel encoders (default: %(default)s, use 1 for serial processing)",
    )
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    inputs = {}
    for item in args.paths:
        if item.is_symlink() or not item.exists():
            parser.error(
                f"Expected an existing regular image file or directory: {item}"
            )
        files = (
            sorted(
                path for path in item.rglob("*") if path.suffix.lower() in EXTENSIONS
            )
            if item.is_dir()
            else [item]
        )
        for path in files:
            inputs.setdefault(os.path.abspath(path), path)
    paths = list(inputs.values())
    failed = False
    # Serialize file conversion and config updates in input order, even for
    # multiple images in one pack or inputs with the same output filename.
    for path, result in zip(
        paths, prepare_images(paths, min(args.jobs, len(paths))), strict=True
    ):
        try:
            target, before, after, old_size, new_size = compress_image(path, result)
            print(
                f"{path} -> {target}: {before:,} -> {after:,} bytes; {old_size} -> {new_size}",
                flush=True,
            )
        except IMAGE_ERRORS as error:
            failed = True
            print(f"{path}: ERROR: {error}", flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
