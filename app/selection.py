# -*- coding: utf-8 -*-
"""划词抓取：模拟 Ctrl+C + 剪贴板序列号检测（对标 macOS 版三层抓取）。

原版三层：AX 焦点元素 → 剪贴板已被 app 改（选中即复制的终端）→ 模拟 ⌘C。
Windows 对应：
  1. AX 层无低成本对应（UI Automation 太重，跳过）
  2. GetClipboardSequenceNumber() 对应 Mac changeCount——鼠标按下时记基线，
     松开时若序列号已变，说明该 app「选中即复制」（终端类），直接读
  3. 否则模拟 Ctrl+C，轮询等序列号变化，变即选中文字进剪贴板

剪贴板保护（模拟 Ctrl+C 会冲掉剪贴板，抓完必须原样还回去）：
  - 备份的是**所有**格式（文本/图片/文件/HTML/RTF/Excel…），不只是纯文本；
    旧实现只备份纯文本，用户刚复制的图片/文件会被划词冲掉
  - 抓取落定后序列号又变了 = 你自己也按了 Ctrl+C → 不还原，保留你的
"""
import ctypes
import time
from dataclasses import dataclass

import keyboard
import win32clipboard

# 选中文字长度合法区间（原版同款：太短是误触，太长是整页全选）
MIN_LEN, MAX_LEN = 2, 500

# 模拟 Ctrl+C 后再等一下才读：app 写剪贴板是一个格式一个格式写的，每写一个
# 序列号 +1；等它写完再记「抓取落定时的序列号」，后面的竞态判断才准
_SETTLE_AFTER_COPY = 0.05

# Win32 原生读写剪贴板内存块（pywin32 对部分格式会自动转换，拿不到原始字节）
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.GetClipboardData.restype = ctypes.c_void_p
_user32.GetClipboardData.argtypes = [ctypes.c_uint]
_user32.SetClipboardData.restype = ctypes.c_void_p
_user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
_kernel32.GlobalAlloc.restype = ctypes.c_void_p
_kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
_kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
_kernel32.GlobalSize.restype = ctypes.c_size_t
_kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
_kernel32.GlobalFree.restype = ctypes.c_void_p
_kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
_GMEM_MOVEABLE = 0x0002

# OLE 簿记格式不备份：系统粘贴时自己重建，照搬反而可能出错。
# GDI 句柄型格式（CF_BITMAP 等）不是内存块，GlobalSize 返回 0 会自然跳过
_SKIP_FORMAT_NAMES = frozenset({"DataObject", "Ole Private Data"})


@dataclass(frozen=True)
class Capture:
    """一次抓取的结果。seq_after = 抓取落定时的剪贴板序列号（还原前据此判断期间有没有人改过）。"""
    text: str
    seq_after: int


# 打开剪贴板被占用时的重试：剪贴板历史（Win+V）、输入法、延迟渲染的程序都会短暂占着
_OPEN_RETRIES = 20
_OPEN_RETRY_DELAY = 0.01


def _open_clipboard() -> bool:
    """打开剪贴板，被占用就重试一小会儿。返回是否成功。"""
    for _ in range(_OPEN_RETRIES):
        try:
            win32clipboard.OpenClipboard()
            return True
        except Exception:
            time.sleep(_OPEN_RETRY_DELAY)
    return False


def get_seq() -> int:
    """剪贴板序列号（每次内容变化 +1，对应 Mac 的 changeCount）。"""
    return _user32.GetClipboardSequenceNumber()


def read_clipboard_text() -> str:
    """读剪贴板纯文本；为空/非文本/被占用返回 ''。"""
    if not _open_clipboard():
        return ""
    try:
        if not win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
            return ""
        return (win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT) or "").strip()
    except Exception:
        return ""
    finally:
        win32clipboard.CloseClipboard()


def format_name(fmt: int) -> str:
    """标准格式（CF_TEXT 等）返回 ''，注册格式返回名字（如 'HTML Format'）。"""
    try:
        return win32clipboard.GetClipboardFormatName(fmt) or ""
    except Exception:
        return ""


# ── 剪贴板内存块读写 ───────────────────────────────────────────
def _read_global(handle: int) -> bytes | None:
    """把剪贴板句柄指向的内存块读成 bytes；不是内存块（GDI 句柄等）返回 None。

    ⚠ GlobalLock 返回的是指针，GlobalUnlock 要的是句柄——两者不能混用，
    传错会破坏堆元数据（0xC0000374 堆损坏，且时好时坏）。
    """
    if not handle:
        return None
    size = _kernel32.GlobalSize(handle)
    if not size:
        return None
    ptr = _kernel32.GlobalLock(handle)
    if not ptr:
        return None
    try:
        return ctypes.string_at(ptr, size)
    finally:
        _kernel32.GlobalUnlock(handle)


