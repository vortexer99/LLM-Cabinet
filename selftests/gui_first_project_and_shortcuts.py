"""空库创建入口和按焦点分派的 F2。全部使用显式临时库及自造文件。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QInputDialog, QLineEdit, QPushButton, QToolBar

from app.models import FileItem, Project
from app.ui.project_dialog import ProjectDialog
from selftests.gui_main_window_regressions import _app, _close_window, _find_file_tree_item, _window


class FirstProjectAndShortcutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _app()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.win, self.repo = _window(self.root)
        self.addCleanup(self.repo.conn.close)
        self.addCleanup(_close_window, self.win)
        self.win.activateWindow()
        self.app.processEvents()

    def click_empty_action(self, text: str) -> None:
        button = next(b for b in self.win.empty_library_panel.findChildren(QPushButton) if b.text() == text)
        self.assertTrue(button.isVisible())
        QTest.mouseClick(button, Qt.LeftButton)

    def test_toolbar_creates_first_project(self) -> None:
        source = self.root / "first.txt"
        source.write_text("样本", encoding="utf-8")
        self.win.first_run_banner.hide()
        toolbar = self.win.findChild(QToolBar)
        add = next(a for a in toolbar.actions() if a.shortcut().toString() == "Ctrl+I")
        with patch.object(QFileDialog, "getOpenFileNames", return_value=([str(source)], "")), patch.object(
            QInputDialog, "getText", return_value=("第一份资料", True)
        ), patch.object(self.win, "_ask_storage_for_import", return_value=("link", "样本说明")):
            add.trigger()
        project = self.repo.get_project(self.win._current_project_id)
        self.assertEqual(project.title, "第一份资料")
        file, = self.repo.list_files(project.id)
        self.assertEqual((Path(file.path), file.label), (source, "样本说明"))
        self.assertFalse(self.win.empty_library_panel.isVisible())

    def test_empty_panel_paths(self) -> None:
        with patch.object(QFileDialog, "getOpenFileNames", return_value=([], "")):
            self.click_empty_action("选择文件…")
        with patch.object(ProjectDialog, "exec", return_value=ProjectDialog.Rejected) as edit:
            self.click_empty_action("创建空项目…")
            edit.assert_called_once()
        folder = self.root / "第一份资料"
        folder.mkdir()
        (folder / "note.txt").write_text("测试", encoding="utf-8")
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(folder)), patch.object(
            QInputDialog, "getText", return_value=("", True)
        ), patch.object(self.win, "_ask_storage_for_import", side_effect=[(None, None), ("copy", None)]):
            self.click_empty_action("选择文件夹…")
            self.assertEqual(self.repo.count_projects_total(), 0)
            self.click_empty_action("选择文件夹…")
        project = self.repo.get_project(self.win._current_project_id)
        self.assertEqual(project.title, folder.name)
        self.assertEqual(project.storage_mode, "copy")
        file, = self.repo.list_files(project.id)
        self.assertEqual(file.subfolder, folder.name)
        self.assertEqual(self.win._resolve(file).read_text(encoding="utf-8"), "测试")

    def test_shortcuts_follow_focus(self) -> None:
        source = self.root / "original.txt"
        source.touch()
        pid = self.repo.save_project(Project(title="快捷键测试"))
        fid = self.repo.add_file(FileItem(project_id=pid, path=str(source), subfolder="示例"))
        self.win.refresh_projects()
        with patch.object(ProjectDialog, "exec", return_value=ProjectDialog.Rejected) as edit:
            for mode, view in (("grid", self.win.proj_view), ("list", self.win.proj_table)):
                self.win._set_view_mode(mode)
                view.setFocus()
                QTest.keyClick(view, Qt.Key_F2)
            self.assertEqual(edit.call_count, 2)
            self.win.search_box.setFocus()
            QTest.keyClick(self.win.search_box, Qt.Key_F2)
            self.assertEqual(edit.call_count, 2)

        tree = self.win.tbl_files
        item = _find_file_tree_item(self.win, fid)
        tree.expandAll()
        tree.setCurrentItem(item)
        tree.setFocus()
        QTest.keyClick(tree, Qt.Key_F2)
        editor = self.app.focusWidget()
        self.assertIsInstance(editor, QLineEdit)
        editor.setText("新的说明")
        QTest.keyClick(editor, Qt.Key_Return)
        self.app.processEvents()
        self.assertEqual(self.repo.get_file(fid).label, "新的说明")
        self.assertTrue(source.is_file())
        tree.setCurrentItem(item.parent())
        tree.setFocus()
        with patch.object(QInputDialog, "getText", return_value=("新目录", True)):
            QTest.keyClick(tree, Qt.Key_F2)
        self.assertEqual(self.repo.get_file(fid).subfolder, "新目录")

        self.win._set_files_view_mode("flat", pid)
        tree.setColumnHidden(1, True)
        tree.setCurrentItem(_find_file_tree_item(self.win, fid))
        tree.setFocus()
        with patch.object(QInputDialog, "getText", return_value=("隐藏列说明", True)):
            QTest.keyClick(tree, Qt.Key_F2)
        self.assertEqual(self.repo.get_file(fid).label, "隐藏列说明")
        tree.setCurrentItem(_find_file_tree_item(self.win, fid))
        with patch.object(QInputDialog, "getText", return_value=("renamed.txt", True)):
            QTest.keyClick(tree, Qt.Key_F2, Qt.ShiftModifier)
        self.assertTrue((self.root / "renamed.txt").is_file())
        self.assertEqual(self.repo.get_file(fid).label, "隐藏列说明")


if __name__ == "__main__":
    unittest.main()
