"""驱动子系统 · OS 键解析（纯函数）。"""

from firmware_manager.drivers.osinfo import os_key, parse_os_release

RHEL8 = 'NAME="Red Hat Enterprise Linux"\nID="rhel"\nVERSION_ID="8.8"\n'
UBUNTU22 = 'NAME="Ubuntu"\nVERSION_ID="22.04"\nID=ubuntu\n'


def test_parse_os_release_strips_quotes() -> None:
    assert parse_os_release(RHEL8) == ("rhel", "8.8")


def test_parse_os_release_handles_ubuntu_and_missing_values() -> None:
    assert parse_os_release(UBUNTU22) == ("ubuntu", "22.04")
    assert parse_os_release("") == ("", "")
    assert parse_os_release("NAME=OnlyName\n") == ("", "")


def test_el_family_keeps_minor_version() -> None:
    """el 族按完整 VERSION_ID 出键 —— 内核模块按次版本分 ABI，截到 el8 会让 8.x 互抢一个包。"""
    assert os_key("rhel", "8.8", "x86_64") == "el8.8-x86_64"
    assert os_key("centos", "7.9", "x86_64") == "el7.9-x86_64"
    assert os_key("rocky", "8.10", "x86_64") == "el8.10-x86_64"


def test_el_stream_major_only_version_stays_major() -> None:
    """CentOS Stream / 只报主版本的主机 → 仍是 el9-x86_64（泛化包正好接这个键）。"""
    assert os_key("centos", "9", "x86_64") == "el9-x86_64"


def test_ubuntu_keeps_full_version() -> None:
    assert os_key("ubuntu", "22.04", "x86_64") == "ubuntu22.04-x86_64"


def test_unknown_distro_falls_back_to_raw_id() -> None:
    assert os_key("deepin", "23", "aarch64") == "deepin23-aarch64"


def test_missing_version_yields_family_only() -> None:
    assert os_key("rhel", "", "x86_64") == "el-x86_64"


def test_empty_identity_yields_empty_key() -> None:
    assert os_key("", "8", "x86_64") == ""


def test_version_segment_is_lowercased() -> None:
    assert os_key("kylin", "V10", "x86_64") == "kylinv10-x86_64"
