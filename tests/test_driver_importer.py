"""``drivers/importer.py`` —— 厂商发布目录（PS3 / 天鹰两种形态）→ 入库草稿行。"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.drivers.importer import (
    build_import_rows,
    guess_os_key_from_path,
    iter_package_files,
    normalize_module,
)


def _touch(folder: Path, *names: str) -> Path:
    for name in names:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"pkg")
    return folder


class TestIterPackageFiles:
    def test_only_rpm_and_deb_are_collected(self, tmp_path: Path) -> None:
        _touch(
            tmp_path,
            "Redhat8/rpms/ps3stor-2.10.3.1_el8.6-1.x86_64.rpm",
            "Redhat8/rpms/ps3stor-2.10.3.1_el8.6-1.x86_64.rpm.md5",
            "Ubuntu22.04-x86_64/deb/ps3stor-2.10.3.1-1.amd64.deb",
            "Redhat8/bootable/ps3storinstall-2.10.3.1_el8.6-1.x86_64.rpm",
            "Redhat8/disks/ps3stor-2.10.3.1_el8.6-1.x86_64.iso",
            "Windows_nosigned/sxe2_win_driver_debug.exe",
        )
        found = [p.name for p in iter_package_files(tmp_path)]
        assert found == [
            "ps3stor-2.10.3.1_el8.6-1.x86_64.rpm",
            "ps3stor-2.10.3.1-1.amd64.deb",
        ]

    def test_missing_folder_is_empty_not_an_error(self, tmp_path: Path) -> None:
        assert iter_package_files(tmp_path / "nope") == ()


class TestNormalizeModule:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("ps3stor", "ps3stor"),
            ("sxe2-ofed", "sxe2_ofed"),
            ("mlx5_core", "mlx5_core"),
            ("SXE2RDMA", "sxe2rdma"),
        ],
    )
    def test_normalised(self, raw: str, expected: str) -> None:
        assert normalize_module(raw) == expected


class TestGuessOsKeyFromPath:
    """目录定族 + 文件名定版本 —— 两种发布树形态都要认。"""

    @pytest.mark.parametrize(
        ("rel_path", "expected"),
        [
            # PS3：<OS>/rpms/<包>
            ("Redhat8/rpms/ps3stor-2.10.3.1_el8.6-1.x86_64.rpm", "el8.6-x86_64"),
            ("CentOS7/rpms/ps3stor-2.10.3.1_el7.5-1.x86_64.rpm", "el7.5-x86_64"),
            ("CentOS9/rpms/ps3stor-2.10.3.1_el9_20241028-1.x86_64.rpm", "el9-x86_64"),
            ("AnolisOS/rpms/ps3stor-2.10.3.1_an23.2-1.aarch64.rpm", "anolis23-aarch64"),
            ("Kylin/rpms/ps3stor-2.10.3.1-52.22.ky10.x86_64.rpm", "kylinv10-x86_64"),
            ("Euler/rpms/ps3stor-2.10.3.1-1.oe2203sp4.x86_64.rpm", "openeuler22-x86_64"),
            ("UOS/rpms/ps3stor-2.10.3.1_UOS20.1070a-1.x86_64.rpm", "uos20-x86_64"),
            ("suse/rpms/ps3stor-2.10.3.1_sle15_sp7-1.x86_64.rpm", "sles15-x86_64"),
            ("BigCloud/rpms/ps3stor-2.10.3.1-1.el8_2.bclinux.x86_64.rpm", "bclinux8-x86_64"),
            ("Ubuntu22.04.2-x86_64/deb/ps3stor-2.10.3.1-1.amd64.deb", "ubuntu22.04-x86_64"),
            # 天鹰：<ARCH>/Linux/<OS>/<包>
            ("X86_64/Linux/RHEL8/sxe2-2.4.0.15-1_rhel_8.6.x86_64.rpm", "el8.6-x86_64"),
            ("X86_64/Linux/RHEL10/sxe2-2.4.0.15-1_rhel_10.1.x86_64.rpm", "el10.1-x86_64"),
            ("X86_64/Linux/Bclinux/sxe2-2.4.0.15-1_Bclinux_21_10u4.x86_64.rpm", "bclinux21-x86_64"),
            ("X86_64/Linux/ctyunos/sxe2-2.4.0.15-1_ctyunos_22.06.x86_64.rpm", "ctyunos22-x86_64"),
            ("X86_64/Linux/OpenCloud/sxe2-2.4.0.15-1_OpenCloud_8.10.x86_64.rpm", "opencloudos8-x86_64"),
            ("X86_64/Linux/NingOS/sxe2-ofed-2.4.0.15-1_NingOS1_OFED2304_1.1.3.0.x86_64.rpm", "ningos1-x86_64"),
            ("X86_64/Linux/EulerOS/sxe2-2.4.0.15-1_eulerosv2r13.x86_64.rpm", "euleros2-x86_64"),
            ("ARM/Linux/Kylin/sxe2-2.4.0.15-1_Kylin_v10_sp3_2403.aarch64.rpm", "kylinv10-aarch64"),
            ("X86_64/Linux/Ubuntu/sxe2-2.4.0.15-1_ubuntu_22.04.5_5.15.amd64.deb", "ubuntu22.04-x86_64"),
            ("X86_64/Linux/TencentOS/sxe2-2.4.0.15-1_Tencent_3.3.x86_64.rpm", "tencentos3-x86_64"),
        ],
    )
    def test_derived_from_tree(self, tmp_path: Path, rel_path: str, expected: str) -> None:
        root = tmp_path
        path = _touch(root, rel_path) / rel_path
        assert guess_os_key_from_path(path, root) == expected

    def test_unknown_arch_gives_empty(self, tmp_path: Path) -> None:
        rel = "AnolisOS/rpms/ps3stor-2.10.3.1_an23.1-1.loongarch64.rpm"
        path = _touch(tmp_path, rel) / rel
        assert guess_os_key_from_path(path, tmp_path) == ""

    def test_flat_folder_falls_back_to_file_name(self, tmp_path: Path) -> None:
        path = _touch(tmp_path, "ps3stor-2.10.3.1_el8.6-1.x86_64.rpm") / "ps3stor-2.10.3.1_el8.6-1.x86_64.rpm"
        assert guess_os_key_from_path(path, tmp_path) == "el8.6-x86_64"

    def test_kylin_carries_v_prefix_like_host_side(self, tmp_path: Path) -> None:
        """``osinfo.os_key("kylin", "V10", "x86_64")`` → ``kylinv10-x86_64``：目录里的键必须一字不差。"""
        from firmware_manager.drivers.osinfo import os_key

        rel = "Kylin/rpms/ps3stor-2.10.3.1-52.22.ky10.x86_64.rpm"
        path = _touch(tmp_path, rel) / rel
        assert guess_os_key_from_path(path, tmp_path) == os_key("kylin", "V10", "x86_64")


class TestBuildImportRows:
    def test_module_is_per_package(self, tmp_path: Path) -> None:
        _touch(
            tmp_path,
            "X86_64/Linux/Kylin/sxe2-2.4.0.15-1_Kylin_v10.x86_64.rpm",
            "X86_64/Linux/Kylin/sxe2rdma-2.4.0.15-1_Kylin_v10.x86_64.rpm",
            "X86_64/Linux/Kylin/sxe2-ofed-2.4.0.15-1_Kylin_v10_OFED2304.x86_64.rpm",
        )
        rows = build_import_rows(tmp_path)
        assert [row.module for row in rows] == ["sxe2", "sxe2_ofed", "sxe2rdma"]
        assert all(row.keep for row in rows)

    def test_module_override_wins(self, tmp_path: Path) -> None:
        _touch(tmp_path, "Kylin/sxe2-2.4.0.15-1_Kylin_v10.x86_64.rpm")
        rows = build_import_rows(tmp_path, module="ps3stor")
        assert [row.module for row in rows] == ["ps3stor"]

    def test_different_minor_versions_do_not_collide(self, tmp_path: Path) -> None:
        """el8.4 / el8.6 / el8.7 是三个内核 ABI：os_key 各带次版本，不得互吞。"""
        _touch(
            tmp_path,
            "Redhat8/rpms/ps3stor-2.10.3.1_el8.4-1.x86_64.rpm",
            "Redhat8/rpms/ps3stor-2.10.3.1_el8.6-1.x86_64.rpm",
            "Redhat8/rpms/ps3stor-2.10.3.1_el8.7-1.x86_64.rpm",
        )
        rows = build_import_rows(tmp_path)
        assert [row.os_key for row in rows] == ["el8.4-x86_64", "el8.6-x86_64", "el8.7-x86_64"]
        assert all(row.keep for row in rows)
        assert all(row.note == "" for row in rows)

    def test_generic_package_beats_kernel_specific_one(self, tmp_path: Path) -> None:
        _touch(
            tmp_path,
            "AnolisOS/rpms/ps3stor-2.10.3.1_an8.9-1.x86_64.rpm",
            "AnolisOS/rpms/ps3stor-2.10.3.1_an8.9_4.19.91-1.x86_64.rpm",
        )
        rows = build_import_rows(tmp_path)
        kept = [row.package_file.name for row in rows if row.keep]
        dropped = [row for row in rows if not row.keep]
        assert kept == ["ps3stor-2.10.3.1_an8.9-1.x86_64.rpm"]
        assert [row.package_file.name for row in dropped] == [
            "ps3stor-2.10.3.1_an8.9_4.19.91-1.x86_64.rpm"
        ]
        assert "同 模块+OS 键+版本" in dropped[0].note

    def test_different_modules_or_os_keys_do_not_collide(self, tmp_path: Path) -> None:
        _touch(
            tmp_path,
            "X86_64/Linux/Kylin/sxe2-2.4.0.15-1_Kylin_v10.x86_64.rpm",
            "X86_64/Linux/Kylin/sxe2-2.4.0.15-1_Kylin_v11.x86_64.rpm",
            "X86_64/Linux/Kylin/sxe2-2.4.0.15-1_Kylin_v10.aarch64.rpm",
        )
        rows = build_import_rows(tmp_path)
        assert len([row for row in rows if row.keep]) == 3

    def test_unsupported_arch_and_unknown_os_are_skipped_with_note(self, tmp_path: Path) -> None:
        _touch(
            tmp_path,
            "Kylin/rpms/ps3stor-2.10.3.1-23.13.ky10.mips64el.rpm",
            "WeirdOS/rpms/ps3stor-2.10.3.1_foo.x86_64.rpm",
            "Kylin/rpms/ps3stor-2.10.3.1-52.22.ky10.x86_64.rpm",
        )
        rows = {row.package_file.name: row for row in build_import_rows(tmp_path)}
        assert rows["ps3stor-2.10.3.1-23.13.ky10.mips64el.rpm"].keep is False
        assert "架构不受支持" in rows["ps3stor-2.10.3.1-23.13.ky10.mips64el.rpm"].note
        assert rows["ps3stor-2.10.3.1_foo.x86_64.rpm"].keep is False
        assert "OS 键猜不出" in rows["ps3stor-2.10.3.1_foo.x86_64.rpm"].note
        assert rows["ps3stor-2.10.3.1-52.22.ky10.x86_64.rpm"].keep is True

    def test_every_kept_row_is_publishable(self, tmp_path: Path) -> None:
        """扫出来的草稿必须能直接过 ``publish_drivers`` 的校验（os_key 与 arch 自洽）。"""
        from firmware_manager.drivers.publish import DriverDraft, publish_drivers

        _touch(
            tmp_path / "src",
            "X86_64/Linux/Kylin/sxe2-2.4.0.15-1_Kylin_v10.x86_64.rpm",
            "AnolisOS/rpms/ps3stor-2.10.3.1_an23.2-1.x86_64.rpm",
            "AnolisOS/rpms/ps3stor-2.10.3.1_an23.1-1.x86_64.rpm",
        )
        rows = [row for row in build_import_rows(tmp_path / "src") if row.keep]
        assert len(rows) == 2
        repo = tmp_path / "drivers"
        results = publish_drivers(
            repo,
            [
                DriverDraft(
                    vendor="Linkdata",
                    module=row.module,
                    version=row.version,
                    os_key=row.os_key,
                    package_file=row.package_file,
                    package_name=row.package_name,
                )
                for row in rows
            ],
        )
        assert len(results) == 2
        assert all(result.manifest.arch == result.manifest.os_key.rsplit("-", 1)[1] for result in results)
