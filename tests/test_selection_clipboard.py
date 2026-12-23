# -*- coding: utf-8 -*-
"""selection 剪贴板保护的单测：在真实剪贴板上验证「完整备份还原」和「竞态保护」。

跑法：python -m pytest tests/test_selection_clipboard.py -v
会短暂占用系统剪贴板；跑完用 backup/restore 把你原来的内容原样放回。
"""
import struct
import sys
from pathlib import Path

import pytest
import win32clipboard as w

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import selection as sel  # noqa: E402


# ── 测试用的小工具（真实剪贴板读写）────────────────────────────
# 打开剪贴板一律走被测的带重试版本：剪贴板历史/输入法会短暂占着，裸 OpenClipboard 会间歇「拒绝访问」
def open_clipboard() -> None:
    assert sel._open_clipboard(), "剪贴板被占用，重试后仍打不开"


def set_text(text: str) -> None:
    open_clipboard()
    try:
        w.EmptyClipboard()
        w.SetClipboardData(w.CF_UNICODETEXT, text)
    finally:
        w.CloseClipboard()


def set_text_and_dib(text: str, dib: bytes) -> None:
    """文本 + 图片两种格式同时在剪贴板（截图工具/Excel 复制时的典型样子）。"""
    open_clipboard()
    try:
        w.EmptyClipboard()
        w.SetClipboardData(w.CF_UNICODETEXT, text)
        w.SetClipboardData(w.CF_DIB, dib)
    finally:
        w.CloseClipboard()


def has_dib() -> bool:
    open_clipboard()
    try:
        return bool(w.IsClipboardFormatAvailable(w.CF_DIB))
    finally:
        w.CloseClipboard()


def read_dib() -> bytes:
    open_clipboard()
    try:
        return w.GetClipboardData(w.CF_DIB)
    finally:
        w.CloseClipboard()


def tiny_dib() -> bytes:
    """2×2 像素 24 位图（BITMAPINFOHEADER + 像素），最小合法图片格式数据。"""
    header = struct.pack("<IiiHHIIiiII", 40, 2, 2, 1, 24, 0, 16, 0, 0, 0, 0)
    return header + b"\x00\x00\xff\xff\x00\x00" + b"\x00\x00\xff\x00\x00\xff\x00\x00"


def clear() -> None:
    open_clipboard()
    try:
        w.EmptyClipboard()
    finally:
        w.CloseClipboard()


@pytest.fixture
def saved_clipboard():
    """用被测的完整备份保存用户剪贴板，测试结束原样放回。"""
    snapshot = sel.backup_clipboard()
    yield
    try:
        clear()
    finally:
        # 清空失败也必须还原——否则用户剪贴板就停在测试数据上了
        sel.restore_clipboard(snapshot)


# ── 完整备份 / 还原 ───────────────────────────────────────────
class TestBackupRestore:
    def test_text_roundtrip(self, saved_clipboard):
        set_text("原来的内容")
        snap = sel.backup_clipboard()
        set_text("后来写进去的")
        sel.restore_clipboard(snap)
        assert sel.read_clipboard_text() == "原来的内容"

    def test_keeps_image_and_text_together(self, saved_clipboard):
        """图片 + 文本同时在：还原后两种都要在（旧实现只还原文本，图片直接丢）。"""
        set_text_and_dib("图片说明", tiny_dib())
        snap = sel.backup_clipboard()
        set_text("划选的文字")  # 模拟 Ctrl+C 把一切冲掉
        sel.restore_clipboard(snap)
        assert has_dib(), "图片格式没还原回来"
        assert read_dib() == tiny_dib(), "图片字节不一致"
        assert sel.read_clipboard_text() == "图片说明"

    def test_empty_snapshot_is_noop(self, saved_clipboard):
        """原本是空剪贴板 → 快照为 () → 还原时什么都不做（不清掉抓到的内容）。"""
        clear()
        snap = sel.backup_clipboard()
        assert snap == ()
        set_text("抓到的")
        sel.restore_clipboard(snap)
        assert sel.read_clipboard_text() == "抓到的"

    def test_skips_ole_bookkeeping_formats(self, saved_clipboard):
        """DataObject / Ole Private Data 是系统簿记，不备份（系统粘贴时自己重建）。"""
        set_text("abc")
        names = {sel.format_name(fmt) for fmt, _ in sel.backup_clipboard()}
        assert names.isdisjoint({"DataObject", "Ole Private Data"})


# ── 抓取 + 还原的组合（把 keyboard.send 换成直接写剪贴板 = 模拟 Ctrl+C 的效果）──
class TestCaptureAndRestore:
    def test_restores_original_after_capture(self, saved_clipboard, monkeypatch):
        set_text("A=原来的")
        monkeypatch.setattr(sel.keyboard, "send", lambda _keys: set_text("S=划选的"))
        text = sel.capture_and_restore(sel.get_seq(), settle_delay=0)
        assert text == "S=划选的"
        assert sel.read_clipboard_text() == "A=原来的"

    def test_no_selection_leaves_clipboard_alone(self, saved_clipboard, monkeypatch):
        """什么都没选中：Ctrl+C 不改变剪贴板，原内容保持。"""
        set_text("A=原来的")
        monkeypatch.setattr(sel.keyboard, "send", lambda _keys: None)
        text = sel.capture_and_restore(sel.get_seq(), settle_delay=0)
        assert text == ""
        assert sel.read_clipboard_text() == "A=原来的"

    def test_side_effect_copy_is_reverted(self, saved_clipboard, monkeypatch):
        """Alt+Q 时光标在 Excel/资源管理器：Ctrl+C 复制了非文本内容 → 抓不到字，但原内容要还回去。"""
        set_text("A=原来的")
        monkeypatch.setattr(sel.keyboard, "send", lambda _keys: set_text_and_dib("图", tiny_dib()))
        text = sel.capture_and_restore(sel.get_seq(), settle_delay=0)
        assert text == ""  # 1 个字不够划词最短长度（2 字）→ 当作没抓到
        assert sel.read_clipboard_text() == "A=原来的"
        assert not has_dib(), "副作用复制出来的图片应被还原覆盖掉"

    def test_same_content_still_bumps_sequence(self, saved_clipboard):
        """竞态判断的根基：内容相同的两次写入，序列号照样 +1，所以能识别出「你也按了 Ctrl+C」。"""
        set_text("S")
        seq1 = sel.get_seq()
        set_text("S")
        assert sel.get_seq() != seq1

    def test_restore_skipped_when_clipboard_changed_after_capture(self, saved_clipboard, monkeypatch):
        """抓取落定后序列号又变了 → 视为你自己复制了东西 → 不还原（否则会冲掉你的）。"""
        set_text("A=原来的")
        monkeypatch.setattr(sel.keyboard, "send", lambda _keys: set_text("S=划选的"))
        snap = sel.backup_clipboard()
        cap = sel.capture_selection(sel.get_seq(), settle_delay=0)
        assert cap.text == "S=划选的"
        set_text("S=划选的")  # 你自己紧接着也按了 Ctrl+C
        assert sel.get_seq() != cap.seq_after, "应能检测到抓取后剪贴板又被改过"

    def test_capture_returns_frozen_result(self, saved_clipboard, monkeypatch):
        monkeypatch.setattr(sel.keyboard, "send", lambda _keys: None)
        cap = sel.capture_selection(sel.get_seq(), settle_delay=0)
        with pytest.raises(Exception):
            cap.text = "改不动"  # type: ignore[misc]
