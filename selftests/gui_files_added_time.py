"""文件添加时间本地显示及真实时间排序；仅显式临时库和合成时间/文件。"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from app.models import FileItem, Project
from app.ui.project_card import EXTRA_COL_UPDATED
from app.utils import utc_to_local_str
from selftests._common import T
from selftests.gui_files_header_sorting import _click
from selftests.gui_files_size_sort import children
from selftests.gui_main_window_regressions import _app, _close_window, _window


def run(root: Path, t: T) -> None:
    win, repo = _window(root)
    try:
        pid = repo.save_project(Project(title="添加时间显示与排序"))
        samples = [
            ("a_latest", "2026-12-09 00:15:50", 50),
            ("b_offset", "2026-12-09T08:15:10+08:00", 10),
            ("c_negative", "2026-12-08T19:15:30-05:00", 30),
            ("d_zulu", "2026-12-09T00:15:20Z", 20),
            ("e_micro", "2026-12-09T00:15:20.000001+00:00", 20.000001),
            ("f_legacy_minute", "2026-12-09 00:15", 0),
            ("g_legacy_unknown", "旧日期：未知", None),
            ("h_empty", "", None),
            ("i_invalid", "2026/12/09 00:15:00", None),
            ("j_equal_instant", "2026-12-09T01:15:20+01:00", 20),
        ]
        times, seconds, names, folders = {}, {}, {}, {}
        for index, folder in enumerate(("", "目录")):
            folders[folder] = []
            for name, timestamp, second in samples:
                path = root / "files" / folder / f"{index}_{name}.txt"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("仅合成文件", encoding="utf-8")
                fid = repo.add_file(FileItem(project_id=pid, path=str(path), subfolder=folder, kind="other"))
                repo.conn.execute("UPDATE files SET added_at=? WHERE id=?", (timestamp, fid))
                times[fid], seconds[fid], names[fid] = timestamp, second, path.name
                folders[folder].append(fid)
        repo.conn.execute("UPDATE projects SET updated_at=? WHERE id=?", (samples[0][1], pid))
        repo.conn.commit()
        win.refresh_projects()
        win._select_project_by_id(pid)
        _app().processEvents()
        local = datetime(2026, 12, 9, 0, 15, tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
        t.assert_eq("应用UTC时间转换符合系统本地时区", utc_to_local_str(samples[0][1]), local)
        col = next(col for col in range(win.proj_model.columnCount())
                   if win.proj_model.column_key(col) == EXTRA_COL_UPDATED)
        t.assert_eq("项目更新时间与文件将采用同一本地时间", win.proj_model.index(
            win.proj_model.index_of_id(pid).row(), col).data(Qt.DisplayRole), local)

        def expected(ids: list[int], descending: bool) -> list[int]:
            return sorted(ids, key=lambda fid: (seconds[fid] is None,
                -(seconds[fid] or 0) if descending else (seconds[fid] or 0), names[fid]))

        def display() -> None:
            for item in win._preview_file_items():
                fid = item.data(0, Qt.UserRole)
                expected_text = local if seconds[fid] is not None else (times[fid] or "—")
                t.assert_eq(f"添加时间本地显示{names[fid]}", item.text(4), expected_text)

        def tree(descending: bool) -> None:
            root_files = [item for item in children(win.tbl_files) if item.data(0, Qt.UserRole) != -1]
            directory = next(item for item in children(win.tbl_files) if item.data(0, Qt.UserRole) == -1)
            for folder, items in (("", root_files), ("目录", children(directory))):
                t.assert_eq(f"树形{folder or '顶层'}秒级及偏移真实时间{'降' if descending else '升'}序",
                    [item.data(0, Qt.UserRole) for item in items], expected(folders[folder], descending))

        display()
        _click(win, 4, t, "树形添加时间升序")
        tree(False)
        _click(win, 4, t, "树形添加时间降序")
        tree(True)
        QTest.mouseClick(win._btn_view_mode, Qt.LeftButton)
        _app().processEvents()
        display()
        _click(win, 4, t, "平铺添加时间升序")
        if win.tbl_files.header().sortIndicatorOrder() != Qt.AscendingOrder:
            _click(win, 4, t, "平铺切换添加时间升序")
        t.assert_eq("平铺秒级及偏移真实时间升序未知末尾", [item.data(0, Qt.UserRole)
            for item in children(win.tbl_files)], expected(list(times), False))
        _click(win, 4, t, "平铺添加时间降序")
        t.assert_eq("平铺秒级及偏移真实时间降序未知末尾", [item.data(0, Qt.UserRole)
            for item in children(win.tbl_files)], expected(list(times), True))
        win._show_project(repo.get_project(pid))
        t.assert_eq("重新显示恢复真实时间降序偏好", [item.data(0, Qt.UserRole)
            for item in children(win.tbl_files)], expected(list(times), True))
    finally:
        _close_window(win)
        repo.conn.close()


if __name__ == "__main__":
    _app()
    checks = T()
    with tempfile.TemporaryDirectory(prefix="cabinet-file-added-time-") as directory:
        run(Path(directory), checks)
    raise SystemExit(0 if checks.report() else 1)
