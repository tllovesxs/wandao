import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from plugins.siyuan.backend import export_siyuan


class SiyuanAssetPathTests(unittest.TestCase):
    def test_same_basename_in_different_directories_gets_unique_local_names(self) -> None:
        first = "assets/topic-a/image.png"
        second = "assets/topic-b/image.png"

        self.assertNotEqual(
            export_siyuan.asset_local_name(first),
            export_siyuan.asset_local_name(second),
        )

    def test_full_paths_map_to_their_own_asset_and_ambiguous_basename_is_omitted(self) -> None:
        first = "assets/topic-a/image.png"
        second = "assets/topic-b/image.png"
        unique = "assets/shared/logo.png"
        replacements = export_siyuan.asset_link_replacements([first, second, unique])

        self.assertNotEqual(replacements[first], replacements[second])
        self.assertEqual(replacements[unique], replacements["logo.png"])
        self.assertNotIn("image.png", replacements)

        markdown = "![a](assets/topic-a/image.png) ![b](assets/topic-b/image.png) ![logo](logo.png)"
        rewritten = export_siyuan.rewrite_resource_links(markdown, replacements)

        self.assertIn(replacements[first], rewritten)
        self.assertIn(replacements[second], rewritten)
        self.assertIn(replacements["logo.png"], rewritten)
        self.assertNotEqual(replacements[first], replacements[second])

    def test_export_keeps_same_named_assets_from_sibling_documents_separate(self) -> None:
        first = export_siyuan.Document("book", "doc-a", "文档 A", ("笔记本", "文档 A"), "parent")
        second = export_siyuan.Document("book", "doc-b", "文档 B", ("笔记本", "文档 B"), "parent")
        source_a = "assets/folder-a/image.png"
        source_b = "assets/folder-b/image.png"

        class FakeAPI:
            def __init__(self, *_args):
                pass

            def markdown(self, document_id):
                source = source_a if document_id == "doc-a" else source_b
                return f"![image]({source})"

            def assets(self, document_id):
                return [source_a if document_id == "doc-a" else source_b]

            def resource(self, source):
                return b"image-a" if source == source_a else b"image-b"

        args = argparse.Namespace(server_url="http://127.0.0.1:6806", api_token="test", output="unused", node_id=[])
        with tempfile.TemporaryDirectory() as temporary, patch.object(export_siyuan, "SiyuanAPI", FakeAPI), patch.object(
            export_siyuan, "selected_documents", return_value=[first, second]
        ), contextlib.redirect_stdout(io.StringIO()):
            args.output = temporary
            report = export_siyuan.export(args)
            asset_files = list((Path(temporary) / "笔记本" / "assets").glob("*.png"))

            self.assertEqual(report["successCount"], 2)
            self.assertEqual(len(asset_files), 2)
            self.assertEqual({path.read_bytes() for path in asset_files}, {b"image-a", b"image-b"})
            markdown_a = (Path(temporary) / "笔记本" / "文档 A.md").read_text(encoding="utf-8")
            markdown_b = (Path(temporary) / "笔记本" / "文档 B.md").read_text(encoding="utf-8")
            self.assertNotEqual(markdown_a, markdown_b)
            self.assertIn("assets/", markdown_a)
            self.assertIn("assets/", markdown_b)


if __name__ == "__main__":
    unittest.main()
