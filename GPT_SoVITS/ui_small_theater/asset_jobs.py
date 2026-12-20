"""独立于素材库窗口生命周期的媒体扫描与图片标注任务。"""
from functools import partial

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, pyqtSignal
from PyQt5.QtGui import QImage

from theater_generation.assets import signature
from theater_generation.image_annotation import describe
from llm.errors import LLMError


class Signals(QObject):
    """跨线程交回任务标识、结果和异常。"""
    done = pyqtSignal(object, object, object)


class Work(QRunnable):
    """在后台运行不触碰 Qt 界面对象的工作。"""

    def __init__(self, key, operation):
        """保存调用与投递信号。"""
        super().__init__()
        self.key = key
        self.operation = operation
        self.signals = Signals()

    def run(self):
        """无论成功失败都投递一次，保证窗口能退出忙碌状态。"""
        try:
            result = self.operation()
        except Exception as exc:
            self.signals.done.emit(self.key, None, exc)
        else:
            self.signals.done.emit(self.key, result, None)


def scan(catalog, files=()):
    """后台导入并生成缩略图，仅将缩小后的 QImage 交回主线程。"""
    failures = []
    added = []
    for path in files:
        try:
            added.append(catalog.add(path))
        except Exception:
            failures.append(path.name)
    records = catalog.inventory()
    thumbs = {}
    for key, (_, _, error) in records.items():
        if key[0] == "backgrounds" and not error:
            image = QImage(str(catalog.location(*key)))
            thumbs[key] = image.scaledToWidth(380) if image.width() > 380 else image
    return records, thumbs, added, failures


class AnnotationQueue(QObject):
    """跨窗口共享两个并发名额，界面关闭后仍能保存已提交的任务。"""

    changed = pyqtSignal(object)

    def __init__(self):
        """队列只保存数据和模型连接，不持有窗口或编辑控件。"""
        super().__init__()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.pending = {}
        self.errors = {}

    def enqueue(self, catalog, name, entry, config):
        """同一张图只入队一次，记录请求前的描述与原文件版本。"""
        key = (catalog.path, name)
        if key in self.pending:
            return
        version = signature(catalog.location("backgrounds", name))
        task = Work(key, partial(describe, catalog, name, version, config))
        task.signals.done.connect(self.complete)
        self.pending[key] = (catalog, (entry.get("description", ""), version))
        self.errors.pop(key, None)
        self.pool.start(task)
        self.changed.emit(key)

    def protect(self, key):
        """用户开始修改描述时立即作废旧结果，包括尚未保存的草稿。"""
        if key in self.pending:
            catalog, _ = self.pending[key]
            self.pending[key] = (catalog, None)

    def complete(self, key, result, error):
        """回到主线程后再检查用户操作，失败仅展示简短原因，避免泄漏请求内容。"""
        catalog, expected = self.pending.pop(key)
        name = key[1]
        try:
            if error:
                raise error
            if expected is None:
                return
            title, description = result
            catalog.update("backgrounds", name, title=title, description=description, expected=expected)
        except LLMError as exc:
            self.errors[key] = f"模型请求失败（{exc.code}），请检查视觉模型配置或重试"
        except Exception as exc:
            self.errors[key] = str(exc)[:120] if isinstance(exc, ValueError) else "读取、标注或保存失败，请重试"
        finally:
            self.changed.emit(key)


annotations = AnnotationQueue()
