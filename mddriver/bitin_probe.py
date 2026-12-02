"""Compare one Modbus write-coil address at a time with the Elements BitIn monitor."""

import argparse
import math
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from ipaddress import IPv4Address

from .config import Outputs
from .modbus import ModbusClient, ModbusError


def report(message: str) -> None:
    print(f"{datetime.now():%H:%M:%S.%f}  {message}", flush=True)


def trace_packet(sending: bool, data: bytes) -> bytes:
    direction = "TX" if sending else "RX"
    report(f"{direction}  {data.hex(' ').upper()}")
    return data


class ProbeNotReady(ModbusError):
    def __init__(self, address: int, feedback: tuple[bool, ...]):
        self.address = address
        outputs = Outputs()
        states = (
            ("远程模式", outputs.remote),
            ("运行", outputs.running),
            ("暂停", outputs.paused),
            ("电机打开", outputs.motor),
        )
        super().__init__(
            "，".join(
                f"{label} BitOut{bit}={int(feedback[bit])}" for label, bit in states
            )
        )


def scan(
    client: ModbusClient,
    addresses: Iterable[int],
    hold: float,
    gap: float,
    *,
    observe: Callable[[int], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    function: str = "0F",
) -> None:
    if function not in ("05", "0F"):
        raise ValueError("支持 FC05 和 FC0F")

    def write(address: int, value: bool) -> None:
        if function == "05":
            client.write_single_coil(address, value)
        else:
            client.write_coils(address, (value,))

    outputs = Outputs()
    for address in addresses:
        feedback = client.read_coils(0, 16)
        if (
            feedback[outputs.remote]
            or feedback[outputs.running]
            or feedback[outputs.paused]
        ):
            raise ProbeNotReady(address, feedback)
        report(f"测试写地址 {address} → 1，观察 Elements 的 BitIn，保持 {hold:g} 秒")
        try:
            write(address, True)
            sleep(hold)
        except ModbusError as exc:
            if not client.connected:
                raise ModbusError(
                    f"写地址 {address} 状态未确认。{exc}。请在现场核对该输入。"
                ) from exc
            raise
        finally:
            if client.connected:
                try:
                    write(address, False)
                except (ModbusError, KeyboardInterrupt) as exc:
                    raise ModbusError(
                        f"写地址 {address} 复位应答未确认。请在现场核对该输入。{exc}"
                    ) from exc
        if not client.connected:
            raise ModbusError(
                f"写地址 {address} 复位未确认，连接已断开。请在现场核对该输入。"
            )
        report(f"写地址 {address} → 0 已收到应答")
        sleep(gap)
        if observe:
            observation = observe(address).strip()
            if observation.lower() == "q":
                break
            if observation:
                report(f"现场观察：写地址 {address} → {observation}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="在同一 TCP 会话逐地址测试写线圈，对照 Elements 的 BitIn。"
    )
    parser.add_argument("host", type=IPv4Address, help="机器人 IPv4")
    parser.add_argument(
        "--first",
        type=int,
        required=True,
        help="首个写线圈地址，含此地址（v2.0.0 BitIn0–255 对应 64–319）",
    )
    parser.add_argument(
        "--last",
        type=int,
        required=True,
        help="最后一个写线圈地址，含此地址（v2.0.0 BitIn0–255 对应 64–319）",
    )
    parser.add_argument("--port", type=int, default=502)
    parser.add_argument("--unit-id", type=int, default=1)
    parser.add_argument("--hold", type=float, default=2, help="置 1 保持秒数，默认 2")
    parser.add_argument("--gap", type=float, default=1, help="复位后的间隔秒数，默认 1")
    parser.add_argument(
        "--fc", type=str.upper, choices=("0F", "05"), default="0F", help="默认 0F"
    )
    parser.add_argument(
        "--step", action="store_true", help="每个地址复位后等待输入观察结果"
    )
    args = parser.parse_args()
    if not 0 <= args.first <= args.last <= 319:
        parser.error(
            "地址需满足 0 ≤ first ≤ last ≤ 319（v2.0.0 BitIn0–255 为 64–319，0–63 为 BubDO 及掩码）"
        )
    if not 1 <= args.port <= 65535 or not 1 <= args.unit_id <= 255:
        parser.error("端口范围为 1–65535，Unit ID 范围为 1–255")
    if not all(math.isfinite(t) and t > 0 for t in (args.hold, args.gap)):
        parser.error("保持时间和间隔必须为有限正数")

    def observe(address: int) -> str:
        return input(
            f"地址 {address} 的现场变化（例：BitIn7，或 无变化；回车下一项，q 停止）："
        )

    print(
        f"{args.host}:{args.port} · Unit {args.unit_id} · FC{args.fc} · 写地址 {args.first}–{args.last}"
    )
    print("请确认机器人和外设已隔离运动，测试范围各位初值均为 0，并由本脚本独占写入。")
    try:
        if input("准备好后输入 RUN 开始：").strip().upper() != "RUN":
            return
        with ModbusClient(
            str(args.host), args.port, args.unit_id, 2, trace_packet=trace_packet
        ) as client:
            first = args.first
            while True:
                try:
                    scan(
                        client,
                        range(first, args.last + 1),
                        args.hold,
                        args.gap,
                        observe=observe if args.step else None,
                        function=args.fc,
                    )
                except ProbeNotReady as exc:
                    first = exc.address
                    report(f"写地址 {first} 尚未置位。当前反馈：{exc}")
                    print(
                        "在 Elements 的「设置 → 远程模式」关闭远程模式，结束正在运行或暂停的任务，保留 Modbus TCP 现场总线。"
                    )
                    answer = input(
                        f"当前连接保留，输入 r 重新检查并从地址 {first} 继续，回车退出："
                    )
                    if answer.strip().lower() == "r":
                        continue
                    break
                answer = input("本轮已结束，会话已保留。输入 r 再测一轮，回车断开：")
                if answer.strip().lower() != "r":
                    break
                first = args.first
    except ModbusError as exc:
        parser.exit(1, f"测试已停止。{exc}\n")
    except (EOFError, KeyboardInterrupt):
        parser.exit(130, "\n测试已停止。\n")


if __name__ == "__main__":
    main()
