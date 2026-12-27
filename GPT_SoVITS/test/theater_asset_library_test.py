"""使用临时素材、真实媒体解码和离线视觉响应检查素材库。"""
from base64 import b64decode
from io import BytesIO
from threading import Event
from unittest.mock import Mock, call

from PIL import Image
import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog

from llm.types import LLMConfig, LLMResult
from theater_generation.assets import AssetCatalog, enabled, signature
from theater_generation.image_annotation import describe
from ui_small_theater.asset_library import AssetLibrary
from ui_small_theater.asset_jobs import annotations
from .theater_generation_ui_test import wait_until


@pytest.fixture
def library(tmp_path):
    """隔离清单与素材目录，任何操作均不接触本地配置。"""
    catalog = AssetCatalog(tmp_path / "catalog.json", tmp_path / "pictures", tmp_path / "audio")
    catalog.backgrounds.mkdir()
    catalog.bgm.mkdir()
    Image.new("RGB", (1600, 800), "blue").save(catalog.backgrounds / "school.png")
    return catalog


@pytest.mark.parametrize("muted", [True, False])
def test_library_preview_restores_stage_mute(monkeypatch, muted):
    from ui_small_theater import asset_library
    stage = Mock()
    stage.isMuted.return_value = muted
    dialog = Mock()
    monkeypatch.setattr(asset_library, "AssetLibrary", lambda parent: dialog)
    def preview():
        handler = dialog.music.player.stateChanged.connect.call_args.args[0]
        handler(asset_library.QMediaPlayer.PlayingState)
        handler(asset_library.QMediaPlayer.PausedState)
        handler(asset_library.QMediaPlayer.PlayingState)
    dialog.exec_.side_effect = preview
    asset_library.open_asset_library(None, stage)
    assert stage.setMuted.call_args_list == [call(True), call(muted), call(True), call(muted)]
    dialog.deleteLater.assert_called_once()


def test_catalog_state_and_recovery(library):
    """清空、升级、损坏后恢复都不会意外启用原素材。"""
    key = "backgrounds", "school.png"
    assert not enabled(library.inventory()[key][0])
    assert enabled(library.update(*key, description="可以在这里告别"))
    library.update(*key, active=False)
    assert not enabled(library.update(*key, description="放学以后"))
    library.update(*key, description="  ")
    library.merge_entries({"school.png": {"description": "不能覆盖"}}, {})
    assert not library.load()["backgrounds"]["school.png"]["description"]
    library.update(*key, description="我的描述")
    path = library.location(*key)
    old = path.read_bytes()
    path.write_bytes(b"broken")
    assert not library.candidates("告别")["backgrounds"]
    path.write_bytes(old)
    assert not enabled(library.inventory()[key][0])
    library.update(*key, active=True)
    assert "school.png" in library.candidates("告别")["backgrounds"]


def test_import_does_not_replace_files(library, tmp_path):
    """同名追加、无效文件拒绝、异常音频自动停用。"""
    external = tmp_path / "school.png"
    Image.new("RGB", (4, 4)).save(external)
    assert library.add(external) == ("backgrounds", "school (2).png")
    assert external.exists()
    assert library.opening_background().name == "school.png"
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"garbage")
    with pytest.raises(Exception):
        library.add(bad)
    library.merge_entries({}, {"bad.wav": {"description": "音乐"}})
    assert not library.candidates("")["bgm"]
    assert library.load()["bgm"]["bad.wav"]["enabled"] is False


def test_visual_payload(library):
    """请求只携带缩放后的图像和标注指令，排队中丢失的图片不发送。"""
    calls = []

    async def transport(request, config):
        """读取实际模型请求，模拟成功响应。"""
        calls.append(request)
        return LLMResult(text='{"name":"学校","description":"适合告别"}')

    path = library.backgrounds / "school.png"
    version = signature(path)
    args = library, path.name, version, LLMConfig("offline", "test"), transport
    assert describe(*args) == ("学校", "适合告别")
    assert "school.png" not in str(calls[0].messages)
    url = calls[0].messages[0]["content"][1]["image_url"]["url"]
    assert Image.open(BytesIO(b64decode(url.split(",")[1]))).size == (1280, 640)
    path.unlink()
    with pytest.raises(ValueError):
        describe(*args)
    assert len(calls) == 1


def test_manual_selection_and_state(library):
    """未标注图片可选，保存后可用，停用后仍能通过选择模式返回。"""
    app = QApplication.instance() or QApplication([])
    dialog = AssetLibrary(group="backgrounds", catalog=library, current_path="school.png")
    dialog.show()
    wait_until(lambda: not dialog.busy)
    assert dialog.current == ("backgrounds", "school.png")
    assert dialog.use.isEnabled() and not dialog.state.isEnabled()
    dialog.description.setPlainText("校园")
    dialog.save.click()
    assert dialog.state.isEnabled() and dialog.state.isChecked()
    assert dialog.cards[dialog.current][0].text() == "AI 编剧可选"
    dialog.state.click()
    assert not dialog.state.isChecked()
    assert dialog.cards[dialog.current][0].text() == "AI 编剧不可选"
    dialog.use.click()
    assert dialog.result() == QDialog.Accepted
    assert dialog.selected_path == str(library.backgrounds / "school.png")
    dialog.deleteLater()
    app.processEvents()


