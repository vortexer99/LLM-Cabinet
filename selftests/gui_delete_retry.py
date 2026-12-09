"""删除失败及重试回归：仅显式临时库、合成文件、模拟回收，禁止真实回收站。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt

from app.models import FileItem, Project
from selftests.gui_main_window_regressions import _app, _close_window, _find_file_tree_item, _window


class DeleteRetryTests(unittest.TestCase):
    """覆盖文件/目录/多项目删除，失败记录保留且所有磁盘动作均隔离。"""

    def setUp(self) -> None:
        self.app = _app()
        self.temp = tempfile.TemporaryDirectory(prefix="cabinet_delete_retry_")
        self.root = Path(self.temp.name).resolve()
        self.win, self.repo = _window(self.root)
        self.trash = self.root / "fake-trash"
        self.trash.mkdir()
        self.blocked = set()
        self.permanent = set()
        self.recycled = []
        self.reports = []
        self.stack = ExitStack()
        for module in ("app.ui.mw_files", "app.ui.mw_projects"):
            self.stack.enter_context(patch(f"{module}.confirm", return_value=True))
            for channel in ("info", "warn"):
                self.stack.enter_context(patch(f"{module}.{channel}", side_effect=lambda parent, title, text, **kwargs: self.reports.append((title, text, kwargs))))
            self.stack.enter_context(patch(f"{module}.move_to_trash", side_effect=self.recycle))
        self.stack.enter_context(patch("app.utils.move_to_trash", side_effect=AssertionError("禁止真实回收站")))

    def tearDown(self) -> None:
        self.stack.close()
        _close_window(self.win)
        self.repo.conn.close()
        self.temp.cleanup()

    def recycle(self, raw: Path) -> str:
        source = Path(raw).resolve()
        self.assertTrue(source.is_relative_to(self.root), f"禁止处理测试目录以外的文件：{source}")
        self.recycled.append(source)
        if source in self.blocked:
            raise PermissionError("模拟仓储文件被占用")
        if source in self.permanent:
            source.unlink()
            return "deleted"
        source.rename(self.trash / f"{len(self.recycled)}-{source.name}")
        return "trash"

    def project(self, name="测试项目") -> int:
        return self.repo.save_project(Project(title=name))

    def file(self, pid: int, name: str, *, stored=True, subfolder="") -> FileItem:
        directory = self.root / "sources" / str(pid)
        directory.mkdir(parents=True, exist_ok=True)
        source = directory / name
        source.write_text(f"合成内容：{pid}/{name}", encoding="utf-8")
        path = self.win.library.import_copy(pid, source) if stored else str(source)
        fid = self.repo.add_file(FileItem(project_id=pid, path=path, is_relative=stored, subfolder=subfolder, label=name))
        return self.repo.get_file(fid)

    def physical(self, file):
        return self.win.library.resolve(file.path, file.is_relative).resolve()

    def show(self, pid):
        self.win.refresh_projects()
        self.win._select_project_by_id(pid)
        self.win.tbl_files.expandAll()
        self.app.processEvents()

    def remove_files(self, pid, ids=(), folders=()):
        self.show(pid)
        self.reports.clear()
        with patch.object(self.win, "_selected_file_ids", return_value=list(ids)), patch.object(
            self.win, "_selected_dir_subfolders", return_value=list(folders),
        ):
            self.win.action_delete_files()
        self.assertLessEqual(len(self.reports), 1)
        return self.reports[0] if self.reports else ("statusBar", self.win.statusBar().currentMessage(), {"detailed": None})

    def remove_projects(self, ids):
        self.reports.clear()
        with patch.object(self.win, "_selected_project_ids", return_value=list(ids)):
            self.win.action_delete_project()
        self.assertLessEqual(len(self.reports), 1)
        return self.reports[0] if self.reports else ("statusBar", self.win.statusBar().currentMessage(), {"detailed": None})

    def test_occupied_single_storage_record_and_file_survive_then_retry(self):
        pid = self.project()
        file = self.file(pid, "blocked.txt")
        source = self.physical(file)
        self.blocked.add(source)
        with self.assertLogs("llm_cabinet.ui"):
            _, summary, options = self.remove_files(pid, [file.id])
        self.assertEqual(self.repo.get_file(file.id), file)
        self.assertTrue(source.is_file())
        self.assertIn("已移除文件记录：0 个", summary)
        self.assertIn("保留失败文件记录：1 个", summary)
        for text in (str(source), f"文件 ID：{file.id}", "失败阶段：回收仓储文件", "PermissionError", "记录保留"):
            self.assertIn(text, options["detailed"])
        self.blocked.clear()
        self.remove_files(pid, [file.id])
        self.assertEqual(self.reports, [])
        self.assertIsNone(self.repo.get_file(file.id))
        self.assertFalse(source.exists())

    def test_mixed_subtree_removal_keeps_failed_item_and_explicit_directories(self):
        pid = self.project()
        good = self.file(pid, "good.txt", subfolder="组/成功")
        bad = self.file(pid, "bad.txt", subfolder="组/失败")
        link = self.file(pid, "link.txt", stored=False, subfolder="组")
        unrelated = self.file(pid, "unrelated.txt", subfolder="组外")
        self.win._save_explicit_subfolders(pid, {"组/成功/空目录", "组/失败", "组外/保留"})
        self.blocked.add(self.physical(bad))
        link_source = self.physical(link)
        with self.assertLogs("llm_cabinet.ui"):
            _, summary, _ = self.remove_files(pid, folders=["组"])
        self.assertIn("已移除文件记录：2 个", summary)
        self.assertIn("保留失败文件记录：1 个", summary)
        self.assertIsNone(self.repo.get_file(good.id))
        self.assertIsNone(self.repo.get_file(link.id))
        self.assertEqual(self.repo.get_file(bad.id), bad)
        self.assertEqual(self.repo.get_file(unrelated.id), unrelated)
        self.assertTrue(link_source.is_file())
        self.assertIn("组/失败", self.win._load_explicit_subfolders(pid))
        self.blocked.clear()
        self.remove_files(pid, folders=["组"])
        self.assertEqual(self.win._load_explicit_subfolders(pid), {"组外/保留"})

    def test_multi_project_partial_failure_preserves_failed_project_and_unknown_content(self):
        first, second = self.project("失败项目"), self.project("成功项目")
        failed = self.file(first, "occupied.txt")
        success = self.file(first, "deleted.txt")
        link = self.file(first, "keep-link.txt", stored=False)
        other = self.file(second, "other.txt")
        other_link = self.file(second, "other-link.txt", stored=False)
        unknown = self.physical(other).parent / "unregistered.bin"
        unknown.write_bytes(b"unregistered must survive")
        self.blocked.add(self.physical(failed))
        with self.assertLogs("llm_cabinet.ui"):
            _, summary, options = self.remove_projects([first, second])
        self.assertIsNotNone(self.repo.get_project(first))
        self.assertEqual([f.id for f in self.repo.list_files(first)], [failed.id])
        self.assertIsNone(self.repo.get_project(second))
        self.assertIsNone(self.repo.get_file(success.id))
        self.assertIn("已删除项目：1 个；保留项目：1 个", summary)
        self.assertIn("已移除文件记录：4 个", summary)
        self.assertTrue(self.physical(link).is_file())
        self.assertTrue(self.physical(other_link).is_file())
        self.assertEqual(unknown.read_bytes(), b"unregistered must survive")
        self.assertNotIn(unknown.resolve(), self.recycled)
        self.assertIn(str(unknown), options["detailed"])
        self.blocked.clear()
        self.remove_projects([first])
        self.assertIsNone(self.repo.get_project(first))

    def test_file_db_failure_rolls_back_only_failed_record_and_retry_handles_missing_source(self):
        pid = self.project()
        bad, good = self.file(pid, "db-fail.txt"), self.file(pid, "db-ok.txt")
        delete = self.repo.delete_file

        def partial_failure(fid):
            if fid == bad.id:
                self.repo.conn.execute("DELETE FROM files WHERE id=?", (fid,))
                raise RuntimeError("模拟文件记录删除失败")
            delete(fid)

        with patch.object(self.repo, "delete_file", side_effect=partial_failure), self.assertLogs("llm_cabinet.ui"):
            _, summary, options = self.remove_files(pid, [bad.id, good.id])
        self.assertEqual(self.repo.get_file(bad.id), bad)
        self.assertIsNone(self.repo.get_file(good.id))
        self.assertFalse(self.physical(bad).exists())
        self.assertFalse(self.repo.conn.in_transaction)
        self.assertIn("已移除文件记录：1 个", summary)
        self.assertIn("失败阶段：删除文件数据库记录", options["detailed"])
        self.assertIn("仓储文件已移入回收站", options["detailed"])
        before = len(self.recycled)
        self.remove_files(pid, [bad.id])
        self.assertIsNone(self.repo.get_file(bad.id))
        self.assertEqual(len(self.recycled), before)

    def test_project_db_failure_rolls_back_project_and_continues_other_projects(self):
        first, second = self.project("DB失败项目"), self.project("正常项目")
        self.file(first, "first.txt")
        self.file(second, "second.txt")
        delete = self.repo.delete_project

        def partial_failure(pid):
            if pid == first:
                self.repo.conn.execute("DELETE FROM projects WHERE id=?", (pid,))
                raise RuntimeError("模拟项目删除失败")
            delete(pid)

        with patch.object(self.repo, "delete_project", side_effect=partial_failure), self.assertLogs("llm_cabinet.ui"):
            _, summary, options = self.remove_projects([first, second])
        self.assertIsNotNone(self.repo.get_project(first))
        self.assertEqual(self.repo.list_files(first), [])
        self.assertIsNone(self.repo.get_project(second))
        self.assertIn("已删除项目：1 个；保留项目：1 个", summary)
        self.assertIn("失败阶段：删除项目数据库记录", options["detailed"])
        self.assertFalse(self.repo.conn.in_transaction)
        self.remove_projects([first])
        self.assertIsNone(self.repo.get_project(first))

    def test_file_db_failure_during_project_delete_retains_project_for_retry(self):
        pid = self.project()
        file = self.file(pid, "project-file-db.txt")
        with patch.object(self.repo, "delete_file", side_effect=RuntimeError("模拟记录删除失败")), self.assertLogs("llm_cabinet.ui"):
            _, summary, _ = self.remove_projects([pid])
        self.assertIsNotNone(self.repo.get_project(pid))
        self.assertIsNotNone(self.repo.get_file(file.id))
        self.assertIn("已删除项目：0 个；保留项目：1 个", summary)
        self.remove_projects([pid])
        self.assertIsNone(self.repo.get_project(pid))

    def test_empty_logical_subtree_is_removed_from_file_remove_action(self):
        pid = self.project()
        self.win._save_explicit_subfolders(pid, {"空目录/子目录/叶子", "空目录外/保留"})
        _, summary, _ = self.remove_files(pid, folders=["空目录"])
        self.assertEqual(self.win._load_explicit_subfolders(pid), {"空目录外/保留"})
        self.assertIn("已移除逻辑目录：1 个", summary)
        self.assertEqual(self.reports, [])
        self.assertEqual(self.recycled, [])

    def test_dedicated_empty_directory_action_removes_explicit_descendants(self):
        pid = self.project()
        self.win._save_explicit_subfolders(pid, {"空父/子/叶子", "其它/保留"})
        self.show(pid)
        node = self.win.tbl_files.topLevelItem(0)
        for row in range(self.win.tbl_files.topLevelItemCount()):
            item = self.win.tbl_files.topLevelItem(row)
            if item.data(0, Qt.UserRole + 1) == "空父":
                node = item
                break
        self.win.tbl_files.setCurrentItem(node)
        self.win.action_delete_empty_subfolder()
        self.assertEqual(self.win._load_explicit_subfolders(pid), {"其它/保留"})
        self.assertEqual(self.recycled, [])

    def test_permanent_fallback_is_reported_once_for_file_and_project(self):
        for project_mode in (False, True):
            with self.subTest(project_mode=project_mode):
                pid = self.project(f"永久删除回退{project_mode}")
                file = self.file(pid, f"permanent-{project_mode}.txt")
                source = self.physical(file)
                self.permanent.add(source)
                _, summary, options = (self.remove_projects([pid]) if project_mode else self.remove_files(pid, [file.id]))
                self.assertIn("永久删除", summary)
                self.assertIn(str(source), options["detailed"])
                self.assertIn(f"文件 ID：{file.id}", options["detailed"])
                self.assertIn("回收站回退", options["detailed"])
                self.assertIsNone(self.repo.get_file(file.id))
                self.assertFalse(source.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
