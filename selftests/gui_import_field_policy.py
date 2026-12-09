"""批量导入字段策略回归：自造项目包、显式临时库和离屏 Qt。"""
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

from PySide6.QtWidgets import QApplication, QDialog, QMainWindow

from app.db import connect
from app.importer import ImportOptions, cleanup_extracted_zips, scan_folders
from app.library import Library
from app.models import Project
from app.repository import Repository
from app.ui.import_dialog import ImportDialog
from app.ui.mw_dnd import DnDMixin


class BatchFieldPolicyTests(unittest.TestCase):
    """确认全部完成前不写库；确认后各项目独立采用用户选择。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cabinet_import_policy_")
        self.root = Path(self.temp.name)
        self.repo = Repository(connect(self.root / "test.db"))
        self.library = Library(self.root / "library")
        self.window = QMainWindow()
        self.window.repo = self.repo
        self.window.library = self.library
        self.window.refresh_projects = Mock()
        self.window._select_project_by_id = Mock()
        self.plans = []
        self.options = ImportOptions(storage_mode="copy", field_policy="create", field_policy_apply_all=False)
        self.repo.save_project(Project(title="已有项目"))
        self.ordinary = self.root / "普通目录"
        self.ordinary.mkdir()
        (self.ordinary / "ordinary.txt").write_text("普通内容", encoding="utf-8")
        self.zip_path = self.root / "第一个项目包.zip"
        with zipfile.ZipFile(self.zip_path, "w") as archive:
            archive.writestr("project.json", self.metadata("自动创建项目", "独立新建字段", "创建值"))
            archive.writestr("sample.txt", "ZIP 内容")
        self.append_folder = self.make_folder("追加项目", "保留描述字段", "追加值")
        self.ignore_folder = self.make_folder("忽略项目", "忽略字段", "忽略值")

    def tearDown(self) -> None:
        cleanup_extracted_zips(self.plans)
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.repo.conn.close()
        self.temp.cleanup()

    @staticmethod
    def metadata(title: str, field: str, value: str) -> str:
        return json.dumps({
            "schema": "llm-cabinet/project-export@4",
            "project": {"title": title, "description_md": "原始描述"},
            "field_values": [{"field_name": field, "value": value}],
            "fields_snapshot": [{"name": field, "type": "text"}],
            "tags": ["导入标签"],
        }, ensure_ascii=False)

    def make_folder(self, title: str, field: str, value: str) -> Path:
        folder = self.root / title
        folder.mkdir()
        (folder / "project.json").write_text(self.metadata(title, field, value), encoding="utf-8")
        (folder / "sample.txt").write_text(title, encoding="utf-8")
        return folder

    def snapshot(self) -> tuple:
        """只读取本用例显式创建的临时库，连关联表一起比较。"""
        return tuple(self.repo.conn.iterdump())

    def run_batch(self, paths: list[Path], decisions: list[str | None]):
        before = self.snapshot()
        pending = iter(decisions)
        asked = []

        def scan(paths, repo, **callbacks):
            plans = scan_folders(paths, repo, **callbacks)
            self.plans.extend(plans)
            return plans

        def ask(source, fields, parent):
            self.assertEqual(self.snapshot(), before, "逐项确认结束前不得写入任何库记录")
            self.assertEqual(list(self.library.root.iterdir()), [], "逐项确认结束前不得复制文件")
            asked.append((source, fields))
            policy = next(pending)
            return SimpleNamespace(
                exec=lambda: QDialog.Rejected if policy is None else QDialog.Accepted,
                policy=lambda: policy,
            )

        def run_inline(_parent, _title, _message, work, **callbacks):
            callbacks["on_done"](work(lambda *args: None, lambda: False))

        with patch("app.importer.scan_folders", side_effect=scan), patch(
            "app.ui.import_dialog.ImportDialog", return_value=SimpleNamespace(
                exec=lambda: QDialog.Accepted, options=lambda: self.options,
            ),
        ), patch("app.ui.import_dialog.FieldPolicyAskDialog", side_effect=ask), patch(
            "app.ui.mw_dnd.run_with_progress", side_effect=run_inline,
        ) as worker, patch("app.ui.mw_dnd.info"), patch("app.ui.mw_dnd.error") as error:
            DnDMixin._run_batch_folder_import(self.window, paths)
            error.assert_not_called()
        return before, asked, worker

    def test_cancel_first_question_leaves_database_and_files_unchanged(self) -> None:
        before, asked, worker = self.run_batch([self.ordinary, self.zip_path, self.append_folder], [None])
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0][0], self.zip_path)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.library.root.iterdir()), [])
        self.assertFalse(self.plans[1].folder.exists())
        self.assertTrue(self.zip_path.exists())
        self.assertEqual([call.args[1] for call in worker.call_args_list], ["扫描导入来源"])
        self.assertIn("已取消批量导入", self.window.statusBar().currentMessage())

    def test_cancel_later_question_does_not_create_earlier_fields(self) -> None:
        before, asked, worker = self.run_batch([self.ordinary, self.zip_path, self.append_folder], ["create", None])
        self.assertEqual(len(asked), 2)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.library.root.iterdir()), [])
        self.assertFalse(self.plans[1].folder.exists())
        self.assertEqual([call.args[1] for call in worker.call_args_list], ["扫描导入来源"])

    def test_success_applies_each_project_policy_after_all_decisions(self) -> None:
        _, asked, worker = self.run_batch(
            [self.ordinary, self.zip_path, self.append_folder, self.ignore_folder],
            ["create", "append_to_desc", "ignore"],
        )
        self.assertEqual(len(asked), 3)
        self.assertEqual([call.args[1] for call in worker.call_args_list], ["扫描导入来源", "批量导入文件夹"])
        projects = {p.title: p for p in self.repo.list_projects()}
        self.assertEqual(len(projects), 5)
        fields = {f.name: f.id for f in self.repo.list_fields()}
        self.assertIn("独立新建字段", fields)
        self.assertNotIn("保留描述字段", fields)
        self.assertNotIn("忽略字段", fields)
        self.assertEqual(projects["自动创建项目"].field_values[fields["独立新建字段"]], "创建值")
        self.assertIn("保留描述字段", projects["追加项目"].description_md)
        self.assertIn("追加值", projects["追加项目"].description_md)
        self.assertEqual(projects["忽略项目"].description_md, "原始描述")
        self.assertFalse(self.plans[1].folder.exists())
        for title in (self.ordinary.name, "自动创建项目", "追加项目", "忽略项目"):
            files = self.repo.list_files(projects[title].id)
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].is_relative)
            self.assertTrue(self.library.resolve(files[0].path, files[0].is_relative).is_file())

    def test_dialog_only_shows_applicable_metadata_options(self) -> None:
        metadata_folder = self.make_folder("已匹配项目", self.repo.list_fields()[0].name, "已有字段值")
        plans = scan_folders([self.ordinary, self.zip_path, metadata_folder], self.repo)
        self.plans.extend(plans)
        for subset, show_title, show_fields in (
            ([plans[0]], False, False), (plans, True, True),
            ([plans[1]], True, True), ([plans[2]], True, False),
        ):
            with self.subTest(count=len(subset), title=show_title):
                dialog = ImportDialog(subset)
                try:
                    dialog.show()
                    self.app.processEvents()
                    self.assertEqual(dialog._title_options.isVisible(), show_title)
                    self.assertEqual(dialog._field_options.isVisible(), show_fields)
                    self.assertTrue(dialog._rb_link.isVisible())
                    if not show_title:
                        self.assertEqual(dialog.options().title_source, "folder_name")
                finally:
                    dialog.close()
                    dialog.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
