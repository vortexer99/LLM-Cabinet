"""仓库目录与文件存储策略。"""
from __future__ import annotations

import shutil
from pathlib import Path

from .utils import app_data_dir


def default_library_root() -> Path:
    p = app_data_dir() / "library"
    p.mkdir(parents=True, exist_ok=True)
    return p


class Library:
    """管理仓库根目录；提供 'copy' 模式下文件落地与解析。"""

    def __init__(self, root: Path | None = None):
        self.root: Path = Path(root) if root else default_library_root()
        self.root.mkdir(parents=True, exist_ok=True)

    def project_dir(self, project_id: int) -> Path:
        d = self.root / f"project_{project_id}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def import_copy(self, project_id: int, src: Path, *, name: str | None = None) -> str:
        """把 src 复制进 project 目录，返回相对仓库根的路径（POSIX 风格）。"""
        src = Path(src)
        target_dir = self.project_dir(project_id)
        filename = name if name is not None else src.name
        if not filename or filename in (".", "..") or Path(filename).name != filename:
            raise ValueError(f"无效的目标文件名：{filename!r}")
        name_path = Path(filename)
        index = 0
        while True:
            target = target_dir / (filename if index == 0 else f"{name_path.stem}_{index}{name_path.suffix}")
            try:
                # 独占本次要写入的文件，其他同时导入的同名文件另取序号。
                target.touch(exist_ok=False)
                break
            except FileExistsError:
                index += 1
        try:
            shutil.copy2(src, target)
        except OSError as exc:
            try:
                target.unlink(missing_ok=True)
            except OSError as cleanup_error:
                raise OSError(f"复制 {src} 到 {target} 失败：{type(exc).__name__}: {exc}\n"
                              f"未写完的副本保留在 {target}：{type(cleanup_error).__name__}: {cleanup_error}") from exc
            raise OSError(f"复制 {src} 到 {target} 失败，已清理未完成副本：{type(exc).__name__}: {exc}") from exc
        return target.relative_to(self.root).as_posix()

    def resolve(self, path: str, is_relative: bool) -> Path:
        """把存储的 path 还原为绝对路径。"""
        return (self.root / path) if is_relative else Path(path)

    def remove_relative(self, rel_path: str) -> None:
        """删除仓库内文件；忽略不存在错误。"""
        p = self.root / rel_path
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            pass
