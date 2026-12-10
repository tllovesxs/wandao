#!/usr/bin/env python3
# Author: tllovesxs
"""
Youdao Cloud Note exporter for Wandao.

This exporter uses the normal web login session from Chrome/Edge and calls the
same web endpoints that the Youdao Cloud Note page uses. It stores cookies only,
not passwords.
"""

from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in _sys.path:
    _sys.path.insert(0, str(_REPO_ROOT))

import argparse
import gzip
import hashlib
import html
import json
import mimetypes
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wandao_core.checkpoint import add_checkpoint_args, open_checkpoint_from_args
from wandao_core.output_layout import add_output_layout_args, resolve_output_directory
from wandao_cli import extend_arg_list_from_file
from wandao_core.credentials import write_private_json
from wandao_core.logging import emit_legacy
from wandao_core.report import finalize_report

from wandao_core.browser import (
    CDPClient,
    DEFAULT_PORT,
    ExportError,
    ExportStopped,
    check_stopped,
    chrome_debug_available,
    default_data_dir,
    default_state_path,
    find_chrome,
    http_json,
    js_string,
    prepare_cookie_for_set,
    sanitize_filename,
    wait_for_debug_port,
)


PROJECT_DIR = Path(__file__).resolve().parent
YOUDAO_WEB_URL = "https://note.youdao.com/web/"
YOUDAO_AUTH_HOST = "note.youdao.com"
DEFAULT_PROFILE = ".youdao-chrome-profile"
DEFAULT_AUTH_FILE = ".youdao_auth.json"
FORBIDDEN_FILENAME_CHARS = r'<>:"/\|?*'
NOTE_SUFFIXES = {".md", ".markdown", ".note", ".clip", ""}

ROOT_ID_URL = "https://note.youdao.com/yws/api/personal/file?method=getByPath&keyfrom=web&cstk={cstk}"
DIR_LIST_URL = (
    "https://note.youdao.com/yws/api/personal/file/{dir_id}"
    "?all=true&f=true&len=1000&sort=1&isReverse=false&method=listPageByParentId"
    "&keyfrom=web&cstk={cstk}"
)
FILE_DOWNLOAD_URL = (
    "https://note.youdao.com/yws/api/personal/sync?method=download&_system=macos"
    "&_systemVersion=&_screenWidth=1280&_screenHeight=800&_appName=ynote"
    "&_appuser=0123456789abcdeffedcba9876543210&_vendor=official-website"
    "&_launch=16&_firstTime=&_deviceId=0123456789abcdef&_platform=web"
    "&_cityCode=110000&_cityName=&sev=j1&keyfrom=web&cstk={cstk}"
)


class YoudaoError(RuntimeError):
    pass


@dataclass
class RemoteNode:
    id: str
    name: str
    is_dir: bool
    parent_id: str = ""
    parent_node_id: str = ""
    node_id: str = ""
    path_parts: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def suffix(self) -> str:
        return Path(self.name or "").suffix.lower()

    @property
    def title(self) -> str:
        stem = Path(self.name or "").stem if self.suffix else self.name
        return stem or self.name or "未命名"

    @property
    def is_note_like(self) -> bool:
        return self.suffix in NOTE_SUFFIXES

    @property
    def modified_time(self) -> float | None:
        value = self.raw.get("modifyTimeForSort") or self.raw.get("modifyTime")
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @property
    def created_time(self) -> float | None:
        value = self.raw.get("createTimeForSort") or self.raw.get("createTime")
        try:
            return float(value)
        except (TypeError, ValueError):
            return None


def select_export_documents(nodes: list[RemoteNode], selected_doc_ids: list[str] | set[str] | None) -> list[RemoteNode]:
    documents = [node for node in nodes if not node.is_dir]
    selected = set(selected_doc_ids or [])
    if not selected:
        return documents
    matched = [node for node in documents if node.id in selected]
    if documents and not matched:
        preview = ", ".join(sorted(selected)[:5])
        raise YoudaoError(
            "选择的有道云笔记文档未匹配当前目录，"
            "请重新读取目录后再试。未匹配 ID：" + preview
        )
    return matched


@dataclass
class DownloadedContent:
    content: bytes
    content_type: str
    final_url: str


def emit(message: str, *, event: str = "log.message", level: str = "info", **fields: Any) -> None:
    emit_legacy("youdao-export", message, event=event, level=level, **fields)


def default_auth_path() -> Path:
    return default_state_path(DEFAULT_AUTH_FILE)


def default_profile_path() -> Path:
    env_profile = os.environ.get("YOUDAO_PROFILE_DIR")
    if env_profile:
        return Path(env_profile).expanduser().resolve()
    return default_data_dir() / DEFAULT_PROFILE


def auth_path_from_args(args: argparse.Namespace) -> Path:
    return Path(args.auth_file).expanduser().resolve() if args.auth_file else default_auth_path()


def profile_path_from_args(args: argparse.Namespace) -> Path:
    return Path(args.profile_dir).expanduser().resolve() if args.profile_dir else default_profile_path()


