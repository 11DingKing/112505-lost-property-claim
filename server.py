#!/usr/bin/env python3
"""兼容 `python3 server.py` / `from server import create_server` 的命名习惯。

真正实现位于 lostfound.server；业务核心在 lostfound.service。
默认端口可用 PORT 环境变量覆盖（8000）。
"""

import os

from lostfound.server import BackendHandler, BackendServer, create_server  # noqa: F401
from lostfound.service import LostFoundService, ServiceError  # noqa: F401


def main() -> int:
    port = int(os.environ.get("PORT", "8000"))
    server = create_server(port)
    print(f"来古失物认领后端监听 http://127.0.0.1:{server.server_port}", flush=True)
    print("接口目录 GET /api", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
