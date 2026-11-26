#!/usr/bin/env python3
"""等价于 app.py，兼容常见的 main 入口命名。"""

from app import main

if __name__ == "__main__":
    raise SystemExit(main())