def _write_global(data: bytes) -> int | None:
    """分配内存块并写入 data，返回句柄。SetClipboardData 成功后所有权归系统。"""
    handle = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
    if not handle:
        return None
    ptr = _kernel32.GlobalLock(handle)
    if not ptr:
        _kernel32.GlobalFree(handle)
        return None
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        _kernel32.GlobalUnlock(handle)  # 传句柄，不是指针
    return handle


def _snapshot_formats():
    """枚举剪贴板所有格式并读成 bytes（调用前须已 OpenClipboard）。"""
    fmt = 0
    while True:
        fmt = win32clipboard.EnumClipboardFormats(fmt)
        if not fmt:
            return
        if format_name(fmt) in _SKIP_FORMAT_NAMES:
            continue
        data = _read_global(_user32.GetClipboardData(fmt))
        if data:
            yield fmt, data


def backup_clipboard() -> tuple[tuple[int, bytes], ...]:
    """完整备份剪贴板（所有格式）。返回不可变快照 ((fmt, bytes), ...)；空剪贴板或被占用 → ()。"""
    if not _open_clipboard():
        return ()
    try:
        return tuple(_snapshot_formats())
    finally:
        win32clipboard.CloseClipboard()


def restore_clipboard(snapshot: tuple[tuple[int, bytes], ...]) -> None:
    """把快照原样写回。空快照 = 原本就是空 → 不动。被占用重试一会儿仍失败就放弃。"""
    if not snapshot:
        return
    if not _open_clipboard():
        return
    try:
        win32clipboard.EmptyClipboard()
        for fmt, data in snapshot:
            handle = _write_global(data)
            if not handle:
                continue
            if not _user32.SetClipboardData(fmt, handle):
                _kernel32.GlobalFree(handle)  # 系统没收，自己释放
    except Exception:
        pass
    finally:
        win32clipboard.CloseClipboard()


# ── 抓取 ──────────────────────────────────────────────────────
def capture_selection(seq_baseline: int, settle_delay: float = 0.18) -> Capture:
    """鼠标松开后调用：抓划选文字。

    seq_baseline: 鼠标按下时刻的剪贴板序列号（识别「选中即复制」的 app）
    settle_delay: 松开后的等待（原版 0.18s：等 app 高亮稳定、等双击第二击）
    返回 Capture；抓不到/长度不合法时 text 为 ''。
    """
    time.sleep(settle_delay)

    # ── 第 2 层：序列号已变 = app 自己写了剪贴板（选中即复制）→ 直接读
    if get_seq() != seq_baseline:
        text = read_clipboard_text()
        return Capture(text if _valid(text) else "", get_seq())

    # ── 第 3 层：模拟 Ctrl+C，等序列号变化
    before = get_seq()
    keyboard.send("ctrl+c")

    # 轮询等剪贴板更新（多数 app 50-150ms 内完成；拿不到就放弃）
    for _ in range(12):  # 12 × 30ms ≈ 360ms 上限
        time.sleep(0.03)
        if get_seq() != before:
            break

    if get_seq() == before:
        return Capture("", before)  # Ctrl+C 没产生任何剪贴板变化 → 没有选中

    time.sleep(_SETTLE_AFTER_COPY)
    text = read_clipboard_text()
    return Capture(text if _valid(text) else "", get_seq())


def capture_and_restore(seq_baseline: int, settle_delay: float) -> str:
    """抓划选文字，完事把剪贴板原样还原。

    - 抓之前完整备份所有格式，抓完原样写回（图片/文件/Excel 都在）
    - 抓取落定后序列号又变了 = 你自己也复制了东西 → 不还原，保留你的
    - 剪贴板原本是空的 → 不还原（抓到什么就留什么，保持原语义）
    """
    snapshot = backup_clipboard()
    cap = capture_selection(seq_baseline, settle_delay)
    if snapshot and get_seq() == cap.seq_after:
        restore_clipboard(snapshot)
    return cap.text


def _valid(text: str) -> bool:
    """长度校验：太短是误触，太长是整页全选（原版 2..500 同款）。"""
    if not text:
        return False
    # 去掉换行空白后计数，且不接受含 NUL 的脏数据
    compact = text.replace("\r", "").replace("\n", "").replace("\x00", "")
    return MIN_LEN <= len(compact) <= MAX_LEN


if __name__ == "__main__":
    # 独立调试：python -m app.selection
    # 用法：随便在屏幕上选中一段文字，然后 3 秒内切回终端看输出
    print("3 秒内去别的窗口选一段文字…")
    time.sleep(3)
    sel = capture_and_restore(get_seq(), settle_delay=0)
    print(f"抓到：{sel!r}" if sel else "没抓到（或长度不合法）")
