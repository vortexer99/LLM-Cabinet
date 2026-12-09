"""LLM 任务面板回归：显式临时库与合成任务，绝不启动队列或调用模型。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QAbstractItemView, QApplication, QDialog, QMainWindow, QPlainTextEdit, QPushButton

from app.db import connect
from app.library import Library
from app.llm.queue import LLMTaskQueue
from app.models import Project
from app.repository import Repository
from app.ui.llm_tasks_panel import LLMTasksDialog
from app.ui.mw_projects import ProjectsMixin


class LLMTasksPanelTests(unittest.TestCase):
    """刷新按任务ID还原选择，活动状态自动同步且不干扰阅读历史。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cabinet_task_panel_")
        self.root = Path(self.temp.name)
        self.repo = Repository(connect(self.root / "explicit-test.db"))
        self.pid = self.repo.save_project(Project(title="合成项目"))
        self.field = self.repo.add_field("合成字段", "text")
        self.config = Mock(side_effect=AssertionError("测试不得读取模型配置或启动调用"))
        self.queue = LLMTaskQueue(self.repo, Library(self.root / "library"), self.config)
        self.dialogs = []

    def tearDown(self) -> None:
        for dialog in self.dialogs:
            dialog.close()
            dialog.deleteLater()
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()
        self.assertIsNone(self.queue._worker)
        self.config.assert_not_called()
        self.repo.conn.close()
        self.temp.cleanup()

    def task(self, status: str, label: str = "任务") -> int:
        tid = self.repo.create_llm_task(self.pid, label, "meta_suggest", "{}", "synthetic", "no-network")
        self.repo.update_llm_task_status(
            tid, status, error=f"{label}独立错误" if status == "failed" else "",
            result_json=json.dumps({
                "suggestions": {"合成字段": f"{label}建议"}, "applicable_count": 1,
                "raw_text": f"{label}原始响应", "user_prompt": f"{label}提示词",
            }, ensure_ascii=False),
        )
        return tid

    def dialog(self, *, auto_refresh: bool = False):
        kwargs = {"task_queue": self.queue} if auto_refresh else {}
        dialog = LLMTasksDialog(self.repo, **kwargs)
        self.dialogs.append(dialog)
        dialog.show()
        dialog.activateWindow()
        self.app.processEvents()
        return dialog

    @staticmethod
    def row(dialog, tid):
        return next(row for row in range(dialog.tbl.rowCount()) if dialog.tbl.item(row, 0).data(Qt.UserRole) == tid)

    def select(self, dialog, tid):
        dialog.tbl.setCurrentCell(self.row(dialog, tid), 0)
        self.app.processEvents()

    def selected_id(self, dialog):
        rows = dialog.tbl.selectionModel().selectedRows(0)
        return rows[0].data(Qt.UserRole) if rows else None

    def wait_for(self, predicate) -> None:
        deadline = time.monotonic() + 1.5
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate(), "任务状态变化后面板未自动同步")

    def test_reload_keeps_task_identity_details_and_reapply_target(self) -> None:
        selected = self.task("running", "选中任务")
        self.task("failed", "另一任务")
        dialog = self.dialog()
        self.select(dialog, selected)
        self.repo.update_llm_task_status(selected, "done")
        dialog.reload()
        self.assertEqual(self.selected_id(dialog), selected)
        self.assertEqual(dialog._current_task.id, selected)
        self.assertIn("选中任务建议", dialog.lbl_detail.text())
        with patch("app.ui.llm_tasks_panel.confirm", return_value=True), patch("app.ui.llm_tasks_panel.info"):
            dialog._reapply_suggestions()
        rows = self.repo.conn.execute("SELECT source_task_id, suggested_value FROM project_field_suggestions").fetchall()
        self.assertEqual([(r[0], r[1]) for r in rows], [(selected, "选中任务建议")])

    def test_error_selection_survives_insert_and_prompt_matches_selected_id(self) -> None:
        selected = self.task("failed", "历史错误")
        dialog = self.dialog()
        self.select(dialog, selected)
        self.task("running", "新任务")
        dialog.reload()
        self.assertEqual(self.selected_id(dialog), selected)
        self.assertIn("历史错误独立错误", dialog.lbl_detail.text())
        captured = []

        def inspect_prompt(prompt_dialog):
            captured.append((prompt_dialog.windowTitle(), prompt_dialog.findChild(QPlainTextEdit).toPlainText()))
            return QDialog.Accepted

        with patch.object(QDialog, "exec", new=inspect_prompt):
            dialog._show_prompt_dialog()
        self.assertIn(f"任务 #{selected}", captured[0][0])
        self.assertIn("历史错误独立错误", captured[0][1])

    def test_clearing_or_deleting_selection_clears_cached_action_target(self) -> None:
        tid = self.task("done", "即将删除")
        self.task("failed", "保留历史")
        dialog = self.dialog()
        self.select(dialog, tid)
        dialog.tbl.clearSelection()
        self.app.processEvents()
        self.assertIsNone(dialog._current_task)
        self.assertFalse(dialog._b_reapply.isEnabled())
        with patch.object(self.repo, "add_suggestions", wraps=self.repo.add_suggestions) as add, patch(
            "app.ui.llm_tasks_panel.confirm", return_value=True,
        ), patch("app.ui.llm_tasks_panel.info"):
            dialog._reapply_suggestions()
            add.assert_not_called()
        self.select(dialog, tid)
        self.repo.conn.execute("DELETE FROM llm_tasks WHERE id=?", (tid,))
        self.repo.conn.commit()
        dialog.reload()
        self.assertIsNone(self.selected_id(dialog))
        self.assertIsNone(dialog._current_task)
        self.assertEqual(dialog.lbl_detail.text(), "")
        self.assertFalse(dialog._b_view_prompt.isEnabled())

    def test_visible_panel_updates_from_existing_queue_signal_without_refocus(self) -> None:
        tid = self.task("running", "运行任务")
        dialog = self.dialog(auto_refresh=True)
        self.select(dialog, tid)
        refresh = next(button for button in dialog.findChildren(QPushButton) if "刷新" in button.text())
        refresh.setFocus()
        self.app.processEvents()
        self.repo.update_llm_task_status(tid, "done", tokens_in=12, tokens_out=8)
        # 真实队列信号来自后台线程；这里仅发信号，不启动任何模型任务。
        emitter = threading.Thread(target=self.queue.task_changed.emit, args=(tid,))
        emitter.start()
        emitter.join(timeout=1)
        self.assertFalse(emitter.is_alive())
        self.wait_for(lambda: dialog.tbl.item(self.row(dialog, tid), 2).text() == "✓ 完成")
        self.assertEqual(self.selected_id(dialog), tid)
        self.assertTrue(dialog._b_reapply.isEnabled())
        self.assertEqual(dialog.tbl.item(self.row(dialog, tid), 3).text(), "12↑ / 8↓")
        self.assertIs(self.app.focusWidget(), refresh)

    def test_hidden_panel_defers_reads_and_duplicate_signals_do_not_rebuild(self) -> None:
        tid = self.task("running", "后台任务")
        dialog = self.dialog(auto_refresh=True)
        self.select(dialog, tid)
        dialog.hide()
        self.repo.update_llm_task_status(tid, "done")
        with patch.object(self.repo, "list_llm_tasks", wraps=self.repo.list_llm_tasks) as read:
            for _ in range(5):
                self.queue.task_changed.emit(tid)
            QTest.qWait(100)
            read.assert_not_called()
        dialog.show()
        self.wait_for(lambda: dialog.tbl.item(self.row(dialog, tid), 2).text() == "✓ 完成")
        old_item = dialog.tbl.item(self.row(dialog, tid), 0)
        with patch.object(self.repo, "list_llm_tasks", wraps=self.repo.list_llm_tasks) as read:
            for _ in range(5):
                self.queue.task_changed.emit(tid)
            QTest.qWait(100)
            self.assertLessEqual(read.call_count, 2)
            self.assertIs(dialog.tbl.item(self.row(dialog, tid), 0), old_item)
        self.assertEqual(self.selected_id(dialog), tid)

    def test_refresh_keeps_history_scroll_anchor(self) -> None:
        ids = [self.task("done", f"历史{i}") for i in range(35)]
        dialog = self.dialog()
        self.select(dialog, ids[8])
        dialog.tbl.scrollToItem(dialog.tbl.item(self.row(dialog, ids[8]), 0), QAbstractItemView.PositionAtTop)
        self.app.processEvents()
        top_row = dialog.tbl.rowAt(0)
        anchor = dialog.tbl.item(top_row, 0).data(Qt.UserRole)
        offset = dialog.tbl.visualItemRect(dialog.tbl.item(top_row, 0)).top()
        self.task("running", "新到任务")
        dialog.reload()
        self.assertEqual(self.selected_id(dialog), ids[8])
        top_row = dialog.tbl.rowAt(0)
        self.assertEqual(dialog.tbl.item(top_row, 0).data(Qt.UserRole), anchor)
        self.assertEqual(dialog.tbl.visualItemRect(dialog.tbl.item(top_row, 0)).top(), offset)

    def test_main_window_opener_connects_queue_and_releases_closed_dialog(self) -> None:
        tid = self.task("running", "入口任务")
        parent = QMainWindow()
        parent.repo = self.repo
        parent.llm_queue = self.queue
        parent._on_llm_suggestions_added = Mock()
        destroyed = []

        def inspect(dialog):
            destroyed.append(QSignalSpy(dialog.destroyed))
            dialog.show()
            self.app.processEvents()
            self.repo.update_llm_task_status(tid, "done")
            self.queue.task_changed.emit(tid)
            self.wait_for(lambda: dialog.tbl.item(self.row(dialog, tid), 2).text() == "✓ 完成")
            dialog.reject()
            return dialog.result()

        try:
            with patch.object(LLMTasksDialog, "exec", new=inspect):
                ProjectsMixin.action_open_llm_tasks(parent)
            self.app.sendPostedEvents(None, QEvent.DeferredDelete)
            self.assertEqual(destroyed[0].count(), 1)
        finally:
            parent.close()
            parent.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
