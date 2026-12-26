from argparse import ArgumentParser
from contextlib import suppress
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

from .agv import AgvConfig, AgvController, load_agv_config
from .cameras import CameraHub, PreviewGate
from .config import RobotConfig, load_robot_config
from .robot import RobotController
from .web import MDDriverRuntime


def _serve(
    port: int,
    config: RobotConfig | None,
    *,
    allow_start: bool,
    agv_config: AgvConfig | None = None,
    managed: bool = False,
    listen: str = "127.0.0.1",
    lan_network: IPv4Network | None = None,
    robot_path: Path | None = None,
    agv_path: Path | None = None,
    cameras_config: Path | None = None,
    preview_enabled: bool = False,
    webhook_config: Path | None = None,
    request_db: Path | None = None,
    e350_config: Path | None = None,
) -> None:
    """One FastAPI application on the public port serves the console, the flow API and the model API."""
    import uvicorn

    from .api_fastapi import create_fastapi_app

    controller = RobotController(config) if config is not None else None
    agv_controller = AgvController(agv_config) if agv_config is not None else None
    hub = CameraHub(cameras_config) if managed and cameras_config is not None else None
    runtime = MDDriverRuntime(
        controller,
        allow_start=allow_start or managed,
        can_configure=managed or config is None,
        agv_controller=agv_controller,
        can_configure_agv=managed or agv_config is None,
        managed=managed,
        robot_path=robot_path,
        agv_path=agv_path,
        listen=listen,
        lan_network=lan_network,
        camera_hub=hub,
        preview_gate=PreviewGate(preview_enabled),
        webhook_config=webhook_config,
        request_db=request_db,
        e350_config=e350_config,
    )

    class Server(uvicorn.Server):
        def handle_exit(self, sig: int, frame: object) -> None:
            runtime.shutdown_event.set()  # ends open streams so the server can exit at once
            super().handle_exit(sig, frame)  # ty: ignore[invalid-argument-type]

    with runtime:
        app = create_fastapi_app(runtime)
        mode = "MDDriver 流程 API + 相机 API" if managed else "机器人启动控制台"
        print(f"{mode} · http://{listen}:{port}（接口文档 /docs，人工预览 /preview）", flush=True)
        server = Server(
            uvicorn.Config(
                app, host=listen, port=port, proxy_headers=False, log_level="warning", timeout_graceful_shutdown=5
            )
        )
        with suppress(KeyboardInterrupt):
            server.run()


def main() -> None:
    parser = ArgumentParser(description="Flexiv Modbus TCP 与 AGV 启动控制台")
    parser.add_argument("--port", type=int, default=8080, help="本机 Web 端口，默认 8080")
    parser.add_argument("--robot-config", type=Path, help="已在现场核对的真机配置文件")
    parser.add_argument("--enable-start", action="store_true", help="开放真机启动")
    parser.add_argument("--agv-config", type=Path, help="AGV（SEER AMR）连接配置文件")
    parser.add_argument("--managed-api", action="store_true", help="启用程序和 AGV 联锁 API")
    parser.add_argument(
        "--listen", type=IPv4Address, default="127.0.0.1", help="HTTP 监听 IPv4，流程 API 可用 0.0.0.0 监听全部接口"
    )
    parser.add_argument("--lan-network", type=IPv4Network, help="允许访问流程 API 的私有 IPv4 网段")
    parser.add_argument(
        "--cameras-config", type=Path, default=Path("cameras.json"), help="相机 SN 与名称映射文件（流程 API）"
    )
    parser.add_argument("--preview-enabled", action="store_true", help="启动时开启人工视频预览，默认关闭")
    parser.add_argument("--request-db", type=Path, help="本机请求回执 SQLite 文件，不启用推送")
    parser.add_argument("--webhook-config", type=Path, help="任务回调配置 TOML")
    parser.add_argument("--e350-config", type=Path, help="E350 TCP 客户端与拧紧记录配置 TOML")
    args = parser.parse_args()
    if args.managed_api and args.e350_config is None and Path("e350.local.toml").is_file():
        args.e350_config = Path("e350.local.toml")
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
        config = load_robot_config(args.robot_config) if args.robot_config is not None else None
        agv_config = load_agv_config(args.agv_config) if args.agv_config is not None else None
        _serve(
            args.port,
            config,
            allow_start=args.enable_start,
            agv_config=agv_config,
            managed=args.managed_api,
            robot_path=args.robot_config,
            agv_path=args.agv_config,
            listen=str(args.listen),
            lan_network=args.lan_network,
            cameras_config=args.cameras_config,
            preview_enabled=args.preview_enabled,
            webhook_config=args.webhook_config,
            request_db=args.request_db,
            e350_config=args.e350_config,
        )
    except (OSError, ValueError) as error:
        parser.exit(1, f"无法启动控制台：{error}\n")


if __name__ == "__main__":
    main()
