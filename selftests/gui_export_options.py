"""导出对话框到落盘回归：真实控件选择、真实导出器、显式合成临时库。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QMainWindow

from app.db import connect
from app.library import Library
from app.models import FileItem, Project
from app.repository import Repository
from app.ui.export_dialog import ExportDialog
from app.ui.mw_projects import ProjectsMixin


class ExportOptionsTests(unittest.TestCase):
    """单项和批量使用同一组真实选项，产物符合界面选择。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cabinet_export_options_")
        self.root = Path(self.temp.name)
        self.repo = Repository(connect(self.root / "test.db"))
        self.library = Library(self.root / "library")
        self.window = QMainWindow()
        self.window.repo = self.repo
        self.window.library = self.library
        self.window._selected_project_ids = lambda: [self.ids[0]]
        self.window._show_export_result = Mock()
        self.ids = []
        for title in ("项目一", "项目二"):
            pid = self.repo.save_project(Project(title=title, tags=["合成标签"], description_md="合成描述"))
            source = self.root / f"{title}.txt"
            source.write_text(f"{title}链接内容", encoding="utf-8")
            self.repo.add_file(FileItem(project_id=pid, path=str(source), subfolder="文档/原始"))
            stored_source = self.root / f"{title}-stored.txt"
            stored_source.write_text(f"{title}仓储内容", encoding="utf-8")
            relative = self.library.import_copy(pid, stored_source)
            self.repo.add_file(FileItem(project_id=pid, path=relative, is_relative=True, subfolder="仓储"))
            self.ids.append(pid)
        self.empty_id = self.repo.save_project(Project(title="空项目"))
        self.window._current_project_id = self.ids[0]
        self.dialogs = []

    def tearDown(self) -> None:
        for dialog in self.dialogs:
            dialog.close()
            dialog.deleteLater()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.repo.conn.close()
        self.temp.cleanup()

    def click(self, dialog, control) -> None:
        dialog._options_scroll.ensureWidgetVisible(control)
        self.app.processEvents()
        self.assertTrue(control.isVisible())
        self.assertTrue(control.isEnabled())
        point = control.rect().center()
        point.setX(10)
        QTest.mouseClick(control, Qt.LeftButton, Qt.NoModifier, point)
        self.app.processEvents()

    def run_export(self, batch: bool, settings: dict, target: Path):
        target.mkdir()
        self.repo.set_setting("last_export_dir", str(target))
        results = []

        def interact(dialog):
            self.dialogs.append(dialog)
            dialog.resize(560, 480)
            dialog.show()
            self.app.processEvents()
            self.assertEqual(dialog.ed_dir.text(), str(target))
            self.assertTrue(dialog.rect().contains(dialog.btn_run.mapTo(dialog, dialog.btn_run.rect().center())))
            self.assertLessEqual(dialog.height(), dialog.screen().availableGeometry().height())
            if settings.get("zip"):
                self.click(dialog, dialog.radio_zip)
            if settings.get("flat"):
                self.click(dialog, dialog.radio_flat)
            if not settings.get("readme", True):
                self.click(dialog, dialog.chk_readme)
            if not settings.get("copy_links", True):
                self.click(dialog, dialog.chk_copy_link)
            if settings.get("metadata"):
                self.click(dialog, dialog.radio_metadata)
                self.assertFalse(dialog.radio_zip.isEnabled())
                self.assertFalse(dialog.radio_flat.isEnabled())
                self.assertFalse(dialog.chk_readme.isEnabled())
                self.assertFalse(dialog.chk_copy_link.isEnabled())
                self.assertEqual(dialog.export_format(), "directory")
                if batch and settings.get("include_empty"):
                    empty = dialog._project_checkboxes[-1]
                    point = empty.rect().center()
                    point.setX(10)
                    QTest.mouseClick(empty, Qt.LeftButton, Qt.NoModifier, point)
            self.assertFalse(any("LLM" in cb.text() for cb in dialog.findChildren(QCheckBox)))
            QTest.mouseClick(dialog.btn_run, Qt.LeftButton)
            self.assertEqual(dialog.result(), QDialog.Accepted)
            return dialog.result()

        def run_inline(_parent, _title, _message, work, **callbacks):
            result = work(lambda *args: None, lambda: False)
            if batch:
                self.assertEqual(result["pending"], [])
                results.extend(value for _title, value in result["results"])
            else:
                results.append(result)
                callbacks["on_done"](result)

        with patch.object(ExportDialog, "exec", new=interact), patch(
            "app.ui.mw_projects.run_with_progress", side_effect=run_inline,
        ):
            if batch:
                ids = self.ids + ([self.empty_id] if settings.get("include_empty") else [])
                ProjectsMixin._export_batch(self.window, ids)
            else:
                ProjectsMixin.action_export_project(self.window)
        self.assertEqual(len(results), (3 if settings.get("include_empty") else 2) if batch else 1)
        return results

    def test_real_single_and_batch_options_produce_matching_artifacts(self) -> None:
        cases = (
            {"zip": False, "flat": False, "readme": True, "copy_links": True},
            {"zip": True, "flat": True, "readme": False, "copy_links": True},
            {"zip": False, "flat": True, "readme": False, "copy_links": False},
            {"zip": True, "metadata": True, "include_empty": True},
        )
        for batch in (False, True):
            for index, settings in enumerate(cases):
                with self.subTest(batch=batch, settings=settings):
                    results = self.run_export(batch, settings, self.root / f"out-{batch}-{index}")
                    for result in results:
                        self.assertFalse(isinstance(result, str), result)
                        if result.project_dir.suffix == ".zip":
                            with zipfile.ZipFile(result.project_dir) as archive:
                                names = set(archive.namelist())
                                read_json = lambda name: json.loads(archive.read(name))
                                self.assert_artifact(settings, result, names, read_json)
                        else:
                            names = {path.relative_to(result.project_dir).as_posix() for path in result.project_dir.rglob("*") if path.is_file()}
                            self.assert_artifact(settings, result, names, lambda name: json.loads((result.project_dir / name).read_text(encoding="utf-8")))

    def assert_artifact(self, settings, result, names, read_json) -> None:
        self.assertIn("project.json", names)
        blob = read_json("project.json")
        self.assertEqual(blob["tags"], [] if blob["project"]["title"] == "空项目" else ["合成标签"])
        if settings.get("metadata"):
            self.assertEqual(names, {"project.json"})
            self.assertEqual(result.n_files_copied, 0)
            self.assertTrue(result.project_dir.is_dir())
            return
        self.assertEqual(result.project_dir.suffix == ".zip", settings["zip"])
        self.assertEqual("README.md" in names, settings["readme"])
        listing = read_json("files.json")
        self.assertEqual(listing["preserve_structure"], not settings["flat"])
        self.assertEqual(result.n_files_copied, 2 if settings["copy_links"] else 1)
        self.assertEqual(result.n_files_referenced, 0 if settings["copy_links"] else 1)
        for item in listing["files"]:
            if item["exported_to"] is None:
                self.assertFalse(settings["copy_links"])
                self.assertEqual(item["original_storage"], "link")
                continue
            self.assertIn(item["exported_to"], names)
            self.assertEqual(len(Path(item["exported_to"]).parts) == 2, settings["flat"])

    def test_empty_project_can_be_selected_only_for_metadata(self) -> None:
        dialog = ExportDialog(projects=[(self.ids[0], "有文件", 2), (self.empty_id, "空项目", 0)], last_export_dir=str(self.root))
        self.dialogs.append(dialog)
        dialog.show()
        self.app.processEvents()
        empty = dialog._project_checkboxes[1]
        self.assertFalse(empty.isChecked())
        self.assertFalse(empty.isEnabled())
        self.click(dialog, dialog.radio_metadata)
        self.assertTrue(empty.isEnabled())
        point = empty.rect().center()
        point.setX(10)
        QTest.mouseClick(empty, Qt.LeftButton, Qt.NoModifier, point)
        self.assertEqual(dialog.selected_projects(), [0, 1])
        self.click(dialog, dialog.radio_package)
        self.assertFalse(empty.isChecked())
        self.assertFalse(empty.isEnabled())
        self.assertEqual(dialog.selected_projects(), [0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
