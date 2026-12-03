import json
from pathlib import Path

from image_assets import read_image


def unique_names(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key: {key}")
        result[key] = value
    return result


def load_stickers(pack: Path):
    root = pack.resolve(strict=True)
    config = json.loads(
        (root / "sticker_config.json").read_text(), object_pairs_hook=unique_names
    )
    if not isinstance(config, dict) or not config:
        raise ValueError("Expected a nonempty sticker pack")
    result = {}
    for name, filename in config.items():
        if not name.strip():
            raise ValueError("Empty sticker name")
        result[name] = None if filename is None else read_image(root, filename)[1]
    return result
