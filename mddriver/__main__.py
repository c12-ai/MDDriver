from argparse import ArgumentParser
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
) -> None:
    controller = RobotController(config) if config is not None else None
    agv_controller = AgvController(agv_config) if agv_config is not None else None
    with WebServer(
        port,
        controller,
        allow_start=allow_start,
        can_configure=config is None,
        agv_controller=agv_controller,
        can_configure_agv=agv_config is None,
    ) as server:
        print(f"机器人启动控制台 · http://127.0.0.1:{server.server_port}", flush=True)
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
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Web 端口必须在 0–65535 之间")
    if args.enable_start and args.robot_config is None:
        parser.error("--enable-start 需要 --robot-config")

    try:
        config = (
            load_robot_config(args.robot_config)
            if args.robot_config is not None
            else None
        )
        agv_config = (
            load_agv_config(args.agv_config) if args.agv_config is not None else None
        )
        _serve(args.port, config, allow_start=args.enable_start, agv_config=agv_config)
    except (OSError, ValueError) as error:
        parser.exit(1, f"无法启动控制台：{error}\n")


if __name__ == "__main__":
    main()
