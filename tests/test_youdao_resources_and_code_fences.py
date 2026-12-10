import json
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path

from plugins.youdao.backend import export_youdao


def code_note(language: str) -> bytes:
    return json.dumps(
        {
            "5": [
                {
                    "6": "cd",
                    "4": {"la": language},
                    "5": [{"7": [{"8": "public void Awake()"}]}],
                }
            ]
        }
    ).encode("utf-8")


class FakeResourceClient:
    def __init__(self, content_type: str = "application/octet-stream", content: bytes = b"resource") -> None:
        self.content_type = content_type
        self.content = content
        self.urls: list[str] = []

    def download_url(self, url: str, timeout: int = 60) -> export_youdao.DownloadedContent:
        self.urls.append(url)
        return export_youdao.DownloadedContent(self.content, self.content_type, url)


def resource_stats() -> dict[str, int]:
    return {
        "imageSuccess": 0,
        "imageFailureCount": 0,
        "attachmentSuccess": 0,
        "attachmentFailureCount": 0,
    }


class YoudaoResourcesAndCodeFenceTests(unittest.TestCase):
    def test_resource_names_strip_markdown_and_percent_sensitive_characters(self) -> None:
        filename = export_youdao.filename_from_url(
            "https://note.youdao.com/yws/resource/image.jpg",
            "J@6ZTSFMT]$6QM_%0LXT%7D44.jpg",
            "image/jpeg",
            "image",
        )

        self.assertEqual(filename, "J-6ZTSFMT-6QM_-0LXT-7D44.jpg")
        self.assertRegex(filename, r"^[A-Za-z0-9._-]+$")

        link = export_youdao.relative_link(
            Path("export/note.md"),
            Path("export/images") / filename,
        )
        self.assertEqual(link, f"images/{filename}")
        self.assertNotIn("%", link)

    def test_relative_link_escapes_literal_percent_if_a_legacy_path_reaches_it(self) -> None:
        link = export_youdao.relative_link(
            Path("export/note.md"),
            Path("export/images/already%encoded.png"),
        )

        self.assertEqual(link, "images/already%25encoded.png")

    def test_json_attachment_with_closing_bracket_is_localized(self) -> None:
        url = "https://note.youdao.com/yws/resource/a.pdf"
        name = "J@6ZTSFMT]$6QM_%0LXT%7D44.pdf"
        content = json.dumps({"5": [{"6": "a", "4": {"fn": name, "re": url}}]}).encode("utf-8")
        markdown = export_youdao.convert_json_note(content)
        client = FakeResourceClient("application/pdf")

        with tempfile.TemporaryDirectory() as directory:
            output = export_youdao.localize_links(
                client,
                markdown,
                Path(directory) / "note.md",
                SimpleNamespace(download_timeout=60, keep_remote_images=True),
                resource_stats(),
            )

            self.assertEqual(client.urls, [url])
            self.assertIn(r"[J@6ZTSFMT\]$6QM_%0LXT%7D44.pdf](<attachments/J-6ZTSFMT-6QM_-0LXT-7D44.pdf>)", output)
            self.assertTrue((Path(directory) / "attachments" / "J-6ZTSFMT-6QM_-0LXT-7D44.pdf").exists())

    def test_xml_attachment_with_closing_bracket_is_localized(self) -> None:
        url = "https://note.youdao.com/yws/resource/a.pdf"
        markdown = export_youdao.convert_xml_note(
            b"<note><body><attach><filename>archive]2024.pdf</filename>"
            b"<resource>https://note.youdao.com/yws/resource/a.pdf</resource></attach></body></note>"
        )
        client = FakeResourceClient("application/pdf")

        with tempfile.TemporaryDirectory() as directory:
            output = export_youdao.localize_links(
                client,
                markdown,
                Path(directory) / "note.md",
                SimpleNamespace(download_timeout=60, keep_remote_images=True),
                resource_stats(),
            )

            self.assertEqual(client.urls, [url])
            self.assertIn(r"[archive\]2024.pdf](<attachments/archive-2024.pdf>)", output)

    def test_resource_url_with_parentheses_is_not_truncated(self) -> None:
        url = "https://note.youdao.com/yws/resource/a(b).jpg"
        client = FakeResourceClient("image/jpeg", b"image")

        with tempfile.TemporaryDirectory() as directory:
            output = export_youdao.localize_links(
                client,
                f"![caption]({url})",
                Path(directory) / "note.md",
                SimpleNamespace(download_timeout=60, keep_remote_images=True),
                resource_stats(),
            )

            self.assertEqual(client.urls, [url])
            self.assertEqual(output, "![caption](<images/caption.jpg>)")
            self.assertTrue((Path(directory) / "images" / "caption.jpg").exists())

    def test_long_resource_name_keeps_original_extension(self) -> None:
        jpeg = export_youdao.filename_from_url(
            "https://note.youdao.com/yws/resource/photo.jpeg",
            "a" * 118 + ".jpeg",
            "image/jpeg",
            "image",
        )
        png = export_youdao.filename_from_url(
            "https://note.youdao.com/yws/resource/photo.png",
            "b" * 120 + ".png",
            "image/png",
            "image",
        )

        self.assertTrue(jpeg.endswith(".jpeg"))
        self.assertTrue(png.endswith(".png"))
        self.assertLessEqual(len(jpeg), 120)
        self.assertLessEqual(len(png), 120)

    def test_index_encodes_hash_and_percent_in_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            note = output / "C# 100%笔记.md"
            note.write_text("# Test\n", encoding="utf-8")
            export_youdao.write_index(
                output,
                [{"title": "C# 100%笔记", "file": str(note), "path": "C# 100%笔记.note", "level": 1}],
            )

            index = (output / "00-有道云笔记入口.md").read_text(encoding="utf-8")
            self.assertIn("- [C# 100%笔记](<C%23%20100%25", index)
            self.assertIn(".md>)", index)

    def test_old_json_default_code_languages_export_as_plain_fences(self) -> None:
        for language in ("", "javascript", "java"):
            with self.subTest(language=language):
                markdown = export_youdao.convert_json_note(code_note(language))

                self.assertEqual(markdown, "```\npublic void Awake()\n```")

    def test_explicit_non_default_code_language_is_preserved(self) -> None:
        markdown = export_youdao.convert_json_note(code_note("csharp"))

        self.assertEqual(markdown, "```csharp\npublic void Awake()\n```")

    def test_preserve_code_language_option_keeps_java_and_javascript(self) -> None:
        for language in ("java", "javascript"):
            with self.subTest(language=language):
                markdown = export_youdao.convert_json_note(code_note(language), blank_legacy_defaults=False)

                self.assertEqual(markdown, f"```{language}\npublic void Awake()\n```")

    def test_old_xml_default_code_language_exports_as_plain_fence(self) -> None:
        markdown = export_youdao.convert_xml_note(
            b"<note><body><code><language>javascript</language><text>public void Awake()</text></code></body></note>"
        )

        self.assertEqual(markdown, "```\npublic void Awake()\n```")


if __name__ == "__main__":
    unittest.main()
