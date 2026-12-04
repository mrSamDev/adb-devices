import hashlib
import stat
import sys
from pathlib import Path

import pytest

from devicefarm.build.apk import (
    ApkIdentity,
    aapt2_version,
    dump_badging,
    parse_badging,
    sha256_file,
)
from devicefarm.contracts.errors import BuildFailed

FIXTURES = Path(__file__).parents[1] / "fixtures" / "build"

pytestmark = pytest.mark.unit


def test_parse_full_package_line() -> None:
    identity = parse_badging((FIXTURES / "badging_sample.txt").read_text())
    assert identity == ApkIdentity("com.example.sample", 7, "1.2.3")


def test_version_name_is_optional() -> None:
    identity = parse_badging((FIXTURES / "badging_no_version_name.txt").read_text())
    assert identity == ApkIdentity("org.example.bare", 1, None)


@pytest.mark.parametrize("fixture", ["badging_bad_package.txt", "badging_garbage.txt"])
def test_invalid_output_raises_build_failed(fixture: str) -> None:
    with pytest.raises(BuildFailed):
        parse_badging((FIXTURES / fixture).read_text())


def test_non_numeric_version_code_is_rejected() -> None:
    with pytest.raises(BuildFailed):
        parse_badging("package: name='a.b' versionCode='x'\n")


async def test_sha256_matches_hashlib(tmp_path: Path) -> None:
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"x" * 3_000_000)
    assert await sha256_file(apk) == hashlib.sha256(b"x" * 3_000_000).hexdigest()


def fake_aapt2(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "aapt2"
    script.write_text(f"#!{sys.executable}\nimport sys\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


async def test_dump_badging_runs_aapt2_and_parses(tmp_path: Path) -> None:
    fixture = (FIXTURES / "badging_sample.txt").read_text()
    aapt2 = fake_aapt2(
        tmp_path,
        f"assert sys.argv[1:3] == ['dump', 'badging']\nsys.stdout.write({fixture!r})",
    )
    identity = await dump_badging(aapt2, tmp_path / "app.apk")
    assert identity.package_id == "com.example.sample"


async def test_dump_badging_non_zero_exit_is_build_failed(tmp_path: Path) -> None:
    aapt2 = fake_aapt2(tmp_path, "sys.exit(1)")
    with pytest.raises(BuildFailed) as err:
        await dump_badging(aapt2, tmp_path / "app.apk")
    assert err.value.details["exit_code"] == 1


async def test_aapt2_version_returns_first_line(tmp_path: Path) -> None:
    aapt2 = fake_aapt2(tmp_path, "sys.stdout.write('Android Asset Packaging Tool 2.19\\nmore\\n')")
    assert await aapt2_version(aapt2) == "Android Asset Packaging Tool 2.19"
