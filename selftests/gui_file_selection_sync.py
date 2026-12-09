"""文件选区与操作目标同步：真实鼠标/快捷键，显式临时库和自造文件。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from app.models import FileItem, Project
from selftests._common import T
from selftests.gui_main_window_regressions import _app, _close_window, _find_file_tree_item, _window


def run(root: Path, t: T) -> None:
    app = _app()
    win, repo = _window(root)
    try:
        pid = repo.save_project(Project(title="文件选区测试"))
        ids, paths = [], {}
        for name, folder in (("file1.txt", ""), ("file2.txt", ""), ("file3.txt", "目录")):
            path = root / "source" / folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("仅临时测试文件", encoding="utf-8")
            fid = repo.add_file(FileItem(project_id=pid, path=str(path), subfolder=folder, kind="other"))
            ids.append(fid)
            paths[fid] = str(path)
        win.refresh_projects()
        win.activateWindow()
        app.processEvents()

        def click(item, ctrl: bool = False) -> None:
            win.tbl_files.scrollToItem(item)
            app.processEvents()
            point = win.tbl_files.visualRect(win.tbl_files.indexFromItem(item, 0)).center()
            t.assert_true("文件点击坐标在视口内", win.tbl_files.viewport().rect().contains(point))
            QTest.mouseClick(win.tbl_files.viewport(), Qt.LeftButton,
                Qt.ControlModifier if ctrl else Qt.NoModifier, point)
            app.processEvents()

        def file_click(fid: int, ctrl: bool = False) -> None:
            click(_find_file_tree_item(win, fid), ctrl)

        def buttons() -> None:
            for label in ("打开", "定位"):
                button = next(b for b in win._files_panel.findChildren(QPushButton) if label in b.text())
                QTest.mouseClick(button, Qt.LeftButton)
            win.tbl_files.setFocus()
            app.processEvents()
            QTest.keyClick(win.tbl_files, Qt.Key_F2, Qt.ShiftModifier)
            app.processEvents()

        with patch.object(win.preview, "show_file") as preview, \
                patch("app.ui.mw_files.open_with_default_app") as opened, \
                patch("app.ui.mw_files.reveal_in_explorer") as revealed, \
                patch("PySide6.QtWidgets.QInputDialog.getText", return_value=("", False)) as rename:
            for mode in ("tree", "flat"):
                if win._files_view_mode != mode:
                    QTest.mouseClick(win._btn_view_mode, Qt.LeftButton)
                    app.processEvents()
                preview.reset_mock()
                file_click(ids[0])
                t.assert_eq(mode + "单次鼠标选择只加载一次预览", preview.call_count, 1)
                t.assert_eq(mode + "选中文件可作为操作目标", win._current_file_row_id(), ids[0])
                preview.reset_mock()
                file_click(ids[0], True)
                t.assert_eq(mode + "Ctrl取消最后文件清空选区", win._selected_file_ids(), [])
                t.assert_eq(mode + "空选区无文件操作目标", win._current_file_row_id(), None)
                t.assert_eq(mode + "空选区清空预览上下文目标", win._current_file_id, None)
                t.assert_eq(mode + "取消选择只清空一次预览", preview.call_count, 1)
                t.assert_eq(mode + "取消选择不重载旧文件", preview.call_args.args, (None,))
                opened.reset_mock()
                revealed.reset_mock()
                rename.reset_mock()
                buttons()
                t.assert_eq(mode + "空选区打开不启动旧文件", opened.call_count, 0)
                t.assert_eq(mode + "空选区定位不显示旧文件", revealed.call_count, 0)
                t.assert_eq(mode + "空选区ShiftF2不重命名旧文件", rename.call_count, 0)

                # 空选区导航从实际显示顺序第一项开始，仍只加载一次。
                first = win._preview_file_items()[0].data(0, Qt.UserRole)
                preview.reset_mock()
                QTest.mouseClick(win.preview._btn_next, Qt.LeftButton)
                app.processEvents()
                t.assert_eq(mode + "空选区下一个从首文件开始", win._current_file_row_id(), first)
                t.assert_eq(mode + "翻页只加载一次预览", preview.call_count, 1)

                # 多选时按 current 文件定位，不能改成 selectedItems 的首项。
                file_click(ids[0])
                preview.reset_mock()
                file_click(ids[1], True)
                t.assert_eq(mode + "多选保留当前文件操作目标", win._current_file_row_id(), ids[1])
                t.assert_eq(mode + "添加多选只预览当前文件一次", preview.call_count, 1)
                t.assert_eq(mode + "当前预览路径对应多选当前文件", preview.call_args.args, (paths[ids[1]],))
                preview.reset_mock()
                QTest.mouseClick(win.preview._btn_previous, Qt.LeftButton)
                app.processEvents()
                t.assert_eq(mode + "多选按当前文件前往上一项", win._current_file_row_id(), ids[0])
                t.assert_eq(mode + "多选导航收束为目标单选", win._selected_file_ids(), [ids[0]])
                t.assert_eq(mode + "多选导航仍只预览一次", preview.call_count, 1)

                if mode == "tree":
                    directory = _find_file_tree_item(win, ids[2]).parent()
                    click(directory)
                    t.assert_eq("目录节点无文件操作目标", win._current_file_row_id(), None)
                    opened.reset_mock()
                    revealed.reset_mock()
                    rename.reset_mock()
                    buttons()
                    t.assert_eq("目录打开不沿用旧文件", opened.call_count, 0)
                    t.assert_eq("目录定位不沿用旧文件", revealed.call_count, 0)
                    t.assert_eq("目录ShiftF2不重命名旧文件", rename.call_count, 0)
                    t.assert_eq("选中目录作为添加文件目标", win._selected_tree_subfolder(), "目录")
                    click(directory, True)
                    t.assert_eq("取消目录选择后不遗留添加目标", win._selected_tree_subfolder(), "")
                    QTest.keyClick(win.tbl_files, Qt.Key_F2)
                    app.processEvents()
                    t.assert_eq("取消目录后F2不重命名幽灵目录", rename.call_count, 0)
    finally:
        _close_window(win)
        repo.conn.close()


if __name__ == "__main__":
    _app()
    checks = T()
    with tempfile.TemporaryDirectory(prefix="cabinet-file-selection-") as directory:
        run(Path(directory), checks)
    raise SystemExit(0 if checks.report() else 1)
