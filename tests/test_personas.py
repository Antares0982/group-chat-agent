import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from group_chat.config import ASSETS, Config
from group_chat.worker import State, Worker


class Personas(TestCase):
    def test_legacy_state_and_credentials_cannot_override_packaged_role(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        codes = ("gpt", "gemini", "deepseek")
        cfg = Config(
            {
                "group": 123,
                "workdir": str(root),
                "agents": {c: {"name": c, "model": "mock"} for c in codes},
            }
        )
        state = State(root)
        self.addCleanup(state.db.close)
        state.put("prompt", "retired SQLite value")
        state.put("session", "existing")
        (root / "persona").write_text("retired credential")
        with (
            patch.dict("os.environ", CREDENTIALS_DIRECTORY=str(root)),
            patch("group_chat.worker.importlib.import_module"),
        ):
            for code in codes:
                with self.subTest(code=code):
                    worker = Worker(cfg, code, Mock(), state)
                    raw = (ASSETS / "personas" / f"{code}.txt").read_bytes().decode()
                    self.assertTrue(raw)
                    snapshot = json.loads(worker.snapshot())
                    self.assertEqual(snapshot["群设定"], raw if code == "gpt" else "")
                    self.assertEqual(state.get("session"), "existing")
                    self.assertNotIn("retired", worker.system)
                    if code == "gpt":
                        self.assertNotIn("\n角色设定：", worker.system)
                    else:
                        self.assertTrue(worker.system.endswith("\n角色设定：\n" + raw))
