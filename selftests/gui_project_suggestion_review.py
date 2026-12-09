"""项目建议审阅回归：暂存、取消、原子保存、失败和并发更新。

只连接显式临时库，所有项目和建议均由测试生成，不访问用户数据库。
"""
from __future__ import annotations

import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from app.db import connect
from app.library import Library
from app.llm.queue import LLMTaskQueue
from app.models import Project
from app.repository import Repository
from app.ui.mw_projects import ProjectsMixin
from app.ui.project_dialog import ProjectDialog
from selftests._common import T, closing_repos


def _dispose(dialog: ProjectDialog) -> None:
    dialog.reject()
    dialog.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    QApplication.processEvents()


def _fixture(repo: Repository) -> tuple[int, int, int]:
    fields = {field.key: field for field in repo.list_fields()}
    description, tags = fields["description"].id, fields["tags"].id
    pid = repo.save_project(Project(title="审阅测试", description_md="原说明", tags=["原标签"]))
    repo.add_suggestions(pid, None, [(description, "建议说明"), (tags, "建议标签")])
    return pid, description, tags


def test_cancellation(repo: Repository, t: T) -> None:
    """单条/全部决定经过取消、Esc、关闭后仍保持待审。"""
    for action in ("apply", "reject", "accept_all", "reject_all"):
        for cancel in ("reject", "escape", "close"):
            pid, description, _tags = _fixture(repo)
            original = repo.get_project(pid)
            dialog = ProjectDialog(original, repo)
            try:
                dialog.show()
                QApplication.processEvents()
                if action == "apply":
                    dialog._apply_one(description)
                elif action == "reject":
                    dialog._reject_one(description)
                else:
                    getattr(dialog, "_" + action)()
                t.assert_eq(f"{action} 暂存时仍有两条待审", len(repo.list_pending_suggestions(pid)), 2)
                if cancel == "escape":
                    QTest.keyClick(dialog, Qt.Key_Escape)
                else:
                    getattr(dialog, cancel)()
                t.assert_eq(f"{action}/{cancel} 结果取消", dialog.result(), QDialog.Rejected)
                t.assert_eq(f"{action}/{cancel} 保留两条待审", len(repo.list_pending_suggestions(pid)), 2)
                t.assert_eq(f"{action}/{cancel} 数据库值未改", repo.get_project(pid).description_md, "原说明")
                t.assert_eq(f"{action}/{cancel} 调用方对象未改", original.description_md, "原说明")
            finally:
                _dispose(dialog)


def test_save_and_failures(repo: Repository, t: T) -> None:
    """真实 SQLite 失败必须同时回滚字段和建议状态，并允许重试。"""
    pid, description, tags = _fixture(repo)
    dialog = ProjectDialog(repo.get_project(pid), repo)
    try:
        dialog._apply_one(description)
        dialog._reject_one(tags)
        title_field = next(field for field in repo.list_fields() if field.is_title)
        title_editor = dialog._editors[title_field.id][1]
        title_editor.setText("")
        with patch("app.ui.project_dialog.warn") as warning:
            dialog._accept()
        t.assert_eq("空标题提示", warning.call_count, 1)
        t.assert_eq("校验失败保留待审", len(repo.list_pending_suggestions(pid)), 2)
        title_editor.setText("保存后的标题")
        repo.conn.execute("CREATE TEMP TRIGGER fail_project_save BEFORE UPDATE ON projects BEGIN SELECT RAISE(ABORT, '模拟保存失败'); END")
        repo.conn.commit()
        with patch("app.ui.project_dialog.warn") as warning, patch("app.ui.project_dialog.logging.exception"):
            dialog._accept()
        t.assert_eq("写入失败提示", warning.call_count, 1)
        t.assert_eq("失败未接受对话框", dialog.result(), QDialog.Rejected)
        t.assert_eq("写入失败回滚所有建议状态", len(repo.list_pending_suggestions(pid)), 2)
        t.assert_eq("写入失败保留原字段", repo.get_project(pid).description_md, "原说明")
        repo.conn.execute("DROP TRIGGER fail_project_save")
        repo.conn.commit()
        dialog._accept()
        t.assert_eq("重试成功接受对话框", dialog.result(), QDialog.Accepted)
        t.assert_eq("保存应用值", repo.get_project(pid).description_md, "建议说明")
        t.assert_eq("驳回不改变字段", repo.get_project(pid).tags, ["原标签"])
        t.assert_eq("保存后无待审", repo.list_pending_suggestions(pid), [])
        statuses = [row[0] for row in repo.conn.execute("SELECT status FROM project_field_suggestions WHERE project_id=? ORDER BY id", (pid,))]
        t.assert_eq("保存对应审阅状态", statuses, ["applied", "rejected"])
    finally:
        _dispose(dialog)


