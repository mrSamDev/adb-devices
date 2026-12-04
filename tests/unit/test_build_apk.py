from pathlib import Path

import pytest

from devicefarm.build.apk import (
    ApkIdentity,
    parse_badging,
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


def test_version_name_from_untrusted_apk_is_capped() -> None:
    identity = parse_badging(f"package: name='a.b' versionCode='1' versionName='{'v' * 500}'\n")
    assert identity.version_name == "v" * 100
