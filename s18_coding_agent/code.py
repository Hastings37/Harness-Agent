#!/usr/bin/env python3
"""保持课程统一入口，同时把实现委托给模块化 CLI。"""

import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from s18_coding_agent.cli.main import main

if __name__ == "__main__":
    main()
