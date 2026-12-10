"""读取浏览器拖放的图片，在创建项目之前验证图像内容。"""
from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote_to_bytes

import httpx
from PySide6.QtCore import QBuffer, QIODevice, QMimeData, QUrl, QUrlQuery
from PySide6.QtGui import QImage, QImageReader, QPixmap

from ..exporter import sanitize_filename, unique_filename
from ..library import Library
from ..models import FileItem, Project
from ..repository import Repository
from ..utils import IMAGE_EXTS, OperationCancelled
from .web_links import web_url


_MAX_BYTES = 64 * 1024 * 1024
_WINDOWS_HTML = 'application/x-qt-windows-mime;value="HTML Format"'


class _ImageHTML(HTMLParser):
    """只取拖动图片的 src，忽略包在外面的超链接。"""

    def __init__(self) -> None:
        super().__init__()
        self.src = ""
        self.base = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "img" and not self.src:
            self.src = values.get("src") or ""
        if tag == "base" and not self.base:
            self.base = values.get("href") or ""


@dataclass
class WebImageDrop:
    """在拖放事件结束前取出数据，后台不再访问浏览器的 MIME 对象。"""

    url: str = ""
    encoded: bytes = b""
    pixels: QImage | None = None
    page_url: str = ""

    @property
    def name(self) -> str:
        """优先使用网址参数 f 指定的图片名，过滤目录和仅代表格式的参数值。"""
        if not self.url.lower().startswith(("http:", "https:")):
            return "网页图片"
        url = QUrl(self.url)
        filename = url.fileName()
        hint = QUrlQuery(url).queryItemValue("f", QUrl.FullyDecoded).strip()
        if "/" not in hint and "\\" not in hint and Path(hint).suffix.lower() in IMAGE_EXTS:
            filename = hint
        return sanitize_filename(Path(filename).stem, fallback="网页图片")

    @property
    def source(self) -> str:
        return self.url if self.url.lower().startswith(("http:", "https:")) else "浏览器拖入的图片"

    @property
    def file_note(self) -> str:
        """记录可回访的网址；位图和内嵌数据只标记拖入方式。"""
        parts = []
        if self.page_url:
            parts.append(f"来源网页：{self.page_url}")
        if (self.url.lower().startswith(("http:", "https:")) and web_url(self.url)
                and self.url != self.page_url):
            parts.append(f"图片地址：{self.url}")
        return " ｜ ".join(parts) or "来源：浏览器拖入（未提供网址）"


def _source_page_url(mime: QMimeData) -> str:
    """读取 Windows HTML 拖放头声明的来源页；图片外层链接可能指向别处。"""
    if mime.hasFormat(_WINDOWS_HTML):
        header = bytes(mime.data(_WINDOWS_HTML)).split(b"<", 1)[0]
        for line in header.splitlines():
            key, _, value = line.partition(b":")
            if key.lower() == b"sourceurl":
                url = web_url(value.decode("utf-8", errors="replace"))
                if url is not None:
                    return url.toString(QUrl.FullyEncoded)
    return ""


def accepts_project_drop(mime: QMimeData) -> bool:
    """悬停期间仅检查类型或地址，不解码图片、不发网络请求。"""
    return (mime.hasUrls() or mime.hasImage()
            or any(fmt.startswith("image/") for fmt in mime.formats())
            or (mime.hasHtml() and "<img" in mime.html().lower())
            or (mime.hasText() and (mime.text().lower().startswith("data:image/")
                                    or web_url(mime.text()) is not None)))


def web_image_from_mime(mime: QMimeData) -> WebImageDrop:
    page_url = _source_page_url(mime)
    urls = mime.urls()
    url = urls[0].toString(QUrl.FullyEncoded) if urls else mime.text().strip()
    if mime.hasHtml():
        html = _ImageHTML()
        html.feed(mime.html())
        if html.src:
            base = QUrl(page_url or url)
            if html.base:
                base = base.resolved(QUrl(html.base))
            url = base.resolved(QUrl(html.src)).toString(QUrl.FullyEncoded)
    for fmt in mime.formats():
        if fmt.startswith("image/"):
            encoded = bytes(mime.data(fmt))
            if encoded:
                return WebImageDrop(url, encoded, page_url=page_url)
    pixels = mime.imageData() if mime.hasImage() else None
    if isinstance(pixels, QPixmap):
        pixels = pixels.toImage()
    if isinstance(pixels, QImage) and not pixels.isNull():
        return WebImageDrop(url, pixels=pixels.copy(), page_url=page_url)
    return WebImageDrop(url, page_url=page_url)


