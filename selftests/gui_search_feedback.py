"""搜索反馈回归：显式临时库验证长查询、错误保留结果和零命中恢复入口。"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from app.db import connect
from app.models import Project
from app.repository import Repository
from selftests._common import T, closing_repos
from selftests.gui_main_window_regressions import _app, _close_window, _titles, _window


def main() -> bool:
    """所有项目、设置和窗口仅使用此函数创建的测试库。"""
    _app()
    t = T()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        tmp = Path(directory)
        repo = Repository(connect(tmp / "cabinet.db"))
        with closing_repos(repo):
            repo.save_project(Project(title="搜索保留项目"))
            repo.save_project(Project(title="另一项目"))

        win, repo = _window(tmp)
        with closing_repos(repo):
            try:
                win._main_splitter.setSizes([220, 650, 380])
                _app().processEvents()
                before_width = win.width()
                before_right = win._main_splitter_sizes()[2]
                query = " OR ".join(['title:"搜索保留项目"'] * 50)
                win.search_box.setText(query)
                win._search_timer.stop()
                win._refresh_filtered_projects()
                _app().processEvents()
                t.assert_eq("长查询只显示简要标题", win.lbl_filter_title.text(), "搜索结果")
                t.assert_eq("完整表达式仍可查看", win.lbl_filter_title.toolTip(), query)
                t.assert_eq("长查询不撑开窗口", win.width(), before_width)
                t.assert_eq("长查询不挤掉右侧预览", win._main_splitter_sizes()[2], before_right)
                t.assert_eq("长表达式正确筛选", _titles(win), {"搜索保留项目"})
                kept_project = win._current_project_id

                win.search_box.setText("   title:")
                win._search_timer.stop()
                win._refresh_filtered_projects()
                _app().processEvents()
                t.assert_eq("无效表达式保留上次结果", _titles(win), {"搜索保留项目"})
                t.assert_eq("无效表达式保留当前预览项目", win._current_project_id, kept_project)
                t.assert_true("错误位置在输入框附近持续显示", win.lbl_search_error.isVisible())
                t.assert_in("错误位置包含原输入前置空格", "位置 10", win.lbl_search_error.text())
                t.assert_true("结果区持续显示旧结果说明", win.search_results_feedback.isVisible())
                t.assert_in("旧结果说明明确有效结果", "上次有效结果", win.lbl_search_results_feedback.text())
                win.statusBar().clearMessage()
                _app().processEvents()
                t.assert_true("状态栏消息消失后错误仍可见", win.lbl_search_error.isVisible())
                t.assert_true("状态栏消息消失后旧结果说明仍可见", win.search_results_feedback.isVisible())
                t.assert_true("语法错误不显示空库引导", win.empty_library_panel.isHidden())
                t.assert_eq("错误不撑开窗口", win.width(), before_width)
                t.assert_eq("错误不挤掉预览", win._main_splitter_sizes()[2], before_right)

                win.search_box.setText("tag:没有匹配的标签")
                win._search_timer.stop()
                win._refresh_filtered_projects()
                _app().processEvents()
                t.assert_eq("合法零命中清空结果", win.proj_model.rowCount(), 0)
                t.assert_true("合法零命中清除旧错误", win.lbl_search_error.isHidden())
                t.assert_in("零命中有解释", "没有匹配", win.lbl_search_results_feedback.text())
                t.assert_true("零命中提供清除筛选", win.btn_clear_search_filters.isVisible())
                QTest.mouseClick(win.btn_clear_search_filters, Qt.LeftButton)
                _app().processEvents()
                t.assert_eq("清除筛选清空表达式", win.search_box.text(), "")
                t.assert_eq("清除筛选恢复全库", _titles(win), {"搜索保留项目", "另一项目"})
                t.assert_true("清除筛选关闭反馈区", win.search_results_feedback.isHidden())
                t.assert_eq("清除筛选恢复全库标题", win.lbl_filter_title.text(), "全部项目")
            finally:
                _close_window(win)
    return t.report()


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