def start_chrome(port: int, profile_dir: Path, url: str, browser_path: str | None = None) -> subprocess.Popen[Any]:
    chrome = find_chrome(browser_path)
    if not chrome:
        raise YoudaoError(
            "未找到 Chrome/Edge/Chromium。请安装浏览器，或在高级设置里手动指定浏览器程序路径。"
        )
    profile_dir.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        [
            chrome,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--disable-popup-blocking",
            url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def open_tab(port: int, url: str) -> None:
    encoded = urllib.parse.quote(url, safe="")
    endpoint = f"http://127.0.0.1:{port}/json/new?{encoded}"
    try:
        urllib.request.urlopen(endpoint, timeout=5).close()
    except urllib.error.HTTPError as exc:
        if exc.code != 405:
            raise
        request = urllib.request.Request(endpoint, method="PUT")
        urllib.request.urlopen(request, timeout=5).close()


def page_for_youdao(port: int) -> dict[str, Any] | None:
    pages = http_json(f"http://127.0.0.1:{port}/json/list", timeout=5)
    for page in pages:
        if page.get("type") != "page":
            continue
        page_url = urllib.parse.urlparse(page.get("url", ""))
        if page_url.hostname == "note.youdao.com":
            return page
    return None


def connect_youdao_browser(args: argparse.Namespace) -> tuple[CDPClient, subprocess.Popen[Any] | None]:
    chrome_proc: subprocess.Popen[Any] | None = None
    if not chrome_debug_available(args.port):
        chrome_proc = start_chrome(args.port, profile_path_from_args(args), YOUDAO_WEB_URL, args.browser_path)
        wait_for_debug_port(args.port, timeout=30)

    page = page_for_youdao(args.port)
    if not page:
        open_tab(args.port, YOUDAO_WEB_URL)
        time.sleep(2)
        page = page_for_youdao(args.port)
    if not page:
        pages = http_json(f"http://127.0.0.1:{args.port}/json/list", timeout=5)
        page = next((item for item in pages if item.get("type") == "page"), None)
    if not page:
        raise YoudaoError("无法打开有道云笔记页面，请确认浏览器可以正常启动。")

    cdp = CDPClient(page["webSocketDebuggerUrl"])
    cdp.connect()
    cdp.send("Runtime.enable")
    cdp.send("Page.enable")
    cdp.send("Network.enable")
    return cdp, chrome_proc


def is_youdao_cookie(cookie: dict[str, Any]) -> bool:
    domain = (cookie.get("domain") or "").lower().lstrip(".")
    name = cookie.get("name") or ""
    is_youdao_domain = domain == "youdao.com" or domain.endswith(".youdao.com")
    is_static_domain = domain == "ydstatic.com" or domain.endswith(".ydstatic.com")
    return (is_youdao_domain or is_static_domain) and (
        name.startswith("YNOTE") or name in {"OUTFOX_SEARCH_USER_ID", "DICT_SESS"}
    )


def save_auth_state(cdp: CDPClient, auth_file: Path) -> dict[str, Any]:
    data = cdp.send("Network.getAllCookies", timeout=20).get("result", {})
    cookies = [cookie for cookie in data.get("cookies", []) if is_youdao_cookie(cookie)]
    names = {cookie.get("name") for cookie in cookies}
    if "YNOTE_CSTK" not in names or "YNOTE_SESS" not in names:
        raise YoudaoError("没有读取到完整的有道云登录 Cookie。请确认浏览器里已经登录并能看到笔记列表。")
    payload = {
        "version": 1,
        "savedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "cookies": cookies,
    }
    write_private_json(auth_file, payload)
    return {"provider": "youdao", "cookieCount": len(cookies), "authFile": str(auth_file)}


def login_and_save_auth(args: argparse.Namespace) -> dict[str, Any]:
    auth_file = auth_path_from_args(args)
    cdp, chrome_proc = connect_youdao_browser(args)
    try:
        cdp.navigate(YOUDAO_WEB_URL)
        emit("Chrome opened. Log in to Youdao Cloud Note in the browser.")
        wait_seconds = float(getattr(args, "login_wait_seconds", 0) or 0)
        if wait_seconds > 0:
            emit(f"请在浏览器中完成登录，工具将在 {int(wait_seconds)} 秒后自动保存凭证。")
            time.sleep(wait_seconds)
        else:
            input("After login is complete and the Youdao note list is visible, press Enter...")
        time.sleep(1)
        result = save_auth_state(cdp, auth_file)
        emit(f"Saved {result['cookieCount']} auth cookies to {auth_file}")
        return result
    finally:
        cdp.close()
        if chrome_proc and args.close_started_chrome:
            chrome_proc.terminate()


def read_auth_payload(auth_file: Path) -> dict[str, Any]:
    if not auth_file.exists():
        raise YoudaoError(f"有道云登录凭证不存在：{auth_file}。请先点击“登录并保存凭证”。")
    try:
        payload = json.loads(auth_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise YoudaoError(f"读取有道云登录凭证失败：{exc}") from exc
    cookies = payload.get("cookies") or []
    if not isinstance(cookies, list) or not cookies:
        raise YoudaoError(f"有道云登录凭证里没有 Cookie：{auth_file}")
    return payload


def is_youdao_https_url(url: str) -> bool:
    """Only the real Youdao web host and its subdomains receive auth cookies."""

    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        return (
            parsed.scheme.lower() == "https"
            and not parsed.username
            and not parsed.password
            and (host == YOUDAO_AUTH_HOST or host.endswith(f".{YOUDAO_AUTH_HOST}"))
        )
    except ValueError:
        return False


def is_https_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.scheme.lower() == "https" and bool(parsed.hostname) and not parsed.username and not parsed.password
    except ValueError:
        return False


def cookie_header(cookies: list[dict[str, Any]], url: str | None = None) -> str:
    parsed = urllib.parse.urlsplit(url) if url else None
    host = (parsed.hostname or "").lower().rstrip(".") if parsed else ""
    request_path = (parsed.path or "/") if parsed else "/"
    parts: list[str] = []
    seen: set[str] = set()
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        if not name or name in seen:
            continue
        if parsed:
            domain = str(cookie.get("domain") or "").lstrip(".").lower().rstrip(".")
            cookie_path = str(cookie.get("path") or "/")
            if not domain or not (host == domain or host.endswith(f".{domain}")):
                continue
            if not request_path.startswith(cookie_path.rstrip("/") or "/"):
                continue
            if cookie.get("secure") and parsed.scheme.lower() != "https":
                continue
        parts.append(f"{name}={value}")
        seen.add(name)
    return "; ".join(parts)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Surface redirects so every hop can receive freshly scoped headers."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def extract_cstk(cookies: list[dict[str, Any]]) -> str:
    for cookie in cookies:
        if cookie.get("name") == "YNOTE_CSTK" and cookie.get("value"):
            return str(cookie["value"])
    raise YoudaoError("Cookie 中缺少 YNOTE_CSTK，请重新登录并保存凭证。")


def throttle_request(args: argparse.Namespace | None) -> None:
    if args is None:
        return
    delay = max(0.0, float(getattr(args, "request_delay", 0) or 0))
    jitter = max(0.0, float(getattr(args, "request_jitter", 0) or 0))
    total = delay + (random.random() * jitter if jitter else 0)
    if total > 0:
        time.sleep(total)


def decode_response_body(headers: Any, data: bytes) -> bytes:
    encoding = ""
    try:
        encoding = headers.get("Content-Encoding", "")
    except Exception:
        pass
    if "gzip" in encoding.lower():
        return gzip.decompress(data)
    return data


def safe_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parsed.path, safe="/:%@%")
    query = urllib.parse.quote_plus(parsed.query, safe="=&:%/@,+%")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, query, parsed.fragment))


