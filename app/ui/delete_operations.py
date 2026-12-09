"""UI 删除入口共享结果：磁盘失败保留记录，逐项失败不影响其余项。"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..library import Library
from ..models import FileItem
from ..repository import Repository

logger = logging.getLogger("llm_cabinet.ui")


@dataclass
class FileRemovalResult:
    removed_ids: list[int] = field(default_factory=list)
    failed_ids: list[int | None] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    permanent_deletions: list[str] = field(default_factory=list)


def deletion_error(
    label: str, source: str | Path, target: str | Path, stage: str,
    exc: Exception, *, outcome: str,
) -> str:
    """删除错误必须保留身份、完整路径、阶段及磁盘和记录的实际状态。"""
    detail = (
        f"{label}\n源路径：{source}\n目标位置：{target}\n"
        f"失败阶段：{stage}\n异常：{type(exc).__name__}: {exc}\n处理结果：{outcome}"
    )
    logger.error("删除操作失败：%s", detail, exc_info=(type(exc), exc, exc.__traceback__))
    return detail


def rollback_deletion(repo: Repository) -> str:
    """撤销尚未提交的删除，避免后续成功项把失败项一并提交。"""
    try:
        repo.conn.rollback()
        return ""
    except Exception as exc:
        logger.exception("删除记录失败后的事务回滚失败")
        return f"\n数据库回滚失败：{type(exc).__name__}: {exc}；请核对记录实际状态。"


def remove_file_records(
    repo: Repository, library: Library, files: list[FileItem],
    recycle: Callable[[Path], str],
) -> FileRemovalResult:
    """仅仓储文件成功回收（或本来缺失）后删除记录；链接原文件不动。"""
    result = FileRemovalResult()
    for file in files:
        source: str | Path = file.path
        target = "系统回收站（不可用时永久删除）" if file.is_relative else "仅移除数据库记录"
        stage = "解析文件路径"
        physical_state = "链接原文件未改动。" if not file.is_relative else "仓储原文件保留。"
        label = f"文件 ID：{file.id}；名称：{file.label or Path(file.path).name}"
        try:
            source = library.resolve(file.path, file.is_relative).absolute()
            if file.is_relative:
                stage = "检查仓储文件"
                try:
                    source.lstat()
                except FileNotFoundError:
                    # 上次回收成功但 DB 写回失败时，重试只需移除遗留记录。
                    physical_state = f"仓储文件已不存在，原路径：{source}。"
                else:
                    if source.is_dir():
                        raise IsADirectoryError(f"仓储文件记录指向目录，未递归删除：{source}")
                    stage = "回收仓储文件"
                    outcome = recycle(source)
                    physical_state = f"仓储文件已移入回收站，原路径：{source} 已无文件。"
                    if outcome == "deleted":
                        physical_state = f"回收站不可用，仓储文件已永久删除，原路径：{source}。"
                        result.permanent_deletions.append(
                            f"{label}\n源路径：{source}\n目标位置：永久删除（系统回收站回退）\n"
                            "处理阶段：回收仓储文件\n处理结果：已永久删除，无法从回收站恢复。"
                        )
            stage = "删除文件数据库记录"
            target = f"数据库 files 记录 ID：{file.id}"
            if file.id is None:
                raise ValueError("文件没有可移除的记录 ID")
            repo.delete_file(file.id)
            result.removed_ids.append(file.id)
        except Exception as exc:
            rollback_note = rollback_deletion(repo) if stage == "删除文件数据库记录" else ""
            result.failed_ids.append(file.id)
            result.errors.append(deletion_error(
                label, source, target, stage, exc,
                outcome=physical_state + "文件记录保留，可排除故障后重试。" + rollback_note,
            ))
    return result
