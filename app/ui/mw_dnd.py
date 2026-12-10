"""拖放导入：DropZone 显隐、拖放编排、批量文件夹导入（task #35：从 main_window.py 拆分，方法体未改动）。

Mixin：拖放导入：DropZone 显隐、拖放编排、批量文件夹导入
"""
from __future__ import annotations

from dataclasses import replace
import json
import logging
import shutil
import warnings
from pathlib import Path

from PySide6.QtCore import (
    QEvent, QItemSelectionModel, QSize, Qt, QTimer,
)
from PySide6.QtGui import QAction, QKeySequence, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStyledItemDelegate,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..models import FileItem, PendingFile, Project
from ..repository import Repository
from ..search import combine_and, field_term, parse_search
from ..search_history import (
    HISTORY_SETTING_KEY,
    SAVED_SEARCHES_SETTING_KEY,
    add_history,
    load_history,
    load_saved_searches,
    remove_history,
    remove_saved_search,
    upsert_saved_search,
)
from ..utils import (
    OperationCancelled,
    detect_kind,
    human_size as _human_size,
    move_to_trash,
    open_with_default_app,
    reveal_in_explorer,
)
from .cover_cache import get_cover
from .dialogs import ask_yes_no_cancel, confirm, error, info, warn
from .dnd import FilesTableDnD, ProjectViewDnD
from .export_dialog import ExportDialog
from .files_table_columns import (
    COLUMNS as FILES_COLUMNS,
    SETTING_KEY as FILES_COLUMNS_SETTING_KEY,
    column_by_key as files_column_by_key,
    dump_prefs as files_dump_prefs,
    load_prefs as files_load_prefs,
    resolve_pref as files_resolve_pref,
)
from .palette import current as _current_palette
from .preview import PreviewPanel
from .project_card import (
    CARD_W as _CARD_W,
    COVER_H as _COVER_H,
    PAD as _CARD_PAD,
    ProjectCardDelegate,
    ProjectModel,
)
from .project_dialog import ProjectDialog
from .search_completion import SearchBoxKeyFilter, SearchCompletionPopup, current_token
from .settings import SettingsDialog
from .storage_cleanup import recycle_sources_with_progress
from .workers import ExportSnapshotRepo, run_with_progress
from .web_image_drop import WebImageDrop, accepts_project_drop, read_web_image, store_web_image

logger = logging.getLogger("llm_cabinet.ui")


