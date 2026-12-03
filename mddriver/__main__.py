from argparse import ArgumentParser
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

from .agv import AgvConfig, AgvController, load_agv_config
from .config import RobotConfig, load_robot_config
from .robot import RobotController
from .web import WebServer


def _serve(
    port: int,
    config: RobotConfig | None,
    *,
    allow_start: bool,
    agv_config: AgvConfig | None = None,
    managed: bool = False,
    listen: str = "127.0.0.1",
    lan_network: IPv4Network | None = None,
) -> None:
    controller = RobotController(config) if config is not None else None
    agv_controller = AgvController(agv_config) if agv_config is not None else None
    with WebServer(
        port,
        controller,
        allow_start=allow_start or managed,
        can_configure=managed or config is None,
        agv_controller=agv_controller,
        can_configure_agv=managed or agv_config is None,
        managed=managed,
        listen=listen,
        lan_network=lan_network,
    ) as server:
        mode = "MDDriver 流程 API" if managed else "机器人启动控制台"
        print(f"{mode} · http://{listen}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main() -> None:
    parser = ArgumentParser(description="Flexiv Modbus TCP 与 AGV 启动控制台")
    parser.add_argument(
        "--port", type=int, default=8080, help="本机 Web 端口，默认 8080"
    )
    parser.add_argument("--robot-config", type=Path, help="已在现场核对的真机配置文件")
    parser.add_argument("--enable-start", action="store_true", help="开放真机启动")
    parser.add_argument("--agv-config", type=Path, help="AGV（SEER AMR）连接配置文件")
    parser.add_argument("--managed-api", action="store_true", help="启用程序和 AGV 联锁 API")
    parser.add_argument("--listen", type=IPv4Address, default="127.0.0.1", help="HTTP 监听 IPv4，流程 API 可用 0.0.0.0 监听全部接口")
    parser.add_argument("--lan-network", type=IPv4Network, help="允许访问流程 API 的私有 IPv4 网段")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Web 端口必须在 0–65535 之间")
    if args.enable_start and args.robot_config is None:
        parser.error("--enable-start 需要 --robot-config")
    if args.lan_network is not None and not any(
        args.lan_network.subnet_of(IPv4Network(network))
        for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        parser.error("--lan-network 必须是 RFC 1918 私有 IPv4 网段")

    try:
        config = (
            load_robot_config(args.robot_config)
            if args.robot_config is not None
            else None
        )
        agv_config = (
            load_agv_config(args.agv_config) if args.agv_config is not None else None
        )
        _serve(
            args.port, config, allow_start=args.enable_start, agv_config=agv_config,
            managed=args.managed_api, listen=str(args.listen), lan_network=args.lan_network,
        )
    except (OSError, ValueError) as error:
        parser.exit(1, f"无法启动控制台：{error}\n")


if __name__ == "__main__":
    main()
