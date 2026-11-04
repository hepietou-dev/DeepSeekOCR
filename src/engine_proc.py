# -*- coding: utf-8 -*-
"""启动 OCR 引擎子进程，并尽可能实时地把输出逐行交给 GUI。

为什么不是简单的 subprocess：
  PyInstaller 冻结的引擎在 stdout 被重定向到管道时会使用块缓冲，
  而且会忽略 PYTHONUNBUFFERED（实测如此），导致进度/日志要等进程
  结束才一次性出现。Windows ConPTY（伪控制台）让子进程以为自己在
  控制台里运行，Python 因此按行刷新；GUI 同时从伪终端的输出管道读取。

  ConPTY 不可用时自动回退到普通管道（功能不受影响，只是日志延迟）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import queue
import re
import subprocess
import sys
import threading

ANSI_RE = re.compile(
    rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)

EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NO_WINDOW = 0x08000000
STARTF_USESTDHANDLES = 0x00000100
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016

# 用户中止时的退出码（GUI 用它区分“失败”和“已中止”）
STOP_EXIT_CODE = 130


class _ConPtyUnavailable(Exception):
    pass


def decode_bytes(raw: bytes) -> str:
    """引擎输出可能是 UTF-8，也可能是 Windows 原生组件的 GBK。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("gbk")
        except UnicodeDecodeError:
            return raw.decode("utf-8", "replace")


def _clean(raw: bytes) -> str:
    # ConPTY 用“光标移到第 N 行第 1 列”表示换行；先还原成真正的换行，
    # 否则日志行会粘在一起。
    raw = re.sub(rb"\x1b\[\d+;1H", b"\n", raw)
    raw = re.sub(rb"\x1b\[H", b"\n", raw)
    return decode_bytes(ANSI_RE.sub(b"", raw)).replace("\r", "").rstrip("\n")


# ----------------------------------------------------------------------
# ConPTY（Windows 10 1809+）
# ----------------------------------------------------------------------

class _COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
        ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD),
        ("dwFillAttribute", wt.DWORD), ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE),
        ("hStdError", wt.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
                ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wt.BOOL)]


def _kernel32():
    if sys.platform != "win32":
        raise _ConPtyUnavailable("非 Windows 平台")
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    if not hasattr(k, "CreatePseudoConsole"):
        raise _ConPtyUnavailable("系统不支持 ConPTY")
    k.CreatePipe.argtypes = [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE),
                             ctypes.c_void_p, wt.DWORD]
    k.CreatePseudoConsole.argtypes = [_COORD, wt.HANDLE, wt.HANDLE, wt.DWORD,
                                      ctypes.POINTER(wt.HANDLE)]
    k.CreatePseudoConsole.restype = ctypes.c_long
    k.ClosePseudoConsole.argtypes = [wt.HANDLE]
    k.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    k.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wt.DWORD, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    k.CreateProcessW.argtypes = [
        wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL,
        wt.DWORD, ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p,
        ctypes.POINTER(_PROCESS_INFORMATION)]
    k.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    k.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    k.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                           ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    k.TerminateProcess.restype = wt.BOOL
    k.CloseHandle.argtypes = [wt.HANDLE]
    return k


def _env_block(env: dict) -> ctypes.Array:
    return ctypes.create_unicode_buffer(
        "".join(f"{k}={v}\0" for k, v in env.items()) + "\0"
    )


