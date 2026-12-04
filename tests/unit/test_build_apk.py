import hashlib
from pathlib import Path

import pytest

from devicefarm.build.apk import (
    ApkIdentity,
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


def test_version_name_from_untrusted_apk_is_capped() -> None:
    identity = parse_badging(f"package: name='a.b' versionCode='1' versionName='{'v' * 500}'\n")
    assert identity.version_name == "v" * 100
