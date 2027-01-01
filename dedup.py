#!/usr/bin/env python3
"""dupfind 启动器：python dedup.py <scan|apply|restore> ..."""
import sys

from dupfind.cli import main

if __name__ == "__main__":
    sys.exit(main())
