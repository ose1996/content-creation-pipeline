#!/usr/bin/env python3
"""Copy a file out of a cloud-synced folder (Google Drive, iCloud Drive), downloading it if needed.

Background jobs (launchd) are not allowed to download "online-only" files by default: reads fail with
EDEADLK ("Resource deadlock avoided"). This turns on dataless-file materialization for this process first.
Usage: fetch.py <src> <dest>      exit 0 = copied, 1 = not available yet
"""
import ctypes
import shutil
import sys

IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES = 3
IOPOL_SCOPE_PROCESS = 0
IOPOL_MATERIALIZE_DATALESS_FILES_ON = 2

if sys.platform == "darwin":
    libc = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)
    libc.setiopolicy_np(IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_PROCESS,
                        IOPOL_MATERIALIZE_DATALESS_FILES_ON)

try:
    shutil.copyfile(sys.argv[1], sys.argv[2])
except OSError as e:
    print(f"fetch: {e}", file=sys.stderr)
    sys.exit(1)
