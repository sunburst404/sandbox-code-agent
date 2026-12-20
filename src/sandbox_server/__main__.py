"""单机沙箱管理服务。SQLite 记录管理意图，Docker 提供运行状态。"""

import argparse
import logging
import math
import signal
import sqlite3
from pathlib import Path

from yaml import YAMLError
from .config import load_config
from .server import serve

logger = logging.getLogger(__name__)


def _stop_server(_signum, _frame):
    """收到终止信号后，让服务进入退出流程。"""
    raise KeyboardInterrupt


def main():
    """解析命令行参数并启动管理服务。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="本机配置文件，默认读取当前目录的 sandbox.yaml")
    parser.add_argument("--port", type=int, help="监听端口，可覆盖配置文件")
    parser.add_argument("--db", type=Path, help="覆盖服务数据库路径")
    parser.add_argument("--idle-ttl", type=float, help="空闲回收时间，单位为秒")
    parser.add_argument("--command-timeout", type=int,
                        help="Bash 执行超时，单位为秒（1 至 120，默认 5）")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
    except (ValueError, OSError, YAMLError) as error:
        parser.error(str(error))
    sandbox = config.sandbox
    port = args.port if args.port is not None else config.server.port
    database = args.db or config.server.database
    ttl = args.idle_ttl if args.idle_ttl is not None else sandbox.lifecycle.idle_ttl
    timeout = args.command_timeout if args.command_timeout is not None else sandbox.execution.timeout
    if not math.isfinite(ttl) or ttl <= 0 or not 0 <= port <= 65535 or not 1 <= timeout <= 120:
        parser.error("端口、空闲回收或命令超时超出范围")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, _stop_server)
    try:
        serve(database.expanduser().resolve(), port, ttl, command_timeout=timeout, config=sandbox, internal=config.internal_agent)
    except KeyboardInterrupt:
        logger.info("管理服务已退出")
    except (OSError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
