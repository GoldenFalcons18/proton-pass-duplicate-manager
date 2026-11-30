"""Locate bundled data files both in source runs and PyInstaller executables."""
import sys
from pathlib import Path


def resource_dir(module_file):
    bundled_dir = getattr(sys, "_MEIPASS", None)
    return Path(bundled_dir) if bundled_dir else Path(module_file).resolve().parent

