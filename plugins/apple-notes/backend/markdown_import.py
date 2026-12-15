"""Parse a Markdown export and write its notes through macOS Notes automation."""

# Attribution for reuse: Apple Notes Migrator (CurtisYan)
# https://github.com/CurtisYan/apple-notes-migrator
# Credit this project and retain existing license notices if you copy, adapt,
# or redistribute this file.

# The Notes attachment insertion and duplicate-reference cleanup were adapted
# from https://github.com/sweetrb/apple-notes-mcp (addAttachmentById).
# MIT License
#
# Copyright (c) 2025 Rob Sweet
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

import hashlib
import html
import json
import os
import stat
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

MAX_ATTACHMENT = 64 * 1024 * 1024
MAX_ARCHIVE_ENTRY = 512 * 1024 * 1024
MAX_ARCHIVE_TOTAL = 8 * 1024 * 1024 * 1024
MAX_ARCHIVE_FILES = 60_000
DEFAULT_FOLDER = "Markdown 导入"
MARKDOWN_EXTENSIONS = {".md", ".markdown"}
SAFE_SCHEMES = {"http", "https", "mailto"}


def unpack_export(source, root):
    """Unpack regular files only, into an empty private directory."""
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ARCHIVE_FILES:
            raise ValueError("ZIP 包含太多文件，请分批导出。")
        seen = set()
        total = 0
        for entry in entries:
            path = PurePosixPath(entry.filename)
            if path.is_absolute() or "\\" in entry.filename or not path.parts or ".." in path.parts:
                raise ValueError("ZIP 里有不安全的路径。")
            if path.parts[0] == "__MACOSX" or path.name == ".DS_Store":
                continue
            file_type = stat.S_IFMT(entry.external_attr >> 16)
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError("ZIP 里有符号链接或特殊文件。")
            if entry.flag_bits & 1:
                raise ValueError("不支持加密 ZIP，请重新导出。")
            target = root.joinpath(*path.parts)
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            key = unicodedata.normalize("NFC", target.as_posix()).casefold()
            if key in seen:
                raise ValueError("ZIP 里有重复的文件路径。")
            seen.add(key)
            if entry.file_size > MAX_ARCHIVE_ENTRY or total + entry.file_size > MAX_ARCHIVE_TOTAL:
                raise ValueError("ZIP 解压后体积过大，请分批导出。")
            target.parent.mkdir(parents=True, exist_ok=True)
            entry_total = 0
            with archive.open(entry) as original, target.open("xb") as output:
                for chunk in iter(lambda: original.read(256 * 1024), b""):
                    entry_total += len(chunk)
                    total += len(chunk)
                    if entry_total > MAX_ARCHIVE_ENTRY or total > MAX_ARCHIVE_TOTAL:
                        raise ValueError("ZIP 解压后体积过大，请分批导出。")
                    output.write(chunk)


def digest(path):
    """Hash an attachment without loading the entire file into memory."""
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def osa(script, *args):
    result = subprocess.run(
        ["/usr/bin/osascript", "-e", "on run argv\n" + script + "\nend run", "--", *map(str, args)],
        capture_output=True, text=True, timeout=90,
    )
    if result.returncode:
        if "-1743" in result.stderr:
            raise RuntimeError("无法控制备忘录（-1743）。请在系统设置 → 隐私与安全性 → 自动化中检查授权。")
        raise RuntimeError(result.stderr.strip() or "备忘录未完成操作。")
    return result.stdout.strip()

FOLDER = r'''
set accountName to item 1 of argv
tell application "Notes"
  if accountName is "" then
    set targetAccount to default account
  else
    set targetAccount to account accountName
  end if
  if (count argv) is 1 then return id of default folder of targetAccount
  set componentName to item 2 of argv
  set matches to every folder of targetAccount whose name is componentName
  set topMatches to {}
  repeat with f in matches
    if class of container of f is account then set end of topMatches to contents of f
  end repeat
  if (count topMatches) > 1 then error "账户下有多个同名文件夹，请重命名后再导入。"
  if (count topMatches) is 0 then
    set targetFolder to make new folder at targetAccount with properties {name:componentName}
  else
    set targetFolder to item 1 of topMatches
  end if
  repeat with i from 3 to count argv
    set componentName to item i of argv
    set matches to every folder of targetFolder whose name is componentName
    if (count matches) > 1 then error "有多个同名子文件夹，请重命名后再导入。"
    if (count matches) is 0 then
      set targetFolder to make new folder at targetFolder with properties {name:componentName}
    else
      set targetFolder to item 1 of matches
    end if
  end repeat
  return id of targetFolder
end tell

'''

FIND_OR_STAGE = '''
set savedId to item 2 of argv
set pendingMarker to item 3 of argv
tell application "Notes"
 set targetFolder to folder id (item 1 of argv)
 if savedId is not "" then
  set savedNotes to every note of targetFolder whose id is savedId
  if (count savedNotes) is 1 then return id of item 1 of savedNotes
 end if
 set pending to every note of targetFolder whose name is pendingMarker
 if (count pending) > 1 then error "发现重复的待导入笔记"
 if (count pending) is 1 then return id of item 1 of pending
 set n to make new note at targetFolder with properties {body:"<p>" & pendingMarker & "</p>"}
 return id of n
end tell
'''

