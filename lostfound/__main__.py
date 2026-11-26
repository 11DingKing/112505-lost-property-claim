"""`python3 -m lostfound` 启动入口。参数同 app.py。"""

from __future__ import annotations

import argparse
import os

from .replay import seed_and_replay
from .server import create_server
from .service import LostFoundService


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="来古村失物认领协同后端")
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--state-file", default=os.environ.get("STATE_FILE"))
    parser.add_argument("--seed-fixtures", action="store_true")
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args(argv)

    service = LostFoundService(state_path=args.state_file)
    if args.seed_fixtures or args.replay:
        seed_and_replay(service)
    httpd = create_server(args.port, host=args.host, service=service)
    print(f"来古失物认领后端监听 http://{args.host}:{httpd.server_port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
