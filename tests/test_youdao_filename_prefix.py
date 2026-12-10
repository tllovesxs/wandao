import unittest
from pathlib import Path

from plugins.youdao.backend.export_youdao import RemoteNode, build_local_paths, parse_args


class YoudaoFilenamePrefixTests(unittest.TestCase):
    def test_default_paths_keep_sorting_prefixes(self) -> None:
        nodes = [
            RemoteNode("housing", "2.租房补贴.note", False, path_parts=["人社局审核", "2.租房补贴.note"]),
            RemoteNode("job", "3.就业补贴.note", False, path_parts=["人社局审核", "3.就业补贴.note"]),
        ]

        paths = build_local_paths(Path("export"), nodes)

        self.assertEqual(paths["housing"].name, "01-2.租房补贴.md")
        self.assertEqual(paths["job"].name, "02-3.就业补贴.md")

    def test_disabled_prefix_preserves_original_titles(self) -> None:
        nodes = [
            RemoteNode("settle", "1.安家补贴.note", False, path_parts=["人社局审核", "1.安家补贴.note"]),
            RemoteNode("housing", "2.租房补贴.note", False, path_parts=["人社局审核", "2.租房补贴.note"]),
            RemoteNode("job", "3.就业补贴.note", False, path_parts=["人社局审核", "3.就业补贴.note"]),
        ]

        paths = build_local_paths(Path("export"), nodes, filename_prefix=False)

        self.assertEqual(paths["settle"].name, "1.安家补贴.md")
        self.assertEqual(paths["housing"].name, "2.租房补贴.md")
        self.assertEqual(paths["job"].name, "3.就业补贴.md")

    def test_disabled_prefix_only_adds_suffix_for_actual_collisions(self) -> None:
        nodes = [
            RemoteNode("first", "补贴.note", False, path_parts=["补贴.note"]),
            RemoteNode("occupied", "补贴 (2).note", False, path_parts=["补贴 (2).note"]),
            RemoteNode("duplicate", "补贴.note", False, path_parts=["补贴.note"]),
            RemoteNode("index", "00-有道云笔记入口.note", False, path_parts=["00-有道云笔记入口.note"]),
            RemoteNode("report", "00-导出报告.json", False, path_parts=["00-导出报告.json"]),
        ]

        paths = build_local_paths(Path("export"), nodes, filename_prefix=False)

        self.assertEqual(paths["first"].name, "补贴.md")
        self.assertEqual(paths["occupied"].name, "补贴 (2).md")
        self.assertEqual(paths["duplicate"].name, "补贴 (3).md")
        self.assertEqual(paths["index"].name, "00-有道云笔记入口 (2).md")
        self.assertEqual(paths["report"].name, "00-导出报告 (2).json")

    def test_cli_defaults_to_prefixes_and_can_disable_them(self) -> None:
        self.assertTrue(parse_args([]).filename_prefix)
        self.assertFalse(parse_args(["--no-filename-prefix"]).filename_prefix)
        self.assertFalse(parse_args([]).preserve_code_languages)
        self.assertTrue(parse_args(["--preserve-code-languages"]).preserve_code_languages)


if __name__ == "__main__":
    unittest.main()
