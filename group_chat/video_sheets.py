"""Build chronological contact sheets alongside Video2Agent's cached media."""

import base64
import hashlib
import math
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont, ImageOps

PER_SHEET = 12
MAX_FRAMES = 120


def spread(values, count):
    if count >= len(values):
        return values
    return [values[int((i + 0.5) * len(values) / count)] for i in range(count)]


def overview_times(duration, frames, cuts):
    """Select timestamps in ms. A cached frame late in a second can miss a subtitle."""
    # An AAC track can run a few milliseconds past the final video frame.
    seconds = max(1, math.ceil((duration - 50) / 1000))
    limit = 96 if seconds <= 180 else MAX_FRAMES
    if seconds <= limit:
        return list(range(0, seconds * 1000, 1000)), 1
    # Anchor 70% across the entire timeline and spend the rest near scene cuts.
    fixed = round(limit * 0.7)
    spacing = duration / (fixed - 1)
    chosen = set()
    for i in range(fixed):
        target = min(round(i * spacing), duration - 500)
        nearest = min(frames, key=lambda t: abs(t - target), default=target)
        chosen.add(nearest if abs(nearest - target) < spacing / 2 else target)
    candidates = []
    for cut in cuts:
        target = min(cut + 250, duration - 200)
        if all(abs(t - target) >= 500 for t in chosen):
            candidates.append(target)
    for target in spread(candidates, limit - len(chosen)):
        nearest = min(frames, key=lambda t: abs(t - target), default=target)
        chosen.add(nearest if abs(nearest - target) <= 200 else target)
    chosen.update(spread(sorted(set(frames) - chosen), limit - len(chosen)))
    return sorted(chosen), None


def window_times(start, end, fps, duration):
    if not 0 <= start < end <= duration + 50 or start >= duration:
        raise ValueError("Use a non-empty interval within the video.")
    count = math.ceil((min(end, duration) - start) * fps / 1000)
    if count > MAX_FRAMES:
        raise ValueError(
            "Request up to 120 frames. Shorten the interval or reduce fps."
        )
    return [start + round(i * 1000 / fps) for i in range(count)]


def decode_window(source, directory, start, fps, count):
    """Decode a continuous interval with a single seek, including windows over 5s."""
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-ss",
            f"{start / 1000:.3f}",
            "-i",
            str(source),
            "-an",
            "-vf",
            f"fps={fps}:round=up,scale=448:448:force_original_aspect_ratio=decrease",
            "-frames:v",
            str(count),
            "-q:v",
            "2",
            "-start_number",
            "0",
            str(directory / "%03d.jpg"),
        ],
        check=True,
        timeout=180,
    )


def render_sheet(paths, times, portrait):
    width, height, columns = (252, 448, 4) if portrait else (448, 252, 3)
    rows = math.ceil(len(times) / columns)
    sheet = Image.new(
        "RGB", (columns * (width + 2) - 2, rows * (height + 26) - 2), "#151920"
    )
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=17)
    for index, t in enumerate(times):
        x = index % columns * (width + 2)
        y = index // columns * (height + 26)
        with Image.open(paths[t]) as frame:
            tile = ImageOps.contain(frame, (width, height), Image.Resampling.LANCZOS)
            sheet.paste(
                tile, (x + (width - tile.width) // 2, y + (height - tile.height) // 2)
            )
        minutes, ms = divmod(t, 60000)
        label = f"{minutes:02}:{ms // 1000:02}.{ms % 1000:03}"
        draw.text((x + 9, y + height + 2), label, font=font, fill="white")
    return sheet


def cached_sheets(root, video, frames, times, fps):
    """Caller holds the same per-video lock as ingest and media expiry."""
    root.mkdir(parents=True, exist_ok=True)
    portrait = (video["height"] or 0) > (video["width"] or 0)
    groups = [times[i : i + PER_SHEET] for i in range(0, len(times), PER_SHEET)]
    files = []
    for group in groups:
        key = f"{video['sha256']}:{group}".encode()
        files.append(root / (hashlib.sha256(key).hexdigest() + ".jpg"))

    source = video["source_path"]
    with TemporaryDirectory(dir=root) as tmp:
        work = Path(tmp)
        missing = [i for i, path in enumerate(files) if not path.is_file()]
        needed = {
            t
            for i in missing
            for t in groups[i]
            if t not in frames or not frames[t].is_file()
        }
        if fps and len(needed) > 2:
            decode_window(source, work, times[0], fps, len(times))
            for i, t in enumerate(times):
                if t in needed:
                    frames[t] = work / f"{i:03d}.jpg"
        for i in missing:
            for t in groups[i]:
                if t not in frames or not frames[t].is_file():
                    from video2agent.media import extract_frame

                    frames[t] = extract_frame(
                        source, t, work / f"extra-{t}.jpg", width=448
                    )
            sheet = render_sheet(frames, groups[i], portrait)
            staged = work / "sheet.jpg"
            sheet.save(staged, "JPEG", quality=88)
            staged.replace(files[i])
    return [
        {
            "type": "image",
            "mimeType": "image/jpeg",
            "data": base64.b64encode(path.read_bytes()).decode("ascii"),
        }
        for path in files
    ]


def video_sheets(cfg, video_id, window=None):
    from video2agent.db import Database
    from video2agent.pipeline import _media_lock, ensure_media_ready
    from video2agent.util import parse_time_ms

    ensure_media_ready(cfg, video_id, need_index=True)
    with _media_lock(cfg, video_id):
        with Database(cfg.db_path) as db:
            video = db.get_video(video_id)
            if not video or video["status"] != "ready" or not video["source_path"]:
                raise ValueError("Re-ingest the video to restore its media.")
            frames = {f["pts_ms"]: Path(f["path"]) for f in db.get_frames(video_id)}
            cuts = [s["start_ms"] for s in db.get_scenes(video_id) if s["start_ms"]]
        duration = video["duration_ms"]
        if window:
            start = parse_time_ms(window["start"])
            end = parse_time_ms(window["end"])
            fps = window["fps"]
            times = window_times(start, end, fps, duration)
            cuts = [t for t in cuts if start < t < end]
        else:
            times, fps = overview_times(duration, frames, cuts)
        root = cfg.derived_dir / video_id / "group-sheets-v1"
        images = cached_sheets(root, video, frames, times, fps)
    return {
        "frame_count": len(times),
        "sheet_count": len(images),
        "frames_per_sheet": PER_SHEET,
        "scene_cuts_ms": spread(cuts, MAX_FRAMES),
        "scene_count": len(cuts) + 1,
    }, images
