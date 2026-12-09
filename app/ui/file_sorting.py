"""文件列表按自然名称、原始字节及真实时间排序。"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from PySide6.QtCore import QCollator, Qt
from PySide6.QtWidgets import QTreeWidgetItem


RAW_NAME_ROLE = Qt.UserRole + 3
FILE_SIZE_ROLE = Qt.UserRole + 5
FILE_ADDED_AT_ROLE = Qt.UserRole + 6


def natural_name_key(text: str) -> tuple:
    """按数字段的数值排序；同值时按完整名称确定顺序。"""
    parts = tuple(
        (1, int(part)) if part.isdecimal() else (0, part.casefold())
        for part in re.split(r"(\d+)", text)
    )
    return parts, text.casefold(), text


def file_size_sort_key(item: QTreeWidgetItem, descending: bool = False) -> tuple:
    """按原始字节排序；未知尺寸始终末尾，同值按文件名确定顺序。"""
    size = item.data(3, FILE_SIZE_ROLE)
    known = isinstance(size, int) and size >= 0
    value = size if known else 0
    name = item.data(0, RAW_NAME_ROLE)
    return not known, -value if descending else value, natural_name_key(
        name if name is not None else item.text(0))


def parse_file_added_at(value: str | None) -> datetime | None:
    """SQLite 无时区旧值按 UTC 解释，带偏移的 ISO 时间统一转成 UTC。"""
    try:
        parsed = datetime.fromisoformat((value or "").strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def file_added_at_value(value: str | None) -> int | None:
    """使用整数微秒保留真实时间精度，避免展示到分钟后的并列及浮点误差。"""
    parsed = parse_file_added_at(value)
    if parsed is None:
        return None
    delta = parsed - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def file_added_at_sort_key(item: QTreeWidgetItem, descending: bool = False) -> tuple:
    """添加时间按原始微秒排序；未知值双向末尾，同一时刻按自然名称。"""
    value = item.data(4, FILE_ADDED_AT_ROLE)
    known = isinstance(value, int)
    name = item.data(0, RAW_NAME_ROLE)
    return not known, (-value if descending else value) if known else 0, natural_name_key(
        name if name is not None else item.text(0))


class FileTreeItem(QTreeWidgetItem):
    """平铺视图对名称/大小/时间使用原始值，其余列沿用 Qt 比较。"""

    def __lt__(self, other: QTreeWidgetItem) -> bool:
        tree = self.treeWidget()
        if tree is not None and tree.sortColumn() == 0:
            name = self.data(0, RAW_NAME_ROLE)
            other_name = other.data(0, RAW_NAME_ROLE)
            return natural_name_key(name if name is not None else self.text(0)) < natural_name_key(
                other_name if other_name is not None else other.text(0)
            )
        if tree is not None and tree.sortColumn() in (3, 4):
            descending = tree.header().sortIndicatorOrder() == Qt.DescendingOrder
            key = file_size_sort_key if tree.sortColumn() == 3 else file_added_at_sort_key
            left, right = key(self, descending), key(other, descending)
            # Qt 会整体反转降序；提前抵消它对未知尺寸及同值名称顺序的反转。
            return left > right if descending else left < right
        # 显式比较展示文本，避免 PySide6 调用基类虚方法时再次进入本方法。
        column = tree.sortColumn() if tree is not None else 0
        return QCollator().compare(self.text(column), other.text(column)) < 0
