#!/usr/bin/env bash
# Check that an image ships compiled bytecode for every module the tool server and CLI import.
# The image's site-packages is not writable by its user, so a module without bytecode is
# compiled again by every process that imports it, and every task run starts a tool server.
# Usage: scripts/check_image.sh IMAGE
set -euo pipefail
IMAGE=${1:?usage: scripts/check_image.sh IMAGE}
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 --entrypoint python "$IMAGE" -c '
import importlib, os, sys
for name in ("lockkeeper.mcp_server", "lockkeeper.cli"):
    importlib.import_module(name)
mods = [
    m for m in list(sys.modules.values())
    if (getattr(m, "__file__", None) or "").endswith(".py") and "/site-packages/" in m.__file__
]
missing = sorted(m.__name__ for m in mods if not (m.__cached__ and os.path.exists(m.__cached__)))
print(f"{len(mods) - len(missing)} of {len(mods)} imported modules have bytecode")
if missing:
    print("without bytecode: " + ", ".join(missing[:20]) + (" ..." if len(missing) > 20 else ""))
    sys.exit(1)
'