class YoudaoClient:
    def __init__(self, auth_file: Path, args: argparse.Namespace | None = None) -> None:
        payload = read_auth_payload(auth_file)
        cookies = [prepare_cookie_for_set(cookie) for cookie in payload.get("cookies", [])]
        self.cookies = [cookie for cookie in cookies if cookie.get("name") and cookie.get("value")]
        self.cstk = extract_cstk(self.cookies)
        self.args = args
        self.request_count = 0

    def request(
        self,
        method: str,
        url: str,
        data: dict[str, Any] | None = None,
        timeout: int = 60,
        extra_headers: dict[str, str] | None = None,
        allow_external_redirects: bool = False,
    ) -> DownloadedContent:
        if not is_youdao_https_url(url):
            raise YoudaoError("拒绝向非 HTTPS 的有道云域名发送认证请求。")
        throttle_request(self.args)
        self.request_count += 1
        attempts = max(1, int(getattr(self.args, "retry", 2) or 1))
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            current_url = url
            current_method = method.upper()
            current_body = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
            try:
                for _redirect in range(4):
                    authenticated = is_youdao_https_url(current_url)
                    if not authenticated and not allow_external_redirects:
                        raise YoudaoError("有道云请求被重定向到未受信任域名，已停止以保护登录凭证。")
                    headers = {
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
                        ),
                        "Accept": "*/*",
                        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                        "Accept-Encoding": "identity",
                    }
                    if authenticated:
                        headers.update({"Origin": "https://note.youdao.com", "Referer": YOUDAO_WEB_URL})
                        scoped_cookie = cookie_header(self.cookies, current_url)
                        if scoped_cookie:
                            headers["Cookie"] = scoped_cookie
                        if extra_headers:
                            headers.update(extra_headers)
                    if current_body is not None:
                        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
                    request = urllib.request.Request(safe_url(current_url), data=current_body, headers=headers, method=current_method)
                    try:
                        response = urllib.request.build_opener(NoRedirectHandler()).open(request, timeout=timeout)
                    except urllib.error.HTTPError as exc:
                        if exc.code not in {301, 302, 303, 307, 308}:
                            raise
                        location = exc.headers.get("Location") if exc.headers else ""
                        if not location:
                            raise YoudaoError(f"有道云重定向缺少 Location：HTTP {exc.code}") from exc
                        next_url = urllib.parse.urljoin(current_url, location)
                        if not is_https_url(next_url):
                            raise YoudaoError("有道云重定向到非 HTTPS 地址，已阻止 Cookie 外泄。") from exc
                        if not is_youdao_https_url(next_url) and not allow_external_redirects:
                            raise YoudaoError("有道云重定向到未受信任域名，已阻止 Cookie 外泄。") from exc
                        current_url = next_url
                        if exc.code in {301, 302, 303} and current_method != "GET":
                            current_method, current_body = "GET", None
                        continue
                    with response:
                        raw = decode_response_body(response.headers, response.read())
                        return DownloadedContent(
                            content=raw,
                            content_type=response.headers.get("Content-Type", ""),
                            final_url=response.geturl(),
                        )
                raise YoudaoError("有道云资源重定向次数超过限制。")
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if exc.code == 401:
                    raise YoudaoError(f"有道云登录已失效，请重新点击“登录并保存凭证”后重试。HTTP 401：{detail[:500]}") from exc
                if exc.code not in {429, 500, 502, 503, 504} or attempt >= attempts:
                    raise YoudaoError(f"有道云接口 HTTP {exc.code}：{detail[:500]}") from exc
                last_error = exc
            except urllib.error.URLError as exc:
                if attempt >= attempts:
                    raise YoudaoError(f"请求有道云失败：{exc}") from exc
                last_error = exc
            time.sleep(min(5.0, 0.8 * attempt))
        raise YoudaoError(f"请求有道云失败：{last_error}")

    def get_json(self, url: str) -> dict[str, Any]:
        content = self.request("GET", url).content
        return json.loads(content.decode("utf-8", errors="replace"))

    def post_json(self, url: str, data: dict[str, Any]) -> dict[str, Any]:
        content = self.request("POST", url, data=data).content
        return json.loads(content.decode("utf-8", errors="replace"))

    def root_info(self) -> dict[str, Any]:
        data = {"path": "/", "entire": "true", "purge": "false", "cstk": self.cstk}
        return self.post_json(ROOT_ID_URL.format(cstk=urllib.parse.quote(self.cstk)), data)

    def dir_info(self, dir_id: str) -> dict[str, Any]:
        return self.get_json(DIR_LIST_URL.format(dir_id=urllib.parse.quote(dir_id, safe=""), cstk=urllib.parse.quote(self.cstk)))

    def download_file(self, file_id: str) -> DownloadedContent:
        data = {
            "fileId": file_id,
            "version": "-1",
            "convert": "true",
            "editorType": "1",
            "cstk": self.cstk,
        }
        return self.request("POST", FILE_DOWNLOAD_URL.format(cstk=urllib.parse.quote(self.cstk)), data=data)

    def download_url(self, url: str, timeout: int = 60) -> DownloadedContent:
        if not is_youdao_https_url(url):
            raise YoudaoError("资源地址不是受信任的 HTTPS 有道云域名，已拒绝下载。")
        # CDN redirects are permitted, but every redirect hop gets a new request
        # and only Youdao hosts receive cookies.
        return self.request("GET", url, timeout=timeout, allow_external_redirects=True)


def file_entry(item: dict[str, Any]) -> dict[str, Any]:
    entry = item.get("fileEntry")
    return entry if isinstance(entry, dict) else item


def entry_id(entry: dict[str, Any]) -> str:
    for key in ("id", "fileId", "fid", "resourceId"):
        value = entry.get(key)
        if value:
            return str(value)
    return ""


def entry_name(entry: dict[str, Any]) -> str:
    for key in ("name", "title", "fileName"):
        value = entry.get(key)
        if value:
            return str(value)
    return "未命名"


def entry_is_dir(entry: dict[str, Any]) -> bool:
    value = entry.get("dir")
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() == "true"
    return bool(value)


def entries_from_dir_info(data: dict[str, Any]) -> list[dict[str, Any]]:
    entries = data.get("entries") or data.get("list") or data.get("files") or []
    return entries if isinstance(entries, list) else []


def build_remote_tree(client: YoudaoClient) -> tuple[list[RemoteNode], str]:
    root = client.root_info()
    root_entry = file_entry(root)
    root_id = entry_id(root_entry)
    try:
        setattr(client, "_wandao_root_name", entry_name(root_entry))
    except Exception:
        pass
    if not root_id:
        raise YoudaoError("没有读取到有道云根目录 ID，可能是登录已失效。")

    nodes: list[RemoteNode] = []

    def walk(parent_id: str, parent_node_id: str, path_parts: list[str]) -> None:
        data = client.dir_info(parent_id)
        for item in entries_from_dir_info(data):
            entry = file_entry(item)
            node_id = entry_id(entry)
            if not node_id:
                continue
            name = entry_name(entry)
            is_dir = entry_is_dir(entry)
            display_name = Path(name).stem if (not is_dir and Path(name).suffix.lower() in NOTE_SUFFIXES) else name
            current_path = [*path_parts, display_name]
            node = RemoteNode(
                id=node_id,
                name=name,
                is_dir=is_dir,
                parent_id=parent_id,
                parent_node_id=parent_node_id,
                node_id=f"youdao:{node_id}",
                path_parts=current_path,
                raw=entry,
            )
            nodes.append(node)
            if is_dir:
                walk(node_id, node.node_id, current_path)

    walk(root_id, "", [])
    return nodes, root_id


def toc_json(args: argparse.Namespace) -> dict[str, Any]:
    client = YoudaoClient(auth_path_from_args(args), args)
    nodes, root_id = build_remote_tree(client)
    payload_nodes = []
    for node in nodes:
        payload_nodes.append(
            {
                "nodeId": node.node_id,
                "exportId": "" if node.is_dir else node.id,
                "title": node.title if not node.is_dir else node.name,
                "parentNodeId": node.parent_node_id,
                "selectable": not node.is_dir,
                "type": "folder" if node.is_dir else "document",
                "path": "/".join(node.path_parts),
                "id": node.id,
                "parent_id": node.parent_id,
            }
        )
    return {
        "provider": "youdao",
        "rootId": root_id,
        "nodes": payload_nodes,
        "totalDocs": sum(1 for node in nodes if not node.is_dir),
        "requestCount": client.request_count,
    }


def decode_text(data: bytes) -> str:
    for encoding in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def md_escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", "<br>")


def json_span_text(span: dict[str, Any]) -> str:
    text = str(span.get("8") or "")
    attrs = span.get("9") or []
    if isinstance(attrs, list):
        for attr in attrs:
            if not isinstance(attr, dict):
                continue
            kind = attr.get("2")
            if kind == "b":
                text = f"**{text}**"
            elif kind == "i":
                text = f"*{text}*"
            elif kind == "u":
                text = f"<u>{text}</u>"
            elif kind == "d":
                text = f"~~{text}~~"
            elif kind == "c":
                color = str(attr.get("0") or "").strip()
                if color:
                    text = f'<font color="{color}">{text}</font>'
    return text


def json_common_text(block: dict[str, Any]) -> str:
    chunks: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            spans = value.get("7")
            if isinstance(spans, list):
                chunks.extend(json_span_text(span) for span in spans if isinstance(span, dict))
            for child in value.get("5") or []:
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(block)
    return "".join(chunks).strip()


