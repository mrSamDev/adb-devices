"""Stand-in `docker` executable: records argv, can emit an APK, hang, fail or plant links."""

import json
import os
import sys
import threading
from pathlib import Path

LOG = Path(os.environ["FAKE_DOCKER_LOG"])
STATE = LOG.parent / "containers"
STATE.mkdir(exist_ok=True)
argv = sys.argv[1:]
with LOG.open("a") as log:
    log.write(json.dumps(argv) + "\n")
verb = argv[0]
if verb == "network":
    internal = os.environ.get("FAKE_DOCKER_NETWORK", "true")
    if internal == "missing":
        sys.stderr.write("Error: No such network\n")
        sys.exit(1)
    sys.stdout.write(internal + "\n")
    sys.exit(0)
if verb == "rm":
    rm_mode = os.environ.get("FAKE_DOCKER_RM", "ok")
    if rm_mode == "hang":
        threading.Event().wait()
    if rm_mode == "fail":
        sys.stderr.write("daemon error\n")
        sys.exit(1)
    if (STATE / argv[-1]).exists():
        (STATE / argv[-1]).unlink()
        sys.exit(0)
    sys.stderr.write("Error: No such container: " + argv[-1] + "\n")
    sys.exit(1)
if verb == "create":
    if os.environ.get("FAKE_DOCKER_CREATE") == "fail":
        sys.exit(125)
    if os.environ.get("FAKE_DOCKER_CREATE") == "hang":
        threading.Event().wait()
    name = next(a for a in argv if a.startswith("--name=")).removeprefix("--name=")
    (STATE / name).write_text(json.dumps(argv))
    sys.exit(0)

created = json.loads((STATE / argv[-1]).read_text())
image_at = next(i for i, a in enumerate(created) if i > 0 and not a.startswith("-"))
command = created[image_at + 1 :]
mounts = [a for a in created if a.startswith("--mount=")]
out = next(m for m in mounts if ",dst=/out" in m).split("src=")[1].split(",")[0]

if command[:1] == ["aapt2"]:
    if os.environ.get("FAKE_DOCKER_AAPT2") == "fail":
        sys.exit(1)
    if command[1] == "version":
        sys.stdout.write("AAPT2 9.9\n")
    else:
        sys.stdout.write("package: name='com.example.sample' versionCode='7' versionName='1.0'\n")
    sys.exit(0)

mode = os.environ["FAKE_DOCKER_MODE"]
if "FAKE_DOCKER_STARTED" in os.environ:
    with Path(os.environ["FAKE_DOCKER_STARTED"]).open("w") as signal_pipe:  # a FIFO
        signal_pipe.write("up")
if mode == "hang":
    threading.Event().wait()
if mode == "fail":
    sys.stdout.write("gradle exploded\n")
    sys.exit(1)
plant = os.environ.get("FAKE_DOCKER_PLANT")
target = os.environ.get("FAKE_DOCKER_TARGET", "")
if plant == "log_symlink":
    Path(out, "build.log").symlink_to(target)
if plant == "apk_symlink":
    Path(out, "app.apk").symlink_to(target)
elif plant == "apk_hardlink":
    os.link(target, Path(out, "app.apk"))
else:
    Path(out, "app.apk").write_bytes(b"PK-fake-apk")
if plant == "toolchain_symlink":
    Path(out, "toolchain.txt").symlink_to(target)
else:
    Path(out, "toolchain.txt").write_text(
        os.environ.get("FAKE_DOCKER_TOOLCHAIN", "gradle=8.9\njdk=17.0.12\n")
    )
if plant == "extra_file":
    Path(out, "extra").write_text("x")
sys.stdout.write("BUILD SUCCESSFUL\n")
