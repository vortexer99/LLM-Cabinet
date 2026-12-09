"""最近库断开、重新接入与取消切换回归；配置及库均使用显式临时路径。"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from app.cabinet import CabinetConfig, LibraryHandle
from app.ui.mw_library import LibraryMenuMixin
from app.ui.welcome_dialog import RESULT_OPEN_EXISTING, WelcomeDialog

# 导入入口不运行 main()，并恢复它安装的全局崩溃钩子，避免测试异常写用户日志。
_original_hook = sys.excepthook
from app.main import _resolve_active_library_root
sys.excepthook = _original_hook


class _SwitchHarness(LibraryMenuMixin, QWidget):
    def __init__(self, config: CabinetConfig, root: Path) -> None:
        super().__init__()
        self.cabinet_config = config
        self.library_root = root
        self.was_closed = False

    def close(self) -> bool:
        self.was_closed = True
        return True


class RecentLibraryRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="cabinet_recent_test_")
        self.root = Path(self.tmp.name)
        self.config_path = self.root / "global-config/cabinet.json"
        self.external = self.make_library("external")
        self.local = self.make_library("local")
        self.config = CabinetConfig(self.external, [
            LibraryHandle(self.external, "外置测试库"), LibraryHandle(self.local, "本地测试库"),
        ])
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(CabinetConfig, "config_path", return_value=self.config_path))
        self.config.save()
        self.widgets: list[QWidget] = []

    def tearDown(self) -> None:
        for widget in self.widgets:
            QWidget.close(widget)
            widget.deleteLater()
        self.app.processEvents()
        self.stack.close()
        self.tmp.cleanup()

    def make_library(self, name: str) -> Path:
        path = self.root / name
        path.mkdir()
        with closing(sqlite3.connect(path / "cabinet.db")) as conn, conn:
            conn.execute("CREATE TABLE synthetic(value TEXT)")
            conn.execute("INSERT INTO synthetic VALUES (?)", (name,))
        (path / ".llm-cabinet").write_text("synthetic fixture")
        return path

    def test_disconnected_active_requires_choice_and_recovers_after_reconnect(self) -> None:
        disconnected = self.root / "unplugged"
        self.external.rename(disconnected)
        before = self.config_path.read_bytes()
        self.assertEqual(_resolve_active_library_root(self.config), (None, self.external))
        self.assertEqual(self.config_path.read_bytes(), before)
        disconnected.rename(self.external)
        self.assertEqual(_resolve_active_library_root(self.config), (self.external, None))
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_no_active_can_still_resolve_an_available_recent(self) -> None:
        self.config.active_library = None
        self.external.rename(self.root / "unplugged")
        self.assertEqual(_resolve_active_library_root(self.config), (self.local, None))

    def test_welcome_can_retry_same_recent_after_drive_reconnect(self) -> None:
        disconnected = self.root / "unplugged"
        self.external.rename(disconnected)
        dialog = WelcomeDialog(self.config, stale_active=self.external)
        self.widgets.append(dialog)
        dialog.show()
        self.app.processEvents()
        item = dialog.lst_recent.item(0)
        self.assertTrue(bool(item.flags() & Qt.ItemIsEnabled), "失效条目应允许重试")
        dialog.lst_recent.setCurrentItem(item)
        with patch("app.ui.welcome_dialog.warn") as warning:
            dialog._on_open_recent_clicked()
        self.assertEqual(warning.call_count, 1)
        self.assertIn(str(self.external), warning.call_args.args[2])
        self.assertTrue(dialog.isVisible())
        disconnected.rename(self.external)
        dialog._reload_recent_list()
        item = dialog.lst_recent.item(0)
        self.assertTrue(bool(item.flags() & Qt.ItemIsEnabled))
        QTest.mouseClick(dialog.lst_recent.viewport(), Qt.LeftButton,
                         pos=dialog.lst_recent.visualItemRect(item).center())
        QTest.mouseDClick(dialog.lst_recent.viewport(), Qt.LeftButton,
                         pos=dialog.lst_recent.visualItemRect(item).center())
        self.app.processEvents()
        self.assertEqual(dialog.result(), RESULT_OPEN_EXISTING)
        self.assertEqual(dialog.opened_path, self.external)

    def test_cancel_switch_preserves_active_config_and_next_startup(self) -> None:
        harness = _SwitchHarness(self.config, self.external)
        self.widgets.append(harness)
        before = self.config_path.read_bytes()
        with patch("app.ui.mw_library.confirm", return_value=False) as confirm:
            harness._lib_open_recent(self.local)
        confirm.assert_called_once()
        self.assertEqual(self.config.active_library, self.external)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse(harness.was_closed)
        self.assertFalse(hasattr(harness, "_pending_switch_to"))
        reloaded = CabinetConfig.load(self.config_path)
        self.assertEqual(_resolve_active_library_root(reloaded), (self.external, None))

    def test_switch_disconnected_then_reconnected_library(self) -> None:
        self.config.active_library = self.local
        self.config.save()
        harness = _SwitchHarness(self.config, self.local)
        self.widgets.append(harness)
        disconnected = self.root / "unplugged"
        self.external.rename(disconnected)
        before = self.config_path.read_bytes()
        with patch("app.ui.mw_library.warn") as warning, patch("app.ui.mw_library.confirm") as confirm:
            harness._lib_open_recent(self.external)
        warning.assert_called_once()
        self.assertIn(str(self.external), warning.call_args.args[2])
        confirm.assert_not_called()
        self.assertEqual(self.config_path.read_bytes(), before)
        disconnected.rename(self.external)
        with patch("app.ui.mw_library.confirm", return_value=True):
            harness._lib_open_recent(self.external)
        self.assertEqual(harness._pending_switch_to, self.external)
        self.assertTrue(harness.was_closed)
        self.assertEqual(CabinetConfig.load(self.config_path).active_library, self.external)


if __name__ == "__main__":
    unittest.main()
