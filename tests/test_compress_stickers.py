import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import compress_stickers as stickers


class CompressStickers(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(stickers, "STICKER_ROOT", self.root))
        self.pack = self.root / "demo"
        self.pack.mkdir()
        self.config = self.pack / "sticker_config.json"

    def invoke(self, *args):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["compress_stickers.py", *map(str, args)]),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            try:
                stickers.main()
            except SystemExit as e:
                return e.code, output.getvalue()
        return 0, output.getvalue()

    def test_parallel_conversions_share_config_and_deduplicate_overlaps(self):
        # Wrong extensions exercise renames without depending on codec heuristics.
        first, second = self.pack / "a.jpg", self.pack / "sub/b.jpg"
        second.parent.mkdir()
        for path in first, second:
            Image.new("RGB", (8, 8)).save(path, format="PNG")
        self.config.write_text('{"a":"a.jpg","b":"sub/b.jpg","still":null}')
        status, output = self.invoke("-j", 2, second, self.pack, first)
        self.assertEqual(status, 0, output)
        self.assertEqual(len(output.splitlines()), 2)
        self.assertTrue(output.startswith(str(second)))
        self.assertEqual(
            json.loads(self.config.read_text()),
            {"a": "a.png", "b": "sub/b.png", "still": None},
        )
        for path in first, second:
            self.assertFalse(path.exists())
            self.assertTrue(path.with_suffix(".png").is_file())

    def test_parallel_errors_preserve_sources_and_continue(self):
        broken = self.pack / "broken.png"
        broken.write_bytes(b"invalid")
        first, second = self.pack / "x.jpg", self.pack / "x.gif"
        Image.new("RGB", (8, 8), "red").save(first, format="PNG")
        Image.new("RGB", (8, 8), "blue").save(second, format="PNG")
        expected = first.read_bytes()
        self.config.write_text('{"a":"x.jpg","b":"x.gif"}')
        status, output = self.invoke("-j", 2, broken, first, second)
        self.assertEqual(status, 1)
        self.assertEqual(output.count("ERROR:"), 2)
        self.assertIn("Converted file already exists", output)
        self.assertEqual(broken.read_bytes(), b"invalid")
        self.assertEqual(first.with_suffix(".png").read_bytes(), expected)
        self.assertTrue(second.exists())
        self.assertEqual(
            json.loads(self.config.read_text()), {"a": "x.png", "b": "x.gif"}
        )

    def test_default_single_file_and_explicit_serial_mode_skip_pool(self):
        path = self.pack / "a.png"
        Image.new("RGB", (8, 8)).save(path)
        with patch.object(stickers, "ProcessPoolExecutor") as pool:
            self.assertEqual(self.invoke()[0], 0)
            self.assertEqual(self.invoke(path)[0], 0)
            (self.pack / "b.png").write_bytes(path.read_bytes())
            self.assertEqual(self.invoke("--jobs", 1, self.pack)[0], 0)
            self.assertEqual(self.invoke("--jobs", 0, self.pack)[0], 2)
            pool.assert_not_called()
