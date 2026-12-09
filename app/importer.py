"""项目导入（task #10 / task #28 T3 导入增强）。

把若干"项目文件夹"批量导入为新项目。每个文件夹一个项目；若根目录下
存在 ``project.json`` ，则按 ``tasks/09`` 输出的 schema 恢复元数据/字段/标签。

task #28 T3 增强：
- ZIP 包导入支持（自动解包到临时目录）
- 封面图还原（cover_file_id 按新 file id 重映射）
- 拍平结构的目录树还原（优先用 files.json 的 subfolder）
- 文件来源标记还原（origin: user/generated）

设计要点见 ``tasks/10-folder-batch-import.md``。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Callable, Literal, Optional

from .library import Library
from .exporter import sanitize_filename
from .import_preferences import apply_import_auto_cover
from .models import FIELD_TYPES, FileItem, PendingFile, Project
from .repository import Repository
from .storage_cleanup import (
    STORAGE_RECYCLE_SOURCE_KEY, SourceSnapshot, capture_storage_source,
    cleanup_storage_sources,
)
from .utils import OperationCancelled, detect_kind

# 当前导入器已知的最高 project-export schema 版本
# @3: files.json 含 subfolder + is_cover + origin（task #28 / task #30）
# @2: fields_snapshot 含 prompt_hint（task #11 T4）；@1 仍兼容
SUPPORTED_SCHEMA_VERSION = 3
SCHEMA_PREFIX = "llm-cabinet/project-export@"

FieldPolicy = Literal["create", "append_to_desc", "ignore"]


# =============================================================================
# 数据类
# =============================================================================
@dataclass
class ImportPlan:
    """单个文件夹的扫描结果，作为预览/确认依据。"""

    folder: Path
    has_project_json: bool = False
    project_json: Optional[dict] = None       # 解析后；None = 无或损坏
    schema_version: Optional[int] = None      # @N 中的 N；None = 未识别
    is_future_schema: bool = False            # schema_version > SUPPORTED_SCHEMA_VERSION
    parse_error: str = ""                     # 解析失败原因（用于 warning 与 UI 状态）
    unmatched_fields: list[str] = dc_field(default_factory=list)  # 库内不存在的字段名
    unmatched_field_values: dict[str, str] = dc_field(default_factory=dict)  # 备用：append_to_desc 时用
    is_zip: bool = False                      # 是否从 ZIP 解压而来（task #28 T3）
    scan_error: str = ""                      # 输入不可读，此项不能继续导入
    archive_path: Path | None = None
    _temp_dir: Path | None = None

    @property
    def source_path(self) -> Path:
        """用户选中的原路径，用于导入预览和结果明细。"""
        return self.archive_path or self.folder

    @property
    def status_text(self) -> str:
        """给 UI 状态列用的简短文本。"""
        if self.scan_error:
            return "无法导入，将跳过"
        if self.parse_error:
            return f"⚠ 配置解析失败，将仅导入文件：{self.parse_error}"
        if not self.has_project_json:
            return "仅导入文件" if self.is_zip else "⚪ 普通文件夹"
        warns: list[str] = []
        if self.is_future_schema:
            warns.append("更新版本生成")
        if self.unmatched_fields:
            warns.append(f"{len(self.unmatched_fields)} 字段未匹配")
        if warns:
            return "⚠ 已识别（" + " · ".join(warns) + "）"
        return "✅ 已识别 project.json"


@dataclass
class ImportOptions:
    """批量导入选项；存储模式仅作用于普通文件夹，ZIP 始终复制。"""

    storage_mode: Literal["link", "copy"] = "link"
    title_source: Literal["project_json", "folder_name"] = "project_json"
    field_policy: FieldPolicy = "append_to_desc"
    field_policy_apply_all: bool = True


@dataclass
class ImportResult:
    """单个项目的导入结果。"""

    project_id: int
    n_files: int = 0
    warnings: list[str] = dc_field(default_factory=list)


def effective_import_storage_mode(
    plan: ImportPlan, options: ImportOptions,
) -> Literal["link", "copy"]:
    """ZIP 的解包目录会在收尾时清理，包内文件必须复制进仓储。"""
    return "copy" if plan.is_zip else options.storage_mode


# =============================================================================
# 扫描阶段
# =============================================================================
def scan_folders(
    folders: list[Path], repo: Repository, *,
    progress: Callable[[int, int, str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[ImportPlan]:
    """扫描每个文件夹，识别其中是否存在合法的 ``project.json``。

    支持 ZIP 包：传入 .zip 文件时会自动解包到临时目录进行扫描。
    导入完成后临时目录会被清理。

    不实际导入；返回 ``ImportPlan`` 列表供 UI 展示。后台使用时 repo 只能是
    主线程预先准备的字段快照（只调用 list_fields），不能传真实数据库连接。
    取消会清理本次全部临时解包目录，再抛出 OperationCancelled。
    """
    existing_field_names = {f.name for f in repo.list_fields()}
    plans: list[ImportPlan] = []

    def check_cancelled() -> None:
        if is_cancelled is not None and is_cancelled():
            raise OperationCancelled()

    try:
        for index, folder in enumerate(folders):
            check_cancelled()
            folder = Path(folder)
            temp_dir = None
            stage = "检查导入来源"
            # 立即登记临时目录所有权，取消发生在当前包中途时也能统一清理。
            pending = ImportPlan(folder=folder)
            plans.append(pending)
            if progress is not None:
                progress(index, len(folders), f"正在扫描：{folder.name}")
            try:
                if folder.is_dir():
                    stage = "扫描项目配置"
                    plan = _scan_one(folder, existing_field_names)
                elif folder.suffix.lower() == ".zip":
                    stage = "打开 ZIP 项目包"
                    with zipfile.ZipFile(folder, "r") as archive:
                        stage = "解压 ZIP 项目包"
                        temp_dir = Path(tempfile.mkdtemp(prefix="llm_cabinet_import_"))
                        pending._temp_dir = temp_dir
                        _safe_extract_zip(archive, temp_dir, progress=progress,
                                          is_cancelled=is_cancelled)
                    check_cancelled()
                    stage = "扫描 ZIP 项目配置"
                    plan = _scan_one(temp_dir, existing_field_names)
                    plan._temp_dir = temp_dir
                    plan.archive_path = folder
                    plan.is_zip = True
                elif not folder.exists():
                    raise FileNotFoundError("所选来源已不存在")
                else:
                    raise ValueError("请选择项目文件夹或 ZIP 项目包")
            except OperationCancelled:
                raise
            except Exception as exc:
                detail = f"来源：{folder}\n失败阶段：{stage}\n原因：{type(exc).__name__}: {exc}"
                if temp_dir is not None:
                    detail += f"\n临时解包位置：{temp_dir}"
                    try:
                        shutil.rmtree(temp_dir)
                        detail += "\n已清理部分解包内容。"
                    except OSError as cleanup_error:
                        detail += f"\n未能清理，请检查上述临时目录：{type(cleanup_error).__name__}: {cleanup_error}"
                plan = ImportPlan(folder=folder, scan_error=detail)
            plans[-1] = plan
        check_cancelled()
    except Exception:
        cleanup_extracted_zips(plans, raise_on_error=True)
        raise

    return plans


def _safe_extract_zip(
    zf: zipfile.ZipFile, target_dir: Path, *,
    progress: Callable[[int, int, str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> None:
    """分块安全解压 ZIP，拒绝越界路径并在文件内响应取消。"""
    target_root = target_dir.resolve()
    members = zf.infolist()
    total_bytes = sum(info.file_size for info in members if not info.is_dir())
    completed_bytes = 0

    def check_cancelled() -> None:
        if is_cancelled is not None and is_cancelled():
            raise OperationCancelled()

    def report(completed_files: int, label: str) -> None:
        if progress is None:
            return
        # 百分比刻度避免大包字节数超过 Qt int32；单个大文件内也能更新进度。
        if completed_files == len(members):
            value = 1000
        elif total_bytes:
            value = min(1000, completed_bytes * 1000 // total_bytes)
        else:
            value = completed_files * 1000 // len(members) if members else 1000
        progress(value, 1000, label)

    for info in members:
        check_cancelled()
        dest = (target_root / info.filename).resolve()
        if dest != target_root and target_root not in dest.parents:
            raise ValueError(f"ZIP 包含非法路径：{info.filename}")
    last_update = 0.0
    for index, info in enumerate(members):
        check_cancelled()
        dest = (target_root / info.filename).resolve()
        label = f"正在解压：{info.filename}（{index + 1}/{len(members)}）"
        report(index, label)
        if info.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as source, dest.open("wb") as output:
                while True:
                    check_cancelled()
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    output.write(block)
                    completed_bytes += len(block)
                    if progress is not None and time.monotonic() - last_update >= 0.05:
                        report(index, label)
                        last_update = time.monotonic()
        report(index + 1, label)


def cleanup_extracted_zips(plans: list[ImportPlan], *, raise_on_error: bool = False) -> None:
    """清理从 ZIP 解压出来的临时目录。"""
    failures: list[str] = []
    for plan in plans:
        temp_dir = plan._temp_dir
        if temp_dir and temp_dir.exists():
            try:
                shutil.rmtree(temp_dir)
            except OSError as exc:
                logging.exception("清理解包临时目录失败：%s", temp_dir)
                failures.append(f"来源：{plan.source_path}\n目标：{temp_dir}\n"
                                f"失败阶段：清理解包临时目录\n{type(exc).__name__}: {exc}")
    if failures and raise_on_error:
        raise RuntimeError("部分临时解包文件未能清理，实际保留位置如下：\n" + "\n\n".join(failures))


def _scan_one(folder: Path, existing_field_names: set[str]) -> ImportPlan:
    folder = Path(folder)
    plan = ImportPlan(folder=folder)
    pj = folder / "project.json"
    if not pj.is_file():
        return plan

    plan.has_project_json = True
    try:
        raw = pj.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as e:
        plan.parse_error = f"读取失败：{e}"
        plan.has_project_json = False
        return plan

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        plan.parse_error = f"JSON 错误：{e.msg}"
        plan.has_project_json = False
        return plan

    if not isinstance(data, dict):
        plan.parse_error = "顶层不是对象"
        plan.has_project_json = False
        return plan

    schema = data.get("schema") or ""
    if not isinstance(schema, str) or not schema.startswith(SCHEMA_PREFIX):
        plan.parse_error = f"schema 字段无效：{schema!r}"
        plan.has_project_json = False
        return plan

    # 解析 schema 版本号
    ver_str = schema[len(SCHEMA_PREFIX):]
    try:
        version = int(ver_str)
    except ValueError:
        plan.parse_error = f"schema 版本号无效：{ver_str!r}"
        plan.has_project_json = False
        return plan

    plan.schema_version = version
    plan.is_future_schema = version > SUPPORTED_SCHEMA_VERSION
    plan.project_json = data

    # 识别未匹配字段（按 field_name 比对，向前兼容字段）
    field_values = data.get("field_values") or []
    for fv in field_values:
        if not isinstance(fv, dict):
            continue
        fname = fv.get("field_name") or ""
        if not fname:
            continue
        if fname not in existing_field_names:
            if fname not in plan.unmatched_fields:
                plan.unmatched_fields.append(fname)
            value = fv.get("value")
            if value is not None and value != "":
                plan.unmatched_field_values[fname] = str(value)

    return plan


# =============================================================================
# 导入阶段
# =============================================================================
def import_folder_as_project(
    repo: Repository,
    library: Library,
    plan: ImportPlan,
    options: ImportOptions,
    *,
    progress: Callable[[int, int, str], None] | None = None,
    ask_field_policy: Callable[[Path, list[str]], FieldPolicy] | None = None,
) -> ImportResult:
    """将一个 ``ImportPlan`` 落地为新项目（同步组合版）。

    task #36 起内部拆成三个阶段，UI 可拆开调用以便把文件复制放进 worker
    线程（``prepare_project_from_plan`` → ``save_project`` →
    ``copy_files_for_import``（worker 可跑）→ ``write_import_file_rows``）；
    本函数保持旧签名旧行为，等价于三阶段在主线程顺序执行。

    Args:
        repo: 数据仓库
        library: 文件仓库（用于 copy 模式落地）
        plan: 扫描阶段产出的计划
        options: 用户选项
        progress: 文件复制进度回调 ``(done, total, name)``
        ask_field_policy: 当 ``options.field_policy_apply_all=False`` 且本项目存在
            未匹配字段时，UI 用此回调让用户**就该项目**单独决策。回调返回
            ``FieldPolicy``。若回调为 ``None``，回退到 ``options.field_policy``。
    """
    warnings: list[str] = []
    project = prepare_project_from_plan(repo, plan, options, warnings, ask_field_policy)
    pid = repo.save_project(project)
    project.id = pid
    prepared = copy_files_for_import(
        library, pid, plan, options, warnings, progress=progress,
    )
    n_files = write_import_file_rows(
        repo, project, plan, prepared, warnings, library=library,
    )
    return ImportResult(project_id=pid, n_files=n_files, warnings=warnings)


def prepare_project_from_plan(
    repo: Repository,
    plan: ImportPlan,
    options: ImportOptions,
    warnings: list[str],
    ask_field_policy: Callable[[Path, list[str]], FieldPolicy] | None = None,
) -> Project:
    """阶段 1（主线程）：决定项目元数据 + 未匹配字段策略。

    返回**尚未持久化**的 ``Project``（tags / field_values 已挂上）；
    调用方负责 ``repo.save_project``。
    """
    # ---- 决定项目元数据 ----
    if plan.scan_error:
        raise ValueError(plan.scan_error)
    if plan.parse_error:
        warnings.append(f"{plan.source_path} 的 project.json 无法读取，已按普通文件夹导入：{plan.parse_error}")
    project, tags, field_value_map = _build_project_from_plan(
        plan, options, warnings, repo,
    )

    # ---- 决定本项目对未匹配字段的处理策略 ----
    effective_policy = options.field_policy
    if plan.unmatched_fields and not options.field_policy_apply_all and ask_field_policy is not None:
        try:
            effective_policy = ask_field_policy(plan.folder, list(plan.unmatched_fields))
        except Exception as e:
            warnings.append(f"未匹配字段策略询问失败，回退默认：{e}")

    # ---- 处理未匹配字段 ----
    if plan.unmatched_fields:
        _apply_field_policy(
            repo, project, plan, effective_policy, field_value_map, warnings,
        )

    project.tags = tags
    project.field_values = field_value_map
    return project


def copy_files_for_import(
    library: Library,
    project_id: int,
    plan: ImportPlan,
    options: ImportOptions,
    warnings: list[str],
    *,
    progress: Callable[[int, int, str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[tuple[PendingFile, str, bool, int | None, SourceSnapshot | None]]:
    """阶段 2（纯文件 IO，可放 worker 线程）：收集并（copy 模式）复制文件。

    返回 ``[(PendingFile, stored_path, is_relative, old_file_id, source_snapshot), ...]``：
    - copy 模式：``stored_path`` 为库内相对路径（已物理复制）
    - link 模式：``stored_path`` 为源文件绝对路径（无 IO）
    - ``source_snapshot`` 是非 ZIP 仓储复制前的源文件状态，其余情况为 None
    失败项跳过并记 ``warnings``。``is_cancelled()`` 为 True 时提前返回
    已处理完的部分（不抛异常，由调用方决定如何收尾）。
    """
    storage_mode = effective_import_storage_mode(plan, options)
    pending_files, file_id_map = _collect_files_to_import(plan, warnings)
    pf_to_old_id = {id(pf): old_id for old_id, pf in file_id_map.items()}

    prepared: list[tuple[PendingFile, str, bool, int | None, SourceSnapshot | None]] = []
    total = len(pending_files)
    for i, pf in enumerate(pending_files):
        if is_cancelled is not None and is_cancelled():
            warnings.append(f"已取消，以下 {total - i} 个文件未处理：\n"
                            + "\n".join(str(p.src) for p in pending_files[i:]))
            break
        try:
            if storage_mode == "copy":
                snapshot = None if plan.is_zip else capture_storage_source(pf.src)
                if pf.copy_name:
                    rel = library.import_copy(project_id, pf.src, name=pf.copy_name)
                else:
                    rel = library.import_copy(project_id, pf.src)
                prepared.append((pf, rel, True, pf_to_old_id.get(id(pf)), snapshot))
            else:
                prepared.append(
                    (pf, str(pf.src.resolve()), False, pf_to_old_id.get(id(pf)), None)
                )
        except Exception as e:
            warnings.append(f"文件：{pf.src.name}\n源路径：{pf.src}\n阶段：准备导入文件\n"
                            f"异常：{type(e).__name__}: {e}")
        if progress is not None:
            try:
                progress(i + 1, total, pf.src.name)
            except Exception:
                logging.getLogger(__name__).exception("导入进度更新失败")
    return prepared


def write_import_file_rows(
    repo: Repository,
    project: Project,
    plan: ImportPlan,
    prepared: list[tuple[PendingFile, str, bool, int | None, SourceSnapshot | None]],
    warnings: list[str],
    *,
    library: Library | None = None,
    cleanup_candidates: list[tuple[SourceSnapshot, str, int]] | None = None,
) -> int:
    """阶段 3（主线程）：把阶段 2 的结果写成 files 行 + 封面还原。"""
    assert project.id is not None
    n_added = 0
    old_to_new_id: dict[int, int] = {}
    candidates: list[tuple[SourceSnapshot, str, int]] = []
    for pf, stored_path, is_rel, old_file_id, snapshot in prepared:
        try:
            fi = FileItem(
                project_id=project.id,
                path=stored_path,
                is_relative=is_rel,
                label=pf.label,
                kind=detect_kind(pf.src),
                ord=n_added,
                subfolder=pf.subfolder,
                origin=pf.origin,
            )
            new_id = repo.add_file(fi)
            if is_rel and snapshot is not None:
                candidates.append((snapshot, stored_path, new_id))
            if old_file_id:
                try:
                    old_to_new_id[int(old_file_id)] = new_id
                except (ValueError, TypeError):
                    pass
            n_added += 1
        except Exception as e:
            # 每条记录独立提交，撤销失败写入，确保后续记录可以继续导入。
            rollback = ""
            try:
                repo.conn.rollback()
            except Exception as undo:
                rollback = f"\n数据库回滚失败：{type(undo).__name__}: {undo}"
            target = library.resolve(stored_path, True) if library and is_rel else stored_path
            if is_rel:
                rollback += f"\n仓储副本保留在：{target}"
            warnings.append(f"文件：{pf.src.name}\n源路径：{pf.src}\n目标路径：{target}\n"
                            f"失败阶段：登记文件记录\n异常：{type(e).__name__}: {e}{rollback}")

    # task #28 T3：封面还原
    pj = plan.project_json or {}
    old_cover_id = pj.get("project", {}).get("cover_file_id")
    if old_cover_id and old_cover_id in old_to_new_id:
        project.cover_file_id = old_to_new_id[old_cover_id]
        try:
            repo.save_project(project)
        except Exception as e:
            warnings.append(f"恢复导出包封面失败：{e}")

    try:
        apply_import_auto_cover(repo, project, library)
    except Exception as e:
        warnings.append(f"自动设置导入封面失败：{e}")

    if cleanup_candidates is not None:
        cleanup_candidates.extend(candidates)
    elif library is not None:
        warnings.extend(cleanup_storage_sources(repo, library, candidates))
    elif candidates and repo.get_setting(STORAGE_RECYCLE_SOURCE_KEY, "0") == "1":
        warnings.append("未提供当前仓库信息，已保留导入的源文件。")

    return n_added


# -----------------------------------------------------------------------------
# 各阶段实现
# -----------------------------------------------------------------------------
def _build_project_from_plan(
    plan: ImportPlan,
    options: ImportOptions,
    warnings: list[str],
    repo: Repository,
) -> tuple[Project, list[str], dict[int, str]]:
    """从 plan + options 构造 ``Project`` 对象（尚未持久化）。

    返回 ``(project, tags, field_value_map_by_id)``。

    field_value_map 仅含**库内已存在**的字段；未匹配字段的处理交给
    ``_apply_field_policy``。
    """
    proj = Project()
    tags: list[str] = []
    fv_by_id: dict[int, str] = {}

    pj = plan.project_json or {}
    proj_data = pj.get("project") if isinstance(pj.get("project"), dict) else {}

    # 标题
    if (
        options.title_source == "project_json"
        and isinstance(proj_data.get("title"), str)
        and proj_data.get("title").strip()
    ):
        proj.title = proj_data["title"].strip()
    else:
        # ZIP 解包目录是随机临时名称，标题应沿用用户选择的原包名称。
        source = plan.source_path
        proj.title = source.stem if plan.is_zip else source.name

    # 顶层老系统字段（v3 schema 兼容兜底）：
    # v3 导出的 project.json 顶层 ``project.{author,date,source_url,rating}``
    # 是真实数据；v4 起这 4 个字段值在 ``field_values_blob`` 里也会出现，但
    # 顶层仍保留作为向后兼容。这里通过 fields 表 key→fid 把顶层值落进
    # ``fv_by_id``；后续 field_values 段如果有同 fid 的条目会覆盖（以更详细
    # 的为准）。
    # 注意：title / description_md 仍是 projects 表列，按 proj 顶层属性赋值。
    key_to_fid = {f.key: f.id for f in repo.list_fields()
                  if f.key and f.id is not None}
    if isinstance(proj_data.get("author"), str) and proj_data["author"]:
        fid = key_to_fid.get("author")
        if fid is not None:
            fv_by_id[fid] = proj_data["author"]
    if isinstance(proj_data.get("date"), str) and proj_data["date"]:
        fid = key_to_fid.get("date")
        if fid is not None:
            fv_by_id[fid] = proj_data["date"]
    if isinstance(proj_data.get("source_url"), str) and proj_data["source_url"]:
        fid = key_to_fid.get("source_url")
        if fid is not None:
            fv_by_id[fid] = proj_data["source_url"]
    rating = proj_data.get("rating")
    if isinstance(rating, int) and rating > 0:
        fid = key_to_fid.get("rating")
        if fid is not None:
            fv_by_id[fid] = str(max(0, min(5, rating)))
    desc = proj_data.get("description_md")
    if isinstance(desc, str):
        proj.description_md = desc

    # ZIP 强制仓储复制，其余按选项；不取导出包内的存储模式。
    proj.storage_mode = effective_import_storage_mode(plan, options)

    # 标签：复用已有，不存在则在 _set_tags 里自动创建（Repository 已有逻辑）
    raw_tags = pj.get("tags")
    if isinstance(raw_tags, list):
        for t in raw_tags:
            if isinstance(t, str) and t.strip():
                tags.append(t.strip())

    # 已匹配字段值：按 field_name 在库内查到字段定义，把值落到 fv_by_id。
    # task #20 schema v4 起：除受保护字段（title/description/tags）外，所有
    # 字段（含老 author/date/source_url/rating）都走 field_values 路径；
    # 不再用 is_system 判断跳过——只跳过受保护字段（title/description/tags
    # 是 Project 顶层属性 + 独立 tags 表，不通过 field_values 写）。
    name_to_field = {f.name: f for f in repo.list_fields() if f.id is not None}
    field_values = pj.get("field_values") or []
    for fv in field_values:
        if not isinstance(fv, dict):
            continue
        fname = fv.get("field_name") or ""
        if not fname or fname in plan.unmatched_fields:
            continue   # 未匹配字段交给 _apply_field_policy 处理
        target = name_to_field.get(fname)
        if target is None or target.id is None:
            continue
        if target.is_required:
            # title / description / tags 走 Project 顶层属性 + 独立 tags 表，
            # 不进 field_values（title/description 已在上面处理过；tags 走 raw_tags）
            continue
        value = fv.get("value")
        if value is None or value == "":
            continue
        fv_by_id[target.id] = str(value)

    if plan.is_future_schema:
        warnings.append(
            f"此包由更新版本（@{plan.schema_version}）的 LLM Cabinet 生成；"
            "建议升级以避免遗漏新字段。"
        )

    return proj, tags, fv_by_id


def _apply_field_policy(
    repo: Repository,
    project: Project,
    plan: ImportPlan,
    policy: FieldPolicy,
    field_value_map: dict[int, str],
    warnings: list[str],
) -> None:
    """处理未匹配字段。会就地修改 ``project.description_md`` / ``field_value_map``。"""
    pj = plan.project_json or {}
    field_values = pj.get("field_values") or []
    fields_snapshot = {
        item.get("name"): item
        for item in (pj.get("fields_snapshot") or [])
        if isinstance(item, dict) and item.get("name")
    }

    if policy == "ignore":
        warnings.append(
            f"已忽略 {len(plan.unmatched_fields)} 个未匹配字段："
            + "、".join(plan.unmatched_fields)
        )
        return

    if policy == "append_to_desc":
        lines: list[str] = []
        for fv in field_values:
            if not isinstance(fv, dict):
                continue
            fname = fv.get("field_name") or ""
            if fname not in plan.unmatched_fields:
                continue
            value = fv.get("value")
            if value is None or value == "":
                continue
            lines.append(f"> - **{fname}**：{value}")
        if lines:
            appendix = "\n".join(["", "> 库内不存在的字段（已保留原值）："] + lines)
            base = (project.description_md or "").rstrip()
            project.description_md = (base + "\n\n" + appendix.lstrip("\n")).lstrip("\n")
        warnings.append(
            f"已把 {len(plan.unmatched_fields)} 个未匹配字段值追加到描述："
            + "、".join(plan.unmatched_fields)
        )
        return

    # policy == "create"
    created: list[str] = []
    failed: list[str] = []
    for fname in plan.unmatched_fields:
        snap = fields_snapshot.get(fname) or {}
        ftype = snap.get("type") or "text"
        if ftype not in FIELD_TYPES:
            warnings.append(f"字段「{fname}」类型 {ftype!r} 不合法，已 fallback 为 text")
            ftype = "text"
        # task #11 T4：@2 schema 起 fields_snapshot 含 prompt_hint
        snap_hint = snap.get("prompt_hint")
        snap_hint = snap_hint if isinstance(snap_hint, str) else ""
        try:
            new_id = repo.add_field(fname, ftype, prompt_hint=snap_hint)
            created.append(fname)
            # 写入值
            for fv in field_values:
                if not isinstance(fv, dict) or fv.get("field_name") != fname:
                    continue
                value = fv.get("value")
                if value is None or value == "":
                    continue
                field_value_map[new_id] = str(value)
                break
        except Exception as e:
            failed.append(f"{fname}（{e}）")
    if created:
        warnings.append(f"已自动创建字段：{'、'.join(created)}")
    if failed:
        warnings.append(f"创建字段失败：{'、'.join(failed)}")


def _safe_project_subfolder(raw: object) -> str:
    """校验并规范化项目包内的逻辑子目录。"""
    if raw is None:
        return ""
    s = str(raw).replace("\\", "/").strip("/")
    if not s:
        return ""
    parts = [p for p in s.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError(f"非法子目录路径：{raw!r}")
    return "/".join(parts)


def _safe_exported_file_path(folder: Path, rel_path: object) -> Path:
    """把 files.json 的 exported_to 解析为包内文件路径。"""
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError("exported_to 不是有效路径")
    p = Path(rel_path)
    if p.is_absolute():
        raise ValueError(f"exported_to 不能是绝对路径：{rel_path}")
    parts = p.parts
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"exported_to 包含非法路径片段：{rel_path}")
    root = folder.resolve()
    resolved = (root / p).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"exported_to 超出项目包目录：{rel_path}")
    return resolved


def _collect_files_to_import(
    plan: ImportPlan, warnings: list[str] | None = None,
) -> tuple[list[PendingFile], dict[int, PendingFile]]:
    """从文件夹收集待导入的文件路径，附带 subfolder 信息（task #17 / task #28 T3）。

    - 普通目录保留 README、根文件和完整子目录；只对导出包排除元数据
    - 若存在 ``files.json``（task #28 @3 导出包），优先读取其中的 subfolder/label/origin
    - 项目包缺少清单时，从包内 ``files/`` 子目录收集文件
    - 否则递归扫整个文件夹，跳过隐藏文件

    返回：
    - pending_files: list[PendingFile]
    - file_id_map: dict[int, PendingFile] 用于旧 file_id → PendingFile 映射（封面还原）
    """
    folder = plan.folder
    file_id_map: dict[int, PendingFile] = {}

    notices = warnings if warnings is not None else []
    files_json_path = folder / "files.json"
    files_list = None
    if files_json_path.is_file():
        try:
            with files_json_path.open(encoding="utf-8-sig") as f:
                files_data = json.load(f)
            entries = files_data.get("files") if isinstance(files_data, dict) else None
            if isinstance(entries, list) and (
                plan.has_project_json or any(isinstance(e, dict) and "exported_to" in e for e in entries)
            ):
                files_list = entries
            elif plan.has_project_json:
                raise ValueError("缺少有效的 files 列表")
        except (OSError, ValueError) as exc:
            if plan.has_project_json:
                notices.append(f"读取 {plan.source_path} 内的 files.json 失败，改按目录收集文件。"
                               f"原因：{type(exc).__name__}: {exc}")

    if files_list is not None:
        pending_files: list[PendingFile] = []
        for number, entry in enumerate(files_list, start=1):
            path_label = f"files.json 第 {number} 项"
            try:
                if not isinstance(entry, dict):
                    raise ValueError("文件记录不是对象")
                exported_to = entry.get("exported_to")
                if exported_to is None and "exported_to" in entry:
                    continue  # 导出时仅记录外部引用，包内没有文件
                path_label += f"（{exported_to}）"
                src = _safe_exported_file_path(folder, exported_to)
                if not src.is_file():
                    raise FileNotFoundError("清单列出的文件未包含在项目包中")
                subfolder = _safe_project_subfolder(entry.get("subfolder", ""))
                origin = entry.get("origin")
                pf = PendingFile(src=src, subfolder=subfolder, label=str(entry.get("label") or ""),
                                 origin="generated" if origin == "generated" else "user")
                old_id = entry.get("id")
                if old_id is not None:
                    try:
                        file_id = int(old_id)
                        file_id_map[file_id] = pf
                    except (TypeError, ValueError, OverflowError) as exc:
                        notices.append(f"来源：{plan.source_path}，{path_label}\n"
                                       f"原文件 ID {old_id!r} 无效，文件照常导入，无法按此 ID 恢复封面。"
                                       f"原因：{type(exc).__name__}: {exc}")
                    else:
                        # 仅还原本软件导出时加的 ID，其他来源的包使用实际文件名。
                        original = entry.get("original_path")
                        if isinstance(original, str) and original:
                            name = sanitize_filename(original.replace("\\", "/").rsplit("/", 1)[-1],
                                                     fallback=f"file_{file_id}")
                            leaf = Path(name)
                            if src.name in (f"{file_id}__{name}", f"{leaf.stem}_{file_id}{leaf.suffix}"):
                                pf.copy_name = name
                pending_files.append(pf)
            except (TypeError, ValueError, OSError) as exc:
                notices.append(f"来源：{plan.source_path}，{path_label}\n阶段：读取导入清单，已跳过此记录。"
                               f"原因：{type(exc).__name__}: {exc}")
        return sorted(pending_files, key=lambda pf: pf.src), file_id_map

    # 回退：物理目录结构扫描
    def _make(src: Path, root: Path) -> PendingFile:
        rel = src.parent.relative_to(root)
        subfolder = rel.as_posix() if str(rel) != "." else ""
        return PendingFile(src=src.resolve(), subfolder=subfolder)

    files_dir = folder / "files"
    if plan.has_project_json and files_dir.is_dir():
        out = sorted(
            (_make(p, files_dir) for p in files_dir.rglob("*") if p.is_file()),
            key=lambda pf: pf.src,
        )
        # 回退模式下 file_id_map 为空
        return out, file_id_map

    skip_names = {"project.json", "files.json", "README.md"} if plan.has_project_json else set()
    out: list[PendingFile] = []
    for p in folder.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(folder)
        # 跳过导出包元数据
        if len(rel.parts) == 1 and p.name in skip_names:
            continue
        # 跳过隐藏文件
        if any(part.startswith(".") for part in rel.parts):
            continue
        out.append(_make(p, folder))
    return sorted(out, key=lambda pf: pf.src), file_id_map


# =============================================================================
# 工具：路径分类
# =============================================================================
def split_paths_by_kind(paths: list[str]) -> tuple[list[Path], list[Path]]:
    """把混合路径分成 (目录列表, 文件列表)。其它（不存在/特殊）忽略。"""
    dirs: list[Path] = []
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            dirs.append(p)
        elif p.is_file():
            files.append(p)
    return dirs, files


__all__ = [
    "FieldPolicy",
    "ImportPlan",
    "ImportOptions",
    "ImportResult",
    "scan_folders",
    "import_folder_as_project",
    "split_paths_by_kind",
    "SUPPORTED_SCHEMA_VERSION",
    "SCHEMA_PREFIX",
]
