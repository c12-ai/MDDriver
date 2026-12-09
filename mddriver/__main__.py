from argparse import ArgumentParser
from contextlib import suppress
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from threading import Thread

from .agv import AgvConfig, AgvController, load_agv_config
from .cameras import CameraHub, PreviewGate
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
    cameras_config: Path | None = None,
    preview_enabled: bool = False,
    legacy_http: bool = False,
) -> None:
    controller = RobotController(config) if config is not None else None
    agv_controller = AgvController(agv_config) if agv_config is not None else None
    hub = CameraHub(cameras_config) if managed and cameras_config is not None else None
    options = {
        "allow_start": allow_start or managed,
        "can_configure": managed or config is None,
        "agv_controller": agv_controller,
        "can_configure_agv": managed or agv_config is None,
        "managed": managed,
        "camera_hub": hub,
        "preview_gate": PreviewGate(preview_enabled),
    }
    if managed and not legacy_http:
        _serve_unified(port, controller, listen, options)
        return
    with WebServer(port, controller, listen=listen, lan_network=lan_network, **options) as server:
        mode = "MDDriver 流程 API" if managed else "机器人启动控制台"
        print(f"{mode} · http://{listen}:{server.server_port}", flush=True)
        with suppress(KeyboardInterrupt):
            server.serve_forever()


def _serve_unified(port: int, controller: RobotController | None, listen: str, options: dict) -> None:
    """FastAPI on the public port; the MDDriver HTTP server runs on loopback behind it, sharing all devices."""
    import uvicorn

    from .api_fastapi import create_fastapi_app

    with WebServer(0, controller, listen="127.0.0.1", **options) as backend:
        worker = Thread(target=backend.serve_forever, kwargs={"poll_interval": 0.2}, name="mddriver-backend", daemon=True)
        worker.start()
        try:
            app = create_fastapi_app(backend, backend.server_port)
            print(f"MDDriver 流程 API + 相机 API · http://{listen}:{port}（接口文档 /docs，人工预览 /preview）", flush=True)
            uvicorn.run(app, host=listen, port=port, log_level="warning")
        finally:
            backend.shutdown()
            worker.join()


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
    parser.add_argument("--lan-network", type=IPv4Network, help="允许访问流程 API 的私有 IPv4 网段（仅 --legacy-http）")
    parser.add_argument("--cameras-config", type=Path, default=Path("cameras.json"), help="相机 SN 与名称映射文件（流程 API）")
    parser.add_argument("--preview-enabled", action="store_true", help="启动时开启人工视频预览，默认关闭")
    parser.add_argument("--legacy-http", action="store_true", help="流程 API 只用内置 HTTP 服务，不提供 FastAPI 与相机接口")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Web 端口必须在 0–65535 之间")
    if args.enable_start and args.robot_config is None:
        parser.error("--enable-start 需要 --robot-config")
    if args.lan_network is not None and not args.legacy_http:
        parser.error("--lan-network 仅支持 --legacy-http；FastAPI 模式请用防火墙限制来源")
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
            cameras_config=args.cameras_config, preview_enabled=args.preview_enabled,
            legacy_http=args.legacy_http,
        )
    except (OSError, ValueError) as error:
        parser.exit(1, f"无法启动控制台：{error}\n")


if __name__ == "__main__":
    main()