def md_escape_link_label(value: str) -> str:
    """Escape a Markdown link label without altering its displayed text."""
    label = str(value).replace("\r", " ").replace("\n", " ")
    return label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def md_unescape_link_label(value: str) -> str:
    """Recover a label parsed from a Markdown link for filename suggestions."""
    chunks: list[str] = []
    index = 0
    while index < len(value):
        if value[index] == "\\" and index + 1 < len(value):
            index += 1
        chunks.append(value[index])
        index += 1
    return "".join(chunks)


def markdown_link(label: str, url: str, *, image: bool = False) -> str:
    """Create a link that remains valid for labels and URLs from legacy notes."""
    destination = str(url).strip().replace("\r", "").replace("\n", "")
    destination = destination.replace("<", "%3C").replace(">", "%3E")
    prefix = "!" if image else ""
    escaped_label = md_escape_link_label(label)
    if not destination:
        return f"{prefix}[{escaped_label}]()"
    return f"{prefix}[{escaped_label}](<{destination}>)"


def json_link_text(block: dict[str, Any]) -> str:
    text = json_common_text(block)
    href = ""
    attrs = block.get("4")
    if isinstance(attrs, dict):
        href = str(attrs.get("hf") or attrs.get("url") or "")
    return markdown_link(text, href) if text and href else text


LEGACY_DEFAULT_CODE_LANGUAGES = {"java", "javascript"}


def code_fence_language(value: Any, blank_legacy_defaults: bool = True) -> str:
    language = str(value or "").strip()
    # Old Youdao notes persist a default language even when none was selected.
    if blank_legacy_defaults and language.casefold() in LEGACY_DEFAULT_CODE_LANGUAGES:
        return ""
    return language


def convert_json_block(block: dict[str, Any], blank_legacy_defaults: bool = True) -> str:
    kind = block.get("6")
    attrs = block.get("4") if isinstance(block.get("4"), dict) else {}

    if kind == "h":
        level_text = str(attrs.get("l") or "h2")
        match = re.search(r"(\d+)", level_text)
        level = min(6, max(1, int(match.group(1)) if match else 2))
        text = json_common_text(block)
        return f"{'#' * level} {text}" if text else ""

    if kind == "im":
        url = str(attrs.get("u") or attrs.get("src") or "")
        return markdown_link("", url, image=True) if url else ""

    if kind == "a":
        name = str(attrs.get("fn") or attrs.get("name") or "附件")
        url = str(attrs.get("re") or attrs.get("u") or attrs.get("url") or "")
        return markdown_link(name, url) if url else name

    if kind == "cd":
        language = code_fence_language(attrs.get("la"), blank_legacy_defaults)
        code_lines = [json_common_text(child) for child in block.get("5") or [] if isinstance(child, dict)]
        return f"```{language}\n" + "\n".join(code_lines) + "\n```"

    if kind == "la":
        lines = [json_common_text(child) for child in block.get("5") or [] if isinstance(child, dict)]
        return "\n".join(f"<mark>{line}</mark>" for line in lines if line)

    if kind == "q":
        lines = [json_common_text(child) for child in block.get("5") or [] if isinstance(child, dict)]
        return "\n".join(f"> {line}" for line in lines if line)

    if kind == "l":
        text = json_common_text(block)
        list_type = str(attrs.get("lt") or "unordered")
        level = int(attrs.get("ll") or 1)
        indent = "  " * max(0, level - 1)
        marker = "1." if list_type == "ordered" else "-"
        return f"{indent}{marker} {text}" if text else ""

    if kind == "t":
        rows: list[list[str]] = []
        for row in block.get("5") or []:
            if not isinstance(row, dict):
                continue
            cells = []
            for cell in row.get("5") or []:
                cells.append(md_escape_cell(json_common_text(cell) if isinstance(cell, dict) else ""))
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        rows = [row + [""] * (width - len(row)) for row in rows]
        if len(rows) == 1:
            rows.insert(0, [""] * width)
        lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
        lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
        return "\n".join(lines)

    if kind == "hr":
        return "---"

    if kind in {"drawio_ynote", "excalidraw", "mindmap"}:
        url = str(attrs.get("u") or attrs.get("src") or "")
        return markdown_link("", url, image=True) if url else ""

    if kind == "media":
        label = str(attrs.get("sr") or attrs.get("name") or "媒体文件")
        url = str(attrs.get("hf") or attrs.get("u") or attrs.get("url") or "")
        return markdown_link(label, url) if url else label

    text = json_link_text(block)
    return text


def convert_json_note(content: bytes, blank_legacy_defaults: bool = True) -> str:
    data = json.loads(decode_text(content))
    blocks = data.get("5") if isinstance(data, dict) else []
    lines = [convert_json_block(block, blank_legacy_defaults) for block in blocks if isinstance(block, dict)]
    return "\n\n".join(line for line in lines if line).strip()


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].replace("-", "_")


def child_text(element: ET.Element, name: str) -> str:
    for child in list(element):
        if local_name(child.tag) == name.replace("-", "_"):
            return "".join(child.itertext()).strip()
    return ""


def element_text(element: ET.Element) -> str:
    text = child_text(element, "text")
    if text:
        return text
    return "".join(element.itertext()).strip()


def convert_table_content(content: str) -> str:
    try:
        table = json.loads(content)
    except Exception:
        return content
    widths = table.get("widths") or []
    cells = table.get("cells") or []
    width = max(1, len(widths))
    rows: list[list[str]] = []
    row: list[str] = []
    for cell in cells:
        row.append(md_escape_cell(str(cell.get("value") or "")))
        if len(row) == width:
            rows.append(row)
            row = []
    if row:
        rows.append(row + [""] * (width - len(row)))
    if not rows:
        return ""
    if len(rows) == 1:
        rows.insert(0, [""] * width)
    lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
    return "\n".join(lines)


def convert_xml_element(
    element: ET.Element,
    list_types: dict[str, str],
    blank_legacy_defaults: bool = True,
) -> str:
    name = local_name(element.tag)
    text = element_text(element)
    if name == "heading":
        level_raw = element.attrib.get("level") or "2"
        try:
            level = 1 if level_raw in {"a", "b"} else min(6, max(1, int(level_raw or 2)))
        except ValueError:
            level = 2
        return f"{'#' * level} {text}" if text else ""
    if name == "image":
        url = child_text(element, "source")
        return markdown_link(text, url, image=True) if url else text
    if name == "attach":
        filename = child_text(element, "filename") or "附件"
        url = child_text(element, "resource")
        return markdown_link(filename, url) if url else filename
    if name == "code":
        language = code_fence_language(child_text(element, "language"), blank_legacy_defaults)
        return f"```{language}\n{text}\n```"
    if name == "todo":
        return f"- [ ] {text}"
    if name == "quote":
        return "\n".join(f"> {line}" for line in text.splitlines() if line)
    if name == "horizontal_line":
        return "---"
    if name == "list_item":
        list_id = element.attrib.get("list-id", "")
        marker = "1." if list_types.get(list_id) == "ordered" else "-"
        return f"{marker} {text}" if text else ""
    if name == "table":
        return convert_table_content(child_text(element, "content"))
    return text


def convert_xml_note(content: bytes, blank_legacy_defaults: bool = True) -> str:
    root = ET.fromstring(content)
    list_types: dict[str, str] = {}
    body: ET.Element | None = None
    for child in list(root):
        if local_name(child.tag) == "body":
            body = child
        for maybe_list in child.iter():
            if local_name(maybe_list.tag) == "list" and maybe_list.attrib.get("id"):
                list_types[maybe_list.attrib["id"]] = maybe_list.attrib.get("type", "unordered")
    body = body or root
    lines = [convert_xml_element(element, list_types, blank_legacy_defaults) for element in list(body)]
    return "\n\n".join(line for line in lines if line).strip()


