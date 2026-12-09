"""ZIP 项目导入存储回归：仅显式临时库、自造包与离屏 Qt。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMainWindow

from app.db import connect
from app.importer import (
    ImportOptions, cleanup_extracted_zips, copy_files_for_import,
    import_folder_as_project, prepare_project_from_plan, scan_folders,
    write_import_file_rows,
)
from app.library import Library
from app.repository import Repository
from app.ui.import_dialog import ImportDialog
from app.ui.mw_dnd import DnDMixin


class ZipImportStorageTests(unittest.TestCase):
    """真实文件复制、数据库记录、临时目录收尾及批量入口组合验证。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cabinet_zip_storage_")
        self.root = Path(self.temp.name)
        self.repo = Repository(connect(self.root / "test.db"))
        self.library = Library(self.root / "library")
        self.folder = self.root / "普通文件夹"
        self.folder.mkdir()
        (self.folder / "ordinary.txt").write_text("普通内容", encoding="utf-8")
        self.zip_path = self.root / "项目包.zip"
        with zipfile.ZipFile(self.zip_path, "w") as archive:
            archive.writestr("project.json", json.dumps({
                "schema": "llm-cabinet/project-export@3",
                "project": {"title": "ZIP 项目", "cover_file_id": 7},
                "tags": ["恢复标签"],
            }))
            archive.writestr("files.json", json.dumps({"files": [{
                "id": 7, "exported_to": "files/archive.txt",
                "subfolder": "子目录", "label": "恢复标签名", "origin": "generated",
            }]}))
            archive.writestr("files/archive.txt", "ZIP 原始内容")
        self.plans = []

    def tearDown(self) -> None:
        cleanup_extracted_zips(self.plans)
        self.repo.conn.close()
        self.temp.cleanup()

    def scan(self, paths: list[Path]):
        plans = scan_folders(paths, self.repo)
        self.plans.extend(plans)
        return plans

    def assert_zip_import(self, pid: int) -> None:
        project = self.repo.get_project(pid)
        self.assertEqual(project.storage_mode, "copy")
        self.assertEqual(project.title, "ZIP 项目")
        self.assertEqual(project.tags, ["恢复标签"])
        files = self.repo.list_files(pid)
        self.assertEqual(len(files), 1)
        item = files[0]
        self.assertTrue(item.is_relative)
        self.assertEqual(item.subfolder, "子目录")
        self.assertEqual(item.label, "恢复标签名")
        self.assertEqual(item.origin, "generated")
        self.assertEqual(project.cover_file_id, item.id)
        self.assertEqual(self.library.resolve(item.path, item.is_relative).read_text(encoding="utf-8"), "ZIP 原始内容")
        self.assertTrue(self.zip_path.is_file())

    def test_sync_zip_overrides_link_and_survives_cleanup(self) -> None:
        self.repo.set_setting("storage_recycle_source", "1")
        plan = self.scan([self.zip_path])[0]
        options = ImportOptions(storage_mode="link")
        with patch("app.storage_cleanup.move_to_trash") as trash:
            result = import_folder_as_project(self.repo, self.library, plan, options)
            trash.assert_not_called()
        self.assertEqual(result.warnings, [])
        self.assertEqual(options.storage_mode, "link")
        cleanup_extracted_zips([plan])
        self.assertFalse(plan.folder.exists())
        self.assert_zip_import(result.project_id)

    def test_unreadable_packages_are_reported_without_creating_projects(self) -> None:
        bad = self.root / "损坏.zip"
        bad.write_bytes(b"invalid")
        window = QMainWindow()
        window.repo = self.repo
        missing = self.root / "已移走的项目包.zip"
        def run_inline(_parent, _title, _message, work, **callbacks):
            callbacks["on_done"](work(lambda *args: None, lambda: False))
        with patch("tempfile.tempdir", str(self.root)), patch("app.ui.mw_dnd.warn") as warning, patch(
            "app.ui.mw_dnd.run_with_progress", side_effect=run_inline,
        ):
            DnDMixin._run_batch_folder_import(window, [bad, missing])
            detail = warning.call_args.kwargs["detailed"]
            for expected in (str(bad), str(missing), "打开 ZIP", "BadZipFile", "FileNotFoundError"):
                self.assertIn(expected, detail)
            plan, = self.scan([bad])
            with self.assertRaisesRegex(ValueError, "BadZipFile"):
                import_folder_as_project(self.repo, self.library, plan, ImportOptions())
        self.assertEqual(self.repo.count_projects_total(), 0)
        self.assertEqual(list(self.root.glob("llm_cabinet_import_*")), [])
        self.assertEqual(bad.read_bytes(), b"invalid")

    def test_partial_unpack_is_cleaned_and_other_plans_survive(self) -> None:
        def partial(_archive, dest: Path, **_callbacks) -> None:
            (dest / "partial.txt").touch()
            raise OSError("测试解包中断")

        with patch("tempfile.tempdir", str(self.root)), patch("app.importer._safe_extract_zip", partial):
            failed, good = self.scan([self.zip_path, self.folder])
        self.assertIn("无法导入", failed.status_text)
        self.assertIn("已清理", failed.scan_error)
        self.assertIn("OSError", failed.scan_error)
        self.assertEqual(list(self.root.glob("llm_cabinet_import_*")), [])
        result = import_folder_as_project(self.repo, self.library, good, ImportOptions())
        self.assertEqual(result.n_files, 1)

    def test_ordinary_folder_keeps_root_and_files_subfolder(self) -> None:
        (self.folder / "files").mkdir()
        (self.folder / "files" / "资料.txt").touch()
        (self.folder / "README.md").write_text("项目正文", encoding="utf-8")
        (self.folder / "files.json").write_text('{"files":["普通数据"]}', encoding="utf-8")
        plan, = self.scan([self.folder])
        result = import_folder_as_project(self.repo, self.library, plan, ImportOptions())
        self.assertEqual(result.warnings, [])
        self.assertEqual({(Path(f.path).name, f.subfolder) for f in self.repo.list_files(result.project_id)},
                         {("README.md", ""), ("ordinary.txt", ""), ("files.json", ""), ("资料.txt", "files")})

    def test_missing_declared_file_is_reported(self) -> None:
        plan, = self.scan([self.zip_path])
        (plan.folder / "files" / "archive.txt").unlink()
        result = import_folder_as_project(self.repo, self.library, plan, ImportOptions())
        self.assertEqual(result.n_files, 0)
        details = "\n".join(result.warnings)
        for expected in (str(self.zip_path), "files/archive.txt", "读取导入清单", "FileNotFoundError"):
            self.assertIn(expected, details)

    def test_invalid_cover_id_preserves_readable_file(self) -> None:
        plan, = self.scan([self.zip_path])
        manifest = plan.folder / "files.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["files"][0]["id"] = "旧编号"
        manifest.write_text(json.dumps(data), encoding="utf-8")
        result = import_folder_as_project(self.repo, self.library, plan, ImportOptions())
        self.assertEqual(result.n_files, 1)
        self.assertIn("旧编号", "\n".join(result.warnings))
        self.assertIsNone(self.repo.get_project(result.project_id).cover_file_id)

    def test_zip_round_trip_preserves_real_names_in_both_structures(self) -> None:
        from app.exporter import ExportOptions, export_project
        from app.models import FileItem, Project

        project = Project(title="原名回环")
        project.id = self.repo.save_project(project)
        source = self.folder / "12__正文_3.md"
        source.write_text("测试", encoding="utf-8")
        self.repo.add_file(FileItem(project_id=project.id, path=str(source), subfolder="文章"))
        for preserve in (True, False):
            package = export_project(self.repo, self.library, project, ExportOptions(
                self.root, export_format="zip", preserve_structure=preserve))
            plan, = self.scan([package.project_dir])
            result = import_folder_as_project(self.repo, self.library, plan, ImportOptions())
            item, = self.repo.list_files(result.project_id)
            self.assertEqual((Path(item.path).name, item.subfolder), (source.name, "文章"))
            self.assertEqual(self.library.resolve(item.path, True).read_text(encoding="utf-8"), "测试")

    def test_menu_shortcuts_and_cancel(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QAction
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QFileDialog
        from app.cabinet import CabinetConfig
        from app.ui.main_window import MainWindow
        from selftests.gui_main_window_regressions import _close_window

        win = MainWindow(self.repo, self.library, db_path=self.root / "test.db",
                         library_root=self.root, cabinet_config=CabinetConfig(self.root, []))
        try:
            win.show()
            win.activateWindow()
            win.proj_view.setFocus()
            self.app.processEvents()
            with patch.object(QFileDialog, "getOpenFileNames", return_value=([], "")) as files, patch.object(
                QFileDialog, "getOpenFileName", return_value=("", "")
            ) as archive, patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.folder)) as folder, patch.object(
                win, "_run_batch_folder_import"
            ) as start:
                QTest.keyClick(win.proj_view, Qt.Key_I, Qt.ControlModifier)
                files.assert_called_once()
                archive.assert_not_called()
                QTest.keyClick(win.proj_view, Qt.Key_I, Qt.ControlModifier | Qt.ShiftModifier)
                archive.assert_called_once()
                folder.assert_not_called()
                start.assert_not_called()
                next(a for a in win.findChildren(QAction) if a.text() == "选择项目包目录…").trigger()
                start.assert_called_once_with([str(self.folder)])
        finally:
            _close_window(win)

    def test_staged_mixed_batch_keeps_each_mode(self) -> None:
        for mode in ("link", "copy"):
            with self.subTest(mode=mode):
                plans = self.scan([self.zip_path, self.folder])
                options = ImportOptions(storage_mode=mode)
                ids = []
                for plan in plans:
                    warnings = []
                    project = prepare_project_from_plan(self.repo, plan, options, warnings)
                    project.id = self.repo.save_project(project)
                    files = copy_files_for_import(self.library, project.id, plan, options, warnings)
                    self.assertEqual(write_import_file_rows(self.repo, project, plan, files, warnings, library=self.library), 1)
                    self.assertEqual(warnings, [])
                    ids.append(project.id)
                cleanup_extracted_zips(plans)
                self.assert_zip_import(ids[0])
                self.assertEqual(self.repo.get_project(ids[1]).storage_mode, mode)
                item = self.repo.list_files(ids[1])[0]
                self.assertEqual(item.is_relative, mode == "copy")
                self.assertEqual(self.library.resolve(item.path, item.is_relative).read_text(encoding="utf-8"), "普通内容")
                self.assertEqual(options.storage_mode, mode)

    def test_dialog_defaults_and_zip_notice(self) -> None:
        mixed = self.scan([self.zip_path, self.folder])
        for plans, default, expected in (
            (mixed, "link", "link"), (mixed, "copy", "copy"),
            ([mixed[0]], "link", "copy"), ([mixed[1]], "copy", "copy"),
        ):
            with self.subTest(count=len(plans), default=default):
                dialog = ImportDialog(plans, default_storage_mode=default)
                try:
                    self.assertEqual(dialog.options().storage_mode, expected)
                    if plans[0].is_zip:
                        labels = "\n".join(label.text() for label in dialog.findChildren(QLabel))
                        self.assertIn("ZIP 包内文件始终复制到仓储", labels)
                        self.assertEqual(dialog.tree.topLevelItem(0).text(0), self.zip_path.name)
                        self.assertIn("复制到仓储", dialog.tree.topLevelItem(0).text(1))
                    if len(plans) == 1 and plans[0].is_zip:
                        self.assertFalse(dialog._rb_link.isEnabled())
                finally:
                    dialog.close()
                    dialog.deleteLater()

    def test_zip_title_uses_original_package_name(self) -> None:
        plan = self.scan([self.zip_path])[0]
        self.assertNotEqual(plan.folder.name, self.zip_path.stem)
        for source, has_title, expected in (
            ("project_json", True, "ZIP 项目"),
            ("folder_name", True, self.zip_path.stem),
            ("project_json", False, self.zip_path.stem),
        ):
            with self.subTest(source=source, has_title=has_title):
                if not has_title:
                    plan.project_json["project"].pop("title")
                project = prepare_project_from_plan(
                    self.repo, plan, ImportOptions(title_source=source), [],
                )
                self.assertEqual(project.title, expected)
        plain_zip = self.root / "无配置包.zip"
        with zipfile.ZipFile(plain_zip, "w") as archive:
            archive.writestr("sample.txt", "无配置")
        plain_plan = self.scan([plain_zip])[0]
        project = prepare_project_from_plan(self.repo, plain_plan, ImportOptions(), [])
        self.assertEqual(project.title, plain_zip.stem)

    def test_dropzone_mixed_inputs_have_explicit_choices(self) -> None:
        loose_file = self.root / "散文件.txt"
        loose_file.write_text("散文件内容", encoding="utf-8")
        paths = [str(self.zip_path), str(self.folder), str(loose_file)]
        expanded = [self.zip_path, self.folder / "ordinary.txt", loose_file]
        for answer in ("yes", "no", "cancel"):
            with self.subTest(answer=answer):
                window = SimpleNamespace(
                    _drop_busy=False, _hide_drop_zone=Mock(),
                    _filter_library_paths=Mock(side_effect=lambda items: items),
                    _run_batch_folder_import=Mock(), _expand_paths=Mock(return_value=expanded),
                    _warn_if_deep_or_large=Mock(return_value=True), _drop_create_project=Mock(),
                )
                with patch("app.ui.mw_dnd.ask_yes_no_cancel", return_value=answer) as ask:
                    DnDMixin._on_dropzone_dropped(window, paths)
                message = ask.call_args.args[2]
                self.assertIn("1 个 ZIP 文件、1 个普通文件夹和 1 个普通散文件", message)
                self.assertIn("1 个普通散文件本次不导入", message)
                self.assertIn("所有内容作为普通文件加入同一个新项目", message)
                self.assertEqual(ask.call_args.kwargs["no"], "按普通文件添加")
                self.assertNotIn("解压为文件夹", message)
                if answer == "yes":
                    window._run_batch_folder_import.assert_called_once_with([self.zip_path, self.folder])
                    window._expand_paths.assert_not_called()
                    window._drop_create_project.assert_not_called()
                elif answer == "no":
                    window._run_batch_folder_import.assert_not_called()
                    window._expand_paths.assert_called_once_with(paths)
                    window._drop_create_project.assert_called_once_with(expanded, source_paths=paths)
                else:
                    window._run_batch_folder_import.assert_not_called()
                    window._expand_paths.assert_not_called()
                    window._drop_create_project.assert_not_called()
                self.assertFalse(window._drop_busy)
                self.assertEqual(self.repo.list_projects(), [])
                self.assertTrue(self.zip_path.is_file())
                self.assertEqual(loose_file.read_text(encoding="utf-8"), "散文件内容")

    def test_dropzone_folder_with_zip_suffix_stays_a_folder(self) -> None:
        folder = self.root / "目录.zip"
        folder.mkdir()
        paths = [str(self.zip_path), str(folder)]
        window = SimpleNamespace(
            _drop_busy=False, _hide_drop_zone=Mock(),
            _filter_library_paths=Mock(side_effect=lambda items: items),
            _run_batch_folder_import=Mock(),
        )
        with patch("app.ui.mw_dnd.ask_yes_no_cancel", return_value="yes") as ask:
            DnDMixin._on_dropzone_dropped(window, paths)
        self.assertIn("1 个 ZIP 文件、1 个普通文件夹和 0 个普通散文件", ask.call_args.args[2])
        window._run_batch_folder_import.assert_called_once_with([self.zip_path, folder])
        _, directory_plan = self.scan([self.zip_path, folder])
        self.assertFalse(directory_plan.is_zip)
        self.assertEqual(directory_plan.folder, folder)
        self.assertEqual(directory_plan.parse_error, "")

    def test_batch_entry_reads_library_default(self) -> None:
        for mode in ("link", "copy"):
            with self.subTest(mode=mode):
                self.repo.set_setting("default_storage_mode", mode)
                window = QMainWindow()
                window.repo = self.repo
                window.library = self.library
                window.refresh_projects = lambda: None
                window._select_project_by_id = lambda pid: None
                created_dialogs = []

                def create_dialog(*args, **kwargs):
                    dialog = ImportDialog(*args, **kwargs)
                    self.assertEqual(dialog.options().storage_mode, mode)
                    created_dialogs.append(dialog)
                    self.plans.extend(dialog._plans)
                    return dialog

                def run_inline(_parent, _title, _message, work, **callbacks):
                    callbacks["on_done"](work(lambda *args: None, lambda: False))

                before = {p.id for p in self.repo.list_projects()}
                try:
                    with patch("app.ui.import_dialog.ImportDialog", side_effect=create_dialog), patch.object(
                        ImportDialog, "exec", return_value=QDialog.Accepted,
                    ), patch("app.ui.mw_dnd.run_with_progress", side_effect=run_inline), patch(
                        "app.ui.mw_dnd.info",
                    ) as info:
                        DnDMixin._run_batch_folder_import(window, [self.zip_path, self.folder])
                        info.assert_not_called()
                    projects = [p for p in self.repo.list_projects() if p.id not in before]
                    self.assertEqual(len(projects), 2)
                    for project in projects:
                        if project.title == "ZIP 项目":
                            self.assert_zip_import(project.id)
                        else:
                            self.assertEqual(project.storage_mode, mode)
                            self.assertEqual(self.repo.list_files(project.id)[0].is_relative, mode == "copy")
                    self.assertFalse(created_dialogs[0]._plans[0].folder.exists())
                finally:
                    for dialog in created_dialogs:
                        dialog.close()
                        dialog.deleteLater()
                    window.close()
                    window.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
