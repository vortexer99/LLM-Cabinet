"""后台文件操作 worker 与进度对话框编排（task #36）。

线程边界（硬约束）：
- worker 线程只做**纯文件 IO**（复制 / 移动 / 打包 / stat）
- sqlite 连接（``repo.conn``）不得跨线程使用：DB 读写在主线程完成
  （启动前快照数据传给 worker；worker 产出结果清单，主线程收尾落库）
- 进度经 Qt 信号送达主线程；取消是协作式的（``is_cancelled`` 轮询，
  任务内抛出 ``OperationCancelled`` 或带着"已完成部分"提前返回）

防重入：进度对话框是 WindowModal 的，运行期间主窗口输入被挡住，
不需要额外的操作互斥锁。
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QEvent, Qt, QThread, Signal
from PySide6.QtWidgets import QProgressDialog, QPushButton, QWidget

from ..utils import OperationCancelled

__all__ = ["FileOpWorker", "run_with_progress", "ExportSnapshotRepo", "OperationCancelled"]


class FileOpWorker(QThread):
    """在后台线程执行一个"纯文件 IO"任务。

    任务签名：``fn(progress_cb, is_cancelled) -> result``
    - ``progress_cb(done, total, name)``：报告进度（信号转发主线程）
    - ``is_cancelled()``：用户是否请求取消；任务应在每项之间检查，
      抛 ``OperationCancelled``（→ cancelled 信号）或提前返回部分结果
      （→ finished_ok，由调用方在 result 里自行标注"未完成"）
    """

    progress = Signal(int, int, str)
    finished_ok = Signal(object)
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn
        self._cancel_requested = False

    def request_cancel(self) -> None:
        self._cancel_requested = True

    def is_cancelled(self) -> bool:
        return self._cancel_requested

    def run(self) -> None:
        try:
            result = self._fn(self.progress.emit, self.is_cancelled)
        except OperationCancelled:
            self.cancelled.emit()
            return
        except Exception as e:  # noqa: BLE001
            self.failed.emit(f"{type(e).__name__}: {e}")
            return
        self.finished_ok.emit(result)


class _FileOpProgressDialog(QProgressDialog):
    """关闭只请求取消，线程退出前始终保留模态窗口。"""

    cancel_requested = Signal()

    def __init__(self, label: str, parent: QWidget, *, cancellable: bool) -> None:
        super().__init__(label, None, 0, 0, parent)
        self._cancellable = cancellable
        self._cancel_requested = False
        self._finished = False
        self._cancel_button: QPushButton | None = None
        if cancellable:
            button = QPushButton("取消", self)
            self.setCancelButton(button)
            # QProgressDialog 的默认点击连接会先隐藏窗口；改为只发请求。
            button.clicked.disconnect()
            button.clicked.connect(self._request_cancel)
            self._cancel_button = button
        parent.installEventFilter(self)

    def _request_cancel(self) -> None:
        if self._finished or not self._cancellable or self._cancel_requested:
            return
        self._cancel_requested = True
        if self._cancel_button is not None:
            self._cancel_button.setEnabled(False)
            self._cancel_button.setText("正在取消…")
        self.setLabelText("正在取消，请稍候…")
        self.setRange(0, 0)
        self.cancel_requested.emit()

    def cancel(self) -> None:
        self._request_cancel()

    def reject(self) -> None:
        if self._finished:
            super().reject()
        else:
            self._request_cancel()

    def done(self, result: int) -> None:
        if self._finished:
            super().done(result)
        else:
            self._request_cancel()

    def event(self, event) -> bool:
        if event.type() == QEvent.ShortcutOverride and event.key() == Qt.Key_Escape:
            # QProgressDialog 安装了直接触发 canceled 的 Esc 快捷键，必须先
            # 接管快捷键再交给 keyPressEvent，否则会绕过取消等待状态而隐藏。
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape and not self._finished:
            self._request_cancel()
            event.accept()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        if self._finished:
            super().closeEvent(event)
        else:
            event.ignore()
            self._request_cancel()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.parentWidget() and event.type() == QEvent.Close and not self._finished:
            self._request_cancel()
            event.ignore()
            return True
        return super().eventFilter(watched, event)

    def finish(self) -> None:
        self._finished = True
        self.parentWidget().removeEventFilter(self)
        self.reset()
        self.close()


def run_with_progress(
    parent: QWidget,
    title: str,
    label: str,
    fn,
    *,
    on_done: Callable[[Any], None] | None = None,
    on_cancel: Callable[[], None] | None = None,
    on_error: Callable[[str], None] | None = None,
    cancellable: bool = True,
) -> FileOpWorker:
    """在后台线程跑 ``fn``，并用模态进度对话框展示进度。

    对话框 WindowModal：运行期间主窗口输入被挡住（防重入）。
    ``cancellable=False`` 时不提供取消按钮（如备份打包，中途取消会留残包）。
    """
    prog = _FileOpProgressDialog(label, parent, cancellable=cancellable)
    prog.setWindowTitle(title)
    prog.setWindowModality(Qt.WindowModal)
    prog.setMinimumDuration(0)
    prog.setAutoClose(False)
    prog.setAutoReset(False)
    prog.show()

    worker = FileOpWorker(fn, parent)
    if cancellable:
        prog.cancel_requested.connect(worker.request_cancel)

    def _on_progress(done: int, total: int, name: str) -> None:
        if prog._cancel_requested:
            return  # 排队中的进度信号不能覆盖「正在取消」提示。
        if total > 0:
            prog.setMaximum(total)
        prog.setValue(min(done, prog.maximum()))
        if name:
            prog.setLabelText(name)

    def _close() -> None:
        prog.finish()

    worker.progress.connect(_on_progress)

    # 结果信号发出时 run() 可能尚未返回。等 finished 再收尾，避免回调关闭
    # 父窗口（或 deleteLater）时销毁仍在运行的 QThread。
    outcome: tuple[str, Any] | None = None

    def _record(kind: str, value=None) -> None:
        nonlocal outcome
        outcome = (kind, value)

    def _finish() -> None:
        _close()
        if outcome is None:
            return
        kind, value = outcome
        if kind == "done" and on_done is not None:
            on_done(value)
        elif kind == "cancel" and on_cancel is not None:
            on_cancel()
        elif kind == "fail" and on_error is not None:
            on_error(value)

    worker.finished_ok.connect(lambda result: _record("done", result))
    worker.cancelled.connect(lambda: _record("cancel"))
    worker.failed.connect(lambda msg: _record("fail", msg))
    worker.finished.connect(_finish)
    worker.finished.connect(worker.deleteLater)
    worker.start()
    return worker


class ExportSnapshotRepo:
    """``export_project`` 的只读 repo 替身。

    数据在主线程快照（``list_files`` / ``list_fields``），worker 线程里
    替代真正的 ``Repository``，避免 sqlite 连接跨线程。
    """

    def __init__(self, files, fields):
        self._files = list(files)
        self._fields = list(fields)

    def list_files(self, _pid):
        return list(self._files)

    def list_fields(self):
        return list(self._fields)
