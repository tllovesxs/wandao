import tempfile
import unittest
import contextlib
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

from plugins.dedao.backend import export_dedao


class DedaoExportTests(unittest.TestCase):
    def test_default_export_writes_report_to_plugin_data_directory(self) -> None:
        output = io.StringIO()
        nodes = [{"nodeId": "topic:test", "parentNodeId": None}]
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = Path(temporary).resolve()
            with (
                patch.dict(os.environ, {"WANDAO_PLUGIN_DATA_DIR": str(data_dir)}),
                patch.object(export_dedao, "read_token", return_value="Bearer test"),
                patch.object(export_dedao, "collect_tree", return_value=(nodes, {})),
                contextlib.redirect_stdout(output),
            ):
                result = export_dedao.main(["--export", "--doc-id", "topic:test"])

            report = data_dir / "exports" / "dedao" / "00-导出报告.json"
            self.assertEqual(result, 0)
            self.assertEqual(json.loads(report.read_text(encoding="utf-8")), json.loads(output.getvalue()))

    def test_login_action_prints_a_valid_wandao_result(self) -> None:
        expected = {"kind": "wandao.result", "schemaVersion": 1, "provider": "dedao-export", "mode": "login", "authenticated": True}
        output = io.StringIO()
        with patch.object(export_dedao, "login", return_value=expected), contextlib.redirect_stdout(output):
            result = export_dedao.main(["--login"])

        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue()), expected)

    def test_collects_owned_and_subscribed_knowledge_with_nested_directory_paths(self) -> None:
        responses = [
            [{"id": 1001, "id_alias": "owned", "name": "我的知识库", "root_dir": {"id": "root-owned"}}],
            {"list": [{"id": 2001, "id_alias": "subscribed", "name": "订阅知识库", "root_dir": {"id": "root-subscribed"}}], "has_more": False},
            {"directories": [{"id": "nested", "name": "子目录", "type": "DEFAULT"}], "resources": [{"resource_type": "NOTE", "resource_note_meta_data": {"note_id": "note-1", "title": "根笔记"}}], "has_next": False},
            {"directories": None, "resources": [{"resource_type": "NOTE", "resource_note_meta_data": {"note_id": "note-2", "title": "子笔记"}}], "has_next": False},
            {"directories": None, "resources": [{"resource_type": "NOTE", "resource_note_meta_data": {"note_id": "note-3", "title": "订阅笔记"}}], "has_next": False},
        ]
        with patch.object(export_dedao, "request_json", side_effect=responses):
            nodes, records = export_dedao.collect_tree("Bearer test", object())

        self.assertEqual(len(records), 3)
        self.assertEqual(records["item:owned:note-2"]["path"], ("我的知识库", "子目录"))
        self.assertEqual(records["item:subscribed:note-3"]["path"], ("订阅知识库",))
        selected = export_dedao.selected_items(nodes, records, ["topic:owned"])
        self.assertEqual([record["id"] for record in selected], ["note-1", "note-2"])

    def test_exports_markdown_and_localizes_an_attachment(self) -> None:
        record = {
            "id": "note-1",
            "title": "含图片的笔记",
            "path": ("我的知识库", "子目录"),
            "resource": {"resource_type": "NOTE"},
            "meta": {"note_id": "note-1"},
        }
        detail = {
            "note": {"title": "含图片的笔记", "content": "正文 ![图](https://static.umiwi.com/note/image.png)", "note_type": "plain_text"},
            "attachments": [{"type": "image", "url": "https://static.umiwi.com/note/image.png", "title": "图"}],
        }
        resource_failures = []
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(export_dedao, "request_json", return_value=detail), patch.object(export_dedao, "download_asset") as download:
                path = export_dedao.export_item("Bearer test", record, Path(temporary), resource_failures)

            body = path.read_text(encoding="utf-8")
            self.assertIn("source: \"得到大脑\"", body)
            self.assertIn("![图](assets/", body)
            self.assertEqual(download.call_count, 1)
            self.assertEqual(resource_failures, [])

    def test_renders_structured_web_content_and_extracts_inline_image_urls(self) -> None:
        structured = {
            "type": "doc",
            "content": [
                {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "标题"}]},
                {"type": "paragraph", "content": [
                    {"type": "text", "text": "强调", "marks": [{"type": "bold"}]},
                    {"type": "text", "text": " 链接", "marks": [{"type": "link", "attrs": {"href": "https://example.com/"}}]},
                    {"type": "image", "attrs": {"src": "https://static.umiwi.com/image.png", "alt": "插图"}},
                ]},
                {"type": "bulletList", "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "条目"}]}]}]},
            ],
        }

        markdown = export_dedao.render_json_content(structured)

        self.assertIn("## 标题", markdown)
        self.assertIn("**强调**", markdown)
        self.assertIn("[链接](https://example.com/)", markdown)
        self.assertIn("![插图](https://static.umiwi.com/image.png)", markdown)
        self.assertIn("- 条目", markdown)
        self.assertEqual(export_dedao.markdown_image_urls(markdown), ["https://static.umiwi.com/image.png"])

    def test_sanitizes_zhihu_tracking_and_auth_parameters(self) -> None:
        url = "https://zhida.zhihu.com/search?content_id=123&content_type=Article&q=长文本&zd_token=secret-token&zhida_source=entity"

        sanitized = export_dedao.sanitize_markdown_urls(f"[文章]({url})")

        self.assertEqual(sanitized, "[文章](https://zhida.zhihu.com/search?content_id=123&content_type=Article)")
        self.assertNotIn("secret-token", sanitized)
        self.assertNotIn("长文本", sanitized)

    def test_sanitizes_auth_parameters_after_balanced_parentheses(self) -> None:
        markdown = "[说明](https://example.com/a_(b)?token=secret-token&ref=note)"

        sanitized = export_dedao.sanitize_markdown_urls(markdown)

        self.assertEqual(sanitized, "[说明](https://example.com/a_(b)?ref=note)")
        self.assertNotIn("secret-token", sanitized)

    def test_export_removes_auth_tokens_from_note_links(self) -> None:
        record = {
            "id": "note-3",
            "title": "含外链的笔记",
            "path": ("我的知识库",),
            "resource": {"resource_type": "NOTE"},
            "meta": {"note_id": "note-3"},
        }
        private_url = "https://example.com/page?token=secret-token"
        detail = {"note": {"title": "含外链的笔记", "content": f"参考资料：{private_url}", "note_type": "plain_text"}}
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(export_dedao, "request_json", return_value=detail):
                path = export_dedao.export_item("Bearer test", record, Path(temporary), [])

            body = path.read_text(encoding="utf-8")
            self.assertIn("https://example.com/page", body)
            self.assertNotIn("secret-token", body)

    def test_export_downloads_images_embedded_in_structured_content(self) -> None:
        record = {
            "id": "note-2",
            "title": "富文本笔记",
            "path": ("我的知识库",),
            "resource": {"resource_type": "NOTE"},
            "meta": {"note_id": "note-2"},
        }
        image_url = "https://static.umiwi.com/content/photo.png"
        detail = {
            "title": "富文本笔记",
            "content": "正文纯文本",
            "json_content": json.dumps({"type": "doc", "content": [
                {"type": "paragraph", "content": [{"type": "image", "attrs": {"src": image_url, "alt": "照片"}}]},
            ]}),
            "attachments": [],
        }
        resource_failures = []
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(export_dedao, "request_json", return_value=detail), patch.object(export_dedao, "download_asset") as download:
                path = export_dedao.export_item("Bearer test", record, Path(temporary), resource_failures)

            body = path.read_text(encoding="utf-8")
            self.assertIn("![照片](assets/", body)
            self.assertNotIn(image_url, body)
            download.assert_called_once()
            self.assertEqual(resource_failures, [])


if __name__ == "__main__":
    unittest.main()