class DnDMixin:
    """拖放导入：DropZone 显隐、拖放编排、批量文件夹导入"""

    def _install_dnd(self) -> None:
        """启用拖放：

        - 卡片视图、文件表通过 ProjectViewDnD/FilesTableDnD helper 处理。
        - DropZone 显示/隐藏由 QApplication 全局事件过滤器控制。
        """
        from PySide6.QtWidgets import QApplication

        # 主窗口本身也接受 drop（兜底）
        self.setAcceptDrops(True)

        QApplication.instance().installEventFilter(self)

        # DropZone 信号
        self.drop_zone.dropped.connect(self._on_dropzone_dropped)
        self.drop_zone.web_image_dropped.connect(self._on_web_image_dropped)

        # 拖动时高亮项目卡片
        self._drag_hover_pid: int | None = None
        # 防抖：防止单次 drop 触发多次新建对话框
        self._drop_busy: bool = False


    def eventFilter(self, obj, ev):  # noqa: D401
        """全局监听 drag 进出，控制 DropZone 显隐（task #41 T4：仅拖放事件）。"""
        et = ev.type()
        if et in (QEvent.DragEnter, QEvent.DragMove, QEvent.Drop) and ev.source() is self.tbl_files:
            # 本表只接管自身的逻辑移动，经过项目卡片或新建区时不触发文件导入。
            if isinstance(obj, QWidget) and obj is not self.tbl_files and obj is not self.tbl_files.viewport():
                ev.ignore()
                return True
            return super().eventFilter(obj, ev)
        if et == QEvent.DragEnter:
            md = ev.mimeData() if hasattr(ev, "mimeData") else None
            if md and accepts_project_drop(md):
                self._show_drop_zone()
        elif et == QEvent.Drop:
            # 任何位置完成 drop 都隐藏
            self._hide_drop_zone()
        elif et == QEvent.DragLeave:
            # 离开顶层窗口时隐藏（子控件之间切换不会触发顶层 leave）
            if obj is self:
                self._hide_drop_zone()
        return super().eventFilter(obj, ev)


    def dragEnterEvent(self, ev):
        if accepts_project_drop(ev.mimeData()):
            ev.acceptProposedAction()
            self._show_drop_zone()


    def dragMoveEvent(self, ev):
        if accepts_project_drop(ev.mimeData()):
            ev.acceptProposedAction()


    def dragLeaveEvent(self, _ev):
        self._hide_drop_zone()


    def dropEvent(self, ev):
        # 落到主窗口空白区（详情面板/工具栏等）：不做处理，仅隐藏
        self._hide_drop_zone()
        ev.ignore()


    def _show_drop_zone(self) -> None:
        if not self.drop_zone.isVisible():
            self.drop_zone.show()


    def _hide_drop_zone(self) -> None:
        self.drop_zone.set_active(False)
        self.drop_zone.hide()
        self._set_drag_hover(None)


    def _filter_library_paths(self, paths: list) -> list:
        """过滤掉库目录自身的路径，防止递归导入。返回过滤后的路径列表。"""
        lib_root = self.library.root.resolve()
        filtered: list[str] = []
        skipped = 0
        for raw in paths:
            p = Path(raw).resolve()
            try:
                p.relative_to(lib_root)
                skipped += 1  # 在库目录内，跳过
            except ValueError:
                filtered.append(str(p))
        if skipped:
            warn(
                self, "提示",
                f"已跳过 {skipped} 个位于库目录内的路径（不能导入库自身）。"
            )
        return filtered


    def _warn_if_deep_or_large(self, files: list) -> bool:
        """检查待导入文件是否过深或过多，弹确认对话框。返回 True 表示继续。"""
        max_depth = 0
        for f in files:
            sf = f.subfolder if isinstance(f, PendingFile) else ""
            if sf:
                depth = sf.count("/") + 1
                max_depth = max(max_depth, depth)

        count = len(files)
        warnings: list[str] = []
        if max_depth >= 5:
            warnings.append(f"目录层级较深（最深 {max_depth} 层）")
        if count >= 500:
            warnings.append(f"文件数量较多（共 {count} 个）")

        if not warnings:
            return True

        return confirm(
            self, "导入确认",
            "检测到以下情况，是否继续导入？",
            informative="\n".join(f"• {w}" for w in warnings),
            yes="继续导入", default_yes=True,
        )


    def _on_dropped_on_project(self, pid: int, paths: list) -> None:
        if self._drop_busy:
            return
        self._drop_busy = True
        try:
            paths = self._filter_library_paths(paths)
            if not paths:
                return
            files = self._expand_paths(paths)
            if not files:
                self._warn_empty_import(paths)
                return
            self._drop_into_project(pid, files)
            self._hide_drop_zone()
        finally:
            self._drop_busy = False


    def _on_dropped_on_files_table(self, paths: list) -> None:
        if self._drop_busy:
            return
        self._drop_busy = True
        try:
            paths = self._filter_library_paths(paths)
            if not paths:
                return
            files = self._expand_paths(paths)
            if not files:
                if len(paths) == 1 and Path(paths[0]).is_dir():
                    self._create_empty_project(Path(paths[0]).name)
                else:
                    self._warn_empty_import(paths)
                return
            if not self._warn_if_deep_or_large(files):
                return
            if self._current_project_id is not None:
                self._drop_into_project(self._current_project_id, files)
            else:
                self._drop_create_project(files, source_paths=paths)
            self._hide_drop_zone()
        finally:
            self._drop_busy = False


    def _on_dropzone_dropped(self, paths: list) -> None:
        if self._drop_busy:
            return
        self._drop_busy = True
        try:
            self._hide_drop_zone()
            paths = self._filter_library_paths(paths)
            if not paths:
                return

            from ..importer import split_paths_by_kind
            dirs, plain_files = split_paths_by_kind(paths)
            # ZIP 文件可恢复项目包；目录即使以 .zip 结尾也仍按目录处理。
            zip_paths = [p for p in plain_files if p.suffix.lower() == ".zip"]
            if zip_paths:
                loose_count = len(plain_files) - len(zip_paths)
                message = (
                    f"检测到 {len(zip_paths)} 个 ZIP 文件、{len(dirs)} 个普通文件夹"
                    f"和 {loose_count} 个普通散文件。\n\n"
                    "选择「导入项目包和文件夹」：ZIP 与普通文件夹分别导入为项目，"
                    "ZIP 包内文件复制到仓储。"
                )
                if loose_count:
                    message += f"{loose_count} 个普通散文件本次不导入。"
                message += (
                    "\n选择「按普通文件添加」：所有内容作为普通文件加入同一个新项目，"
                    "展开普通文件夹，ZIP 原包作为文件添加。"
                )
                ans = ask_yes_no_cancel(
                    self, "检测到 ZIP 文件",
                    message, yes="导入项目包和文件夹", no="按普通文件添加",
                )
                if ans == "yes":  # 导入项目包
                    self._run_batch_folder_import([
                        Path(p) for p in paths if Path(p) in dirs or Path(p) in zip_paths
                    ])
                    return
                elif ans == "cancel":
                    return
                # 普通文件添加保留 ZIP 原包，沿用下面的目录展开路径。

            # 分支：全是目录且 ≥ 2 个 → 走批量文件夹导入流程（task #10）
            if dirs and not plain_files and len(dirs) >= 2:
                self._handle_multi_folder_drop(dirs)
                return
            # 否则沿用旧路径
            files = self._expand_paths(paths)
            if not files:
                # 空文件夹处理：单个空目录 → 创建 0 文件项目；否则提示
                if len(paths) == 1 and Path(paths[0]).is_dir():
                    self._create_empty_project(Path(paths[0]).name)
                else:
                    self._warn_empty_import(paths)
                return
            if not self._warn_if_deep_or_large(files):
                return
            self._drop_create_project(files, source_paths=paths)
        finally:
            self._drop_busy = False


    def _on_web_image_dropped(self, drop: WebImageDrop, pid: int | None = None, subfolder: str = "") -> None:
        """松手时确定目标项目和逻辑目录，后台读取图片后在主线程入库。"""
        if self._drop_busy:
            return
        self._hide_drop_zone()
        self._drop_busy = True
        started = False
        try:
            if pid is None:
                title, ok = QInputDialog.getText(
                    self, "新建项目", "网页图片将保存到项目仓库。请输入项目标题：", text=drop.name,
                )
                if not ok:
                    return
                project = Project(title=title.strip() or drop.name, storage_mode="copy")
            else:
                project = self.repo.get_project(pid)
                if project is None:
                    self.statusBar().showMessage(f"目标项目 {pid} 已不存在", 4000)
                    return

            def failed(message: str) -> None:
                self._drop_busy = False
                warn(self, "网页图片导入失败", f"未能将图片保存到「{project.title}」。",
                     detailed=f"来源：{drop.source}\n目标项目：{project.title}（{pid or '新项目'}）\n{message}")

            def cancelled() -> None:
                self._drop_busy = False
                self.statusBar().showMessage("已取消网页图片导入", 4000)

            def done(result: tuple[str, bytes]) -> None:
                # 读取完成和主线程收到完成信号之间，用户仍可能点击取消。
                if worker.is_cancelled():
                    cancelled()
                    return
                self._drop_busy = False
                filename, data = result
                try:
                    store_web_image(self.repo, self.library, project, filename, data, subfolder,
                                    file_note=drop.file_note)
                except Exception as exc:
                    failed(f"{type(exc).__name__}: {exc}")
                    return
                if pid is None:
                    self._finish_dropped_project(project, added=1, total=1)
                else:
                    self.refresh_projects()
                    self._select_project_by_id(pid)
                    self.statusBar().showMessage(f"已将「{filename}」加入「{project.title}」", 4000)

            worker = run_with_progress(
                self, "导入网页图片", "正在读取并验证图片…",
                lambda _progress, is_cancelled: read_web_image(drop, is_cancelled),
                on_done=done, on_error=lambda msg: failed(f"阶段：读取并验证图片\n原因：{msg}"),
                on_cancel=cancelled,
            )
            started = True
        finally:
            if not started:
                self._drop_busy = False


    def _create_empty_project(self, title: str) -> None:
        """创建一个 0 文件的项目（用户拖入空文件夹时）。"""
        p = Project(title=title)
        self.repo.save_project(p)
        self.refresh_projects()
        self.statusBar().showMessage(f"已创建空项目「{title}」", 4000)


    def _warn_empty_import(self, paths: list) -> None:
        """所有路径展开后为空时提示用户。"""
        from ..importer import split_paths_by_kind
        dirs, _ = split_paths_by_kind(paths)
        if dirs:
            info(
                self, "提示",
                f"拖入的 {len(dirs)} 个文件夹都是空的，没有文件可导入。"
            )
        else:
            info(self, "提示", "没有文件可导入。")


    def _handle_multi_folder_drop(self, dirs: list) -> None:
        """≥ 2 个目录拖到 DropZone：先问"单/多项目"，再走批量导入。"""
        from .folder_drop_mode_dialog import FolderDropModeDialog
        mode_dlg = FolderDropModeDialog(len(dirs), parent=self)
        if mode_dlg.exec() != QDialog.Accepted:
            return  # 用户取消

        if mode_dlg.mode() == "merge":
            # 合并为一个新项目：沿用旧路径（_drop_create_project）
            files = self._expand_paths([str(d) for d in dirs])
            if not files:
                self._warn_empty_import([str(d) for d in dirs])
                return
            if not self._warn_if_deep_or_large(files):
                return
            self._drop_create_project(files, source_paths=[str(d) for d in dirs])
            return

        # separate 模式：批量导入
        self._run_batch_folder_import(dirs)


    def _run_batch_folder_import(self, dirs: list) -> None:
        """先快照字段，再后台扫描来源；预览确认前不写入库。"""
        from ..importer import cleanup_extracted_zips, scan_folders

        if getattr(self, "_folder_scan_running", False):
            return
        sources = [Path(path) for path in dirs]
        if not sources:
            return
        # SQLite 连接不跨线程；扫描只需要已存在字段的名字。
        snapshot = ExportSnapshotRepo([], self.repo.list_fields())
        self._folder_scan_running = True
        worker_holder: list = []

        def finish() -> None:
            self._folder_scan_running = False
            self._folder_scan_worker = None

        def cancelled() -> None:
            finish()
            self.statusBar().showMessage("已取消导入扫描，未写入任何项目、字段或文件", 6000)

        def failed(message: str) -> None:
            finish()
            logger.error("导入来源扫描失败：%s", message)
            error(self, "导入扫描失败", "未能完成来源扫描，未写入任何项目、字段或文件。",
                  detailed="来源：\n" + "\n".join(str(path) for path in sources)
                  + f"\n失败阶段：扫描导入来源或清理临时解包\n{message}")

        def scan(progress_cb, is_cancelled):
            return scan_folders(sources, snapshot, progress=progress_cb, is_cancelled=is_cancelled)

        def done(plans) -> None:
            worker = worker_holder[0] if worker_holder else None
            if worker is not None and worker.is_cancelled():
                # 处理扫描返回后、主线程收到完成信号前的取消；清理也保持后台执行。
                self._folder_scan_worker = run_with_progress(
                    self, "取消导入扫描", "正在清理临时解包文件…",
                    lambda _progress, _cancelled: cleanup_extracted_zips(plans, raise_on_error=True),
                    on_done=lambda _result: cancelled(), on_error=failed, cancellable=False,
                )
                return
            finish()
            DnDMixin._continue_batch_folder_import(self, plans)

        try:
            worker = run_with_progress(
                self, "扫描导入来源", "正在扫描项目包与文件夹…", scan,
                on_done=done, on_cancel=cancelled, on_error=failed,
            )
            worker_holder.append(worker)
            # 同步测试 runner 可能已经完成回调，此时不能重新登记已结束的 worker。
            if self._folder_scan_running:
                self._folder_scan_worker = worker
        except Exception as exc:
            failed(f"{type(exc).__name__}: {exc}")


    def _continue_batch_folder_import(self, plans: list) -> None:
        """对每个文件夹独立建项目（task #10 主流程；task #36 线程化）。

        流程：预检（主线程：收齐字段策略）→ 阶段 1（元数据 + 建项目行）→
        阶段 2（worker：收集 + 复制文件）→ 阶段 3（主线程：写 files 行）。
        中途取消时，从未进入复制阶段的项目会删掉刚建的空项目行，
        保持与旧版"未导入"一致的语义。
        """
        from ..importer import (
            ImportOptions,
            cleanup_extracted_zips,
            copy_files_for_import,
            prepare_project_from_plan,
            write_import_file_rows,
        )
        from .import_dialog import FieldPolicyAskDialog, ImportDialog

        if plans and all(plan.scan_error for plan in plans):
            warn(self, "无法导入", f"所选 {len(plans)} 项均无法读取，未创建项目。",
                 detailed="\n\n".join(plan.scan_error for plan in plans))
            return
        dlg = ImportDialog(
            plans, parent=self,
            recycle_source=self.repo.get_setting("storage_recycle_source", "0") == "1",
            default_storage_mode=self.repo.get_setting("default_storage_mode", "link") or "link",
        )
        if dlg.exec() != QDialog.Accepted:
            cleanup_extracted_zips(plans)
            return
        options = dlg.options()

        # 先收齐逐项目决策；自动创建字段也会写库，必须晚于最后一次确认。
        project_options: dict[int, ImportOptions] = {}
        try:
            for plan in plans:
                if getattr(plan, "scan_error", ""):
                    continue
                policy = options.field_policy
                if plan.unmatched_fields and not options.field_policy_apply_all:
                    source = getattr(plan, "source_path", plan.folder)
                    ask = FieldPolicyAskDialog(source, list(plan.unmatched_fields), parent=self)
                    if ask.exec() != QDialog.Accepted:
                        cleanup_extracted_zips(plans)
                        self.statusBar().showMessage("已取消批量导入，未写入任何项目、字段或文件", 6000)
                        return
                    policy = ask.policy()
                project_options[id(plan)] = replace(
                    options, field_policy=policy, field_policy_apply_all=True,
                )
        except Exception as exc:
            logger.exception("批量导入字段策略确认失败")
            cleanup_extracted_zips(plans)
            error(self, "批量导入失败", f"字段策略确认失败，尚未写入数据：{type(exc).__name__}: {exc}")
            return

        # ---- 阶段 1（主线程）：元数据 + 字段策略 + 建项目行 ----
        prepared_projects: list = []  # (plan, project, warnings)
        all_warnings: list[str] = []
        for plan in plans:
            w: list[str] = []
            try:
                project = prepare_project_from_plan(
                    self.repo, plan, project_options.get(id(plan), options), w,
                )
                pid = self.repo.save_project(project)
                project.id = pid
                prepared_projects.append((plan, project, w))
            except Exception as e:
                all_warnings.append(f"[{plan.source_path}] 导入失败：{type(e).__name__}: {e}")

        if not prepared_projects:
            cleanup_extracted_zips(plans)
            if all_warnings:
                warn(self, "批量导入失败", "所有项目都未能导入：",
                     detailed="\n".join(all_warnings))
            return

        n_plans = len(prepared_projects)

        # ---- 阶段 2（worker）：收集 + 复制文件 ----
        def _do(progress_cb, is_cancelled):
            results: dict = {}  # pid -> (prepared, warnings)
            for i, (plan, project, _w) in enumerate(prepared_projects):
                if is_cancelled():
                    break
                progress_cb(i, n_plans, f"导入「{plan.source_path.name}」…")
                pw: list[str] = []
                def report_file(done: int, total: int, name: str) -> None:
                    progress_cb(i, n_plans, f"{plan.source_path.name} · {done}/{total} · {name}")

                prep = copy_files_for_import(
                    self.library, project.id, plan, options, pw,
                    is_cancelled=is_cancelled, progress=report_file,
                )
                results[project.id] = (prep, pw)
            progress_cb(len(results), n_plans, "")
            return {"results": results, "cancelled": is_cancelled()}

        # ---- 阶段 3（主线程）：写 files 行 + 收尾 ----
        def _on_done(payload):
            try:
                results = payload["results"]
                n_ok = 0
                n_files_total = 0
                last_pid: int | None = None
                cleanup_candidates: list = []
                for plan, project, w in prepared_projects:
                    all_warnings.extend(f"[{plan.source_path.name}] {x}" for x in w)
                    if project.id in results:
                        prep, pw = results[project.id]
                        n = write_import_file_rows(
                            self.repo, project, plan, prep, pw, library=self.library,
                            cleanup_candidates=cleanup_candidates,
                        )
                        all_warnings.extend(f"[{plan.source_path.name}] {x}" for x in pw)
                        n_ok += 1
                        n_files_total += n
                        last_pid = project.id
                    else:
                        # 取消时没轮到的项目：删掉刚建的空项目行（= 未导入）
                        self.repo.delete_project(project.id)

                all_warnings.extend(recycle_sources_with_progress(
                    self, self.repo, self.library, cleanup_candidates,
                ))
                self.refresh_projects()
                if last_pid is not None:
                    self._select_project_by_id(last_pid)

                msg = (
                    f"批量导入完成：{n_ok} / {len(plans)} 个项目，"
                    f"共 {n_files_total} 个文件"
                )
                if payload["cancelled"]:
                    msg = "批量导入已取消（" + msg + "）"
                self.statusBar().showMessage(msg, 6000)

                if all_warnings:
                    head = msg + f"\n\n{len(all_warnings)} 条提示信息："
                    info(self, "批量导入：警告与提示", head,
                         detailed="\n".join(all_warnings))
            finally:
                cleanup_extracted_zips(plans)

        def _on_error(msg):
            # worker 异常：已建的项目行是空壳，删掉保持"未导入"语义
            try:
                for _plan, project, _w in prepared_projects:
                    if not self.repo.list_files(project.id):
                        self.repo.delete_project(project.id)
                self.refresh_projects()
            finally:
                cleanup_extracted_zips(plans)
            error(self, "批量导入失败", msg)

        run_with_progress(
            self, "批量导入文件夹", "正在导入项目…", _do,
            on_done=_on_done,
            on_error=_on_error,
        )


    def _on_drag_hover_changed(self, pid) -> None:
        self._set_drag_hover(pid)


    def _set_drag_hover(self, pid) -> None:
        if pid == self._drag_hover_pid:
            return
        self._drag_hover_pid = pid
        if pid is not None:
            idx = self.proj_model.index_of_id(int(pid))
            if idx.isValid():
                self.proj_view.setCurrentIndex(idx)
        self.proj_view.viewport().update()


    def _expand_paths(self, paths: list) -> list[PendingFile]:
        """把混合路径展开为 [PendingFile, ...]。

        - 文件 → PendingFile(src=绝对路径, subfolder="")
        - 目录 → 递归收集所有文件，目录名作为 subfolder 前缀
          例：拖入 myfolder/sub/a.txt → subfolder="myfolder/sub"
        - import_ignore_dotfiles 设置为 "1" 时，跳过 . 开头的文件和目录
        """
        ignore_dot = self.repo.get_setting("import_ignore_dotfiles", "1") == "1"
        out: list[PendingFile] = []
        for raw in paths:
            p = Path(raw)
            if p.is_file():
                if ignore_dot and p.name.startswith("."):
                    continue
                out.append(PendingFile(src=p.resolve(), subfolder=""))
            elif p.is_dir():
                root = p.resolve()
                dir_name = root.name
                for sub in sorted(root.rglob("*")):
                    if ignore_dot and any(
                        part.startswith(".") for part in sub.relative_to(root).parts
                    ):
                        continue
                    if sub.is_file():
                        rel = sub.parent.relative_to(root)
                        if str(rel) == ".":
                            subfolder = dir_name
                        else:
                            subfolder = f"{dir_name}/{rel.as_posix()}"
                        out.append(PendingFile(src=sub.resolve(), subfolder=subfolder))
        return out


    def _drop_into_project(self, pid: int, files: list[PendingFile]) -> None:
        if not files:
            return
        p = self.repo.get_project(pid)
        if not p:
            return
        # 拖放也走"添加文件"对话框，统一存储方式询问语义
        default_mode = self.repo.get_setting("default_storage_mode", "link") or "link"
        storage, label = self._ask_storage_for_import(files, default_mode)
        if storage is None:
            return  # 用户取消
        if label:
            files[0].label = label
        added = self._import_files(p, files, ask_label=False, storage=storage)
        self._select_project_by_id(pid)
        self._show_project(self.repo.get_project(pid))
        self.statusBar().showMessage(
            f"已加入「{p.title}」：{added} / {len(files)} 个文件", 4000
        )


    def _drop_create_project(
        self, files: list, source_paths: list | None = None,
    ) -> None:
        if not files:
            return
        # 默认标题：
        # 1) 拖入的原始路径里只要有文件夹，就用第一个文件夹的名字（按目录组织时更直观）
        # 2) 否则用第一个文件的 stem
        default_title = ""
        if source_paths:
            for raw in source_paths:
                p = Path(raw)
                if p.is_dir():
                    default_title = p.name
                    break
        if not default_title:
            first = files[0]
            default_title = first.src.stem if isinstance(first, PendingFile) else Path(first).stem
        title, ok = QInputDialog.getText(
            self, "新建项目",
            f"将 {len(files)} 个文件加入新项目。请输入项目标题：",
            text=default_title,
        )
        if not ok:
            return
        title = title.strip() or default_title
        default_mode = self.repo.get_setting("default_storage_mode", "link") or "link"
        storage, label = self._ask_storage_for_import(files, default_mode)
        if storage is None:
            return  # 用户取消（不创建项目）
        if label and isinstance(files[0], PendingFile):
            files[0].label = label
        p = Project(title=title, storage_mode=storage)
        pid = self.repo.save_project(p)
        p.id = pid
        added = self._import_files(p, files, ask_label=False, storage=storage)
        self._finish_dropped_project(p, added, len(files))


    def _finish_dropped_project(self, p: Project, added: int, total: int) -> None:
        """按库偏好设置封面，刷新并选中新项目。"""
        # 拖放合并新项目与文件夹/ZIP 导入使用同一库级封面策略。
        from ..import_preferences import apply_import_auto_cover
        try:
            apply_import_auto_cover(self.repo, p, self.library)
        except Exception as exc:
            logging.exception("导入新项目后自动设置封面失败")
            warn(self, "自动封面失败", f"项目和文件已导入，但封面未能设置：{exc}")
        self.refresh_projects()
        self._select_project_by_id(p.id)
        self.statusBar().showMessage(
            f"新建项目「{p.title}」并加入 {added} / {total} 个文件", 4000
        )
