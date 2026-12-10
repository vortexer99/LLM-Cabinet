"""拖放支持：通过 viewport 事件过滤器实现，比 QListView/QTableWidget 子类更可靠。

两个 helper 类各自管理一个目标 view：
- ProjectViewDnD: 卡片墙；落在某张卡片上 → files_dropped_on_item(pid, paths)
- FilesTableDnD:  文件表；落在表内任意位置 → files_dropped(paths)

两者都同时在 view 自己 + view.viewport() 上装事件过滤器，因为不同 Qt 版本/不同视图，
DragEnter/Drop 事件的目标可能是 view 也可能是 viewport。
"""
from __future__ import annotations

import os

from PySide6.QtCore import QEvent, QMimeData, QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import QTreeWidget

from .web_image_drop import accepts_project_drop, web_image_from_mime

DEBUG = os.environ.get("LLMCABINET_DND_DEBUG") == "1"
PROJECT_IDS_MIME = "application/x-llmcabinet-project-ids"
FILE_PATH_ROLE = Qt.UserRole + 4


def _log(*args):
    if DEBUG:
        print("[DnD]", *args)


def extract_local_paths(mime) -> list[str]:
    if not mime.hasUrls():
        return []
    out: list[str] = []
    for url in mime.urls():
        if url.isLocalFile():
            out.append(url.toLocalFile())
    return out


def decode_project_ids(mime) -> list[int]:
    """从项目拖放 MIME 中解析项目 id，自动去重并忽略坏值。"""
    if not mime.hasFormat(PROJECT_IDS_MIME):
        return []
    raw = bytes(mime.data(PROJECT_IDS_MIME)).decode("utf-8", errors="ignore")
    ids: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        try:
            pid = int(part.strip())
        except ValueError:
            continue
        if pid > 0 and pid not in seen:
            ids.append(pid)
            seen.add(pid)
    return ids


class ProjectViewDnD(QObject):
    files_dropped_on_item = Signal(int, list)
    web_image_dropped = Signal(object, int)
    drag_hover_changed = Signal(object)  # int | None

    def __init__(self, view, role_id: int):
        super().__init__(view)
        self.view = view
        self.role_id = role_id
        self._hover_pid: int | None = None

        from PySide6.QtWidgets import QAbstractItemView
        view.setDragDropMode(QAbstractItemView.DragDrop)
        view.setAcceptDrops(True)
        view.viewport().setAcceptDrops(True)
        view.setDragEnabled(True)
        view.setDropIndicatorShown(False)

        view.installEventFilter(self)
        view.viewport().installEventFilter(self)

    def _pid_at_event(self, ev) -> int | None:
        try:
            pos = ev.position().toPoint()
        except AttributeError:
            pos = ev.pos()
        idx = self.view.indexAt(pos)
        if not idx.isValid():
            return None
        return idx.data(self.role_id)

    def _set_hover(self, pid):
        if pid != self._hover_pid:
            self._hover_pid = pid
            self.drag_hover_changed.emit(pid)

    def eventFilter(self, obj, ev):
        et = ev.type()
        if et not in (
            QEvent.DragEnter, QEvent.DragMove, QEvent.DragLeave, QEvent.Drop
        ):
            return False

        target = "view" if obj is self.view else "viewport"
        _log(f"proj/{target} {et}")

        if et == QEvent.DragEnter:
            if accepts_project_drop(ev.mimeData()):
                ev.acceptProposedAction()
            else:
                ev.ignore()
            return True

        if et == QEvent.DragMove:
            if not accepts_project_drop(ev.mimeData()):
                ev.ignore()
                return True
            pid = self._pid_at_event(ev)
            self._set_hover(pid)
            ev.acceptProposedAction()
            return True

        if et == QEvent.DragLeave:
            self._set_hover(None)
            return False

        if et == QEvent.Drop:
            if not accepts_project_drop(ev.mimeData()):
                ev.ignore()
                return True
            paths = extract_local_paths(ev.mimeData())
            pid = self._pid_at_event(ev)
            self._set_hover(None)
            _log(f"proj drop pid={pid} paths={len(paths)}")
            ev.acceptProposedAction()
            if pid is not None and paths:
                self.files_dropped_on_item.emit(int(pid), paths)
            elif pid is not None:
                self.web_image_dropped.emit(web_image_from_mime(ev.mimeData()), int(pid))
            # 落在空白区直接吞掉（不创建项目，用户应拖到下方 DropZone）
            return True

        return False


