"""操作日志与本地写锁。

写锁用一个独占创建的锁文件串行化本机 Agent 写入：

- 锁文件内容为 JSON，记录 ``pid``、``host``、``token``、``created_at``；
- 跨进程互斥：``O_CREAT | O_EXCL`` 保证只有一个进程能创建；
- 异常释放：``finally`` 中删除，进程内报错不会留下死锁；
- stale 清理：锁文件超过 ``stale_seconds``，或记录的本机 PID 已不存在时
  自动清理，避免上次崩溃把后续写入永久挡住；
- 释放前校验 ``token``，不会误删已被其他进程接管的锁。
"""

from __future__ import annotations

import json
import os
import re
import socket
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from ..models import OperationLog

LOCK_PATH = Path(__file__).resolve().parents[2] / ".ledger-agent.lock"

_LEGACY_PID = re.compile(r"pid=(\d+)")


class WriteLockBusy(RuntimeError):
    pass


def _pid_alive(pid: int) -> bool:
    """判断 PID 是否仍在运行；权限不足时按“仍存活”处理，避免误删活锁。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        query_limited = 0x1000
        still_active = 259
        handle = kernel32.OpenProcess(query_limited, False, pid)
        if not handle:
            # 5 = ERROR_ACCESS_DENIED：进程存在但当前用户无权查询。
            return kernel32.GetLastError() == 5
        try:
            exit_code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _read_lock(target: Path) -> tuple[dict | None, str]:
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None, ""
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        payload = None
    return (payload if isinstance(payload, dict) else None), text


def _lock_is_stale(target: Path, stale_seconds: int) -> bool:
    try:
        age = time.time() - target.stat().st_mtime
    except OSError:
        return False
    # 超过 TTL 一律视为 stale（与历史行为一致）；未超时但记录的死 PID
    # 可立即判定 stale，避免崩溃后要等满一小时。
    if age > stale_seconds:
        return True
    payload, text = _read_lock(target)
    pid: int | None = None
    if payload is not None:
        owner_host = payload.get("host")
        if owner_host not in (None, socket.gethostname()):
            # 共享盘上其他主机的进程无法用本机 PID 判断。
            return False
        candidate = payload.get("pid")
        if isinstance(candidate, int):
            pid = candidate
    else:
        match = _LEGACY_PID.search(text)
        if match is not None:
            pid = int(match.group(1))
    if pid is not None:
        return not _pid_alive(pid)
    return False


def _release(target: Path, token: str) -> None:
    payload, _ = _read_lock(target)
    if payload is not None and payload.get("token") != token:
        # 锁已被 stale 清理后由其他进程重建，不能删除别人的锁。
        return
    try:
        target.unlink()
    except FileNotFoundError:
        pass


@contextmanager
def write_lock(path: Path | None = None, stale_seconds: int = 3600):
    target = Path(path) if path is not None else LOCK_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and _lock_is_stale(target, stale_seconds):
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise WriteLockBusy(
                f"无法清理 stale 锁文件（锁：{target}）：{exc}"
            ) from exc
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        owner, _ = _read_lock(target)
        holder = ""
        if owner is not None and owner.get("pid") is not None:
            holder = f"，持有者 PID {owner['pid']}"
        raise WriteLockBusy(
            f"另一个 Agent 正在写入（锁：{target}{holder}）。请等待完成后重试，"
            "确认没有进程运行时再删除该锁文件。"
        ) from exc

    token = uuid.uuid4().hex
    try:
        payload = {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "token": token,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        try:
            os.write(fd, (json.dumps(payload, ensure_ascii=False) + "\n").encode())
        finally:
            os.close(fd)
        yield
    finally:
        _release(target, token)


def log_operation(
    session: Session,
    ledger_id: int,
    *,
    actor: str,
    session_ref: str | None,
    action: str,
    target_type: str | None = None,
    target_id: int | None = None,
    detail: dict | None = None,
) -> OperationLog:
    item = OperationLog(
        ledger_id=ledger_id,
        actor=actor,
        session_ref=session_ref,
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=json.dumps(detail, ensure_ascii=False) if detail else None,
    )
    session.add(item)
    session.flush()
    return item