def test_annotation_model_shared_across_images_and_hidden_for_music(library):
    """没有选中图片也能设置标注模型，音乐页不展示图片标注入口。"""
    app = QApplication.instance() or QApplication([])
    dialog = AssetLibrary(catalog=library)
    dialog.show()
    wait_until(lambda: not dialog.busy)
    assert dialog.bulk.isVisible() and dialog.bulk.text() == "批量标注"
    for action in (dialog.ai, dialog.cards[dialog.current][1]):
        assert action.isVisible() and action.text() == "AI 标注"
        assert action.icon().isNull()
    dialog.filter.setCurrentText("AI 可选")
    assert dialog.current is None and dialog.models.isEnabled() and dialog.models.isVisible()
    dialog.filter.setCurrentText("仅手动")
    assert dialog.current == ("backgrounds", "school.png")
    dialog.switch("bgm")
    assert all(widget.isHidden() for widget in (dialog.models, dialog.model_label, dialog.bulk))
    dialog.switch("backgrounds")
    assert dialog.models.isVisible()
    dialog.reject()
    dialog.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("manual", [True, False])
def test_late_annotation(library, monkeypatch, manual):
    """窗口关闭后仍保存结果，但不覆盖用户输入中的描述。"""
    app = QApplication.instance() or QApplication([])
    from ui_small_theater import asset_jobs
    event = Event()

    def response(*args):
        """延迟返回，留出切换或关闭窗口的时间。"""
        event.wait(3)
        return "自动名称", "自动描述"

    monkeypatch.setattr(asset_jobs, "describe", response)
    dialog = AssetLibrary(catalog=library, current_path="school.png")
    dialog.show()
    wait_until(lambda: not dialog.busy)
    key = dialog.current
    annotations.enqueue(library, key[1], {}, None)
    assert dialog.spinner.isVisible()
    if manual:
        dialog.description.setPlainText("正在编辑")
    else:
        dialog.reject()
        dialog.deleteLater()
        QTest.qWait(20)
    event.set()
    wait_until(lambda: not annotations.pending)
    entry = library.load()["backgrounds"].get(key[1], {})
    if manual:
        assert not enabled(entry)
        assert dialog.description.toPlainText() == "正在编辑"
        dialog.save.click()
        dialog.reject()
        dialog.deleteLater()
    else:
        assert enabled(entry) and entry["description"] == "自动描述"
    app.processEvents()


def test_batch_click_concurrency_and_retry(library, monkeypatch):
    """批量请求最多并行两张，失败项保持停用，可从卡片单独重试。"""
    from ui_small_theater import asset_jobs, asset_library
    from PyQt5.QtWidgets import QMessageBox
    from types import SimpleNamespace
    app = QApplication.instance() or QApplication([])
    gate = Event()
    calls = []
    for name in ("other.png", "retry.png"):
        Image.new("RGB", (10, 10)).save(library.backgrounds / name)

    def respond(catalog, name, version, config):
        """首次标注第三张时模拟服务不可用，重试恢复。"""
        calls.append(name)
        gate.wait(3)
        if name == "retry.png" and calls.count(name) == 1:
            raise ValueError("测试失败")
        return name, "已填写"

    config = LLMConfig("local", "test")
    monkeypatch.setattr(asset_jobs, "describe", respond)
    monkeypatch.setattr(asset_library, "model_choices", lambda _: {"local": config})
    monkeypatch.setattr(asset_library, "settings", SimpleNamespace(
        theater_image_provider=SimpleNamespace(value="local"),
        theater_image_consent=SimpleNamespace(value="local|")))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
    dialog = AssetLibrary(catalog=library)
    dialog.show()
    wait_until(lambda: not dialog.busy)
    dialog.filter.setCurrentIndex(2)
    dialog.list.selectAll()
    dialog.bulk.click()
    wait_until(lambda: len(calls) == 2)
    assert len(annotations.pending) == 3
    gate.set()
    wait_until(lambda: not annotations.pending)
    key = "backgrounds", "retry.png"
    assert dialog.current == key and dialog.list.count() == 1
    retry = dialog.cards[key][1]
    assert retry.text() == "重试"
    QTest.mouseClick(retry, Qt.LeftButton)
    wait_until(lambda: not annotations.pending)
    assert calls.count("retry.png") == 2
    assert dialog.list.count() == 0
    assert len(library.candidates("")["backgrounds"]) == 3
    dialog.reject()
    dialog.deleteLater()
    app.processEvents()
