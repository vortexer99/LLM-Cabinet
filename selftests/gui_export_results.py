"""使用临时库、合成文件与真实导出器，验证部分失败、取消和结果按钮。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import connect
from app.exporter import ExportOptions, export_project
from app.library import Library
from app.models import FileItem, Project
from app.repository import Repository
from app.ui.mw_projects import ProjectsMixin
from app.utils import OperationCancelled


class ExportResultTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = Repository(connect(root / "explicit.db"))
        self.addCleanup(self.repo.conn.close)
        self.library = Library(root / "library")
        self.project = Project(title="导出测试")
        self.project.id = self.repo.save_project(self.project)
        self.source = root / "正文.txt"
        self.source.write_text("正文", encoding="utf-8")
        self.repo.add_file(FileItem(project_id=self.project.id, path=str(self.source)))
        self.output = root / "out"
        self.output.mkdir()

    def test_result_lists_every_failed_file_and_opens_zip_parent(self) -> None:
        missing = [self.source.with_name(f"缺失{i}.txt") for i in range(9)]
        for path in missing:
            self.repo.add_file(FileItem(project_id=self.project.id, path=str(path)))
        result = export_project(self.repo, self.library, self.project, ExportOptions(
            self.output, include_readme=False, export_format="zip"))
        self.assertTrue(result.project_dir.is_file())
        self.assertEqual((result.n_files_copied, result.n_files_referenced, result.n_files_failed), (1, 0, 9))
        with patch("app.ui.mw_projects.confirm", return_value=True) as message, patch(
            "app.ui.mw_projects.open_with_default_app"
        ) as open_folder:
            ProjectsMixin()._show_export_result(result)
            open_folder.assert_called_once_with(self.output)
        detail = message.call_args.kwargs["detailed"]
        self.assertIn("复制失败：9", message.call_args.args[2])
        for path in missing:
            self.assertIn(str(path), detail)
        for value in ("文件 ID", "目标路径", "复制到导出包", "FileNotFoundError"):
            self.assertIn(value, detail)

    def test_cancel_during_copy_or_zip_cleans_only_current_output(self) -> None:
        before = self.output / self.project.title
        before.mkdir()
        marker = before / "此前已导出.txt"
        marker.touch()
        for output_format in ("directory", "zip"):
            def cancel(_done: int, total: int, _name: str) -> None:
                if output_format == "directory" or total == 0:
                    raise OperationCancelled()

            with self.subTest(output_format=output_format), self.assertRaises(OperationCancelled):
                export_project(self.repo, self.library, self.project,
                               ExportOptions(self.output, export_format=output_format), progress=cancel)
            self.assertEqual(list(self.output.iterdir()), [before])
            self.assertTrue(marker.is_file())
            self.assertTrue(self.source.is_file())

    def test_failed_copy_cleans_partial_file_and_preserves_intentional_references(self) -> None:
        def fail_copy(src: Path, dest: Path) -> None:
            dest.write_bytes(b"partial")
            raise OSError("模拟磁盘写入中断")

        with patch("app.exporter.shutil.copy2", side_effect=fail_copy):
            result = export_project(self.repo, self.library, self.project, ExportOptions(self.output))
        self.assertEqual(result.n_files_failed, 1)
        self.assertEqual(list((result.project_dir / "files").iterdir()), [])
        ref = export_project(self.repo, self.library, self.project, ExportOptions(self.output, copy_link_files=False))
        self.assertEqual((ref.n_files_referenced, ref.n_files_failed, ref.warnings), (1, 0, []))

    def test_cancel_batch_reports_completed_and_remaining_projects(self) -> None:
        from PySide6.QtWidgets import QDialog

        untouched = self.repo.save_project(Project(title="尚未开始"))
        missing = self.source.with_name("无法读取.txt")
        self.repo.add_file(FileItem(project_id=self.project.id, path=str(missing)))
        window = ProjectsMixin()
        window.repo = self.repo
        window.library = self.library
        def run_inline(_parent, _title, _label, work, *, on_done, on_error):
            # 完整写出首个目录包后，在下一项目开始前触发取消。
            on_done(work(lambda *_args: None, lambda: (self.output / self.project.title / "README.md").exists()))

        with patch("app.ui.mw_projects.ExportDialog") as create, patch(
            "app.ui.mw_projects.run_with_progress", side_effect=run_inline
        ), patch("app.ui.mw_projects.confirm", return_value=False) as summary:
            dialog = create.return_value
            dialog.exec.return_value = QDialog.Accepted
            dialog.target_root.return_value = self.output
            dialog.selected_projects.return_value = [0, 1]
            dialog.mode.return_value = "package"
            dialog.export_format.return_value = "directory"
            dialog.preserve_structure.return_value = True
            dialog.include_llm_history.return_value = False
            dialog.copy_link_files.return_value = dialog.include_readme.return_value = True
            window._export_batch([self.project.id, untouched])
        self.assertEqual(summary.call_count, 1)
        self.assertIn("取消", summary.call_args.args[1])
        self.assertIn("有提示 1 个", summary.call_args.args[2])
        self.assertIn("取消未完成 1 个", summary.call_args.args[2])
        self.assertIn(str(missing), summary.call_args.kwargs["detailed"])
        self.assertIn("《尚未开始》取消未完成", summary.call_args.kwargs["detailed"])
        self.assertEqual(len(list(self.output.iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