def convert_html_note(content: bytes) -> str:
    text = decode_text(content)
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", text)
    text = re.sub(r"(?is)<img[^>]+src=[\"']([^\"']+)[\"'][^>]*>", lambda m: f"\n![]({html.unescape(m.group(1))})\n", text)
    text = re.sub(
        r"(?is)<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
        lambda m: f"[{html_to_plain(m.group(2))}]({html.unescape(m.group(1))})",
        text,
    )
    for level in range(6, 0, -1):
        text = re.sub(
            rf"(?is)<h{level}[^>]*>(.*?)</h{level}>",
            lambda m, level=level: "\n" + "#" * level + " " + html_to_plain(m.group(1)) + "\n",
            text,
        )
    text = re.sub(r"(?is)<br\s*/?>", "\n", text)
    text = re.sub(r"(?is)</(p|div|section|article|li|tr)>", "\n", text)
    text = re.sub(r"(?is)<li[^>]*>", "- ", text)
    return html_to_plain(text)


def html_to_plain(text: str) -> str:
    text = re.sub(r"(?is)<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.rstrip() for line in text.splitlines()]
    compact: list[str] = []
    blank = False
    for line in lines:
        if not line.strip():
            if not blank:
                compact.append("")
            blank = True
        else:
            compact.append(line)
            blank = False
    return "\n".join(compact).strip()


def convert_note_to_markdown(
    node: RemoteNode,
    downloaded: DownloadedContent,
    blank_legacy_defaults: bool = True,
) -> tuple[str, bool]:
    suffix = node.suffix
    head = downloaded.content[:80].lstrip()
    content_type = downloaded.content_type.lower()
    if suffix in {".md", ".markdown"} or "markdown" in content_type:
        return decode_text(downloaded.content).strip(), True
    if head.startswith(b"{"):
        return convert_json_note(downloaded.content, blank_legacy_defaults), True
    if head.startswith(b"<?xml") or head.startswith(b"<note"):
        try:
            return convert_xml_note(downloaded.content, blank_legacy_defaults), True
        except ET.ParseError:
            return convert_html_note(downloaded.content), True
    if head.startswith(b"<"):
        return convert_html_note(downloaded.content), True
    if suffix in {".note", ".clip", ""}:
        return decode_text(downloaded.content).strip(), True
    return "", False


def content_disposition_filename(value: str) -> str:
    match = re.search(r"filename\*=UTF-8''([^;]+)", value or "", flags=re.I)
    if match:
        return urllib.parse.unquote(match.group(1))
    match = re.search(r'filename="?([^";]+)"?', value or "", flags=re.I)
    return urllib.parse.unquote(match.group(1)) if match else ""


def extension_from_type(content_type: str, fallback: str = "") -> str:
    main = (content_type or "").split(";", 1)[0].strip().lower()
    if main == "image/jpeg":
        return ".jpg"
    if main == "text/markdown":
        return ".md"
    return mimetypes.guess_extension(main) or fallback


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    index = 2
    while True:
        candidate = parent / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


RESOURCE_FILENAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_resource_filename(value: str, fallback: str, max_len: int = 120) -> str:
    """Make a local attachment name safe for Markdown links and URL parsers."""
    # Preserve the original suffix before applying the final length limit.
    filename = sanitize_filename(value, fallback=fallback, max_len=max(len(str(value)), len(fallback), max_len))
    suffix = Path(filename).suffix
    stem = filename[:-len(suffix)] if suffix else filename
    safe_stem = RESOURCE_FILENAME_UNSAFE_RE.sub("-", stem).strip(".-")
    safe_suffix = re.sub(r"[^A-Za-z0-9]+", "", suffix.lstrip("."))
    if not safe_stem:
        safe_stem = RESOURCE_FILENAME_UNSAFE_RE.sub("-", fallback).strip(".-") or "resource"
    extension = f".{safe_suffix}" if safe_suffix else ""
    max_stem_len = max(1, max_len - len(extension))
    safe_stem = safe_stem[:max_stem_len].rstrip(".-") or "resource"
    return f"{safe_stem}{extension}"


def relative_link(from_file: Path, target: Path) -> str:
    rel = os.path.relpath(target, from_file.parent).replace("\\", "/")
    return markdown_relative_link(rel)


def markdown_relative_link(value: str) -> str:
    return urllib.parse.quote(value.replace("\\", "/"), safe="/._-")


def filename_from_url(url: str, suggested: str, content_type: str, fallback_stem: str) -> str:
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query)
    for key in ("filename", "download", "name"):
        if query.get(key):
            suggested = query[key][0]
            break
    basename = urllib.parse.unquote(Path(parsed.path).name or "")
    raw_name = suggested or basename or fallback_stem
    name = sanitize_resource_filename(raw_name, fallback=fallback_stem, max_len=120)
    suffix = Path(name).suffix
    if not suffix:
        name += extension_from_type(content_type, ".bin")
    return name


def write_resource_file(target: Path, content: bytes) -> Path:
    if target.exists():
        try:
            if hashlib.sha1(target.read_bytes()).digest() == hashlib.sha1(content).digest():
                return target
        except OSError:
            pass
        target = unique_path(target)
    target.write_bytes(content)
    return target


def is_image_content(content_type: str, path: Path) -> bool:
    main_type = (content_type or "").split(";", 1)[0].strip().lower()
    if main_type.startswith("image/"):
        return True
    return path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}


def download_resource(
    client: YoudaoClient,
    url: str,
    md_path: Path,
    suggested_name: str,
    is_image: bool,
    timeout: int,
) -> tuple[str, bool]:
    downloaded = client.download_url(url, timeout=timeout)
    filename = filename_from_url(
        downloaded.final_url or url,
        suggested_name,
        downloaded.content_type,
        "image" if is_image else "attachment",
    )
    image_file = is_image_content(downloaded.content_type, Path(filename))
    folder = md_path.parent / ("images" if is_image and image_file else "attachments")
    folder.mkdir(parents=True, exist_ok=True)
    target = write_resource_file(folder / filename, downloaded.content)
    return relative_link(md_path, target), image_file


YOUDAO_RESOURCE_HOST_RE = r"(?:[A-Za-z0-9-]+\.)*note\.youdao\.com"
# Kept for external callers and security regressions. localize_links uses the
# balanced-parentheses parser below rather than these limited recognition regexes.
IMAGE_LINK_RE = re.compile(rf"!\[[^\]]*\]\(<*https://{YOUDAO_RESOURCE_HOST_RE}(?::\d+)?/", re.I)
ANY_LINK_RE = re.compile(rf"(?<!!)\[[^\]]+\]\(<*https://{YOUDAO_RESOURCE_HOST_RE}(?::\d+)?/", re.I)


