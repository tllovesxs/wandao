#!/usr/bin/env python3
"""Export a user's Dedao Brain knowledge bases through its web session."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import argparse
import hashlib
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from wandao_core.browser import CDPClient, CDPTimeoutError, ExportError, ExportStopped, check_stopped, default_data_dir, emit, http_json, sanitize_filename, start_chrome, terminate_process_tree, wait_for_debug_port
from wandao_core.credentials import write_private_json
from wandao_core.report import finalize_report
from wandao_cli import extend_arg_list_from_file

PROVIDER = "dedao-export"
KNOWLEDGE_URL = "https://knowledge-api.trytalks.com/v1/web/"
NOTE_URL = "https://get-notes.luojilab.com/voicenotes/web/"
MAX_ASSET_SIZE = 128 * 1024 * 1024


def state_dir() -> Path:
    return default_data_dir()


def token_file() -> Path:
    return state_dir() / "session.json"


def resolve_output_path(value: str | Path) -> Path:
    output = Path(value).expanduser()
    if not output.is_absolute():
        output = default_data_dir() / output
    return output.resolve()


def read_token() -> str:
    try:
        token = json.loads(token_file().read_text(encoding="utf-8"))["token"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ExportError("请先点击“网页登录”并完成登录。") from exc
    if not isinstance(token, str) or not token.startswith("Bearer "):
        raise ExportError("登录凭证无效，请重新登录。")
    return token


def request_json(url: str, token: str) -> Any:
    request = urllib.request.Request(url, headers={
        "Authorization": token,
        "X-Appid": "3",
        "X-Av": "1.2.2",
        "X-Request-ID": str(int(time.time() * 1000)),
        "User-Agent": "Mozilla/5.0",
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ExportError("得到大脑登录已失效或没有访问权限，请重新登录。") from exc
        raise ExportError(f"得到大脑请求失败（HTTP {exc.code}）。") from exc
    except (OSError, ValueError) as exc:
        raise ExportError("无法连接得到大脑或解析服务响应。") from exc
    if not isinstance(result, dict):
        raise ExportError("得到大脑返回了无法识别的数据。")
    error = result.get("error")
    error_message = error.get("message") if isinstance(error, dict) else ""
    if result.get("success") is False or result.get("message") or error_message:
        message = result.get("message") or error_message or "请求失败"
        raise ExportError(f"得到大脑请求失败：{message}")
    return result.get("c", result.get("data", result))


def login(args: argparse.Namespace) -> dict[str, Any]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = start_chrome(port, state_dir() / "browser", "about:blank")
    client = None
    try:
        wait_for_debug_port(port)
        pages = http_json(f"http://127.0.0.1:{port}/json/list")
        page = next(item for item in pages if item.get("type") == "page" and item.get("webSocketDebuggerUrl"))
        client = CDPClient(page["webSocketDebuggerUrl"])
        client.connect()
        client.send("Network.enable")
        client.send("Page.enable")
        client.send("Page.navigate", {"url": "https://www.biji.com/note"})
        emit(args, "请在打开的浏览器中登录得到大脑，完成后等待自动识别。")
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            check_stopped(args)
            if process.poll() is not None:
                raise ExportError("登录窗口已关闭，请重新登录。")
            try:
                event = client.wait_for_event("Network.requestWillBeSent", timeout=3)
            except CDPTimeoutError:
                continue
            except ExportError as exc:
                if "Timed out" in str(exc):
                    continue
                raise
            request = event.get("params", {}).get("request", {})
            if not str(request.get("url", "")).startswith(NOTE_URL):
                continue
            headers = request.get("headers", {})
            token = next((str(value) for key, value in headers.items() if key.lower() == "authorization"), "")
            if not re.fullmatch(r"Bearer\s+\S+", token, re.IGNORECASE):
                continue
            try:
                request_json(KNOWLEDGE_URL + "topic/mine/list?page=1&size=20", token)
            except ExportError:
                continue
            write_private_json(token_file(), {"token": token})
            emit(args, "得到大脑登录成功。", event="auth.login.completed", level="success")
            return finalize_report({
                "platform": "dedao",
                "authenticated": True,
                "savedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "failures": [],
                "resourceFailures": [],
            }, provider=PROVIDER, mode="login")
        raise ExportError("等待登录超时，请重新点击网页登录。")
    finally:
        if client:
            client.close()
        terminate_process_tree(process)


def list_topics(token: str) -> list[dict[str, Any]]:
    topics: dict[str, dict[str, Any]] = {}
    for endpoint in ("topic/mine/list", "subscribe/topic/list"):
        page = 1
        while True:
            params = {"page": page, "size": 20}
            if endpoint.startswith("subscribe"):
                params["exclude_mine"] = "true"
            data = request_json(KNOWLEDGE_URL + endpoint + "?" + urllib.parse.urlencode(params), token)
            wrapper = data if isinstance(data, dict) else {}
            items = data if isinstance(data, list) else wrapper.get("items", wrapper.get("list", wrapper.get("topics")))
            if not isinstance(items, list):
                raise ExportError("得到大脑返回了无法识别的知识库列表。")
            before = len(topics)
            for item in items:
                if isinstance(item, dict) and (item.get("id_alias") or item.get("id")):
                    topics[str(item.get("id_alias") or item["id"])] = item
            more = wrapper.get("has_next", wrapper.get("has_more", len(items) >= 20))
            if not items or not more or len(topics) == before:
                break
            page += 1
    return list(topics.values())


def collect_tree(token: str, args: argparse.Namespace) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    nodes: list[dict[str, Any]] = []
    records: dict[str, dict[str, Any]] = {}
    for topic in list_topics(token):
        check_stopped(args)
        alias = str(topic.get("id_alias") or topic.get("id"))
        root = topic.get("root_dir") or {}
        root_id = str(root.get("id") or "") if isinstance(root, dict) else ""
        if not root_id:
            raise ExportError(f"知识库 {topic.get('name', alias)} 缺少根目录，无法完整读取。")
        title = str(topic.get("name") or alias)
        topic_key = f"topic:{alias}"
        nodes.append({"nodeId": topic_key, "exportId": topic_key, "parentNodeId": "root", "title": title, "selectable": True})
        pending = [(root_id, topic_key, (title,))]
        visited = {root_id}
        while pending:
            directory, parent, path = pending.pop(0)
            page = 1
            previous_page_signature: tuple[tuple[str, ...], tuple[str, ...]] | None = None
            while True:
                check_stopped(args)
                query = urllib.parse.urlencode({"topic_id": "-1", "topic_id_alias": alias, "directory_id": directory, "sort": "create_time_desc", "resource_type": "0", "page": page})
                data = request_json(KNOWLEDGE_URL + "topic/resource/list/mix?" + query, token)
                if not isinstance(data, dict):
                    raise ExportError("得到大脑返回了无法识别的目录数据。")
                resources = data.get("resources") or []
                children = data.get("directories") or []
                if not isinstance(resources, list) or not isinstance(children, list):
                    raise ExportError("得到大脑返回了无法识别的目录数据。")
                page_signature = (
                    tuple(sorted(str(item.get("note_id") or item.get("resource_id_alias") or item.get("id_alias") or item.get("id") or "") for item in resources if isinstance(item, dict))),
                    tuple(sorted(str(item.get("id") or "") for item in children if isinstance(item, dict))),
                )
                if data.get("has_next") and page_signature == previous_page_signature:
                    raise ExportError(f"知识库 {title} 的目录分页重复，已中止扫描以避免不完整导出。")
                previous_page_signature = page_signature
                for child in children:
                    if not isinstance(child, dict) or not child.get("id") or child.get("type", "DEFAULT") != "DEFAULT":
                        continue
                    child_id = str(child["id"])
                    if child_id in visited:
                        continue
                    visited.add(child_id)
                    name = str(child.get("name") or child_id)
                    key = f"dir:{alias}:{child_id}"
                    nodes.append({"nodeId": key, "exportId": key, "parentNodeId": parent, "title": name, "selectable": True})
                    pending.append((child_id, key, path + (name,)))
                for resource in resources:
                    if not isinstance(resource, dict):
                        continue
                    meta = resource.get("resource_note_meta_data")
                    meta = meta if isinstance(meta, dict) else resource
                    identifier = meta.get("note_id") or resource.get("resource_id_alias") or resource.get("id_alias") or resource.get("id")
                    if not identifier:
                        raise ExportError("知识库中有无法识别的条目，请检查详细日志。")
                    key = f"item:{alias}:{identifier}"
                    if key in records:
                        continue
                    name = note_title(meta, resource, str(identifier))
                    nodes.append({"nodeId": key, "exportId": key, "parentNodeId": parent, "title": name, "selectable": True})
                    records[key] = {
                        "resource": resource,
                        "meta": meta,
                        "path": path,
                        "id": str(identifier),
                        "title": name,
                        "resource_type": str(resource.get("resource_type") or "NOTE"),
                    }
                if not data.get("has_next"):
                    break
                if not resources and not children:
                    raise ExportError("得到大脑分页返回空页，目录可能不完整。")
                page += 1
    return nodes, records


def note_title(meta: dict[str, Any], resource: dict[str, Any], identifier: str) -> str:
    title = str(meta.get("title") or resource.get("post_name") or "").strip()
    if title:
        return title
    content = meta.get("content") or meta.get("body_text") or ""
    if isinstance(content, str):
        for line in content.splitlines():
            candidate = re.sub(r"^\s{0,3}#{1,6}\s+", "", line).strip()
            candidate = re.sub(r"\s+", " ", candidate)
            if candidate:
                return candidate[:80].rstrip()
    return f"未命名笔记-{identifier[-8:]}"


def selected_items(nodes: list[dict[str, Any]], records: dict[str, dict[str, Any]], selected: list[str]) -> list[dict[str, Any]]:
    choices = set(selected)
    known = {node["nodeId"] for node in nodes}
    if not choices or choices - known:
        raise ExportError("请选择有效的知识库或笔记，必要时重新读取目录。")
    included = set(choices)
    # A breadth-first scan places parents before children.
    for node in nodes:
        if node["parentNodeId"] in included:
            included.add(node["nodeId"])
    return [records[node["nodeId"]] for node in nodes if node["nodeId"] in included and node["nodeId"] in records]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def download_asset(url: str, destination: Path) -> None:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443) or not (host == "umiwi.com" or host.endswith(".umiwi.com")):
        raise ExportError("资源地址不属于得到大脑的资源域名。")
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=45) as response:
        data = response.read(MAX_ASSET_SIZE + 1)
    if len(data) > MAX_ASSET_SIZE:
        raise ExportError("资源超过 128 MB。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)


def render_json_content(value: Any) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return ""
    if not isinstance(value, dict):
        return ""

    def render_inline(node: Any) -> str:
        if not isinstance(node, dict):
            return ""
        node_type = node.get("type")
        if node_type == "text":
            text = str(node.get("text") or "")

            def wrap(content: str, prefix: str, suffix: str) -> str:
                match = re.match(r"^(\s*)(.*?)(\s*)$", content, re.DOTALL)
                if not match or not match.group(2):
                    return content
                return f"{match.group(1)}{prefix}{match.group(2)}{suffix}{match.group(3)}"

            for mark in node.get("marks") or []:
                if not isinstance(mark, dict):
                    continue
                mark_type = mark.get("type")
                attrs = mark.get("attrs") if isinstance(mark.get("attrs"), dict) else {}
                if mark_type == "bold":
                    text = wrap(text, "**", "**")
                elif mark_type == "italic":
                    text = wrap(text, "*", "*")
                elif mark_type == "strike":
                    text = wrap(text, "~~", "~~")
                elif mark_type == "code":
                    text = wrap(text, "`", "`")
                elif mark_type == "link":
                    href = str(attrs.get("href") or "")
                    if href.startswith(("https://", "http://", "mailto:", "tel:", "#")):
                        text = wrap(text, f"[", f"]({href})")
            return text
        if node_type == "image":
            attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
            src = str(attrs.get("src") or "")
            alt = str(attrs.get("alt") or "image").replace("]", "")
            return f"![{alt}]({src})" if src else ""
        if node_type == "hardBreak":
            return "  \n"
        return "".join(render_inline(child) for child in node.get("content", []) if isinstance(child, dict))

    def render_block(node: Any, depth: int = 0) -> str:
        if not isinstance(node, dict):
            return ""
        node_type = node.get("type")
        children = [child for child in node.get("content", []) if isinstance(child, dict)]
        if node_type == "text" or node_type == "image":
            return render_inline(node)
        if node_type == "paragraph":
            return "".join(render_inline(child) for child in children).strip()
        if node_type == "heading":
            attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
            try:
                level = min(6, max(1, int(attrs.get("level", 1))))
            except (TypeError, ValueError):
                level = 1
            content = "".join(render_inline(child) for child in children).strip()
            return f"{'#' * level} {content}" if content else ""
        if node_type in {"bulletList", "orderedList", "taskList"}:
            lines = []
            for index, child in enumerate(children, 1):
                rendered = render_block(child, depth + 1)
                if not rendered:
                    continue
                prefix = "- " if node_type in {"bulletList", "taskList"} else f"{index}. "
                attrs = child.get("attrs") if isinstance(child.get("attrs"), dict) else {}
                if node_type == "taskList":
                    prefix = "- [x] " if attrs.get("checked") else "- [ ] "
                first, *rest = rendered.splitlines()
                indent = "  " * depth
                lines.append(indent + prefix + first)
                lines.extend(indent + "  " + line for line in rest)
            return "\n".join(lines)
        if node_type in {"listItem", "taskItem"}:
            return "\n".join(part for part in (render_block(child, depth) for child in children) if part)
        if node_type == "blockquote":
            content = "\n\n".join(part for part in (render_block(child, depth) for child in children) if part)
            return "\n".join(f"> {line}" if line else ">" for line in content.splitlines())
        if node_type == "codeBlock":
            attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
            language = str(attrs.get("language") or "")
            content = "".join(render_inline(child) for child in children)
            return f"```{language}\n{content.rstrip()}\n```"
        if node_type == "table":
            rows = []
            for row in children:
                cells = ["".join(render_inline(cell_child) for cell_child in cell.get("content", []) if isinstance(cell_child, dict)).replace("|", "\\|").replace("\n", "<br>") for cell in row.get("content", []) if isinstance(cell, dict)]
                if cells:
                    rows.append(cells)
            if not rows:
                return ""
            width = max(len(row) for row in rows)
            rows = [row + [""] * (width - len(row)) for row in rows]
            return "| " + " | ".join(rows[0]) + " |\n| " + " | ".join(["---"] * width) + " |\n" + "\n".join("| " + " | ".join(row) + " |" for row in rows[1:])
        if node_type == "horizontalRule":
            return "---"
        return "\n\n".join(part for part in (render_block(child, depth) for child in children) if part)

    content = value.get("content")
    if not isinstance(content, list):
        return ""
    return "\n\n".join(part for part in (render_block(node) for node in content) if part).strip()


def sanitize_markdown_urls(markdown: str) -> str:
    secret_parameters = {"access_token", "auth", "authorization", "token", "zd_token"}

    def clean(url: str) -> str:
        try:
            parsed = urllib.parse.urlsplit(url)
            query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            if parsed.hostname == "zhida.zhihu.com" and parsed.path == "/search":
                query = [(key, value) for key, value in query if key in {"content_id", "content_type"}]
            else:
                query = [(key, value) for key, value in query if key.lower() not in secret_parameters]
            return urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(query)))
        except (ValueError, UnicodeError):
            return url

    def consume_url(start: int) -> int:
        """Consume a URL, including balanced parentheses in its path/query."""
        index = start
        parentheses = 0
        while index < len(markdown):
            character = markdown[index]
            if character == "\\" and index + 1 < len(markdown):
                index += 2
                continue
            if character == "(":
                parentheses += 1
            elif character == ")":
                if parentheses == 0:
                    break
                parentheses -= 1
            elif character in "<>" or character.isspace() or character in "]\"'":
                break
            index += 1
        return index

    output: list[str] = []
    cursor = 0
    url_start = re.compile(r"https?://", re.IGNORECASE)
    while match := url_start.search(markdown, cursor):
        start = match.start()
        end = consume_url(start)
        if end <= start:
            end = start + len(match.group(0))
        output.append(markdown[cursor:start])
        output.append(clean(markdown[start:end]))
        cursor = end
    output.append(markdown[cursor:])
    return "".join(output)


def markdown_image_urls(markdown: str) -> list[str]:
    matches = re.finditer(r"!\[[^\]]*\]\((?:<(?P<bracketed>[^>]+)>|(?P<plain>[^\s)]+))", markdown)
    return list(dict.fromkeys(match.group("bracketed") or match.group("plain") for match in matches))


def export_item(token: str, record: dict[str, Any], root: Path, resource_failures: list[dict[str, Any]]) -> Path:
    meta, resource = record["meta"], record["resource"]
    kind = record.get("resource_type", "NOTE")
    if kind == "FILE":
        raise ExportError("知识库中的独立文件暂不支持单独导出。")
    if kind == "BLOGGER_POST":
        detail = {}
        note = meta
        body = note.get("content") or note.get("body_text") or resource.get("post_cleaned_summary")
    else:
        detail_id = str(meta.get("prime_id") or record["id"])
        detail = request_json(NOTE_URL + "notes/" + urllib.parse.quote(detail_id, safe=""), token)
        if not isinstance(detail, dict):
            raise ExportError("无法读取笔记详情。")
        note = detail.get("note", detail)
        if not isinstance(note, dict):
            raise ExportError("无法识别笔记详情。")
        body = note.get("content") or note.get("body_text")
    structured_body = render_json_content(note.get("json_content"))
    if structured_body:
        body = structured_body
    if not isinstance(body, str):
        raise ExportError("笔记详情未返回正文。")
    title = note_title(note, resource, record["id"])
    folder = root.joinpath(*(sanitize_filename(part) for part in record["path"]))
    folder.mkdir(parents=True, exist_ok=True)
    suffix = hashlib.sha256(record["id"].encode()).hexdigest()[:10]
    target = folder / f"{sanitize_filename(title, max_len=100)}-{suffix}.md"
    attachments = detail.get("attachments", note.get("attachments", []))
    if not isinstance(attachments, list):
        attachments = []
    links = []
    attachment_by_url = {item.get("url"): item for item in attachments if isinstance(item, dict) and isinstance(item.get("url"), str)}
    urls = list(attachment_by_url)
    urls.extend(url for url in markdown_image_urls(body) if url not in attachment_by_url)
    for url in urls:
        attachment = attachment_by_url.get(url, {})
        original_name = urllib.parse.unquote(Path(urllib.parse.urlsplit(url).path).name) or "resource"
        name = f"{hashlib.sha256(url.encode()).hexdigest()[:12]}-{sanitize_filename(original_name)}"
        relative = f"assets/{name}"
        try:
            download_asset(url, folder / "assets" / name)
            body = body.replace(url, relative)
            label = str(attachment.get("title") or original_name).replace("]", "")
            if relative not in body:
                links.append(f"{'!' if attachment.get('type') == 'image' else ''}[{label}](<{relative}>)")
        except Exception as exc:
            resource_failures.append({"documentId": record["id"], "name": original_name, "message": str(exc)})
    audio = detail.get("audio", note.get("audio"))
    if isinstance(audio, str) and audio.strip():
        body += "\n\n## 录音转写\n\n" + audio.strip()
    metadata = {"id": record["id"], "title": title, "source": "得到大脑", "type": note.get("note_type", "")}
    frontmatter = "---\n" + "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in metadata.items()) + "\n---\n\n"
    body = sanitize_markdown_urls(body)
    target.write_text(frontmatter + body.rstrip() + ("\n\n" + "\n".join(links) if links else "") + "\n", encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--login", action="store_true")
    parser.add_argument("--scan-toc", action="store_true")
    parser.add_argument("--export", action="store_true")
    parser.add_argument("--output", default="exports/dedao")
    parser.add_argument("--doc-id", action="append", default=[])
    parser.add_argument("--doc-id-file", default="")
    args = parser.parse_args(argv)
    extend_arg_list_from_file(args, attr="doc_id", file_attr="doc_id_file")
    mode = "login" if args.login else "scan" if args.scan_toc else "export"
    try:
        if args.login:
            result = login(args)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        token = read_token()
        nodes, records = collect_tree(token, args)
        if args.scan_toc:
            result = finalize_report({"platform": "dedao", "totalDocs": len(records), "nodes": nodes, "failures": [], "resourceFailures": []}, provider=PROVIDER, mode=mode)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if not args.export:
            raise ExportError("请指定读取目录或导出。")
        selected = selected_items(nodes, records, args.doc_id)
        root = resolve_output_path(args.output)
        root.mkdir(parents=True, exist_ok=True)
        failures: list[dict[str, Any]] = []
        resource_failures: list[dict[str, Any]] = []
        count = 0
        for index, record in enumerate(selected, 1):
            check_stopped(args)
            emit(args, f"正在导出 {index}/{len(selected)}：{record['title']}", event="document.export.started")
            try:
                target = export_item(token, record, root, resource_failures)
                count += 1
                emit(args, f"已导出 {record['title']}", event="document.export.completed", output=str(target))
            except ExportStopped:
                raise
            except Exception as exc:
                failures.append({"documentId": record["id"], "title": record["title"], "message": str(exc)})
        report_path = root / "00-导出报告.json"
        report = finalize_report({"platform": "dedao", "totalDocs": len(selected), "successCount": count, "failures": failures, "resourceFailures": resource_failures, "output": str(root)}, provider=PROVIDER, mode=mode, report_file=report_path, output=root)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False))
        return 1 if failures or resource_failures else 0
    except Exception as exc:
        result = finalize_report({"platform": "dedao", "totalDocs": 0, "successCount": 0, "failures": [{"message": str(exc)}], "resourceFailures": [], "error": str(exc)}, provider=PROVIDER, mode=mode)
        print(json.dumps(result, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
