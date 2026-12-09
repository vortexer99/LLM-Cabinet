"""通用进度窗口关闭/取消回归；仅受控慢任务与自造临时文件。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QProgressDialog, QPushButton, QWidget

from app.ui.workers import OperationCancelled, run_with_progress


class WorkerProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="cabinet_worker_progress_")
        self.root = Path(self.temporary.name)
        self.parent = QWidget()
        self.parent.show()
        self.release = threading.Event()
        self.started = threading.Event()
        self.done: list[str] = []

    def tearDown(self) -> None:
        self.release.set()
        self.wait_for(lambda: bool(self.done))
        self.parent.close()
        self.parent.deleteLater()
        self.app.processEvents()
        self.temporary.cleanup()

    def wait_for(self, condition, timeout=4) -> None:
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(condition(), "受控任务未及时收尾")
        self.app.processEvents()

    def start(self, cancellable: bool) -> tuple:
        def slow(progress, is_cancelled):
            (self.root / "synthetic-copy.txt").write_text("controlled fixture")
            self.started.set()
            if not self.release.wait(3):
                raise TimeoutError("测试未释放慢任务")
            progress(1, 2, "任务退出前的最后一次进度")
            if is_cancelled():
                raise OperationCancelled()
            return "done"
        worker = run_with_progress(
            self.parent, "受控复制", "正在处理合成文件", slow,
            on_done=lambda result: self.done.append(result),
            on_cancel=lambda: self.done.append("cancelled"),
            on_error=lambda message: self.done.append(message), cancellable=cancellable,
        )
        self.wait_for(self.started.is_set)
        return worker, self.parent.findChild(QProgressDialog)

    def test_cancel_button_keeps_modal_visible_until_worker_exit(self) -> None:
        worker, dialog = self.start(True)
        requests = QSignalSpy(dialog.cancel_requested)
        button = dialog.findChild(QPushButton)
        QTest.mouseClick(button, Qt.LeftButton)
        self.assertTrue(dialog.isVisible(), "取消不能先隐藏模态框")
        self.assertTrue(worker.isRunning())
        self.assertTrue(worker.is_cancelled())
        self.assertIn("正在取消", dialog.labelText())
        self.assertFalse(button.isEnabled())
        worker.progress.emit(1, 2, "不能覆盖正在取消状态")
        self.app.processEvents()
        self.assertIn("正在取消", dialog.labelText())
        QTest.keyClick(dialog, Qt.Key_Escape)
        dialog.close()
        self.assertTrue(dialog.isVisible())
        self.assertIs(self.app.activeModalWidget(), dialog)
        self.assertEqual(requests.count(), 1)
        self.release.set()
        self.wait_for(lambda: bool(self.done))
        self.assertEqual(self.done, ["cancelled"])
        self.assertFalse(dialog.isVisible())

    def test_escape_and_close_keep_cancellable_dialog_visible(self) -> None:
        worker, dialog = self.start(True)
        QTest.keyClick(dialog, Qt.Key_Escape)
        self.assertTrue(dialog.isVisible(), "Esc 不能先隐藏模态框")
        self.assertIn("正在取消", dialog.labelText())
        dialog.close()
        self.assertTrue(dialog.isVisible())
        self.assertTrue(worker.isRunning())

    def test_uncancellable_dialog_ignores_escape_close_and_cancel(self) -> None:
        worker, dialog = self.start(False)
        self.assertIsNone(dialog.findChild(QPushButton))
        QTest.keyClick(dialog, Qt.Key_Escape)
        self.assertTrue(dialog.isVisible(), "不可取消任务的 Esc 不应隐藏进度")
        dialog.close()
        self.assertTrue(dialog.isVisible())
        dialog.cancel()
        self.assertTrue(dialog.isVisible())
        self.assertFalse(worker.is_cancelled())
        self.assertTrue(worker.isRunning())
        self.parent.close()
        self.assertTrue(self.parent.isVisible())
        self.assertFalse(worker.is_cancelled())

    def test_parent_close_is_deferred_until_task_exits(self) -> None:
        worker, dialog = self.start(True)
        self.parent.close()
        self.assertTrue(self.parent.isVisible())
        self.assertTrue(dialog.isVisible())
        self.assertTrue(worker.is_cancelled())
        self.release.set()
        self.wait_for(lambda: bool(self.done))
        self.parent.close()
        self.assertFalse(self.parent.isVisible())


if __name__ == "__main__":
    unittest.main()