class ProjectFileTree(QTreeWidget):
    """树形和平铺共用的文件拖动源，外部接收本地文件 URL。"""

    def __init__(self) -> None:
        super().__init__()
        self.dragged_file_ids: list[int] = []

    def startDrag(self, supported_actions: Qt.DropAction) -> None:
        items = [item for item in self.selectedItems() if item.data(0, FILE_PATH_ROLE)]
        if not items:
            return
        paths = dict.fromkeys(item.data(0, FILE_PATH_ROLE) for item in items)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(path) for path in paths])
        drag = QDrag(self)
        drag.setMimeData(mime)
        # 内部移动按开始拖动时的记录 ID 处理；系统只获准复制，避免移走原文件。
        self.dragged_file_ids = [item.data(0, Qt.UserRole) for item in items]
        try:
            drag.exec(Qt.CopyAction)
        finally:
            self.dragged_file_ids = []
            drag.deleteLater()


class FilesTableDnD(QObject):
    files_dropped = Signal(list)
    web_image_dropped = Signal(object, str)
    files_moved = Signal(list, str, object, bool)  # file_ids, target_subfolder, target_file_id, before

    def __init__(self, table: ProjectFileTree):
        super().__init__(table)
        self.table = table
        from PySide6.QtWidgets import QAbstractItemView
        table.setDragDropMode(QAbstractItemView.DragDrop)
        table.setAcceptDrops(True)
        table.viewport().setAcceptDrops(True)
        table.setDragEnabled(True)
        table.setDefaultDropAction(Qt.CopyAction)
        table.setDropIndicatorShown(True)
        table.installEventFilter(self)
        table.viewport().installEventFilter(self)

    def _subfolder_for_item(self, item) -> str:
        if item is None:
            return ""
        fid = item.data(0, Qt.UserRole)
        if fid is not None and fid < 0:
            return item.data(0, Qt.UserRole + 1) or ""
        sf = item.data(0, Qt.UserRole + 2)
        if sf is not None:
            return sf or ""
        parent = item.parent()
        if parent is not None:
            return parent.data(0, Qt.UserRole + 1) or ""
        return ""

    def eventFilter(self, obj, ev):
        et = ev.type()
        if et not in (
            QEvent.DragEnter, QEvent.DragMove, QEvent.DragLeave, QEvent.Drop
        ):
            return False
        target = "table" if obj is self.table else "viewport"
        _log(f"files/{target} {et}")
        if et == QEvent.DragLeave:
            return False
        internal = ev.source() is self.table
        if et in (QEvent.DragEnter, QEvent.DragMove):
            if internal and self.table.dragged_file_ids:
                ev.setDropAction(Qt.CopyAction)
                ev.accept()
            elif not internal and accepts_project_drop(ev.mimeData()):
                ev.acceptProposedAction()
            else:
                ev.ignore()
            return True
        if et == QEvent.Drop:
            if not internal and accepts_project_drop(ev.mimeData()):
                paths = extract_local_paths(ev.mimeData())
                _log(f"files drop paths={len(paths)}")
                ev.acceptProposedAction()
                if paths:
                    self.files_dropped.emit(paths)
                else:
                    item = self.table.itemAt(ev.position().toPoint())
                    self.web_image_dropped.emit(web_image_from_mime(ev.mimeData()), self._subfolder_for_item(item))
                return True

            if not internal or not self.table.dragged_file_ids:
                ev.ignore()
                return True
            try:
                pos = ev.position().toPoint()
            except AttributeError:
                pos = ev.pos()
            target = self.table.itemAt(pos)
            target_fid = None
            before = False
            target_subfolder = self._subfolder_for_item(target)
            if target is not None:
                fid = target.data(0, Qt.UserRole)
                if fid is not None and fid > 0:
                    target_fid = int(fid)
                    rect = self.table.visualItemRect(target)
                    before = pos.y() < rect.center().y()
            file_ids = self.table.dragged_file_ids
            _log(
                "files move",
                f"ids={file_ids}",
                f"target_sf={target_subfolder!r}",
                f"target_fid={target_fid}",
                f"before={before}",
            )
            ev.setDropAction(Qt.CopyAction)
            ev.accept()
            self.files_moved.emit(file_ids, target_subfolder, target_fid, before)
            return True
        return False

