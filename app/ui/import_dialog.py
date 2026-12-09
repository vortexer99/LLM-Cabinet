"""批量导入文件夹对话框（task #10）。

展示扫描结果，让用户配置：
- 文件存储模式（链接 / 复制）
- 标题来源（project.json / 文件夹名）
- 未匹配字段策略（自动创建 / 追加到描述 / 忽略）+ 是否应用到全部
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QRadioButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from ..importer import FieldPolicy, ImportOptions, ImportPlan


class ImportDialog(QDialog):
    """批量导入文件夹对话框。"""

    def __init__(
        self, plans: list[ImportPlan], parent=None, *,
        recycle_source: bool = False, default_storage_mode: str = "link",
    ):
        super().__init__(parent)
        self.setWindowTitle("批量导入文件夹")
        self.resize(720, 560)

        self._plans = plans
        self._recycle_source = recycle_source
        self._default_storage_mode = default_storage_mode
        readable = [plan for plan in plans if not plan.scan_error]
        self._zip_count = sum(plan.is_zip for plan in readable)
        self._only_zip = bool(readable) and self._zip_count == len(readable)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(10)

        # ---- 顶部说明 ----
        n_recognized = sum(1 for p in plans if p.has_project_json and not p.parse_error and not p.scan_error)
        self._has_project_metadata = n_recognized > 0
        self._has_unmatched_fields = any(p.unmatched_fields and not p.scan_error for p in plans)
        n_failed = sum(bool(p.scan_error) for p in plans)
        head = QLabel(
            f"将导入 {len(plans) - n_failed} 个项目，其中 {n_recognized} 个含项目配置。"
            + (f"另有 {n_failed} 项无法读取，将跳过。" if n_failed else "")
        )
        head.setWordWrap(True)
        lay.addWidget(head)

        # ---- 文件夹清单（树形：父行=文件夹，子行=未匹配字段预览） ----
        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["文件夹", "状态"])
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(False)
        self.tree.setAlternatingRowColors(True)
        h = self.tree.header()
        h.setStretchLastSection(False)
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        h.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._populate_tree()
        lay.addWidget(self.tree, 1)

        # ---- 选项区 ----
        lay.addWidget(self._build_options_group())

        # ---- 按钮 ----
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("📥  开始导入")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    # ------------------------------------------------------------------ helpers
    def _populate_tree(self) -> None:
        for plan in self._plans:
            source = plan.source_path
            status = plan.status_text
            if plan.is_zip and not plan.scan_error:
                status = "📦 ZIP：复制到仓储 · " + status
            parent = QTreeWidgetItem([source.name, status])
            parent.setToolTip(0, str(source))
            if plan.scan_error:
                parent.setToolTip(1, plan.scan_error)
            self.tree.addTopLevelItem(parent)

            if plan.has_project_json and plan.project_json:
                self._add_preview_children(parent, plan)

        self.tree.expandToDepth(0)

    def _add_preview_children(self, parent: QTreeWidgetItem, plan: ImportPlan) -> None:
        """把 project.json 的关键预览信息作为子节点展示。"""
        pj = plan.project_json or {}
        proj_data = pj.get("project") if isinstance(pj.get("project"), dict) else {}

        title = proj_data.get("title") or "(无标题)"
        QTreeWidgetItem(parent, ["标题", str(title)])

        tags = pj.get("tags") or []
        if isinstance(tags, list) and tags:
            QTreeWidgetItem(parent, ["标签", "、".join(str(t) for t in tags)])

        # 字段值
        fvs = pj.get("field_values") or []
        if isinstance(fvs, list) and fvs:
            fv_node = QTreeWidgetItem(parent, ["字段值", f"{len(fvs)} 项"])
            for fv in fvs:
                if not isinstance(fv, dict):
                    continue
                fname = fv.get("field_name") or "(无名)"
                value = fv.get("value")
                value_str = "" if value is None else str(value)
                child = QTreeWidgetItem(
                    fv_node, [str(fname), value_str[:200]]
                )
                if fname in plan.unmatched_fields:
                    child.setText(0, f"⚠ {fname}（库内不存在）")

        # 未匹配字段单独提示
        if plan.unmatched_fields:
            warn = QTreeWidgetItem(parent, [
                "⚠ 未匹配字段",
                "、".join(plan.unmatched_fields),
            ])
            warn.setToolTip(1, "这些字段在当前库的字段表中不存在；按下方策略处理。")

    def _build_options_group(self) -> QWidget:
        gb = QGroupBox("选项")
        v = QVBoxLayout(gb)
        v.setSpacing(8)

        # 文件存储模式
        row1 = QHBoxLayout()
        row1.addWidget(QLabel(
            "普通文件夹存储：" if self._zip_count and not self._only_zip else "文件存储模式："
        ))
        self._rb_link = QRadioButton("🔗 链接到原位置")
        self._rb_copy = QRadioButton("📦 复制到仓储")
        self._rb_copy.setChecked(self._only_zip or self._default_storage_mode == "copy")
        self._rb_link.setChecked(not self._rb_copy.isChecked())
        self._rb_link.setEnabled(not self._only_zip)
        self._rb_copy.setEnabled(not self._only_zip)
        bg1 = QButtonGroup(self)
        bg1.addButton(self._rb_link)
        bg1.addButton(self._rb_copy)
        row1.addWidget(self._rb_link)
        row1.addWidget(self._rb_copy)
        row1.addStretch(1)
        v.addLayout(row1)

        if self._only_zip:
            hint = "ZIP 包内文件始终复制到仓储，原 ZIP 包保留；导入完成后清理解包临时目录。"
        elif self._zip_count:
            hint = (
                "上述选择仅用于普通文件夹，默认沿用当前库设置。\n"
                "ZIP 包内文件始终复制到仓储，原 ZIP 包保留；导入完成后清理解包临时目录。"
            )
        else:
            hint = "默认沿用当前库设置。链接到原位置仅在原机器有效；跨机器请选「复制到仓储」。"
        link_hint = QLabel(hint)
        link_hint.setWordWrap(True)
        link_hint.setStyleSheet("color: gray; font-size: 11px;")
        v.addWidget(link_hint)

        if self._recycle_source:
            recycle_hint = QLabel(
                "本库已开启原文件回收：选择仓储模式时，成功复制并入库的原文件将移入回收站。\n"
                "原目录、未导入文件和解包导入的 ZIP 原包保留；回收站不可用时保留原文件。"
            )
            recycle_hint.setWordWrap(True)
            v.addWidget(recycle_hint)

        # 标题来源
        self._title_options = QWidget()
        title_layout = QVBoxLayout(self._title_options)
        title_layout.setContentsMargins(0, 0, 0, 0)
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("项目标题：    "))
        self._rb_title_pj = QRadioButton("沿用 project.json")
        self._rb_title_folder = QRadioButton("文件夹名／ZIP 包名")
        self._rb_title_pj.setChecked(self._has_project_metadata)
        self._rb_title_folder.setChecked(not self._has_project_metadata)
        bg2 = QButtonGroup(self)
        bg2.addButton(self._rb_title_pj)
        bg2.addButton(self._rb_title_folder)
        row2.addWidget(self._rb_title_pj)
        row2.addWidget(self._rb_title_folder)
        row2.addStretch(1)
        title_layout.addLayout(row2)
        title_hint = QLabel(
            "  「沿用 project.json」时若无标题，自动使用文件夹名或 ZIP 包名。"
        )
        title_hint.setStyleSheet("color: gray; font-size: 11px;")
        title_layout.addWidget(title_hint)
        self._title_options.setVisible(self._has_project_metadata)
        v.addWidget(self._title_options)

        # 未匹配字段策略
        self._field_options = QWidget()
        field_layout = QVBoxLayout(self._field_options)
        field_layout.setContentsMargins(0, 0, 0, 0)
        row3 = QHBoxLayout()
        row3.addWidget(QLabel("未匹配字段："))
        self._rb_field_create = QRadioButton("自动创建")
        self._rb_field_append = QRadioButton("追加到描述")
        self._rb_field_ignore = QRadioButton("忽略")
        self._rb_field_append.setChecked(True)  # 默认值（保守）
        bg3 = QButtonGroup(self)
        bg3.addButton(self._rb_field_create)
        bg3.addButton(self._rb_field_append)
        bg3.addButton(self._rb_field_ignore)
        row3.addWidget(self._rb_field_create)
        row3.addWidget(self._rb_field_append)
        row3.addWidget(self._rb_field_ignore)
        row3.addStretch(1)
        field_layout.addLayout(row3)
        self._cb_apply_all = QCheckBox("应用到本次所有项目")
        self._cb_apply_all.setChecked(True)
        field_layout.addWidget(self._cb_apply_all)
        field_hint = QLabel(
            "  ⚠「自动创建」会把未知字段写入当前库的字段表，影响整个库。\n"
            "  取消勾选「应用到本次所有项目」时，遇到未匹配字段会逐项目询问。"
        )
        field_hint.setStyleSheet("color: gray; font-size: 11px;")
        field_hint.setWordWrap(True)
        field_layout.addWidget(field_hint)
        self._field_options.setVisible(self._has_unmatched_fields)
        v.addWidget(self._field_options)

        return gb

    # ------------------------------------------------------------------ getters
    def options(self) -> ImportOptions:
        if self._rb_field_create.isChecked():
            policy: FieldPolicy = "create"
        elif self._rb_field_ignore.isChecked():
            policy = "ignore"
        else:
            policy = "append_to_desc"
        return ImportOptions(
            storage_mode="copy" if self._rb_copy.isChecked() else "link",
            title_source=(
                "project_json" if self._rb_title_pj.isChecked() else "folder_name"
            ),
            field_policy=policy,
            field_policy_apply_all=self._cb_apply_all.isChecked(),
        )


# =============================================================================
# 单项目级"未匹配字段策略"询问对话框
# =============================================================================
class FieldPolicyAskDialog(QDialog):
    """当用户取消勾选"应用到全部"时，对每个含未匹配字段的项目弹这个询问。"""

    def __init__(self, folder: Path, unmatched_fields: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("未匹配字段处理")
        self.setMinimumWidth(420)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(10)

        head = QLabel(
            f"项目「<b>{folder.name}</b>」中有 {len(unmatched_fields)} 个字段在当前库中不存在："
        )
        head.setWordWrap(True)
        head.setTextFormat(Qt.RichText)
        lay.addWidget(head)

        names = QLabel("、".join(unmatched_fields))
        names.setWordWrap(True)
        names.setStyleSheet("color: gray;")
        lay.addWidget(names)

        self._rb_create = QRadioButton("自动创建（写入当前库的字段表）")
        self._rb_append = QRadioButton("追加到描述（不动 schema）")
        self._rb_ignore = QRadioButton("忽略（丢弃这些字段值）")
        self._rb_append.setChecked(True)
        bg = QButtonGroup(self)
        bg.addButton(self._rb_create)
        bg.addButton(self._rb_append)
        bg.addButton(self._rb_ignore)
        lay.addWidget(self._rb_create)
        lay.addWidget(self._rb_append)
        lay.addWidget(self._rb_ignore)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def policy(self) -> FieldPolicy:
        if self._rb_create.isChecked():
            return "create"
        if self._rb_ignore.isChecked():
            return "ignore"
        return "append_to_desc"