def parse_markdown_link(markdown: str, start: int) -> tuple[bool, str, str, int] | None:
    """Parse a Markdown link and retain balanced parentheses in its destination."""
    is_image = markdown.startswith("![", start)
    label_start = start + 2 if is_image else start + 1
    if label_start >= len(markdown) or markdown[label_start - 1] != "[":
        return None

    index = label_start
    while index < len(markdown):
        if markdown[index] == "\\" and index + 1 < len(markdown):
            index += 2
            continue
        if markdown[index] == "]":
            break
        index += 1
    if index >= len(markdown) or index + 1 >= len(markdown) or markdown[index + 1] != "(":
        return None

    label = markdown[label_start:index]
    destination_start = index + 2
    if destination_start < len(markdown) and markdown[destination_start] == "<":
        destination_end = markdown.find(">", destination_start + 1)
        if destination_end == -1 or destination_end + 1 >= len(markdown) or markdown[destination_end + 1] != ")":
            return None
        return is_image, label, markdown[destination_start + 1:destination_end], destination_end + 2

    depth = 1
    index = destination_start
    while index < len(markdown):
        if markdown[index] == "\\" and index + 1 < len(markdown):
            index += 2
            continue
        if markdown[index] == "(":
            depth += 1
        elif markdown[index] == ")":
            depth -= 1
            if depth == 0:
                return is_image, label, markdown[destination_start:index], index + 1
        index += 1
    return None


def localize_links(client: YoudaoClient, markdown: str, md_path: Path, args: argparse.Namespace, stats: dict[str, int]) -> str:
    localized: list[str] = []
    index = 0
    while index < len(markdown):
        if markdown[index] not in "![":
            localized.append(markdown[index])
            index += 1
            continue
        if markdown[index] == "!" and not markdown.startswith("![", index):
            localized.append(markdown[index])
            index += 1
            continue

        parsed = parse_markdown_link(markdown, index)
        if not parsed:
            localized.append(markdown[index])
            index += 1
            continue

        is_image, raw_label, raw_url, end = parsed
        original = markdown[index:end]
        url = html.unescape(raw_url).strip()
        if not is_youdao_https_url(url):
            localized.append(original)
            index = end
            continue

        label = md_unescape_link_label(raw_label)
        resource_type = "image" if is_image else "attachment"
        try:
            local, image_file = download_resource(client, url, md_path, label, is_image, args.download_timeout)
            if is_image and image_file:
                stats["imageSuccess"] += 1
                replacement = markdown_link(label, local, image=True)
            else:
                stats["attachmentSuccess"] += 1
                attachment_label = label or Path(urllib.parse.unquote(local)).name or "附件"
                replacement = markdown_link(attachment_label, local)
        except Exception as exc:
            failure_key = "imageFailureCount" if is_image else "attachmentFailureCount"
            stats[failure_key] += 1
            emit(
                f"有道云{('图片' if is_image else '附件')}下载失败：{url}：{exc}",
                event="resource.download.failed",
                level="error",
                resource={"type": resource_type, "url": url, "host": urllib.parse.urlparse(url).netloc},
                error={"type": type(exc).__name__, "message": str(exc)},
            )
            replacement = original if not is_image or args.keep_remote_images else markdown_link(label, "", image=True)

        localized.append(replacement)
        index = end
    return "".join(localized)


def clean_markdown(markdown: str, title: str) -> str:
    markdown = markdown.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not markdown:
        markdown = f"# {title}\n"
    return markdown + "\n"


def apply_remote_file_time(path: Path, node: RemoteNode) -> None:
    modified = node.modified_time
    created = node.created_time or modified
    if modified is None:
        return
    try:
        os.utime(path, (created or modified, modified))
    except OSError:
        pass


def should_skip_existing(path: Path, node: RemoteNode, args: argparse.Namespace) -> bool:
    if not args.incremental or args.update_existing or not path.exists():
        return False
    modified = node.modified_time
    if modified is None:
        return True
    return path.stat().st_mtime >= modified


SYSTEM_OUTPUT_FILENAMES = {"00-有道云笔记入口.md", "00-导出报告.json"}


def node_output_filename(node: RemoteNode) -> str:
    if node.is_note_like:
        return f"{sanitize_filename(node.title, fallback='未命名笔记', max_len=90)}.md"
    return sanitize_filename(node.name, fallback="未命名文件", max_len=120)


def output_parent_for_node(output: Path, node: RemoteNode) -> Path:
    current = output
    for part in node.path_parts[:-1]:
        folder = sanitize_filename(part, fallback="未命名目录", max_len=90)
        current = current / folder
    return current


def path_for_node(output: Path, node: RemoteNode, counters: dict[str, int], create_dirs: bool = True) -> Path:
    parts = node.path_parts[:-1]
    current = output_parent_for_node(output, node)
    if create_dirs:
        current.mkdir(parents=True, exist_ok=True)

    key = "/".join(parts)
    counters[key] = counters.get(key, 0) + 1
    prefix = f"{counters[key]:02d}-"
    return current / f"{prefix}{node_output_filename(node)}"


def unique_output_filename(filename: str, protected_filenames: set[str], used_filenames: set[str]) -> str:
    filename_key = filename.casefold()
    if filename_key not in used_filenames:
        used_filenames.add(filename_key)
        return filename

    stem = Path(filename).stem
    suffix = Path(filename).suffix
    index = 2
    while True:
        candidate = f"{stem} ({index}){suffix}"
        candidate_key = candidate.casefold()
        if candidate_key not in protected_filenames and candidate_key not in used_filenames:
            used_filenames.add(candidate_key)
            return candidate
        index += 1


def build_local_paths(output: Path, nodes: list[RemoteNode], filename_prefix: bool = True) -> dict[str, Path]:
    documents = [node for node in nodes if not node.is_dir]
    if filename_prefix:
        counters: dict[str, int] = {}
        return {
            node.id: path_for_node(output, node, counters, create_dirs=False)
            for node in documents
        }

    protected_by_parent: dict[str, set[str]] = {}
    for node in documents:
        parent = output_parent_for_node(output, node)
        parent_key = str(parent).casefold()
        protected_by_parent.setdefault(parent_key, set()).add(node_output_filename(node).casefold())

    used_by_parent: dict[str, set[str]] = {
        str(output).casefold(): {filename.casefold() for filename in SYSTEM_OUTPUT_FILENAMES}
    }
    paths: dict[str, Path] = {}
    for node in documents:
        parent = output_parent_for_node(output, node)
        parent_key = str(parent).casefold()
        filename = unique_output_filename(
            node_output_filename(node),
            protected_by_parent[parent_key],
            used_by_parent.setdefault(parent_key, set()),
        )
        paths[node.id] = parent / filename
    return paths


def write_index(output: Path, exported_rows: list[dict[str, Any]]) -> None:
    lines = [
        "# 有道云笔记导出目录",
        "",
        "本文档由万能导根据有道云笔记目录生成。",
        "",
    ]
    for row in sorted(exported_rows, key=lambda item: item.get("path", "")):
        rel = Path(row["file"]).relative_to(output).as_posix()
        indent = "  " * max(0, int(row.get("level", 1)) - 1)
        lines.append(f"{indent}- {markdown_link(str(row['title']), markdown_relative_link(rel))}")
    (output / "00-有道云笔记入口.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def emit_progress(
    index: int,
    total: int,
    exported: int,
    skipped: int,
    failures: int,
    resource_stats: dict[str, int] | None = None,
) -> None:
    stats = {
        "exportedDocs": exported,
        "skippedDocs": skipped,
        "failureCount": failures,
    }
    if resource_stats:
        stats.update(resource_stats)
    emit(
        "progress "
        f"done={index} queued={max(0, total - index)} exported={exported} "
        f"skipped={skipped} failures={failures}",
        event="task.progress",
        progress={"current": index, "total": total},
        stats=stats,
    )


