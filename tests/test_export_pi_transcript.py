import runpy
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

script = runpy.run_path(
    str(
        Path(__file__).resolve().parents[1]
        / ".agents/skills/export-pi-transcript/scripts/export_transcript.py"
    )
)
export = script["export"]
save_output = script["save_output"]
TURN = '# 最近群聊轮次\n\n[{"id":"1","content":["你好"]}]\n\n{\n  "text": null\n}\n'


class TranscriptExport(TestCase):
    @patch("subprocess.run")
    def test_copy_one_worker(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, TURN)
        for agent in ("gpt", "gemini", "deepseek"):
            with self.subTest(agent=agent):
                run.reset_mock()
                self.assertEqual(export("pi", agent), TURN)
                run.assert_called_once()
                command = run.call_args.args[0]
                self.assertEqual(command[0], "ssh")
                self.assertIn("BatchMode=yes", command)
                self.assertEqual(command[-2], "pi")
                self.assertEqual(
                    command[-1],
                    f"sudo -n -u group-chat-{agent} cat "
                    f"/var/lib/group-chat-{agent}/latest-transcript.md",
                )

    @patch("subprocess.run")
    def test_unsafe_arguments_and_unavailable_transcripts(self, run):
        for host, agent in (("-bad", "gpt"), ("pi; cmd", "gpt"), ("pi", "../other")):
            with self.assertRaises(ValueError):
                export(host, agent)
        run.assert_not_called()
        for status, body in ((1, TURN), (0, "unexpected"), (0, TURN[:-3])):
            run.return_value = subprocess.CompletedProcess([], status, body)
            with self.assertRaises(ValueError):
                export("pi")

    def test_private_output_outside_git(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "turn.md"
            self.assertEqual(save_output(TURN, path), path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                save_output("other", path)
            self.assertEqual(path.read_text(), TURN)
            (path.parent / ".git").write_text("gitdir: elsewhere")
            with self.assertRaises(ValueError):
                save_output(TURN, path.parent / "other.md")