def test_concurrent_update(repo: Repository, path: Path, t: T) -> None:
    pid, description, tags = _fixture(repo)
    dialog = ProjectDialog(repo.get_project(pid), repo)
    try:
        # 先处理仍有效的记录，再遇到并发更新，验证整个事务回滚。
        dialog._reject_one(description)
        dialog._apply_one(tags)
        other = Repository(connect(path))
        with closing_repos(other):
            other.add_suggestions(pid, None, [(tags, "更新后的建议")])
        with patch("app.ui.project_dialog.warn") as warning, patch("app.ui.project_dialog.logging.exception"):
            dialog._accept()
        t.assert_in("并发提示重新打开", "重新打开", warning.call_args.args[2])
        t.assert_eq("并发冲突未关闭为接受", dialog.result(), QDialog.Rejected)
        t.assert_eq("冲突回滚前面已处理的建议", len(repo.list_pending_suggestions(pid)), 2)
        t.assert_eq("冲突不写过期建议值", repo.get_project(pid).tags, ["原标签"])
        statuses = [row[0] for row in repo.conn.execute("SELECT status FROM project_field_suggestions WHERE project_id=? ORDER BY id", (pid,))]
        t.assert_eq("保留 superseded 及新待审", statuses, ["pending", "superseded", "pending"])
    finally:
        _dispose(dialog)


def test_queue_shares_review_lock(repo: Repository, path: Path, t: T) -> None:
    """后台队列与窗口使用同一连接，后台提交不得提前结束审阅事务。"""
    pid, _, _ = _fixture(repo)
    suggestion = repo.list_pending_suggestions(pid)[0]
    queue = LLMTaskQueue(repo, Library(path.parent / "library"), lambda: None)

    def queue_can_write() -> bool:
        if not queue._db_lock.acquire(blocking=False):
            return False
        queue._db_lock.release()
        return True

    save_project = repo.save_project
    with ThreadPoolExecutor(max_workers=1) as worker:
        def check_and_save(project: Project, *, commit: bool) -> int:
            t.assert_true("事务中后台队列不能抢先提交", not worker.submit(queue_can_write).result())
            return save_project(project, commit=commit)

        with patch.object(repo, "save_project", side_effect=check_and_save):
            repo.save_project_with_suggestion_resolutions(repo.get_project(pid), {suggestion.id: "rejected"})
        t.assert_true("保存完成后后台恢复写入", worker.submit(queue_can_write).result())


def test_llm_launch(repo: Repository, t: T) -> None:
    """真实主窗 LLM 启动逻辑关闭编辑器时不提交暂存决定。"""
    pid, description, _tags = _fixture(repo)
    original = repo.get_project(pid)
    dialog = ProjectDialog(original, repo)
    fake = SimpleNamespace(
        llm_queue=object(), repo=repo,
        _llm_check_configured_or_prompt=lambda **_kwargs: True,
        _enqueue_meta_suggest=Mock(),
    )
    suggest_dialog = SimpleNamespace(exec=lambda: QDialog.Accepted, ref_file_ids=[], user_note="", target_field_ids=[])
    try:
        dialog._accept_all()
        with patch("app.ui.llm_suggest_dialog.LLMSuggestDialog", return_value=suggest_dialog), patch("app.llm.load_config", return_value=object()):
            ProjectsMixin._launch_llm_from_dialog(fake, dialog, original)
        t.assert_eq("LLM 入队一次", fake._enqueue_meta_suggest.call_count, 1)
        t.assert_eq("LLM 关闭保留待审", len(repo.list_pending_suggestions(pid)), 2)
        t.assert_eq("LLM 不提交已填草稿", repo.get_project(pid).description_md, "原说明")
        t.assert_eq("LLM 使用原始项目数据", fake._enqueue_meta_suggest.call_args.args[0].description_md, "原说明")
        t.assert_eq("LLM 关闭编辑器结果取消", dialog.result(), QDialog.Rejected)
    finally:
        _dispose(dialog)


def main() -> int:
    application = QApplication.instance() or QApplication([])
    t = T()
    with tempfile.TemporaryDirectory(prefix="cabinet_suggestion_review_") as directory:
        path = Path(directory) / "test.db"
        repo = Repository(connect(path))
        with closing_repos(repo):
            test_cancellation(repo, t)
            test_save_and_failures(repo, t)
            test_concurrent_update(repo, path, t)
            test_queue_shares_review_lock(repo, path, t)
            test_llm_launch(repo, t)
    application.processEvents()
    return 0 if t.report() else 1


if __name__ == "__main__":
    raise SystemExit(main())
