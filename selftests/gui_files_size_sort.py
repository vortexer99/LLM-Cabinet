"""文件大小排序：真实表头、临时数据库与自造物理文件，不读取用户库。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem

from app.models import FileItem, Project
from app.ui.file_sorting import RAW_NAME_ROLE
from selftests._common import T
from selftests.gui_files_header_sorting import _click, _select
from selftests.gui_main_window_regressions import _app, _close_window, _window


def children(parent: QTreeWidget | QTreeWidgetItem) -> list[QTreeWidgetItem]:
    if isinstance(parent, QTreeWidget):
        return [parent.topLevelItem(i) for i in range(parent.topLevelItemCount())]
    return [parent.child(i) for i in range(parent.childCount())]


def run(root: Path, t: T) -> None:
    win, repo = _window(root)
    try:
        pid = repo.save_project(Project(title="大小排序测试"))
        sizes: dict[int, int | None] = {}
        folders: dict[str, list[int]] = {}
        names: dict[int, str] = {}
        # 包括零字节、跨单位、同显示数值但实际不同的尺寸和两种未知情况。
        samples = [("b-2mb", 2 * 1024**2, False), ("a-900kb", 900 * 1024, False),
                   ("c-10kb", 10 * 1024, False), ("d-900b", 900, False),
                   ("e-zero", 0, False), ("f-2mb-plus", 2 * 1024**2 + 1, False),
                   ("g-missing", None, True), ("h-unknown", None, False)]
        for index, folder in enumerate(("", "目录2", "目录2/深层")):
            folders[folder] = []
            for name, size, missing in samples:
                path = root / "files" / folder / f"{index}-{name}.dat"
                if size is not None:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("wb") as stream:
                        stream.truncate(size)
                file_id = repo.add_file(FileItem(project_id=pid, path=str(path),
                    subfolder=folder, missing=missing, kind="other"))
                sizes[file_id] = size
                names[file_id] = path.name
                folders[folder].append(file_id)
        win.refresh_projects()
        _select(win, pid)

        def expected(ids: list[int], descending: bool) -> list[int]:
            return sorted(ids, key=lambda fid: (sizes[fid] is None,
                -(sizes[fid] or 0) if descending else (sizes[fid] or 0), names[fid]))

        def assert_tree(descending: bool) -> None:
            def visit(parent, folder: str) -> None:
                nodes = children(parent)
                dirs = [item for item in nodes if item.data(0, Qt.UserRole) == -1]
                files = [item for item in nodes if item.data(0, Qt.UserRole) != -1]
                t.assert_eq(f"树形{folder or '顶层'}大小{'降' if descending else '升'}序",
                    [item.data(0, Qt.UserRole) for item in files], expected(folders[folder], descending))
                t.assert_eq(f"树形{folder or '顶层'}目录始终在前", nodes[:len(dirs)], dirs)
                for directory in dirs:
                    visit(directory, directory.data(0, Qt.UserRole + 1))
            visit(win.tbl_files, "")

        _click(win, 3, t, "树形大小升序")
        assert_tree(False)
        _click(win, 3, t, "树形大小降序")
        assert_tree(True)
        # 重选项目必须通过落库的大小排序偏好恢复结果。
        _select(win, pid)
        assert_tree(True)
        QTest.mouseClick(win._btn_view_mode, Qt.LeftButton)
        _app().processEvents()
        t.assert_eq("进入真实平铺视图", win._files_view_mode, "flat")
        _click(win, 3, t, "平铺大小升序")
        if win.tbl_files.header().sortIndicatorOrder() != Qt.AscendingOrder:
            _click(win, 3, t, "平铺切换大小升序")
        t.assert_eq("平铺跨单位和精确字节升序，未知末尾",
            [item.data(0, Qt.UserRole) for item in children(win.tbl_files)], expected(list(sizes), False))
        _click(win, 3, t, "平铺大小降序")
        t.assert_eq("平铺跨单位和精确字节降序，未知末尾",
            [item.data(0, Qt.UserRole) for item in children(win.tbl_files)], expected(list(sizes), True))
        _select(win, pid)
        t.assert_eq("平铺重选恢复大小降序",
            [item.data(0, Qt.UserRole) for item in children(win.tbl_files)], expected(list(sizes), True))
        t.assert_true("缺失与未知大小仍显示破折号", all(item.text(3) == "—"
            for item in children(win.tbl_files) if sizes[item.data(0, Qt.UserRole)] is None))
    finally:
        _close_window(win)
        repo.conn.close()


if __name__ == "__main__":
    _app()
    checks = T()
    with tempfile.TemporaryDirectory(prefix="cabinet-file-size-sort-") as directory:
        run(Path(directory), checks)
    raise SystemExit(0 if checks.report() else 1)