def _run_conpty(args, env, on_line, cwd, width=1000, height=200,
                stop_event=None) -> int:
    if stop_event is not None and stop_event.is_set():
        return STOP_EXIT_CODE

    k = _kernel32()
    h_in_read = wt.HANDLE()
    h_in_write = wt.HANDLE()
    h_out_read = wt.HANDLE()
    h_out_write = wt.HANDLE()
    hpc = wt.HANDLE()
    pi = _PROCESS_INFORMATION()
    attr_buf = None
    hpc_closed = False
    process_created = False
    try:
        sa = _SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
        sa.bInheritHandle = True
        if not k.CreatePipe(ctypes.byref(h_in_read), ctypes.byref(h_in_write),
                            ctypes.byref(sa), 0):
            raise OSError(ctypes.get_last_error(), "CreatePipe(input)")
        if not k.CreatePipe(ctypes.byref(h_out_read), ctypes.byref(h_out_write),
                            ctypes.byref(sa), 0):
            raise OSError(ctypes.get_last_error(), "CreatePipe(output)")

        hr = k.CreatePseudoConsole(_COORD(width, height), h_in_read, h_out_write,
                                   0, ctypes.byref(hpc))
        if hr != 0:
            raise _ConPtyUnavailable(f"CreatePseudoConsole 失败 (0x{hr & 0xffffffff:08x})")

        # 伪控制台已持有输入/输出句柄，父进程的两个方向句柄可关闭
        k.CloseHandle(h_in_read)
        h_in_read = wt.HANDLE()
        k.CloseHandle(h_out_write)
        h_out_write = wt.HANDLE()

        size = ctypes.c_size_t(0)
        k.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attr_buf = ctypes.create_string_buffer(size.value)
        if not k.InitializeProcThreadAttributeList(
            attr_buf, 1, 0, ctypes.byref(size)
        ):
            raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList")
        if not k.UpdateProcThreadAttribute(
            attr_buf, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
            ctypes.c_void_p(hpc.value), ctypes.sizeof(hpc), None, None
        ):
            raise OSError(ctypes.get_last_error(), "UpdateProcThreadAttribute")

        si = _STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        invalid = ctypes.c_void_p(-1).value
        si.StartupInfo.hStdInput = invalid
        si.StartupInfo.hStdOutput = invalid
        si.StartupInfo.hStdError = invalid
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

        env_buf = _env_block(env)
        cmdline = subprocess.list2cmdline([str(a) for a in args])
        flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
        ok = k.CreateProcessW(
            None, ctypes.c_wchar_p(cmdline), None, None, False, flags,
            ctypes.cast(env_buf, ctypes.c_void_p), cwd, ctypes.byref(si),
            ctypes.byref(pi)
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "CreateProcessW")
        process_created = True

        lines: queue.Queue = queue.Queue()

        def reader():
            try:
                buf = ctypes.create_string_buffer(65536)
                pending = b""
                while True:
                    got = wt.DWORD(0)
                    ok = k.ReadFile(h_out_read, buf, len(buf), ctypes.byref(got), None)
                    if not ok or got.value == 0:
                        break
                    pending += buf.raw[: got.value]
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        for part in _clean(line).split("\n"):
                            lines.put(part)
                if pending:
                    for part in _clean(pending).split("\n"):
                        lines.put(part)
            except Exception as exc:  # noqa: BLE001
                lines.put(f"[读取引擎输出失败] {exc}")
            finally:
                lines.put(None)

        t = threading.Thread(target=reader, daemon=True)
        t.start()

        exit_code = None
        stop_sent = False
        while True:
            if stop_event is not None and stop_event.is_set() and not stop_sent:
                k.TerminateProcess(pi.hProcess, STOP_EXIT_CODE)
                stop_sent = True
            try:
                text = lines.get(timeout=0.05)
            except queue.Empty:
                if exit_code is None and k.WaitForSingleObject(pi.hProcess, 0) == 0:
                    code = wt.DWORD()
                    k.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
                    exit_code = int(code.value)
                    k.ClosePseudoConsole(hpc)
                    hpc_closed = True
                    k.CloseHandle(h_in_write)
                    h_in_write = wt.HANDLE()
                continue
            if text is None:
                break
            if text:
                on_line(text)

        t.join(timeout=3)
        if exit_code is None:
            code = wt.DWORD()
            k.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
            exit_code = int(code.value)
            if not hpc_closed:
                k.ClosePseudoConsole(hpc)
                hpc_closed = True
                t.join(timeout=3)
        return exit_code
    except _ConPtyUnavailable:
        raise
    except Exception:
        if not process_created:
            raise _ConPtyUnavailable(str(sys.exc_info()[1]))
        raise
    finally:
        for h in (h_in_read, h_in_write, h_out_read):
            if h and h.value:
                try:
                    k.CloseHandle(h)
                except Exception:
                    pass
        if pi.hProcess:
            try:
                k.CloseHandle(pi.hProcess)
            except Exception:
                pass
        if pi.hThread:
            try:
                k.CloseHandle(pi.hThread)
            except Exception:
                pass
        if hpc and not hpc_closed:
            try:
                k.ClosePseudoConsole(hpc)
            except Exception:
                pass


def _run_pipe(args, env, on_line, cwd, stop_event=None) -> int:
    process = subprocess.Popen(
        [str(a) for a in args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        cwd=cwd,
        creationflags=CREATE_NO_WINDOW,
    )

    if stop_event is not None:
        def _watch():
            while process.poll() is None:
                if stop_event.wait(0.1):
                    try:
                        process.terminate()
                    except OSError:
                        pass
                    return

        threading.Thread(target=_watch, daemon=True).start()

    assert process.stdout is not None
    for raw in iter(process.stdout.readline, b""):
        text = _clean(raw)
        if text:
            on_line(text)
    process.stdout.close()
    return process.wait()


def run_engine(args, env, on_line, cwd=None, stop_event=None) -> int:
    """运行引擎，逐行回调输出，返回退出码（中止时为 STOP_EXIT_CODE）。"""
    try:
        return _run_conpty(args, env, on_line, cwd, stop_event=stop_event)
    except _ConPtyUnavailable as exc:
        on_line(f"[提示] ConPTY 不可用（{exc}），回退到管道模式；进度可能延迟显示。")
        return _run_pipe(args, env, on_line, cwd, stop_event=stop_event)
