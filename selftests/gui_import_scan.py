"""项目包扫描线程与取消回归：显式临时数据库、配置目录及自造 ZIP。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QProgressDialog, QPushButton

from app.cabinet import CabinetConfig
from app.db import connect
from app.importer import _safe_extract_zip, scan_folders
from app.library import Library
from app.repository import Repository
from app.ui.main_window import MainWindow
from app.ui.workers import FileOpWorker
from selftests.gui_main_window_regressions import _close_window


class ImportScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cabinet_import_scan_test_")
        self.root = Path(self.temp.name)
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(CabinetConfig, "config_path", return_value=self.root / "config/cabinet.json"))
        self.stack.enter_context(patch("tempfile.tempdir", str(self.root)))
        self.repo = Repository(connect(self.root / "test.db"))
        self.library = Library(self.root / "library")
        self.archive = self.root / "synthetic.zip"
        with zipfile.ZipFile(self.archive, "w") as archive:
            for index in range(24):
                archive.writestr(f"sample-{index}.txt", b"x" * 65536)
        self.window = MainWindow(self.repo, self.library, db_path=self.root / "test.db",
                                 library_root=self.root, cabinet_config=CabinetConfig(self.root, []))
        self.window.show()
        self.window.activateWindow()
        self.window.proj_view.setFocus()
        self.app.processEvents()
        self.before = tuple(self.repo.conn.iterdump())
        self.stack.enter_context(patch("app.ui.mw_library.QFileDialog.getOpenFileName", return_value=(str(self.archive), "")))
        self.ticks: list[int] = []
        self.timer = QTimer()
        self.timer.setInterval(5)
        self.timer.timeout.connect(lambda: self.ticks.append(1))
        self.timer.start()
        real_read = zipfile.ZipExtFile.read
        def slow_read(source, size=-1):
            time.sleep(0.012)
            return real_read(source, size)
        self.stack.enter_context(patch.object(zipfile.ZipExtFile, "read", slow_read))

    def tearDown(self) -> None:
        for worker in self.window.findChildren(FileOpWorker):
            worker.request_cancel()
        self.wait_for(lambda: not getattr(self.window, "_folder_scan_running", False))
        self.timer.stop()
        _close_window(self.window)
        self.repo.conn.close()
        self.stack.close()
        self.temp.cleanup()

    def wait_for(self, condition, timeout=5) -> None:
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(condition(), "扫描未及时结束")
        self.app.processEvents()

    def trigger_zip_shortcut(self) -> float:
        before = time.monotonic()
        QTest.keyClick(self.window.proj_view, Qt.Key_I, Qt.ControlModifier | Qt.ShiftModifier)
        return time.monotonic() - before

    def test_zip_shortcut_scan_runs_in_worker_and_keeps_timer_responsive(self) -> None:
        scan_threads: list[int] = []
        field_threads: list[int] = []
        preview_threads: list[int] = []
        captured = []
        main_thread = threading.get_ident()
        real_fields = self.repo.list_fields
        def fields():
            field_threads.append(threading.get_ident())
            return real_fields()
        def extract(*args, **kwargs):
            scan_threads.append(threading.get_ident())
            return _safe_extract_zip(*args, **kwargs)
        def preview(plans, **_kwargs):
            captured.extend(plans)
            preview_threads.append(threading.get_ident())
            return SimpleNamespace(exec=lambda: QDialog.Rejected)
        with patch.object(self.repo, "list_fields", side_effect=fields), patch(
            "app.importer._safe_extract_zip", side_effect=extract,
        ), patch("app.ui.import_dialog.ImportDialog", side_effect=preview):
            elapsed = self.trigger_zip_shortcut()
            self.assertLess(elapsed, 0.25, "选择 ZIP 后入口不应同步解压整个包")
            self.wait_for(lambda: bool(scan_threads))
            self.assertNotEqual(scan_threads, [main_thread])
            self.window._run_batch_folder_import([self.archive])
            self.wait_for(lambda: len(self.ticks) >= 4)
            progress = self.window.findChildren(QProgressDialog)[-1]
            self.assertTrue(progress.isVisible())
            self.wait_for(lambda: bool(captured))
        self.assertEqual(field_threads, [main_thread])
        self.assertEqual(preview_threads, [main_thread])
        self.assertFalse(captured[0]._temp_dir.exists())
        self.assertEqual(tuple(self.repo.conn.iterdump()), self.before)

    def test_cancel_scan_cleans_all_packages_without_preview_or_writes(self) -> None:
        with patch("app.ui.import_dialog.ImportDialog") as preview:
            self.window._run_batch_folder_import([self.archive, self.archive])
            # 第一份包已完成、第二份包开始写文件后再取消，检查两份输出都被清理。
            self.wait_for(lambda: len(list(self.root.glob("llm_cabinet_import_*"))) == 2)
            progress = self.window.findChildren(QProgressDialog)[-1]
            # 真实取消信号，与用户关闭可取消进度窗口相同。
            progress.close()
            self.wait_for(lambda: not getattr(self.window, "_folder_scan_running", False))
            preview.assert_not_called()
        self.assertEqual(list(self.root.glob("llm_cabinet_import_*")), [])
        self.assertEqual(tuple(self.repo.conn.iterdump()), self.before)
        self.assertTrue(self.archive.is_file())
        self.assertIn("已取消", self.window.statusBar().currentMessage())

    def test_cancel_during_large_single_file(self) -> None:
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("single-large-file.bin", b"x" * (8 * 1024 * 1024))
        with patch("app.ui.import_dialog.ImportDialog") as preview:
            self.trigger_zip_shortcut()
            self.wait_for(lambda: any(path.stat().st_size >= 1024 * 1024
                                     for path in self.root.glob("llm_cabinet_import_*/*.bin")))
            progress = self.window.findChildren(QProgressDialog)[-1]
            self.wait_for(lambda: progress.value() > 0)
            self.assertLess(progress.value(), progress.maximum())
            cancel = next(button for button in progress.findChildren(QPushButton) if button.text() == "取消")
            QTest.mouseClick(cancel, Qt.LeftButton)
            self.wait_for(lambda: not self.window._folder_scan_running)
            preview.assert_not_called()
        self.assertEqual(list(self.root.glob("llm_cabinet_import_*")), [])
        self.assertEqual(tuple(self.repo.conn.iterdump()), self.before)

    def test_cancel_cleanup_failure_reports_actual_temp_location(self) -> None:
        real_rmtree = shutil.rmtree
        def refuse_cleanup(path, *args, **kwargs):
            if Path(path).name.startswith("llm_cabinet_import_"):
                raise PermissionError("合成的清理权限错误")
            return real_rmtree(path, *args, **kwargs)
        with patch("app.ui.import_dialog.ImportDialog") as preview, patch(
            "app.ui.mw_dnd.error",
        ) as error, patch("app.importer.shutil.rmtree", side_effect=refuse_cleanup), self.assertLogs(level="ERROR"):
            self.trigger_zip_shortcut()
            self.wait_for(lambda: bool(list(self.root.glob("llm_cabinet_import_*/*"))))
            retained = list(self.root.glob("llm_cabinet_import_*"))
            self.window.findChildren(QProgressDialog)[-1].close()
            self.wait_for(lambda: error.called)
            preview.assert_not_called()
        detail = error.call_args.kwargs["detailed"]
        self.assertIn("PermissionError", detail)
        self.assertIn("清理解包临时目录", detail)
        self.assertIn(str(retained[0]), detail)
        self.assertEqual(tuple(self.repo.conn.iterdump()), self.before)

    def test_cancel_after_scan_result_cleans_in_worker(self) -> None:
        scanned = threading.Event()
        release = threading.Event()
        def delayed_result(*args, **kwargs):
            plans = scan_folders(*args, **kwargs)
            scanned.set()
            if not release.wait(3):
                raise TimeoutError("测试未释放扫描结果")
            return plans
        try:
            with patch("app.importer.scan_folders", side_effect=delayed_result), patch(
                "app.ui.import_dialog.ImportDialog",
            ) as preview:
                self.trigger_zip_shortcut()
                self.wait_for(scanned.is_set)
                self.window.findChildren(QProgressDialog)[-1].close()
                release.set()
                self.wait_for(lambda: not self.window._folder_scan_running)
                preview.assert_not_called()
        finally:
            release.set()
        self.assertEqual(list(self.root.glob("llm_cabinet_import_*")), [])
        self.assertEqual(tuple(self.repo.conn.iterdump()), self.before)
        self.assertIn("已取消", self.window.statusBar().currentMessage())

    def test_close_window_requests_cancel_and_waits_for_cleanup(self) -> None:
        with patch("app.ui.import_dialog.ImportDialog") as preview:
            self.trigger_zip_shortcut()
            self.wait_for(lambda: bool(list(self.root.glob("llm_cabinet_import_*/*"))))
            self.window.close()
            self.assertTrue(self.window.isVisible())
            self.wait_for(lambda: not self.window._folder_scan_running)
            preview.assert_not_called()
        self.assertEqual(list(self.root.glob("llm_cabinet_import_*")), [])
        self.assertEqual(tuple(self.repo.conn.iterdump()), self.before)

    def test_corrupt_zip_reports_scan_error_without_preview_or_writes(self) -> None:
        self.archive.write_bytes(b"synthetic corrupt archive")
        with patch("app.ui.import_dialog.ImportDialog") as preview, patch("app.ui.mw_dnd.warn") as warning:
            self.trigger_zip_shortcut()
            self.wait_for(lambda: warning.called)
            preview.assert_not_called()
        self.assertIn(str(self.archive), warning.call_args.kwargs["detailed"])
        self.assertIn("BadZipFile", warning.call_args.kwargs["detailed"])
        self.assertEqual(tuple(self.repo.conn.iterdump()), self.before)

    def test_folder_menu_still_scans_and_previews_folder(self) -> None:
        folder = self.root / "ordinary-folder"
        folder.mkdir()
        (folder / "data.txt").write_text("synthetic directory input")
        plans = []
        def preview(results, **_kwargs):
            plans.extend(results)
            return SimpleNamespace(exec=lambda: QDialog.Rejected)
        with patch("app.ui.mw_library.QFileDialog.getExistingDirectory", return_value=str(folder)), patch(
            "app.ui.import_dialog.ImportDialog", side_effect=preview,
        ):
            next(action for action in self.window.findChildren(QAction)
                 if action.text() == "选择项目包目录…").trigger()
            self.wait_for(lambda: bool(plans))
        self.assertFalse(plans[0].is_zip)
        self.assertEqual(plans[0].folder, folder)
        self.assertEqual(tuple(self.repo.conn.iterdump()), self.before)


if __name__ == "__main__":
    unittest.main()
