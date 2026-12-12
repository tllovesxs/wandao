import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN / "backend"))

import import_apple_notes as provider
import markdown_import as importer


class AppleNotesProviderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.export = self.work / "export"
        self.data = self.work / "plugin-data"
        self.section = self.export / "项目" / "周报"
        self.section.mkdir(parents=True)
        files = self.export / "files"
        files.mkdir()
        (files / "截图 1.png").write_bytes(b"synthetic image")
        (files / "附录.pdf").write_bytes(b"synthetic PDF")
        self.document = self.section / "示例.md"
        self.document.write_text(
            "# 标题\n\n**主要内容**\n\n"
            "![图片](../../files/截图%201.png) [附件](../../files/附录.pdf)\n\n"
            "<script>alert(1)</script>\n\n正文末尾",
            encoding="utf-8",
        )
        # Every test defaults to rejecting calls to the operating system.
        fake = patch.object(importer, "osa", side_effect=AssertionError("Unexpected Notes call"))
        self.osa = fake.start()
        self.addCleanup(fake.stop)

    def run_provider(self, write=False):
        with patch.dict(os.environ, {"WANDAO_PLUGIN_DATA_DIR": str(self.data),
                                    "WANDAO_RUN_ID": "fixture-run", "WANDAO_JOB_ID": "fixture-job"}):
            return provider.run(self.export, "测试导入", "", write=write)

    @unittest.skipUnless(os.name == "posix", "The escape fixture creates a symbolic link")
    def test_preview_notes_and_resources_without_writes(self):
        outside = self.work / "outside.pdf"
        outside.write_bytes(b"outside")
        (self.section / "外部.pdf").symlink_to(outside)
        (self.section / "缺失.md").write_text(
            "[溢出](../../../outside.pdf) [链接](外部.pdf) ![不存在](missing.png)", encoding="utf-8"
        )
        report = self.run_provider()
        self.assertEqual(report["kind"], "wandao.result")
        self.assertEqual(report["provider"], "apple-notes-import")
        self.assertEqual(report["mode"], "import")
        self.assertEqual((report["runId"], report["jobId"]), ("fixture-run", "fixture-job"))
        self.assertEqual(report["totalDocs"], 2)
        self.assertEqual(report["successCount"], 1)
        self.assertEqual(report["failureCount"], 1)
        self.assertEqual(report["outcome"], "partial")
        self.assertEqual(len(report["resourceFailures"]), 3)
        self.assertFalse(self.data.exists())
        self.osa.assert_not_called()

    def test_preview_command_runs_with_bundled_wheels(self):
        archive = self.work / "export.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for item in self.export.rglob("*"):
                if item.is_file():
                    output.write(item, item.relative_to(self.export))
        command = [sys.executable, "-S", str(PLUGIN / "backend" / "import_apple_notes.py"),
                   "--source", str(archive)]
        environment = dict(os.environ, PYTHONPATH=str(REPO), WANDAO_PLUGIN_DATA_DIR=str(self.data))
        output = subprocess.run(command, check=True, capture_output=True, text=True, env=environment)
        report = json.loads(output.stdout)
        self.assertTrue(report["preview"])
        self.assertEqual((report["totalDocs"], report["successCount"]), (1, 1))
        self.assertFalse(self.data.exists())

    def install_fake_notes(self, *, truncate=False):
        state = {"body": "", "attachments": {}, "writes": 0}

        def execute(code, *args):
            if code == importer.FOLDER:
                self.assertEqual(args[1:], ("测试导入", "项目", "周报"))
                return "fixture-folder"
            if code == importer.FIND_OR_STAGE:
                _, saved, marker = args
                if not saved:
                    state["body"] = f"<p>{marker}</p>"
                return "fixture-note"
            if code == importer.READ_BODY:
                return state["body"]
            if code == importer.REPLACE_BODY:
                _, previous, new = args
                self.assertEqual(previous.read_text(encoding="utf-8"), state["body"])
                body = new.read_text(encoding="utf-8")
                self.assertIn("<h1>示例</h1>", body)
                self.assertIn("<strong>主要内容</strong>", body)
                self.assertNotIn("<script>", body)
                state["body"] = body.replace("正文末尾", "") if truncate else body
                state["writes"] += 1
                return ""
            if code == importer.ATTACH:
                _, path, name = args
                state["attachments"][name] = path.read_bytes()
                return name
            if code == importer.COUNT:
                return str(len(state["attachments"]))
            if code == importer.SAVE:
                _, name, target = args
                target.write_bytes(state["attachments"][name])
                return ""
            self.fail("Unexpected Notes command")

        self.osa.side_effect = execute
        return state

    @unittest.skipUnless(os.name == "posix", "The simulated writer uses POSIX file locking")
    def test_simulated_write_checks_body_and_attachments_and_skips_repeat(self):
        state = self.install_fake_notes()
        with patch.object(sys, "platform", "darwin"):
            first = self.run_provider(write=True)
            second = self.run_provider(write=True)
        self.assertEqual((first["importedDocs"], first["failureCount"]), (1, 0))
        self.assertEqual((second["importedDocs"], second["skippedCount"]), (0, 1))
        self.assertTrue((self.data / "imports" / "journal.json").is_file())
        self.assertEqual(state["writes"], 1)
        self.assertEqual(set(state["attachments"]), {"截图 1.png", "附录.pdf"})

    @unittest.skipUnless(os.name == "posix", "The simulated writer uses POSIX file locking")
    def test_truncated_body_is_not_reported_as_success(self):
        state = self.install_fake_notes(truncate=True)
        with patch.object(sys, "platform", "darwin"):
            report = self.run_provider(write=True)
        self.assertEqual((report["importedDocs"], report["failureCount"]), (0, 1))
        self.assertEqual(report["outcome"], "partial")
        self.assertFalse(state["attachments"])
        self.assertNotIn("verified", (self.data / "imports" / "journal.json").read_text())


if __name__ == "__main__":
    unittest.main()
