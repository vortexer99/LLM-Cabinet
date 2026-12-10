"""网页图片拖放回归：仅使用显式临时库、合成图片及本地 HTTP 服务。"""
from __future__ import annotations

import base64
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
from threading import Thread
import time
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QBuffer, QIODevice, QMimeData, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QImage
from PySide6.QtWidgets import QProgressDialog, QPushButton, QWidget

from app.import_preferences import IMPORT_AUTO_COVER_KEY
from app.models import Project
from app.ui.web_image_drop import WebImageDrop, read_web_image
from app.utils import OperationCancelled
from selftests.gui_main_window_regressions import _app, _close_window, _find_file_tree_item, _window


def main(root: Path) -> None:
    app = _app()
    win, repo = _window(root)
    repo.set_setting(IMPORT_AUTO_COVER_KEY, "1")
    image = QImage(3, 2, QImage.Format_RGB32)
    image.fill(Qt.green)
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    assert image.save(buffer, "PNG")
    png = bytes(buffer.data())
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(png if self.path == "/art" else b"<html>login</html>")

        def log_message(self, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"

    def drag(mime: QMimeData, target: QWidget | None = None, point: QPointF | None = None) -> None:
        if target is None:
            target = win.drop_zone
        if point is None:
            point = QPointF(2, 2)
        args = (Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        app.sendEvent(win, QDragEnterEvent(point, *args))
        assert win.drop_zone.isVisible()
        app.sendEvent(target, QDragEnterEvent(point, *args))
        event = QDropEvent(point, *args)
        app.sendEvent(target, event)
        assert event.isAccepted()
        until = time.monotonic() + 10
        while win._drop_busy and time.monotonic() < until:
            app.processEvents()
            time.sleep(0.01)
        assert not win._drop_busy

    def verify_image(title: str, expected_note: str) -> None:
        project = repo.get_project(win._current_project_id)
        assert project and project.title == title, (title, win.statusBar().currentMessage())
        file, = repo.list_files(project.id)
        assert file.label == expected_note
        assert _find_file_tree_item(win, file.id).text(1) == expected_note
        assert file.is_relative and file.kind == "image" and project.cover_file_id == file.id
        path = win.library.resolve(file.path, True)
        assert path.suffix == ".png" and QImage(str(path)) == image

    try:
        remote = QMimeData()
        remote.setUrls([QUrl(url + "/art")])
        linked = QMimeData()
        linked.setUrls([QUrl(url + "/page")])
        linked.setHtml('<a href="/page"><img src="/art"></a>')
        page_url = url + "/gallery?id=7"
        linked.setData('application/x-qt-windows-mime;value="HTML Format"',
                       f"Version:1.0\r\nSourceURL:{page_url}\r\n<html>".encode())
        bitmap = QMimeData()
        bitmap.setImageData(image)
        encoded = QMimeData()
        encoded.setData("image/png", png)
        # 浏览器已提供图片内容，只用网址取名，测试不访问外部站点。
        named_url = "https://images.example.invalid/data/0123456789abcdef.png?f=SD260.png"
        encoded.setUrls([QUrl(named_url)])
        for query, expected in [("f=%E7%94%BB%20A.jpg", "画 A"), ("f=webp", "art"),
                                ("f=..%2Fother.png", "art")]:
            assert WebImageDrop(url + "/art.png?" + query).name == expected
        inline = QMimeData()
        inline.setHtml('<img src="data:image/png;base64,' + base64.b64encode(png).decode() + '">')
        linked_note = f"来源网页：{page_url} ｜ 图片地址：{url}/art"
        no_url_note = "来源：浏览器拖入（未提供网址）"
        for title, mime, note in [("网址", remote, f"图片地址：{url}/art"),
                                  ("链接中的图片", linked, linked_note), ("位图", bitmap, no_url_note),
                                  ("内嵌图片", inline, no_url_note), ("图片文件数据", encoded, f"图片地址：{named_url}")]:
            with patch("app.ui.mw_dnd.QInputDialog.getText", return_value=(title, True)) as prompt:
                drag(mime)
                verify_image(title, note)
                if mime is encoded:
                    assert prompt.call_args.kwargs["text"] == "SD260"
                    file, = repo.list_files(win._current_project_id)
                    assert Path(file.path).name == "SD260.png"
        assert requests == ["/art", "/art"]

        def cancel_download() -> None:
            dialog = next(d for d in win.findChildren(QProgressDialog) if d.isVisible())
            dialog.findChild(QPushButton).click()

        with patch("app.ui.mw_dnd.QInputDialog.getText", return_value=("取消下载", True)):
            QTimer.singleShot(0, cancel_download)
            drag(remote)
            assert "已取消" in win.statusBar().currentMessage()
        previous_requests = list(requests)
        with patch("app.ui.mw_dnd.QInputDialog.getText", return_value=("", False)):
            drag(remote)
        assert requests == previous_requests
        bad = QMimeData()
        bad.setText(url + "/login")
        with patch("app.ui.mw_dnd.QInputDialog.getText", return_value=("坏图片", True)), \
                patch("app.ui.mw_dnd.warn") as warning:
            drag(bad)
            assert "/login" in warning.call_args.kwargs["detailed"]
        with patch("app.ui.mw_dnd.QInputDialog.getText", return_value=("入库失败", True)), \
                patch.object(repo, "add_file", side_effect=OSError("模拟登记失败")), \
                patch("app.ui.mw_dnd.warn") as warning:
            drag(bitmap)
            assert "模拟登记失败" in warning.call_args.kwargs["detailed"]
        assert repo.conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 5
        assert len(list(win.library.root.rglob("*.png"))) == 5
        try:
            read_web_image(WebImageDrop(url + "/art"), lambda: True)
        except OperationCancelled:
            assert requests == previous_requests + ["/login"]
        else:
            raise AssertionError("取消后仍继续读取图片")
        local = QMimeData()
        path = root / "local.png"
        assert image.save(str(path))
        local.setUrls([QUrl.fromLocalFile(str(path))])
        with patch("app.ui.mw_dnd.QInputDialog.getText", return_value=("本地图片", True)), \
                patch.object(win, "_ask_storage_for_import", return_value=("link", "")):
            drag(local)
            file, = repo.list_files(win._current_project_id)
            assert not file.is_relative and Path(file.path) == path
            assert file.label == ""

        # 先选中另一个项目，再拖向目标卡片或表格行。已有项目直接追加图片。
        other = win._current_project_id
        pid = repo.save_project(Project(title="网页素材"))
        win.refresh_projects()
        with patch("app.ui.mw_dnd.QInputDialog.getText") as title_dialog:
            for mode, view in (("grid", win.proj_view), ("list", win.proj_table)):
                win._select_project_by_id(other)
                win._set_view_mode(mode)
                index = win.proj_model.index_of_id(pid)
                view.scrollTo(index)
                app.processEvents()
                drag(linked, view.viewport(), QPointF(view.visualRect(index).center()))
                assert win._current_project_id == pid
            files = repo.list_files(pid)
            assert len(files) == 2 and files[0].path != files[1].path
            assert all(file.label == linked_note for file in files)
            assert len(repo.list_files(other)) == 1
            assert repo.get_project(pid).cover_file_id is None

            tree = win.tbl_files
            win._save_explicit_subfolders(pid, {"素材"})
            win._set_files_view_mode("tree", pid)
            win._show_project(repo.get_project(pid))
            folder, = tree.findItems("素材", Qt.MatchContains, 0)
            drag(bitmap, tree.viewport(), QPointF(tree.visualItemRect(folder).center()))
            added = repo.list_files(pid)[-1]
            assert added.subfolder == "素材" and added.is_relative
            assert added.label == no_url_note
            win._set_files_view_mode("flat", pid)
            row = _find_file_tree_item(win, added.id)
            drag(encoded, tree.viewport(), QPointF(tree.visualItemRect(row).center()))
            assert repo.list_files(pid)[-1].subfolder == "素材"
            assert Path(repo.list_files(pid)[-1].path).name == "SD260.png"
            assert repo.list_files(pid)[-1].label == f"图片地址：{named_url}"
            target_files = {f.path for f in repo.list_files(pid)}
            assert len(target_files) == 4
            for name in target_files:
                assert QImage(str(win.library.resolve(name, True))) == image

            with patch.object(repo, "add_file", side_effect=OSError("追加失败")), \
                    patch("app.ui.mw_dnd.warn") as warning:
                drag(bitmap, tree.viewport())
                assert "追加失败" in warning.call_args.kwargs["detailed"]
            QTimer.singleShot(0, cancel_download)
            drag(remote, tree.viewport())
            assert {f.path for f in repo.list_files(pid)} == target_files
            assert len(list(win.library.project_dir(pid).iterdir())) == 4
            assert repo.get_project(pid).storage_mode == "link"
            assert repo.conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 7
            title_dialog.assert_not_called()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        _close_window(win)
        repo.conn.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        main(Path(tmp))
    print("网页图片拖放、新建与追加项目文件、取消与失败回滚验证通过")
