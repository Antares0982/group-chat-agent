import io
import json
import runpy
import subprocess
from contextlib import redirect_stderr, redirect_stdout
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


def sample(agent):
    return json.dumps(
        {
            "version": 1,
            "agent": agent,
            "backend": agent,
            "model": "test",
            "effort": "low",
            "batch": "batch",
            "session": "session",
            "started": "2026-10-10T02:45:21+00:00",
            "duration_ms": 512,
            "system": "PRIVATE\n~~~\n![private](http://example.org)",
            "snapshot": {"群记忆": ["记忆"]},
            "injection": "inline",
            "status": "completed",
            "tools": [],
            "notes": [],
            "history": [{"kind": "assistant", "value": "早上好"}],
            "events": [
                {"kind": "input", "value": {"text": "问题"}},
                {"kind": "tool", "value": {"name": "fetch_url", "result": "工具内容"}},
                {"kind": "usage", "value": {"used": 50}},
                {"kind": "reply", "value": '{"text": null}'},
            ],
        },
        ensure_ascii=False,
    )


class TranscriptExport(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.run = self.enterContext(patch("subprocess.run"))

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        code = 0
        with (
            patch("sys.argv", ["export_transcript.py", *args]),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            try:
                script["main"]()
            except SystemExit as err:
                code = err.code
        self.assertNotIn("PRIVATE", output.getvalue() + errors.getvalue())
        return code, output.getvalue(), errors.getvalue()

    def test_copy_all_by_default(self):
        agents = ("gpt", "gemini", "deepseek")
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, sample(a)) for a in agents
        ]
        folder = self.root / "export"
        with patch(
            "tempfile.mkdtemp",
            side_effect=lambda **kw: folder.mkdir(mode=0o700) or folder,
        ) as create:
            code, output, errors = self.invoke()
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(create.call_args.kwargs["dir"], "/tmp")
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.run.call_count, 3)
        for agent, call in zip(agents, self.run.call_args_list):
            command = call.args[0]
            self.assertEqual(command[0], "ssh")
            self.assertIn("BatchMode=yes", command)
            self.assertEqual(command[-2], "pi")
            self.assertEqual(
                command[-1],
                f"sudo -n -u group-chat-{agent} cat "
                f"/var/lib/group-chat-{agent}/latest-transcript.json",
            )
            path = folder / f"{agent}.md"
            self.assertIn(str(path), output)
            self.assertIn("completed", output)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            text = path.read_text()
            for item in (
                "~~~~text\nPRIVATE",
                "记忆",
                "早上好",
                "问题",
                "工具内容",
                "Token",
                '{"text": null}',
            ):
                self.assertIn(item, text)

    def test_failure_does_not_hide_other_workers_or_leak_remote_data(self):
        folder = self.root / "export"
        self.run.side_effect = [
            subprocess.TimeoutExpired("ssh", 30),
            subprocess.CompletedProcess([], 1, "", "sudo: PRIVATE"),
            subprocess.CompletedProcess([], 0, sample("deepseek")),
        ]
        code, output, errors = self.invoke("--output", str(folder))
        self.assertEqual(code, 1)
        self.assertIn("gpt", errors)
        self.assertIn("gemini", errors)
        self.assertIn("deepseek", output)
        self.assertEqual(list(folder.iterdir()), [folder / "deepseek.md"])
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)

    def test_single_worker_and_custom_host(self):
        data = json.loads(sample("gemini"))
        data["status"] = "failed"
        data["events"].pop()
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(data))
        path = self.root / "agent.md"
        code, output, errors = self.invoke(
            "--agent", "gemini", "--host", "rpi", "--output", str(path)
        )
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("failed", output)
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0][-2], "rpi")
        self.assertIn("工具内容", path.read_text())

    def test_unsafe_arguments_and_unavailable_transcripts(self):
        for host, agent in (("-bad", "gpt"), ("pi; cmd", "gpt"), ("pi", "../other")):
            with self.assertRaises(ValueError):
                export(host, agent)
        self.run.assert_not_called()
        for status, body in (
            (255, sample("gpt")),
            (1, ""),
            (0, "# 最近群聊轮次"),
            (0, sample("gemini")),
            (0, sample("gpt")[:-3]),
            (0, sample("gpt").replace('"reply"', '"assistant"')),
        ):
            self.run.return_value = subprocess.CompletedProcess([], status, body)
            with self.assertRaises(ValueError):
                export("pi", "gpt")

    def test_private_output_outside_git(self):
        path = self.root / "turn.md"
        self.assertEqual(save_output("test", path), path)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            save_output("other", path)
        self.assertEqual(path.read_text(), "test")
        (path.parent / ".git").write_text("gitdir: elsewhere")
        with self.assertRaises(ValueError):
            save_output("test", self.root / "other.md")
        self.run.return_value = subprocess.CompletedProcess([], 0, sample("gpt"))
        self.assertEqual(self.invoke("--output", str(self.root / "folder"))[0], 1)
        self.assertFalse((self.root / "folder").exists())