ATTACH = '''
tell application "Notes"
 set n to note id (item 1 of argv)
 set fileName to item 3 of argv
 set existing to every attachment of n whose name is fileName
 if (count existing) > 0 then return id of item 1 of existing
 set a to make new attachment at n with data (POSIX file (item 2 of argv))
 set newId to id of a
 set hits to {}
 set attachmentIds to id of every attachment of n
 repeat with i from 1 to count of attachmentIds
  if item i of attachmentIds is newId then set end of hits to i
 end repeat
 repeat with j from (count of hits) to 2 by -1
  delete attachment (item j of hits) of n
 end repeat
 return newId
end tell
'''
COUNT = '''
tell application "Notes"
 set n to note id (item 1 of argv)
 return count of attachments of n
end tell
'''
SAVE = '''
tell application "Notes"
 set n to note id (item 1 of argv)
 set a to first attachment of n whose id is (item 2 of argv)
 save a in (POSIX file (item 3 of argv))
end tell
'''

READ_BODY = '''
tell application "Notes" to return body of note id (item 1 of argv)
'''
REPLACE_BODY = '''
set oldBody to read (POSIX file (item 2 of argv)) as «class utf8»
set cleanBody to read (POSIX file (item 3 of argv)) as «class utf8»
tell application "Notes"
 set n to note id (item 1 of argv)
 considering case
  if body of n is not oldBody and body of n is not (oldBody & linefeed) then error "备忘录正文在修复前发生变更"
 end considering
 if (count of attachments of n) is not 0 then error "待导入的笔记已有附件。"
 set body of n to cleanBody
end tell
'''

def verify_attachments(note_id, paths, work):
    for path in paths:
        attachment_id = osa(ATTACH, note_id, path, path.name)
        saved = work / ('verify-' + path.name)
        saved.unlink(missing_ok=True)
        osa(SAVE, note_id, attachment_id, saved)
        if not saved.is_file() or digest(saved) != digest(path):
            raise RuntimeError('附件保存内容验证失败：' + path.name)
        saved.unlink()
    count = int(osa(COUNT, note_id))
    if count != len(paths):
        raise RuntimeError(f'附件数量不符：预期 {len(paths)}，实际 {count}')


def save_journal(path, journal):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(journal, ensure_ascii=False, indent=2))
    temporary.replace(path)


@dataclass(frozen=True)
class Note:
    key: str
    relative_path: PurePosixPath
    title: str
    body: str
    files: tuple[Path, ...]
    missing: tuple[str, ...]


def markdown_parser():
    if sys.version_info < (3, 10):
        raise RuntimeError("Markdown 导入需要 Python 3.10 或更新版本。")
    vendor = Path(__file__).resolve().parent.parent / "vendor"
    for wheel in ("markdown_it_py-4.3.0-py3-none-any.whl", "mdurl-0.1.2-py3-none-any.whl"):
        location = str(vendor / wheel)
        if location not in sys.path:
            sys.path.insert(0, location)
    try:
        from markdown_it import MarkdownIt
    except ImportError as error:
        raise RuntimeError("插件缺少内置 Markdown 解析器，请重新安装插件。") from error
    return MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def read_note(parser, root, file):
    relative = PurePosixPath(file.relative_to(root).as_posix())
    data = file.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError(f"Markdown 需要使用 UTF-8：{relative}") from error
    file_hash = hashlib.sha256(data).hexdigest()
    key = hashlib.sha256(f"{relative}\0{file_hash}".encode()).hexdigest()
    files, missing = {}, {}

    def register(reference, *, image):
        url = urlsplit(reference)
        if url.scheme.lower() in SAFE_SCHEMES:
            return
        path = unquote(url.path)
        if not image and (reference.startswith("#") or PurePosixPath(path).suffix.lower() in MARKDOWN_EXTENSIONS):
            return
        if path and not (url.scheme or url.netloc or path.startswith("/") or "\\" in path or "\0" in path):
            try:
                target = (file.parent / path).resolve()
                if target.is_relative_to(root) and target.is_file():
                    files[target] = None
                    return
            except (OSError, RuntimeError):
                pass
        if image or PurePosixPath(path).suffix:
            missing[reference] = None

    environment = {}
    tokens = parser.parse(text, environment)
    for block in tokens:
        for token in block.children or ():
            if token.type == "image":
                reference = token.attrGet("src") or ""
                register(reference, image=True)
                token.content = parser.renderer.renderInlineAsText(token.children or [], parser.options, environment)
                token.type = "text"
                token.children = None
            elif token.type == "link_open":
                reference = token.attrGet("href") or ""
                if urlsplit(reference).scheme.lower() not in SAFE_SCHEMES:
                    register(reference, image=False)
                    token.attrs.pop("href", None)
    title = " ".join(file.stem.splitlines()).strip()[:100] or "未命名笔记"
    body = f"<h1>{html.escape(title)}</h1>" + parser.renderer.render(tokens, parser.options, environment)
    return Note(key, relative, title, body, tuple(files), tuple(missing))


