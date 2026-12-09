"""搜索历史编辑会话回归：显式临时库与合成数据，不读取用户库。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMenu

from app.search import parse_search
from app.search_history import HISTORY_SETTING_KEY, load_history
from selftests._common import T
from selftests.gui_main_window_regressions import _app, _close_window, _window


def run(root: Path, t: T) -> None:
    app = _app()
    win, repo = _window(root)

    def history() -> list[str]:
        return load_history(repo.get_setting(HISTORY_SETTING_KEY, "[]"))

    def settle() -> None:
        for _ in range(150):
            app.processEvents()
            if not win._search_timer.isActive():
                return
            QTest.qWait(10)
        raise AssertionError("搜索防抖定时器超时")

    def replace(text: str) -> None:
        win.search_box.setFocus()
        win.search_box.setText(text)
        settle()

    def enter() -> None:
        win._completion.hide()
        QTest.keyClick(win.search_box, Qt.Key_Return)
        app.processEvents()

    try:
        # 旧格式和曾经独立执行过的短词必须保留，不通过前缀猜测清理旧数据。
        legacy = ["old_search", "al", "alpha_previous"]
        repo.set_setting(HISTORY_SETTING_KEY, json.dumps(legacy))
        win.search_box.setFocus()
        for letter in "alpha":
            QTest.keyClicks(win.search_box, letter)
            settle()
        t.assert_eq("慢速逐字输入只增加最终查询", history(), ["alpha", *legacy])
        t.assert_true("历史仍存为旧格式字符串列表", all(isinstance(q, str) for q in json.loads(
            repo.get_setting(HISTORY_SETTING_KEY))))

        # 更正、缩短或中途语法无效都属于同一次编辑。
        replace("alphabet")
        replace("alph")
        t.assert_eq("同次编辑缩短查询替换临时历史", history(), ["alph", *legacy])
        replace('title:"')
        t.assert_eq("无效查询保留本次最后有效搜索", history(), ["alph", *legacy])
        replace("alpha")
        enter()
        replace("beta")
        t.assert_eq("回车后下一次编辑保留前次搜索", history(), ["beta", "alpha", *legacy])
        win.btn_search_all.setFocus()
        app.processEvents()
        replace("gamma")
        t.assert_eq("失焦后重新输入是独立搜索", history()[:3], ["gamma", "beta", "alpha"])
        win.search_box.clear()
        settle()
        replace("delta")
        t.assert_eq("清空再输入保留前次有效搜索", history()[:4], ["delta", "gamma", "beta", "alpha"])

        # 字段/token 补全延续同一编辑，整句历史补全和侧栏属于明确选择。
        win._apply_completion("delta_complete", "token")
        settle()
        t.assert_eq("token补全替换当前编辑历史", history()[0], "delta_complete")
        t.assert_true("token补全移除半截历史", "delta" not in history())
        win._apply_completion("old_search", "all")
        t.assert_eq("整句历史补全置顶已有条目", history()[:2], ["old_search", "delta_complete"])
        t.assert_true("整句补全不弹候选", not win._completion.has_candidates())
        replace("following")
        t.assert_eq("补全后继续编辑保留明确选择", history()[:2], ["following", "old_search"])
        win.search_box.setText("pending_sidebar")
        with patch.object(win, "refresh_projects", wraps=win.refresh_projects) as refresh:
            win._set_filter_query(parse_search("has:video").ast)
            t.assert_eq("侧栏取代待防抖搜索仍只刷新一次", refresh.call_count, 1)
        t.assert_true("侧栏不执行已被取代的待防抖文本", "pending_sidebar" not in history())
        replace("sidebar_next")
        t.assert_eq("侧栏选择和后续输入分别保存", history()[:3], ["sidebar_next", 'has:"video"', "following"])

        # 菜单显示前先刷新尚在防抖的有效输入，再读取最新历史。
        win.search_box.setText("menu_pending")
        def menu_factory(parent):
            menu = QMenu(parent)
            def choose(*_args):
                recent = next(a.menu() for a in menu.actions() if a.text() == "最近搜索")
                t.assert_eq("菜单显示最后有效完整查询", recent.actions()[0].text(), "menu_pending")
                next(a for a in recent.actions() if a.text() == "alpha").trigger()
            menu.exec = choose
            return menu
        with patch("app.ui.mw_search.QMenu", side_effect=menu_factory):
            win._show_search_menu()
        t.assert_eq("历史菜单恢复完整文本", win.search_box.text(), "alpha")
        t.assert_eq("历史菜单选择置顶", history()[:2], ["alpha", "menu_pending"])
        replace("delete_pending")
        win._delete_search_history("alpha")
        replace("after_delete")
        t.assert_true("后续编辑不恢复已删除历史", "alpha" not in history())

        # 保持组合输入法候选时，Enter 不应选中应用自身的补全候选。
        win.search_box.clear()
        settle()
        win.search_box.setFocus()
        app.sendEvent(win.search_box, QInputMethodEvent("zhong", []))
        win._completion.show_candidates(win.search_box, [("测试", [("标签", "tag:", "token")])])
        with patch.object(win._completion, "handle_key", wraps=win._completion.handle_key) as handle:
            QTest.keyClick(win.search_box, Qt.Key_Return)
            t.assert_eq("输入法预编辑期间不截获回车补全", handle.call_count, 0)
        commit = QInputMethodEvent()
        commit.setCommitString("中文")
        app.sendEvent(win.search_box, commit)
        settle()
        t.assert_eq("输入法提交文字保存搜索", history()[0], "中文")
        t.assert_true("输入法预编辑文字不进历史", "zhong" not in history())
        app.sendEvent(win.search_box, QInputMethodEvent("sousuo", []))
        QTest.keyClick(win.search_box, Qt.Key_Return)
        commit = QInputMethodEvent()
        commit.setCommitString("搜索")
        app.sendEvent(win.search_box, commit)
        settle()
        t.assert_eq("多次输入法提交只保留本轮最终搜索", history()[0], "中文搜索")
        t.assert_true("多次输入法提交不遗留中间搜索", "中文" not in history())

        win._finish_search_history_edit()
        full_history = [f"legacy_{i}" for i in range(20)]
        repo.set_setting(HISTORY_SETTING_KEY, json.dumps(full_history))
        replace("x")
        replace("xyz")
        t.assert_eq("编辑会话只占一个历史名额", history(), ["xyz", *full_history[:19]])

        # 关闭前的快速输入也要执行并落库，新窗口继续使用旧 JSON 历史。
        win.search_box.setText("reopen_final")
        win.close()  # 先走真实关闭路径；通用清理助手会主动停止防抖定时器。
        _close_window(win)
        win = None
        t.assert_eq("窗口关闭刷新尚未执行的最终查询", history()[0], "reopen_final")
        clone, clone_repo = _window(root)
        try:
            t.assert_eq("重新打开恢复最终搜索历史", load_history(clone_repo.get_setting(
                HISTORY_SETTING_KEY, "[]")), history())
            clone.search_box.setText("reopen")
            app.processEvents()
            t.assert_true("重开后最终历史参与补全", any(
                clone._completion.item(i).data(Qt.UserRole) == "reopen_final"
                for i in range(clone._completion.count())))
        finally:
            _close_window(clone)
            clone_repo.conn.close()
    finally:
        if win is not None:
            _close_window(win)
        repo.conn.close()


if __name__ == "__main__":
    _app()
    checks = T()
    with tempfile.TemporaryDirectory(prefix="cabinet-search-history-edit-") as directory:
        run(Path(directory), checks)
    raise SystemExit(0 if checks.report() else 1)
