"""文件表编辑交互回归：显式临时库、自造文件和真实 Qt 双击。"""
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
from PySide6.QtWidgets import QAbstractItemView, QInputDialog, QLineEdit

from app.models import FileItem, Project
from selftests.gui_main_window_regressions import _app, _close_window, _find_file_tree_item, _window


class FileLabelEditingTests(unittest.TestCase):
    """树形和平铺均只能直接编辑说明，不改变原文件及其余单元格。"""

    def setUp(self) -> None:
        self.app = _app()
        directory = tempfile.TemporaryDirectory(prefix="cabinet_file_edit_")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.win, self.repo = _window(self.root)
        self.addCleanup(self.repo.conn.close)
        self.addCleanup(_close_window, self.win)
        self.source = self.root / "sample.txt"
        self.source.write_text("合成文件内容", encoding="utf-8")
        self.pid = self.repo.save_project(Project(title="说明编辑测试"))
        self.fid = self.repo.add_file(FileItem(
            project_id=self.pid, path=str(self.source), label="原说明", subfolder="示例",
        ))
        self.win.refresh_projects()
        self.win._select_project_by_id(self.pid)
        self.win.activateWindow()
        self.app.processEvents()

    def select_mode(self, mode: str):
        self.win._set_files_view_mode(mode, self.pid)
        tree = self.win.tbl_files
        tree.expandAll()
        for col in range(tree.columnCount()):
            tree.setColumnHidden(col, False)
            tree.setColumnWidth(col, 110)
        self.app.processEvents()
        item = _find_file_tree_item(self.win, self.fid)
        self.assertIsNotNone(item)
        tree.setCurrentItem(item)
        tree.setFocus()
        return item

    def double_click(self, item, column: int) -> None:
        tree = self.win.tbl_files
        index = tree.indexFromItem(item, column)
        tree.scrollTo(index)
        self.app.processEvents()
        point = tree.visualRect(index).center()
        self.assertTrue(tree.viewport().rect().contains(point))
        QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier, point)
        QTest.mouseDClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier, point)
        self.app.processEvents()

    def test_double_click_label_edits_in_both_modes(self) -> None:
        for mode in ("tree", "flat"):
            with self.subTest(mode=mode):
                item = self.select_mode(mode)
                self.double_click(item, 1)
                self.assertEqual(self.win.tbl_files.state(), QAbstractItemView.EditingState)
                editor = self.app.focusWidget()
                self.assertIsInstance(editor, QLineEdit)
                editor.setText(f"{mode} 新说明")
                QTest.keyClick(editor, Qt.Key_Return)
                self.app.processEvents()
                self.assertEqual(self.repo.get_file(self.fid).label, f"{mode} 新说明")
                self.assertEqual(self.source.read_text(encoding="utf-8"), "合成文件内容")

    def test_other_columns_stay_readonly_and_name_still_opens(self) -> None:
        for mode in ("tree", "flat"):
            item = self.select_mode(mode)
            original = [item.text(col) for col in range(self.win.tbl_files.columnCount())]
            for col in (0, 2, 3, 4, 5):
                with self.subTest(mode=mode, column=col), patch.object(self.win, "action_open_current_file") as open_file:
                    self.double_click(item, col)
                    self.assertNotEqual(self.win.tbl_files.state(), QAbstractItemView.EditingState)
                    self.assertEqual([item.text(c) for c in range(len(original))], original)
                    if col == 0:
                        open_file.assert_called_once()
                    else:
                        open_file.assert_not_called()

    def test_readonly_restore_keeps_size_date_and_storage_columns(self) -> None:
        for mode in ("tree", "flat"):
            item = self.select_mode(mode)
            for col in (0, 2, 3, 4, 5):
                with self.subTest(mode=mode, column=col):
                    expected = item.text(col)
                    item.setText(col, "不应保留的编辑")
                    self.assertEqual(item.text(col), expected)
            self.assertEqual(self.repo.get_file(self.fid).label, "原说明")

    def test_f2_edits_label_and_hidden_label_uses_dialog(self) -> None:
        for mode in ("tree", "flat"):
            with self.subTest(mode=mode):
                item = self.select_mode(mode)
                self.win.tbl_files.setCurrentItem(item, 3)
                QTest.keyClick(self.win.tbl_files, Qt.Key_F2)
                editor = self.app.focusWidget()
                self.assertIsInstance(editor, QLineEdit)
                editor.setText(f"{mode} F2 说明")
                QTest.keyClick(editor, Qt.Key_Return)
                self.app.processEvents()
                self.assertEqual(self.repo.get_file(self.fid).label, f"{mode} F2 说明")
                self.win.tbl_files.setColumnHidden(1, True)
                self.win.tbl_files.setFocus()
                with patch.object(QInputDialog, "getText", return_value=(f"{mode} 隐藏说明", True)) as dialog:
                    QTest.keyClick(self.win.tbl_files, Qt.Key_F2)
                    dialog.assert_called_once()
                self.assertEqual(self.repo.get_file(self.fid).label, f"{mode} 隐藏说明")

    def test_switch_file_view_preserves_selection_and_playback(self) -> None:
        self.select_mode("tree")
        with patch.object(self.win.preview, "show_file") as load_preview:
            for expected in ("flat", "tree"):
                self.win._btn_view_mode.click()
                self.assertEqual(self.win._files_view_mode, expected)
                self.assertEqual(self.win._selected_file_ids(), [self.fid])
                self.assertEqual(self.win._current_file_row_id(), self.fid)
                item = _find_file_tree_item(self.win, self.fid)
                self.assertTrue(self.win.tbl_files.visualItemRect(item).isValid())
                load_preview.assert_not_called()

    def test_note_failure_restores_value_and_keeps_draft_in_details(self) -> None:
        item = self.select_mode("tree")
        def fail_write(file):
            self.repo.conn.execute("UPDATE files SET label=? WHERE id=?", (file.label, file.id))
            raise OSError("模拟数据库写入失败")
        with patch.object(self.repo, "update_file", side_effect=fail_write), patch(
            "app.ui.mw_files.warn"
        ) as warn, self.assertLogs("llm_cabinet.ui"):
            item.setText(1, "待保留的说明")
        self.assertEqual(item.text(1), "原说明")
        self.assertEqual(self.repo.get_file(self.fid).label, "原说明")
        self.assertIn("待保留的说明", warn.call_args.kwargs["detailed"])

    def test_hide_and_restore_widths_retains_project_columns(self) -> None:
        self.select_mode("tree")
        self.win.tbl_files.setColumnWidth(1, 187)
        self.win._toggle_file_column(1, False)
        self.win._apply_files_columns_prefs(self.pid)
        self.win._toggle_file_column(1, True)
        self.assertEqual(self.win.tbl_files.columnWidth(1), 187)
        self.win._toggle_file_column(2, False)
        self.win._reset_files_columns_to_default()
        self.assertTrue(self.win.tbl_files.isColumnHidden(2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
