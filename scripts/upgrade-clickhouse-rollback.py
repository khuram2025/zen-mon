#!/usr/bin/python3
"""Rollback step: undo a ClickHouse upgrade that this update made.

A run_hook step takes no arguments, so this runs
``upgrade-clickhouse.py --rollback`` from the same signed payload.
"""
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
hook = Path(__file__).with_name("upgrade-clickhouse.py")
os.execv(sys.executable, [sys.executable, "-I", str(hook), "--rollback"])