def export_youdao(args: argparse.Namespace) -> dict[str, Any]:
    output_root = Path(args.output).expanduser().resolve()
    output = output_root
    output_root.mkdir(parents=True, exist_ok=True)
    checkpoint = open_checkpoint_from_args(args, "youdao", "export")
    client: YoudaoClient | None = None
    try:
        client = YoudaoClient(auth_path_from_args(args), args)
        nodes, root_id = build_remote_tree(client)
        output = resolve_output_directory(
            output_root,
            str(getattr(client, "_wandao_root_name", "") or "有道云笔记"),
            root_id,
            auto_output_folder=bool(getattr(args, "auto_output_folder", False)),
            preserve_legacy=bool(getattr(args, "incremental", False) or getattr(args, "resume", False) or getattr(args, "retry_failed", False)),
            fallback="有道云笔记",
        )
    except ExportStopped as exc:
        report = {
            "provider": "youdao",
            "rootId": "",
            "output": str(output),
            "totalDocs": 0,
            "exportedDocs": 0,
            "skippedDocs": 0,
            "failureCount": 0,
            "failures": [],
            "stopped": True,
            "requestCount": client.request_count if client else 0,
            "imageSuccess": 0,
            "imageFailureCount": 0,
            "attachmentSuccess": 0,
            "attachmentFailureCount": 0,
        }
        if checkpoint:
            checkpoint.start_task(
                {
                    "source": YOUDAO_WEB_URL,
                    "outputDir": str(output),
                    "stage": "scanning",
                    "resume": bool(getattr(args, "resume", False)),
                    "retryFailed": bool(getattr(args, "retry_failed", False)),
                }
            )
            checkpoint.fail_task("stopped", status="stopped")
            report["checkpoint"] = checkpoint.stats()
            checkpoint.close()
        report_path = output / "00-导出报告.json"
        report = finalize_report(report, provider="youdao", mode="export", report_file=report_path, output=output)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        emit("有道云笔记导出已停止", event="task.stopped", level="warn", reportFile=str(report_path))
        return report
    local_paths = build_local_paths(output, nodes, filename_prefix=getattr(args, "filename_prefix", True))
    docs = select_export_documents(nodes, args.selected_doc_ids)
    if checkpoint:
        checkpoint.start_task(
            {
                "source": YOUDAO_WEB_URL,
                "outputDir": str(output),
                "rootId": root_id,
                "totalDocs": len(docs),
                "resume": bool(getattr(args, "resume", False)),
                "retryFailed": bool(getattr(args, "retry_failed", False)),
            }
        )
        for node in docs:
            checkpoint.upsert_item(
                f"youdao:node:{node.id}",
                title=node.title,
                source_url="/".join(node.path_parts),
                source_id=node.id,
                parent_key=node.parent_id,
                metadata={"id": node.id, "path": node.path_parts, "isNoteLike": node.is_note_like},
            )
        if getattr(args, "retry_failed", False):
            docs = [node for node in docs if checkpoint.item_status(f"youdao:node:{node.id}") == "failed"]
    total = len(docs)
    exported = 0
    skipped = 0
    failures: list[dict[str, Any]] = []
    stopped = False
    rows: list[dict[str, Any]] = []
    stats = {
        "imageSuccess": 0,
        "imageFailureCount": 0,
        "attachmentSuccess": 0,
        "attachmentFailureCount": 0,
    }
    emit(
        f"开始导出有道云笔记：共 {total} 篇。",
        event="task.started",
        totals={"documents": total, "nodes": len(nodes)},
        output=str(output),
    )

    for index, node in enumerate(docs, start=1):
        md_or_file_path = local_paths[node.id]
        item_key = f"youdao:node:{node.id}"
        try:
            check_stopped(args)
            if checkpoint and getattr(args, "resume", False) and not args.update_existing and checkpoint.item_status(item_key) == "completed":
                row_file = md_or_file_path.with_suffix(".md") if node.is_note_like else md_or_file_path
                skipped += 1
                if row_file.exists():
                    rows.append(
                        {
                            "title": node.title,
                            "file": str(row_file),
                            "path": "/".join(node.path_parts),
                            "level": len(node.path_parts),
                        }
                    )
                emit_progress(index, total, exported, skipped, len(failures), stats)
                continue
            if should_skip_existing(md_or_file_path, node, args):
                if checkpoint:
                    checkpoint.complete_item(item_key, local_path=str(md_or_file_path), metadata={"id": node.id, "skippedExisting": True})
                skipped += 1
                rows.append(
                    {
                        "title": node.title,
                        "file": str(md_or_file_path),
                        "path": "/".join(node.path_parts),
                        "level": len(node.path_parts),
                    }
                )
                emit_progress(index, total, exported, skipped, len(failures), stats)
                continue

            if checkpoint:
                checkpoint.start_item(item_key, "content")
            emit(
                f"开始导出有道云笔记：{node.title}",
                event="document.export.started",
                doc={"id": node.id, "title": node.title, "index": index, "path": "/".join(node.path_parts)},
            )
            downloaded = client.download_file(node.id)
            check_stopped(args)
            markdown, is_markdown = convert_note_to_markdown(
                node,
                downloaded,
                blank_legacy_defaults=not getattr(args, "preserve_code_languages", False),
            )
            resource_failures_before = stats["imageFailureCount"] + stats["attachmentFailureCount"]
            if is_markdown:
                md_path = md_or_file_path.with_suffix(".md")
                md_path.parent.mkdir(parents=True, exist_ok=True)
                markdown = localize_links(client, markdown, md_path, args, stats)
                check_stopped(args)
                md_path.write_text(clean_markdown(markdown, node.title), encoding="utf-8")
                apply_remote_file_time(md_path, node)
                row_file = md_path
            else:
                file_path = md_or_file_path
                file_path.parent.mkdir(parents=True, exist_ok=True)
                file_path.write_bytes(downloaded.content)
                apply_remote_file_time(file_path, node)
                row_file = file_path

            exported += 1
            if checkpoint:
                resource_failures_in_doc = (
                    stats["imageFailureCount"] + stats["attachmentFailureCount"] - resource_failures_before
                )
                if resource_failures_in_doc:
                    checkpoint.fail_item(item_key, f"{resource_failures_in_doc} 个图片或附件下载失败")
                else:
                    checkpoint.complete_item(item_key, local_path=str(row_file), metadata={"id": node.id, "path": node.path_parts})
            rows.append(
                {
                    "title": node.title,
                    "file": str(row_file),
                    "path": "/".join(node.path_parts),
                    "level": len(node.path_parts),
                }
            )
            emit(
                f"有道云笔记导出完成：{node.title}",
                event="document.export.completed",
                doc={"id": node.id, "title": node.title, "index": index, "path": str(row_file)},
            )
        except ExportStopped:
            stopped = True
            if checkpoint:
                checkpoint.fail_item(item_key, "stopped")
            emit(f"有道云笔记导出已停止：{node.title}", event="task.stopped", level="warn")
            break
        except Exception as exc:
            if checkpoint:
                checkpoint.fail_item(item_key, str(exc))
            failures.append({"id": node.id, "title": node.title, "path": "/".join(node.path_parts), "error": str(exc)})
            emit(
                f"有道云笔记导出失败：{node.title}：{exc}",
                event="document.export.failed",
                level="error",
                doc={"id": node.id, "title": node.title, "index": index, "path": "/".join(node.path_parts)},
                error={"type": type(exc).__name__, "message": str(exc)},
            )
        if index % max(1, args.progress_every) == 0 or index == total:
            emit_progress(index, total, exported, skipped, len(failures), stats)

    write_index(output, rows)
    report = {
        "provider": "youdao",
        "rootId": root_id,
        "output": str(output),
        "totalDocs": total,
        "exportedDocs": exported,
        "skippedDocs": skipped,
        "failureCount": len(failures),
        "failures": failures,
        "stopped": stopped,
        "requestCount": client.request_count,
        **stats,
    }
    if checkpoint:
        report["checkpoint"] = checkpoint.stats()
    report_path = output / "00-导出报告.json"
    report = finalize_report(report, provider="youdao", mode="export", report_file=report_path, output=output)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if checkpoint:
        resource_failure_count = stats["imageFailureCount"] + stats["attachmentFailureCount"]
        if stopped:
            checkpoint.fail_task("stopped", status="stopped")
        elif failures or resource_failure_count:
            checkpoint.fail_task(
                f"{len(failures)} 个文档失败，{resource_failure_count} 个资源失败",
                status="failed",
            )
        else:
            checkpoint.complete_task(report)
        checkpoint.close()
    emit(
        "有道云笔记导出已停止" if stopped else ("有道云笔记导出完成" if not failures else f"有道云笔记导出完成，但有 {len(failures)} 个失败项"),
        event="task.stopped" if stopped else "task.completed",
        level="warn" if stopped or failures or (stats["imageFailureCount"] + stats["attachmentFailureCount"]) else "success",
        reportFile=str(report_path),
        stats={"exportedDocs": exported, "skippedDocs": skipped, "failureCount": len(failures), **stats},
    )
    return report


