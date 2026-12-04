"""Stand-in `docker` executable: records argv, can emit an APK, hang, or fail."""

import json
import os
import sys
import threading
from pathlib import Path

LOG = Path(os.environ["FAKE_DOCKER_LOG"])
argv = sys.argv[1:]
with LOG.open("a") as log:
    log.write(json.dumps(argv) + "\n")
if argv[0] == "kill":
    sys.exit(0)
mode = os.environ["FAKE_DOCKER_MODE"]
if mode == "hang":
    threading.Event().wait()
if mode == "fail":
    sys.stdout.write("gradle exploded\n")
    sys.exit(1)
out = next(a for a in argv if a.endswith(",dst=/out")).split("src=")[1].split(",")[0]
Path(out, "app.apk").write_bytes(b"PK-fake-apk")
Path(out, "toolchain.txt").write_text("gradle=8.9\njdk=17.0.12\n")
sys.stdout.write("BUILD SUCCESSFUL\n")
