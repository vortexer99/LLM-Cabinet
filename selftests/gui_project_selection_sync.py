"""项目选区与详情同步：显式临时库、真实鼠标/快捷键，不读取用户库。"""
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
from PySide6.QtWidgets import QToolBar

from app.models import FileItem, Project
from selftests._common import T
from selftests.gui_main_window_regressions import _app, _close_window, _window


def run(root: Path, t: T) -> None:
    app = _app()
    win, repo = _window(root)
    try:
        ids = []
        for i in range(3):
            pid = repo.save_project(Project(title=f"项目{i}"))
            path = root / f"project_{i}.txt"
            path.write_text(f"项目{i}的独立文件", encoding="utf-8")
            repo.add_file(FileItem(project_id=pid, path=str(path), kind="other"))
            ids.append(pid)
        win.refresh_projects()
        win.activateWindow()
        app.processEvents()

        def switch(mode: str) -> None:
            QTest.mouseClick(win.btn_view_grid if mode == "grid" else win.btn_view_list, Qt.LeftButton)
            app.processEvents()

        def click(pid: int, ctrl: bool = False) -> None:
            view = win.proj_view if win.view_stack.currentIndex() == 0 else win.proj_table
            index = win.proj_model.index_of_id(pid)
            view.scrollTo(index)
            app.processEvents()
            point = view.visualRect(index).center()
            t.assert_true("项目点击坐标在视口内", view.viewport().rect().contains(point))
            QTest.mouseClick(view.viewport(), Qt.LeftButton,
                Qt.ControlModifier if ctrl else Qt.NoModifier, point)
            app.processEvents()

        def empty(label: str) -> None:
            t.assert_eq(label + "选区为空", win._selected_project_ids(), [])
            t.assert_eq(label + "无操作目标", win._current_project_id, None)
            t.assert_eq(label + "详情显示未选择", win.lbl_meta_title.text(), "（未选择项目）")
            t.assert_eq(label + "清空文件列表", win.tbl_files.topLevelItemCount(), 0)
            t.assert_true(label + "隐藏批量面板", not win._batch_panel.isVisible())

        for mode in ("grid", "list"):
            switch(mode)
            click(ids[0])
            t.assert_eq(mode + "单选详情", win._current_project_id, ids[0])
            click(ids[1], True)
            t.assert_eq(mode + "真实Ctrl多选", set(win._selected_project_ids()), set(ids[:2]))
            t.assert_eq(mode + "多选不保留单项目目标", win._current_project_id, None)
            t.assert_true(mode + "显示批量面板", win._batch_panel.isVisible())
            click(ids[1], True)
            t.assert_eq(mode + "取消当前项剩单选", win._selected_project_ids(), [ids[0]])
            t.assert_eq(mode + "详情跟随剩余选中项", win._current_project_id, ids[0])
            t.assert_eq(mode + "详情标题跟随剩余选中项", win.lbl_meta_title.text(), "项目0")
            click(ids[0], True)
            empty(mode + "取消最后一项")

            view = win.proj_view if mode == "grid" else win.proj_table
            with patch("app.ui.mw_projects.ProjectDialog") as dialog, \
                    patch("app.ui.mw_files.QFileDialog.getOpenFileNames", return_value=([], "")) as picker, \
                    patch("app.ui.mw_files.info"), \
                    patch.object(win, "refresh_projects"):
                dialog.Accepted = 1
                dialog.return_value.exec.return_value = 0
                toolbar = win.findChildren(QToolBar)[0]
                action = next(a for a in toolbar.actions() if "编辑项目" in a.text())
                QTest.mouseClick(toolbar.widgetForAction(action), Qt.LeftButton)
                view.setFocus()
                app.processEvents()
                QTest.keyClick(view, Qt.Key_F2)
                QTest.keyClick(view, Qt.Key_I, Qt.ControlModifier)
                app.processEvents()
                t.assert_eq(mode + "空选区工具栏及F2不编辑旧项目", dialog.call_count, 0)
                t.assert_eq(mode + "空选区CtrlI不向旧项目添加文件", picker.call_count, 0)

            switch("list" if mode == "grid" else "grid")
            empty(mode + "空选区切换视图")

        switch("grid")
        click(ids[0])
        with patch.object(win, "_show_project", wraps=win._show_project) as show:
            switch("list")
            t.assert_eq("切换列表保留单选", win._selected_project_ids(), [ids[0]])
            t.assert_eq("切换列表补齐整行选区", len(win.proj_table.selectionModel().selectedIndexes()),
                win.proj_model.columnCount())
            t.assert_eq("切换视图不重建详情预览", show.call_count, 0)
        click(ids[0], True)
        empty("网格单选切列表后一次Ctrl取消")
    finally:
        _close_window(win)
        repo.conn.close()


if __name__ == "__main__":
    _app()
    checks = T()
    with tempfile.TemporaryDirectory(prefix="cabinet-project-selection-") as directory:
        run(Path(directory), checks)
    raise SystemExit(0 if checks.report() else 1)