def load(root):
    root = Path(root).resolve(strict=True)
    parser = markdown_parser()
    matching = []

    def listing_error(error):
        raise error

    for directory, subdirectories, names in os.walk(root, onerror=listing_error):
        parent = Path(directory)
        subdirectories[:] = [name for name in subdirectories
                             if name != "__MACOSX" and not name.startswith(".") and not (parent / name).is_symlink()]
        for name in names:
            file = parent / name
            if (not name.startswith(".") and file.suffix.lower() in MARKDOWN_EXTENSIONS
                    and not file.is_symlink() and file.is_file()):
                matching.append(file)
    if not matching:
        raise ValueError("此文件夹或 ZIP 里没有 Markdown 文件。")
    return [read_note(parser, root, file) for file in sorted(matching, key=lambda item: item.as_posix())]


@contextmanager
def open_export(source):
    """Read a folder or ZIP. Keep this context open while using attachments."""
    source = Path(source).expanduser().resolve(strict=True)
    if source.is_dir():
        yield load(source)
    elif source.suffix.lower() == ".zip":
        with tempfile.TemporaryDirectory(prefix="markdown-export-") as work:
            root = Path(work)
            unpack_export(source, root)
            yield load(root)
    else:
        raise ValueError("请选择包含 Markdown 的文件夹或 ZIP。")


def plan_import(notes, *, folder):
    folder = folder.strip()
    if not folder:
        raise ValueError("请输入根文件夹名称。")
    return [(note, (folder, *note.relative_path.parts[:-1])) for note in notes]


class BodyText(HTMLParser):
    """Normalize text after Notes rewrites the incoming HTML."""
    ignored = {"head", "script", "style", "object", "audio", "video", "iframe", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in self.ignored:
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


def body_text(markup):
    parser = BodyText()
    parser.feed(markup)
    parser.close()
    return "".join("".join(parser.text).split())


def validate_note(note, path):
    if note.missing:
        raise ValueError("缺少附件或路径不受支持：" + "、".join(note.missing))
    if len(path) > 30 or any(not part.strip() or len(part) > 180 or "\n" in part or "\r" in part for part in path):
        raise ValueError("目标文件夹名称或层级无效。")
    names = set()
    for file in note.files:
        if not file.is_file() or not 0 < file.stat().st_size <= MAX_ATTACHMENT:
            raise ValueError("附件为空、不存在或超过 64 MiB：" + file.name)
        name = unicodedata.normalize("NFC", file.name).casefold()
        if name in names:
            raise ValueError("这条笔记有不同文件使用同一个附件名称。")
        names.add(name)


def write_note(note, folder_id, journal, journal_path, temporary):
    key = json.dumps([folder_id, note.key])
    receipt = journal.get(key, {})
    saved_id = receipt.get("id", "")
    pending = "md-pending-" + note.key
    note_id = osa(FIND_OR_STAGE, folder_id, saved_id, pending)
    if receipt.get("status") == "verified" and note_id == saved_id:
        return "skipped"

    current_body = osa(READ_BODY, note_id)
    observed = body_text(current_body)
    expected = body_text(note.body)
    if observed != pending and observed != expected:
        raise RuntimeError("待恢复的笔记正文有变更，已保留现有内容。")

    journal[key] = {"id": note_id, "status": "in_progress"}
    save_journal(journal_path, journal)
    if observed == pending:
        old_path, new_path = temporary / "old.html", temporary / "new.html"
        old_path.write_text(current_body, encoding="utf-8")
        new_path.write_text(note.body, encoding="utf-8")
        osa(REPLACE_BODY, note_id, old_path, new_path)
        if body_text(osa(READ_BODY, note_id)) != expected:
            raise RuntimeError("备忘录回读的正文与 Markdown 不一致。")

    verify_attachments(note_id, note.files, temporary)
    if body_text(osa(READ_BODY, note_id)) != expected:
        raise RuntimeError("附件写入后的正文与 Markdown 不一致。")
    journal[key]["status"] = "verified"
    save_journal(journal_path, journal)
    return "saved"


def import_plan(planned, *, account="", state_dir, on_result):
    """Write to local Notes and pass each result to the callback."""

    if sys.platform != "darwin":
        raise RuntimeError("写入苹果备忘录需要在 macOS 上运行。")
    import fcntl

    work = Path(state_dir).expanduser().resolve()
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (work / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("同一导入记录已被另一个进程使用。") from error
        with tempfile.TemporaryDirectory(prefix="markdown-write-") as temporary:
            write_batch(planned, account, work / "journal.json", Path(temporary), on_result)


def write_batch(planned, account, journal_path, temporary, on_result):
    journal = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else {}
    folders = {}
    for note, path in planned:
        try:
            validate_note(note, path)
            if path not in folders:
                folders[path] = osa(FOLDER, account, *path)
            result = write_note(note, folders[path], journal, journal_path, temporary)
            status = ""
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            result, status = "failed", str(error)
        on_result(note, result, status)