def run_gui() -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext

    root = tk.Tk()
    root.title("万能导 - 有道云笔记导出")
    root.geometry("820x620")

    output_var = tk.StringVar(value=str((PROJECT_DIR / "exports" / "youdao").resolve()))
    incremental_var = tk.BooleanVar(value=True)
    log_box = scrolledtext.ScrolledText(root, height=24)

    frame = tk.Frame(root)
    frame.pack(fill="both", expand=True, padx=16, pady=16)
    tk.Label(frame, text="输出目录").pack(anchor="w")
    row = tk.Frame(frame)
    row.pack(fill="x", pady=(0, 8))
    tk.Entry(row, textvariable=output_var).pack(side="left", fill="x", expand=True)
    tk.Button(row, text="浏览", command=lambda: output_var.set(filedialog.askdirectory() or output_var.get())).pack(side="left", padx=(8, 0))
    tk.Checkbutton(frame, text="增量导出", variable=incremental_var).pack(anchor="w")
    log_box.pack(in_=frame, fill="both", expand=True, pady=12)

    def run_action(extra: list[str]) -> None:
        command = [sys.executable, str(Path(__file__).resolve()), *extra]
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.PIPE, text=True, encoding="utf-8")
        if "--login" in extra and proc.stdin:
            messagebox.showinfo("登录提示", "请在浏览器中完成登录，完成后点击确定保存凭证。")
            proc.stdin.write("\n")
            proc.stdin.close()
        assert proc.stdout
        for line in proc.stdout:
            log_box.insert("end", line)
            log_box.see("end")
            root.update_idletasks()
        if proc.wait() != 0:
            messagebox.showerror("执行失败", "请查看日志。")

    def login() -> None:
        run_action(["--login"])

    def scan() -> None:
        run_action(["--scan-toc"])

    def export_all() -> None:
        args = ["--output", output_var.get()]
        if incremental_var.get():
            args.append("--incremental")
        run_action(args)

    actions = tk.Frame(frame)
    actions.pack(fill="x")
    tk.Button(actions, text="登录并保存凭证", command=login).pack(side="left", padx=(0, 8))
    tk.Button(actions, text="读取目录", command=scan).pack(side="left", padx=(0, 8))
    tk.Button(actions, text="导出全部", command=export_all).pack(side="left", padx=(0, 8))
    tk.Button(actions, text="退出", command=root.destroy).pack(side="right")

    root.mainloop()
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导出有道云笔记为 Markdown")
    parser.add_argument("--gui", action="store_true", help="打开简易图形界面")
    parser.add_argument("--login", action="store_true", help="打开浏览器登录并保存 Cookie")
    parser.add_argument("--login-wait-seconds", type=float, default=0.0, help="等待指定秒数后自动保存登录凭证")
    parser.add_argument("--scan-toc", action="store_true", help="读取远端目录并输出 JSON")
    parser.add_argument("--output", help="Markdown 输出目录")
    parser.add_argument("--auth-file", help=f"登录 Cookie 文件，默认 {default_auth_path()}")
    parser.add_argument("--profile-dir", help=f"浏览器配置目录，默认 {default_profile_path()}")
    parser.add_argument("--browser-path", help="可选 Chrome/Edge/Chromium 可执行文件路径")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Chrome DevTools 调试端口")
    parser.add_argument("--close-started-chrome", action="store_true", help="任务结束后关闭本脚本启动的浏览器")
    parser.add_argument("--doc-id", action="append", dest="selected_doc_ids", help="只导出指定笔记 ID，可重复")
    parser.add_argument("--doc-id-file", default="", help="从文件读取要导出的笔记 ID，JSON 数组或逐行文本均可")
    parser.add_argument("--incremental", action="store_true", help="已有文件则跳过")
    parser.add_argument("--update-existing", action="store_true", help="配合 --incremental 时也更新已有文件")
    parser.set_defaults(filename_prefix=True)
    parser.add_argument("--filename-prefix", dest="filename_prefix", action="store_true", help="文件名前添加排序编号")
    parser.add_argument("--no-filename-prefix", dest="filename_prefix", action="store_false", help="保留原始文件名，仅在重名时添加后缀")
    parser.add_argument("--preserve-code-languages", action="store_true", help="保留旧版笔记中的 Java/JavaScript 代码语言标记")
    add_checkpoint_args(parser)
    add_output_layout_args(parser)
    parser.add_argument("--progress-every", type=int, default=1, help="每处理多少篇输出一次进度")
    parser.add_argument("--request-delay", type=float, default=0.8, help="每次请求前固定等待秒数")
    parser.add_argument("--request-jitter", type=float, default=0.4, help="每次请求额外随机等待秒数")
    parser.add_argument("--download-timeout", type=int, default=60, help="图片和附件下载超时时间")
    parser.add_argument("--retry", type=int, default=2, help="网络请求失败时的重试次数")
    parser.add_argument("--keep-remote-images", action="store_true", default=True, help="图片下载失败时保留远程链接")
    parser.add_argument("--drop-failed-images", dest="keep_remote_images", action="store_false", help="图片下载失败时移除远程链接")
    args = parser.parse_args(argv)
    extend_arg_list_from_file(args, "selected_doc_ids")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if not argv or args.gui:
        print("旧版 Python GUI 已废弃，请使用 Wandao 桌面端：start-wandao.cmd 或 ./start-wandao.sh", file=sys.stderr)
        return 2
    try:
        if args.login:
            result = login_and_save_auth(args)
        elif args.scan_toc:
            result = toc_json(args)
        else:
            if not args.output:
                raise YoudaoError("--output is required unless --login or --scan-toc is used")
            result = export_youdao(args)
    except KeyboardInterrupt:
        emit("有道云笔记导出已停止。", event="task.stopped", level="warn")
        print("Interrupted.", file=sys.stderr)
        return 130
    except (YoudaoError, ExportError) as exc:
        emit(
            f"有道云笔记导出失败：{exc}",
            event="task.failed",
            level="error",
            error={"type": type(exc).__name__, "message": str(exc)},
        )
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        emit(
            f"有道云笔记导出失败：{exc}",
            event="task.failed",
            level="error",
            error={"type": type(exc).__name__, "message": str(exc)},
        )
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 130 if result.get("stopped") else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