def read_web_image(drop: WebImageDrop, cancelled: Callable[[], bool]) -> tuple[str, bytes]:
    """优先使用浏览器交付的数据，仅对 HTTP(S) 图片地址执行下载。"""
    def check_cancel() -> None:
        if cancelled():
            raise OperationCancelled()

    check_cancel()
    buffer = QBuffer()
    if drop.pixels is not None:
        buffer.open(QIODevice.WriteOnly)
        if not drop.pixels.save(buffer, "PNG"):
            raise ValueError("无法将拖入的图像保存为 PNG。")
        if buffer.size() > _MAX_BYTES:
            raise ValueError("图片超过 64 MiB。")
        check_cancel()
        return drop.name + ".png", bytes(buffer.data())

    data = drop.encoded
    if not data and drop.url.lower().startswith("data:image/"):
        header, _, payload = drop.url.partition(",")
        if len(payload) > 3 * _MAX_BYTES:
            raise ValueError("内嵌图片超过 64 MiB。")
        data = unquote_to_bytes(payload)
        if header.lower().endswith(";base64"):
            data = base64.b64decode(data, validate=True)
    elif not data:
        if not web_url(drop.url):
            raise ValueError("浏览器未提供图片内容或可下载的 HTTP(S) 地址。")
        with httpx.stream("GET", drop.url, follow_redirects=True, timeout=15) as response:
            response.raise_for_status()
            chunks = bytearray()
            for chunk in response.iter_bytes(64 * 1024):
                check_cancel()
                if len(chunks) + len(chunk) > _MAX_BYTES:
                    raise ValueError("下载的图片超过 64 MiB。")
                chunks.extend(chunk)
            data = bytes(chunks)
    check_cancel()
    if len(data) > _MAX_BYTES:
        raise ValueError("图片超过 64 MiB。")
    buffer.setData(data)
    buffer.open(QIODevice.ReadOnly)
    reader = QImageReader(buffer)
    fmt = bytes(reader.format()).decode("ascii")
    suffix = ".jpg" if fmt == "jpeg" else "." + fmt
    if suffix not in IMAGE_EXTS or reader.read().isNull():
        raise ValueError("未取得可读取的图片。该地址可能返回了网页或登录页面。")
    check_cancel()
    return drop.name + suffix, data


def store_web_image(repo: Repository, library: Library, project: Project, filename: str, data: bytes,
                    subfolder: str = "", *, file_note: str) -> None:
    """将图片加入指定项目，新项目随图片一同提交；失败时仅清理本次写入。"""
    target = library.root
    created = False
    stage = "准备目标项目"
    if repo.conn.in_transaction:
        raise RuntimeError("当前数据库事务尚未完成，请稍后重试。")
    try:
        with repo.conn:
            pid = project.id
            if pid is None:
                pid = repo.save_project(project, commit=False)
            else:
                repo.touch_project(pid, commit=False)
                if repo.get_project(pid) is None:
                    raise ValueError(f"目标项目 {pid} 已不存在。")
            stage = "写入仓储图片"
            folder = library.project_dir(pid)
            target = folder / unique_filename(folder, filename)
            with target.open("xb") as stream:
                created = True
                stream.write(data)
            stage = "登记图片并提交项目"
            repo.add_file(FileItem(project_id=pid, path=target.relative_to(library.root).as_posix(),
                                   is_relative=True, kind="image", subfolder=subfolder,
                                   label=file_note, ord=10_000), commit=False)
    except Exception as exc:
        details = f"文件：{filename}\n目标：{target}\n阶段：{stage}\n原因：{type(exc).__name__}: {exc}"
        if created:
            try:
                target.unlink()
            except OSError as cleanup:
                raise RuntimeError(f"{details}\n回滚清理失败，图片保留在 {target}："
                                   f"{type(cleanup).__name__}: {cleanup}") from exc
        raise RuntimeError(f"{details}\n本次导入已回滚。") from exc
