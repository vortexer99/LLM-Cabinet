"""欢迎页恢复备份回归：真实后台线程、显式临时库与自造 ZIP，绝不读取用户库。"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QProgressDialog, QWidget

from app.cabinet import CabinetConfig
from app.library_check import restore_library
from app.ui.welcome_dialog import RESULT_NEW_CUSTOM, RESULT_OPEN_EXISTING, WelcomeDialog
from app.ui.workers import FileOpWorker, run_with_progress


class WelcomeRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="cabinet_welcome_test_")
        self.root = Path(self.tmp.name)
        self.target = self.root / "restored"
        self.target.mkdir()
        # 自建最小 SQLite 库，ZIP 只含本测试构造的数据。
        source = self.root / "source.db"
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("CREATE TABLE fixture(value TEXT)")
            conn.execute("INSERT INTO fixture VALUES ('synthetic')")
        self.archive = self.root / "backup.zip"
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.write(source, "test-library/cabinet.db")
            archive.writestr("test-library/.llm-cabinet", "test fixture")
            archive.writestr("test-library/library/sample.txt", "synthetic payload")
        self.dialog = WelcomeDialog(CabinetConfig(None, []))
        self.dialog.show()
        self.stack = ExitStack()
        self.choose_zip = self.stack.enter_context(patch(
            "app.ui.welcome_dialog.QFileDialog.getOpenFileName",
            return_value=(str(self.archive), ""),
        ))
        self.choose_target = self.stack.enter_context(patch(
            "app.ui.welcome_dialog.QFileDialog.getExistingDirectory",
            return_value=str(self.target),
        ))
        self.infos = self.stack.enter_context(patch("app.ui.welcome_dialog.info"))
        self.errors = self.stack.enter_context(patch("app.ui.welcome_dialog.error"))
        self.warnings = self.stack.enter_context(patch("app.ui.welcome_dialog.warn"))

    def tearDown(self) -> None:
        self.wait_for(lambda: not self.dialog._restore_running)
        self.dialog.close()
        self.dialog.deleteLater()
        self.app.processEvents()
        self.stack.close()
        self.tmp.cleanup()

    def wait_for(self, condition, timeout: float = 5) -> None:
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(condition(), "后台任务未按时结束")
        self.app.processEvents()

    def test_success_stays_responsive_and_blocks_close_or_restart(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        thread_ids: list[int] = []
        progress: list[tuple[int, int, str]] = []
        callbacks_on_finished_thread: list[bool] = []

        def slow_restore(source, target, *, progress):
            thread_ids.append(threading.get_ident())
            progress(1, 2, "正在处理合成备份文件")
            entered.set()
            if not release.wait(3):
                raise TimeoutError("测试未释放恢复任务")
            def report(done, total, name):
                # 记录真实底层恢复回调，并继续交给 Qt 进度信号。
                progress_records.append((done, total, name))
                progress(done, total, name)
            return restore_library(source, target, progress=report)

        progress_records = progress
        self.infos.side_effect = lambda *_a, **_kw: callbacks_on_finished_thread.append(
            all(not worker.isRunning() for worker in self.dialog.findChildren(FileOpWorker))
        )
        ticks: list[bool] = []
        timer = QTimer()
        timer.setInterval(5)
        timer.timeout.connect(lambda: ticks.append(True))
        timer.start()
        try:
            with patch("app.library_check.restore_library", side_effect=slow_restore) as restore:
                before = time.monotonic()
                self.dialog._restore_button.click()
                self.assertLess(time.monotonic() - before, 0.5)
                self.wait_for(entered.is_set)
                self.wait_for(lambda: len(ticks) >= 3)
                self.assertNotEqual(thread_ids, [threading.get_ident()])
                progress_dialog = self.dialog.findChild(QProgressDialog)
                self.assertTrue(progress_dialog.isVisible())
                self.wait_for(lambda: progress_dialog.value() == 1)
                self.assertEqual(progress_dialog.maximum(), 2)
                self.assertEqual(progress_dialog.labelText(), "正在处理合成备份文件")
                self.assertFalse(self.dialog._restore_button.isEnabled())
                self.dialog._on_restore_from_backup()
                self.dialog.reject()
                self.dialog.done(RESULT_NEW_CUSTOM)
                QTest.keyClick(self.dialog, Qt.Key_Escape)
                self.dialog.close()
                self.assertTrue(self.dialog.isVisible())
                # 恢复期间关闭进度窗口也应保持可见，欢迎页继续防止重入。
                progress_dialog.close()
                self.assertTrue(progress_dialog.isVisible())
                self.assertTrue(self.dialog._restore_running)
                self.assertIn("正在恢复", self.dialog._restore_button.text())
                self.assertEqual(restore.call_count, 1)
                self.assertEqual(self.choose_zip.call_count, 1)
                release.set()
                self.wait_for(lambda: self.dialog.result() == RESULT_OPEN_EXISTING)
        finally:
            release.set()
            timer.stop()
        self.assertEqual(self.dialog.opened_path, self.target)
        self.assertEqual((self.target / "library/sample.txt").read_text(), "synthetic payload")
        with closing(sqlite3.connect(self.target / "cabinet.db")) as conn:
            self.assertEqual(conn.execute("SELECT value FROM fixture").fetchone()[0], "synthetic")
        self.assertTrue(progress)
        self.assertEqual(callbacks_on_finished_thread, [True])
        self.errors.assert_not_called()

    def test_corrupt_backup_reports_details_and_allows_retry(self) -> None:
        self.archive.write_bytes(b"this is not a zip")
        with self.assertLogs("app.ui.welcome_dialog", level="ERROR"):
            self.dialog._restore_button.click()
            self.wait_for(lambda: self.errors.called)
        detail = self.errors.call_args.kwargs["detailed"]
        self.assertIn("BadZipFile", detail)
        self.assertIn(str(self.archive), detail)
        self.assertIn(str(self.target), detail)
        self.assertIn("失败阶段", detail)
        self.assertTrue(self.dialog.isVisible())
        self.assertTrue(self.dialog._restore_button.isEnabled())
        self.assertIsNone(self.dialog.opened_path)
        # 失败后允许正常重试，重新构造一份有效备份。
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.write(self.root / "source.db", "cabinet.db")
        self.dialog._restore_button.click()
        self.wait_for(lambda: self.dialog.result() == RESULT_OPEN_EXISTING)
        self.assertEqual(self.choose_zip.call_count, 2)

    def test_cancel_and_nonempty_target_never_start_worker(self) -> None:
        self.choose_zip.return_value = ("", "")
        self.dialog._restore_button.click()
        self.choose_target.assert_not_called()
        self.choose_zip.return_value = (str(self.archive), "")
        self.choose_target.return_value = ""
        self.dialog._restore_button.click()
        self.choose_target.return_value = str(self.target)
        (self.target / "keep.txt").write_text("keep")
        self.dialog._restore_button.click()
        self.warnings.assert_called_once()
        self.assertFalse(self.dialog._restore_running)
        self.assertEqual(self.dialog.findChildren(FileOpWorker), [])
        self.assertEqual((self.target / "keep.txt").read_text(), "keep")

    def test_archive_without_library_stays_at_welcome(self) -> None:
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("readme.txt", "synthetic invalid archive")
        with self.assertLogs("app.ui.welcome_dialog", level="ERROR"):
            self.dialog._restore_button.click()
            self.wait_for(lambda: self.errors.called)
        self.assertIn("ValueError", self.errors.call_args.kwargs["detailed"])
        self.assertTrue(self.dialog.isVisible())
        self.assertIsNone(self.dialog.opened_path)
        self.dialog.close()
        self.assertFalse(self.dialog.isVisible())

    def test_worker_callbacks_wait_for_actual_thread_exit(self) -> None:
        # 刻意延迟结果信号后的 run() 返回，确定三种收尾均不销毁活线程。
        for signal_name in ("finished_ok", "failed", "cancelled"):
            with self.subTest(signal=signal_name):
                emitted = threading.Event()
                release = threading.Event()
                callbacks: list[str] = []
                parent = QWidget()
                class DelayedWorker(FileOpWorker):
                    def run(self):
                        signal = getattr(self, signal_name)
                        signal.emit() if signal_name == "cancelled" else signal.emit("fixture")
                        emitted.set()
                        release.wait(3)
                def complete(value=""):
                    self.assertFalse(worker.isRunning())
                    callbacks.append(value)
                try:
                    with patch("app.ui.workers.FileOpWorker", DelayedWorker):
                        worker = run_with_progress(
                            parent, "测试", "测试任务", lambda *_a: None,
                            on_done=complete, on_error=complete, on_cancel=complete,
                            cancellable=False,
                        )
                    self.wait_for(emitted.is_set)
                    self.assertEqual(callbacks, [])
                    release.set()
                    self.wait_for(lambda: bool(callbacks))
                finally:
                    release.set()
                    parent.close()
                    parent.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
