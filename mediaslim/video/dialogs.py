"""Legacy command-line confirmation prompts."""
import os
import select
import sys
import time
from typing import Optional

def _input_with_timeout(prompt: str, timeout: float) -> Optional[str]:
    """
    在 ``timeout`` 秒内从 stdin 读取一行。

    与内置 ``input()`` 的区别：

    - 超时不再无限阻塞，直接返回 None；
    - 不会留下仍在阻塞的读取线程，避免后续交互被“幽灵输入”污染。

    平台实现：

    - POSIX：``select.select`` 监听 ``sys.stdin``，可读时再 ``readline``。
    - Windows：``msvcrt.kbhit()`` 轮询按键，逐字符回显并处理退格。

    :param prompt: 显示给用户的提示文本（含末尾空格）。
    :param timeout: 等待输入的最大秒数；必须为正数。
    :return: 读取到的行（不含换行符）；超时返回 None；EOF 返回空字符串。
    """
    sys.stdout.write(prompt)
    sys.stdout.flush()

    if os.name == "nt":
        import msvcrt

        start = time.monotonic()
        chars: list[str] = []

        while True:
            if time.monotonic() - start >= timeout:
                return None

            if msvcrt.kbhit():
                ch = msvcrt.getwch()

                if ch in ("\r", "\n"):
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    return "".join(chars)

                if ch == "\x03":  # Ctrl+C
                    raise KeyboardInterrupt

                if ch == "\b":  # Backspace
                    if chars:
                        chars.pop()
                        sys.stdout.write("\b \b")
                        sys.stdout.flush()
                    continue

                if ch in ("\x00", "\xe0"):
                    # 方向键 / 功能键会产生两字节序列，丢弃第二个字节。
                    msvcrt.getwch()
                    continue

                chars.append(ch)
                sys.stdout.write(ch)
                sys.stdout.flush()
                continue

            time.sleep(0.05)

    # POSIX：select 仅对终端 / 管道有效；对于非 selectable 的 stdin，
    # 退化为阻塞读取，行为与 input() 一致。
    try:
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
    except (OSError, ValueError):
        return input()

    if not ready:
        return None

    line = sys.stdin.readline()
    if line == "":
        return ""
    return line.rstrip("\r\n")


def ask_yes_no(
    prompt: str,
    default: bool = False,
    assume_yes: bool = False,
    timeout: Optional[float] = None,
) -> bool:
    """
    询问用户 yes/no 问题。

    :param prompt: 显示的问题文本。
    :param default: 用户直接回车时采用的默认值。
    :param assume_yes: 为 True 时跳过询问并直接返回 True（用于 --yes 无人值守）。
    :param timeout: 可选的等待秒数；超时返回 ``default``。
        None 表示无限期阻塞等待（保持原有行为）。
    :return: 用户的选择。
    """
    if assume_yes:
        return True

    suffix = "[Y/n]" if default else "[y/N]"

    while True:
        if timeout is not None:
            raw = _input_with_timeout(f"{prompt} {suffix} ", timeout)
            if raw is None:
                # 超时：补一个换行，避免后续输出与提示同一行。
                print()
                return default
            answer = raw.strip().lower()
        else:
            answer = input(f"{prompt} {suffix} ").strip().lower()

        if not answer:
            return default
        if answer in {"y", "yes", "是", "好", "确认"}:
            return True
        if answer in {"n", "no", "否", "不", "取消"}:
            return False
        print("请输入 y 或 n。")


