"""
DistroNomad - Sistemler Arası Uyumluluk ve Sağlamlaştırma Testleri.

Farklı Linux dağıtım aileleri, OpenSSL sürümleri, dosya sistemleri, çekirdek adlandırmaları,
donanım kombinasyonları, SELinux, salt-okunur sistemler ve yetki araçları arasındaki
uyumsuzluk giderimlerini tamamen sentetik verilerle doğrular.
"""

from __future__ import annotations

import builtins
import gzip
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

from distronomad import drivers
from distronomad.archive import (
    extract_tar_archive,
    open_archive_stream,
    read_manifest_from_backup,
)
from distronomad.backup import BackupEngine, check_fat32_risk, is_fat_filesystem
from distronomad.crypto import (
    decrypt_archive,
    encrypt_archive,
    is_bad_password_stderr,
    password_candidates,
)
from distronomad.discovery import SystemScanner
from distronomad.hardware import classify_nvidia_generation, scan_hardware_profile
from distronomad.models import (
    BackupManifest,
    ConfigItem,
    CustomPathItem,
    PackageItem,
    RestoreOptions,
    SystemInfo,
)
from distronomad.packagemap import (
    detect_distro_family,
    get_install_command,
    is_distro_specific_system_package,
    translate_package,
)
from distronomad.restore import (
    RestoreEngine,
    _harden_pm_install_cmd,
    is_cross_distro_sensitive_config,
    is_cross_distro_shell_config,
)
from distronomad.standalone_script import generate_standalone_restore_script
from distronomad.sysutil import (
    adapt_privilege_cmd,
    clean_subprocess_env,
    detect_immutable_system,
    which_system_tool,
)


# ---------------------------------------------------------------------------
# Katman 1: Şifreleme, Akış, Ortam İzolasyonu ve Dosya Sistemi
# ---------------------------------------------------------------------------

def test_large_encrypted_archive_manifest_inspect_succeeds(tmp_path):
    """P0-1: >256 KB şifreli arşivde read_manifest_from_backup erken kapanınca sahte parola hatası vermemelidir."""
    src_home = tmp_path / "src_home"
    cfg_dir = src_home / ".config" / "demoapp"
    cfg_dir.mkdir(parents=True)
    # Boru tamponunu (64 KiB) rahatça aşan 512 KiB rastgele (sıkıştırılamaz) veri
    (cfg_dir / "blob.bin").write_bytes(os.urandom(512 * 1024))

    sys_info = SystemInfo(
        distro_id="arch",
        distro_name="Arch Linux",
        home_dir=str(src_home),
        available_package_managers=["pacman"],
    )
    cfg = ConfigItem(
        id="cfg_demo",
        name="demoapp",
        category="Uygulama",
        source_path=str(cfg_dir),
        rel_path=".config/demoapp",
        is_selected=True,
    )
    out_file = tmp_path / "large_backup.tar.zst"
    pwd = "Test-Parola-2026-!@#"

    engine = BackupEngine(
        system_info=sys_info,
        packages=[PackageItem(name="git", manager="pacman", is_selected=True)],
        configs=[cfg],
        custom_paths=[],
        output_path=out_file,
        archive_format="tar.zst",
        password=pwd,
    )
    enc_path = engine.run()
    assert enc_path.exists()

    # Hızlı inceleme: tüm arşivi açmadan manifest okumalı ve sahte parola hatası vermemeli
    manifest = read_manifest_from_backup(enc_path, password=pwd, raise_on_crypto_error=True)
    assert manifest is not None
    assert manifest.system_info.distro_id == "arch"
    assert len(manifest.packages) == 1

    # RestoreEngine.load_manifest(extract_files=False) aynı şekilde çalışmalı
    re_engine = RestoreEngine(backup_path=enc_path, password=pwd)
    loaded = re_engine.load_manifest(extract_files=False)
    assert loaded.system_info.distro_id == "arch"
    assert re_engine.temp_extracted_dir is None

    # Yanlış parola ise açıkça ValueError fırlatmalı
    re_bad = RestoreEngine(backup_path=enc_path, password="yanlis-parola")
    with pytest.raises(ValueError):
        re_bad.load_manifest(extract_files=False)


def test_utf8_password_and_space_fallback(tmp_path, monkeypatch):
    """UTF-8 (Türkçe/Unicode) parola ve boşluklu parola uyumluluğunu doğrular."""
    monkeypatch.setenv("LC_ALL", "C")
    inner = tmp_path / "plain.txt"
    inner.write_bytes(b"Merhaba Linux Dunyasi!" * 100)
    src = tmp_path / "sample.tar.gz"
    with tarfile.open(src, "w:gz") as tar:
        tar.add(inner, arcname="plain.txt")

    enc = tmp_path / "sample.tar.gz.enc"
    dec = tmp_path / "dec.tar.gz"

    pwd_utf8 = "Şifre-ÜĞİÖÇ-2026"
    encrypt_archive(src, enc, pwd_utf8)
    decrypt_archive(enc, dec, pwd_utf8)
    assert dec.read_bytes() == src.read_bytes()

    # Boşluksuz şifrelenmiş arşiv, başında/sonunda boşlukla girilse bile yedek adayla açılabilmeli
    dec2 = tmp_path / "dec2.tar.gz"
    decrypt_archive(enc, dec2, f"  {pwd_utf8}  ")
    assert dec2.read_bytes() == src.read_bytes()

    assert password_candidates("  abc  ") == ["  abc  ", "abc"]
    assert password_candidates("abc") == ["abc"]


def test_real_openssl_error_not_masked_as_bad_password():
    """Gerçek sistem/seçenek/kütüphane hataları parola hatası olarak maskelenmemelidir."""
    assert is_bad_password_stderr("bad decrypt\ndigital envelope routines") is True
    assert is_bad_password_stderr("bad magic number") is True
    assert is_bad_password_stderr("enc: Unrecognized flag -pbkdf2") is False
    assert is_bad_password_stderr("error while loading shared libraries: libcrypto.so.3") is False


def test_magic_bytes_override_mismatched_extension(tmp_path):
    """Gzip içeriği yanlışlıkla .tar.zst uzantısıyla adlandırılmış olsa bile açılabilmelidir."""
    fake_zst = tmp_path / "actually_gzip.tar.zst"
    inner_file = tmp_path / "hello.txt"
    inner_file.write_text("merhaba", encoding="utf-8")

    with tarfile.open(fake_zst, "w:gz") as tar:
        tar.add(inner_file, arcname="hello.txt")

    extract_dir = tmp_path / "out"
    extract_dir.mkdir()
    extract_tar_archive(fake_zst, extract_dir)
    assert (extract_dir / "hello.txt").read_text(encoding="utf-8") == "merhaba"

    with open_archive_stream(fake_zst) as stream:
        with tarfile.open(fileobj=stream, mode="r|*") as tar:
            names = [m.name for m in tar]
    assert "hello.txt" in names


def test_clean_subprocess_env_strips_pyinstaller_and_adds_sbin(monkeypatch):
    """PyInstaller LD_LIBRARY_PATH sızıntısını temizler ve /usr/sbin ekler."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/_MEI12345", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI12345:/usr/local/lib")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    env = clean_subprocess_env(include_sbin=True)
    assert "/tmp/_MEI12345" not in env.get("LD_LIBRARY_PATH", "")
    assert "/usr/local/lib" in env.get("LD_LIBRARY_PATH", "")
    assert "/usr/sbin" in env["PATH"].split(os.pathsep)
    assert "/sbin" in env["PATH"].split(os.pathsep)


def test_exfat_ntfs_dir_backup_warns_without_breaking_archive_mode(tmp_path):
    """exFAT/NTFS üzerinde 'dir' formatı uyarı üretir, arşiv formatı (.tar.zst) engelsiz devam eder."""
    mountinfo = tmp_path / "mountinfo"
    usb_dir = tmp_path / "usb"
    usb_dir.mkdir()
    mountinfo.write_text(
        f"42 1 8:17 / {usb_dir} rw,relatime - exfat /dev/sdb1 rw\n",
        encoding="utf-8",
    )

    assert is_fat_filesystem(usb_dir / "bak", mountinfo_path=mountinfo) is False

    res_archive = check_fat32_risk(usb_dir / "bak.tar.zst", archive_format="tar.zst", mountinfo_path=mountinfo)
    assert res_archive.has_risk is False

    res_dir = check_fat32_risk(usb_dir / "bak_dir", archive_format="dir", mountinfo_path=mountinfo)
    assert res_dir.has_risk is True
    assert res_dir.reason == "non_posix_dir_unsupported"
    assert res_dir.target_fs == "exfat"


def test_zstandard_fallback_updates_extension_and_manifest(tmp_path, monkeypatch):
    """Python zstandard modülü yoksa tar.zst yedek uzantısı ve manifesti .tar.gz olarak tutarlı güncellenir."""
    src_home = tmp_path / "home"
    src_home.mkdir()
    dot_file = src_home / ".testrc"
    dot_file.write_text("export FOO=1\n", encoding="utf-8")

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "zstandard":
            raise ImportError("no zstandard")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    engine = BackupEngine(
        system_info=SystemInfo(distro_id="debian", distro_name="Debian", home_dir=str(src_home)),
        packages=[],
        configs=[ConfigItem(id="c1", name="testrc", category="Kabuk", source_path=str(dot_file), rel_path=".testrc")],
        custom_paths=[],
        output_path=tmp_path / "backup.tar.zst",
        archive_format="tar.zst",
    )
    final_path = engine.run()
    assert final_path.name.endswith(".tar.gz")
    assert final_path.read_bytes()[:2] == b"\x1f\x8b"
    manifest = read_manifest_from_backup(final_path)
    assert manifest is not None
    assert manifest.archive_format == "tar.gz"


# ---------------------------------------------------------------------------
# Katman 2: Çapraz Dağıtım Paket Sorgusu, Yöneticiler ve Yetki Yükseltme
# ---------------------------------------------------------------------------

def test_query_repo_packages_apt_rc100_returns_empty_set_not_none(tmp_path):
    """P0-4: apt-cache show tüm adaylar yokken rc=100 döndüğünde None değil boş küme dönmelidir."""
    engine = RestoreEngine(backup_path=tmp_path)

    def fake_run(cmd, *args, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 100, stdout="", stderr="N: Unable to locate package cachyos-settings\nE: No packages found\n"
        )

    with patch("distronomad.restore.subprocess.run", side_effect=fake_run):
        res = engine._query_repo_packages("apt", ["cachyos-settings", "yay-bin"])
    assert res == set()


def test_cross_distro_apt_updates_before_query_and_filters_distro_meta(tmp_path):
    """Çapraz dağıtım geçişinde apt-get update sorgudan önce çalışmalı ve kaynak dağıtım meta paketleri elenmelidir."""
    backup_dir = tmp_path / "bak"
    backup_dir.mkdir()
    manifest_data = {
        "created_at": "2026-10-20T00:00:00",
        "version": "1.0.0",
        "system_info": {"distro_id": "cachyos", "distro_like": "arch", "distro_name": "CachyOS", "home_dir": "/home/src"},
        "packages": [],
        "configs": [],
        "custom_paths": [],
    }
    (backup_dir / "manifest.json").write_text(json.dumps(manifest_data), encoding="utf-8")

    engine = RestoreEngine(backup_path=backup_dir)
    engine.load_manifest(extract_files=False)

    pkgs = [
        PackageItem(name="linux-cachyos", manager="pacman"),
        PackageItem(name="mkinitcpio", manager="pacman"),
        PackageItem(name="openssh", manager="pacman"),
        PackageItem(name="nonexistent-aur-tool", manager="pacman"),
    ]
    target_sys = SystemInfo(
        distro_id="pardus",
        distro_like="debian",
        distro_name="Pardus",
        home_dir=str(tmp_path / "target_home"),
        available_package_managers=["apt"],
    )
    opts = RestoreOptions(
        target_home=str(tmp_path / "target_home"),
        install_packages=True,
        selected_packages=pkgs,
        restore_system_state=False,
    )

    call_order = []

    def fake_run(cmd, *args, **kwargs):
        call_order.append(list(cmd))
        if cmd[0] == "apt-cache":
            assert "linux-cachyos" not in cmd
            assert "mkinitcpio" not in cmd
            return subprocess.CompletedProcess(
                cmd, 100, stdout="Package: openssh-client\n", stderr="W: Unable to locate package nonexistent-aur-tool\n"
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("distronomad.restore.subprocess.run", side_effect=fake_run):
        res = engine.execute_restore(opts, target_system_info=target_sys)

    assert "openssh-client" in res["installed_packages"]
    assert "linux-cachyos" in res["untranslated_packages"]
    assert "mkinitcpio" in res["untranslated_packages"]
    assert "nonexistent-aur-tool" in res["untranslated_packages"]

    # apt-get update, apt-cache show'dan ÖNCE çağrılmış olmalı ve yalnızca 1 kez çalışmalı
    update_indices = [i for i, c in enumerate(call_order) if "update" in c]
    cache_indices = [i for i, c in enumerate(call_order) if c[0] == "apt-cache"]
    assert len(update_indices) == 1
    assert len(cache_indices) == 1
    assert update_indices[0] < cache_indices[0]


def test_dnf5_newline_query_and_apk_scanner(monkeypatch, tmp_path):
    """DNF5 --qf formatı \\n içermeli; Alpine apk tarayıcısı çalışmalıdır."""
    calls = []

    def fake_run_scan(self, cmd, manager, timeout=15, action_noun="paket"):
        calls.append(cmd)
        if manager == "dnf":
            return "git 2.45.0\nneovim 0.10.0\n"
        if manager == "apk":
            return "curl\ngit\n"
        return None

    monkeypatch.setattr(SystemScanner, "_run_scan_cmd", fake_run_scan)
    scanner = SystemScanner(home_dir=str(tmp_path))

    dnf_pkgs = scanner._scan_dnf()
    assert [p.name for p in dnf_pkgs] == ["git", "neovim"]
    assert calls[0][-1].endswith("\n")

    apk_cmd, _ = get_install_command("apk", ["curl", "git"])
    assert apk_cmd == ["sudo", "apk", "add", "--", "curl", "git"]


def test_privilege_adaptation_root_and_doas(monkeypatch):
    """Root oturumunda sudo kaldırılır; sudo yoksa doas kullanılır."""
    monkeypatch.setattr("distronomad.sysutil.is_root", lambda: True)
    assert adapt_privilege_cmd(["sudo", "apt-get", "update"]) == ["apt-get", "update"]

    monkeypatch.setattr("distronomad.sysutil.is_root", lambda: False)
    monkeypatch.setattr("distronomad.sysutil.detect_privilege_tool", lambda: "doas")
    assert adapt_privilege_cmd(["sudo", "apk", "add", "git"], noninteractive=True) == ["doas", "-n", "apk", "add", "git"]


def test_distro_family_and_meta_package_classification():
    """Genişletilmiş dağıtım aileleri ve çapraz dağıtım sistem paketi filtresi."""
    assert detect_distro_family("pardus") == "debian"
    assert detect_distro_family("bazzite") == "fedora"
    assert detect_distro_family("opensuse-aeon") == "suse"
    assert detect_distro_family("void") == "void"
    assert detect_distro_family("nixos") == "nixos"

    assert is_distro_specific_system_package("linux-cachyos") is True
    assert is_distro_specific_system_package("grub-efi-amd64") is True
    assert is_distro_specific_system_package("yay-bin") is True
    assert is_distro_specific_system_package("neovim") is False

    assert translate_package("openssh", "arch", "debian") == "openssh-client"
    assert translate_package("openssh", "arch", "fedora") == "openssh-clients"
    assert translate_package("go", "arch", "debian") == "golang-go"
    assert translate_package("ninja", "arch", "debian") == "ninja-build"


def test_harden_pm_cmd_for_zypper_flatpak_and_user_npm(monkeypatch, tmp_path):
    """zypper --non-interactive, flatpak --noninteractive ve kullanıcı-içi npm sudo kaldırma."""
    monkeypatch.setattr("distronomad.sysutil.is_root", lambda: False)
    monkeypatch.setattr("distronomad.sysutil.detect_privilege_tool", lambda: "sudo")

    z_cmd = _harden_pm_install_cmd("zypper", ["sudo", "zypper", "install", "-y", "--", "git"])
    assert "--non-interactive" in z_cmd

    f_cmd = _harden_pm_install_cmd("flatpak", ["flatpak", "install", "-y", "flathub", "--", "org.videolan.VLC"])
    assert "--noninteractive" in f_cmd

    fake_home = tmp_path / "userhome"
    nvm_npm = fake_home / ".nvm" / "bin" / "npm"
    nvm_npm.parent.mkdir(parents=True)
    nvm_npm.write_text("#!/bin/sh\n")
    monkeypatch.setattr("distronomad.restore.Path.home", lambda: fake_home)
    monkeypatch.setattr("distronomad.restore.shutil.which", lambda name: str(nvm_npm) if name == "npm" else None)
    n_cmd = _harden_pm_install_cmd("npm", ["sudo", "npm", "install", "-g", "--", "typescript"])
    assert n_cmd[0] == "npm"


def test_immutable_system_detection(tmp_path):
    """OSTree, NixOS ve transactional sistemler doğru tespit edilmelidir."""
    r1 = tmp_path / "ostree_root"
    (r1 / "run").mkdir(parents=True)
    (r1 / "run" / "ostree-booted").write_text("")
    assert detect_immutable_system(r1) == "ostree"

    r2 = tmp_path / "nix_root"
    (r2 / "etc").mkdir(parents=True)
    (r2 / "etc" / "NIXOS").write_text("")
    assert detect_immutable_system(r2) == "nixos"

    r3 = tmp_path / "normal_root"
    r3.mkdir()
    assert detect_immutable_system(r3) is None


# ---------------------------------------------------------------------------
# Katman 3: Çekirdek Başlıkları, Sürücü Güvenliği ve Hibrit GPU
# ---------------------------------------------------------------------------

def test_debian13_single_hyphen_header_metapackage():
    """Debian 13+ / Pardus 25 tek tireli çekirdek sürümü için başlık üst paketi üretilmelidir."""
    assert drivers._debian_header_metapackage("6.12.118+deb13-amd64") == "linux-headers-amd64"
    assert drivers._debian_header_metapackage("6.12.118+deb13-rt-amd64") == "linux-headers-rt-amd64"
    assert drivers._debian_header_metapackage("6.12.118+deb13-cloud-arm64") == "linux-headers-cloud-arm64"
    assert drivers._debian_header_metapackage("6.1.0-18-amd64") == "linux-headers-amd64"
    assert drivers._debian_header_metapackage("6.8.0-45-generic") == "linux-headers-generic"
    assert drivers._debian_header_metapackage("6.12.10") is None
    assert drivers._debian_header_metapackage("6.12.10-123") is None


def test_nvidia_open_module_and_sig_enforce_false_handling(tmp_path, monkeypatch):
    """nvidia-current-open modülü tanınmalı ve lockdown'suz çekirdekte sig_enforce=N bloklamamalıdır."""
    assert "nvidia-current-open" in drivers.driver_module_names("nvidia-driver")

    sig_f = tmp_path / "sig_enforce"
    sig_f.write_text("N\n", encoding="utf-8")
    monkeypatch.setattr(drivers, "SIG_ENFORCE_FILE", sig_f)
    monkeypatch.setattr(drivers, "LOCKDOWN_FILE", tmp_path / "nonexistent_lockdown")

    # Secure Boot okunamadı ama lockdown LSM yok ve sig_enforce=N -> False
    assert drivers.unsigned_modules_blocked(None) is False
    # Secure Boot açık olarak tespit edildiyse temkinli kalıp True döndür
    assert drivers.unsigned_modules_blocked(True) is True


def test_nvidia_generation_and_hybrid_gpu_recommendations(monkeypatch):
    """Blackwell RTX 50xx açık modül, legacy Kepler Mesa, hibrit GPU ise hem NVIDIA hem iGPU önermelidir."""
    assert classify_nvidia_generation(["NVIDIA GeForce RTX 5080"]) == "blackwell"
    assert classify_nvidia_generation(["NVIDIA GeForce GTX 660"]) == "legacy"
    assert classify_nvidia_generation(["NVIDIA GeForce GTX 750 Ti"]) == "modern"
    assert classify_nvidia_generation(["NVIDIA GeForce RTX 4060"]) == "modern"

    # Hibrit Intel + NVIDIA RTX 5070 taraması
    lspci_out = (
        "00:02.0 VGA compatible controller: Intel Corporation Iris Xe Graphics\n"
        "01:00.0 3D controller: NVIDIA Corporation GeForce RTX 5070\n"
    )

    def fake_run(cmd, *args, **kwargs):
        if cmd[0] == "lspci":
            return subprocess.CompletedProcess(cmd, 0, stdout=lspci_out, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("distronomad.hardware.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("distronomad.hardware.subprocess.run", fake_run)

    prof = scan_hardware_profile()
    assert prof.gpu_vendor == "hybrid"
    assert "nvidia-open-dkms" in prof.recommended_packages["arch"]
    assert "vulkan-intel" in prof.recommended_packages["arch"]
    assert "mesa-vulkan-drivers" in prof.recommended_packages["debian"]
    assert "nvidia-open-kernel-dkms" in prof.recommended_packages["debian"]


# ---------------------------------------------------------------------------
# Katman 4: Konfigürasyon Güvenliği, SELinux ve restore.sh
# ---------------------------------------------------------------------------

def test_scan_configs_excludes_distronomad_and_dconf_and_includes_kxmlgui6(tmp_path):
    """~/.config/distronomad ve ikili ~/.config/dconf taranmamalı; Plasma 6 kxmlgui6 taranmalıdır."""
    home = tmp_path / "home"
    (home / ".config" / "distronomad").mkdir(parents=True)
    (home / ".config" / "dconf").mkdir(parents=True)
    (home / ".config" / "nvim").mkdir(parents=True)
    (home / ".local" / "share" / "kxmlgui6").mkdir(parents=True)

    scanner = SystemScanner(home_dir=str(home))
    cfgs = scanner.scan_configs()
    rel_paths = {c.rel_path for c in cfgs}

    assert ".config/distronomad" not in rel_paths
    assert ".config/dconf" not in rel_paths
    assert ".config/nvim" in rel_paths
    assert ".local/share/kxmlgui6" in rel_paths


def test_cross_distro_sensitive_configs_and_selinux_relabel(tmp_path, monkeypatch):
    """Çapraz dağıtım hassas ayarları tanınmalı ve SELinux enforcing ortamında restorecon çalışmalıdır."""
    assert is_cross_distro_sensitive_config(".config/pipewire") is True
    assert is_cross_distro_sensitive_config(".config/systemd/user") is True
    assert is_cross_distro_sensitive_config(".config/nvim") is False
    assert is_cross_distro_shell_config(".bashrc") is True
    assert is_cross_distro_shell_config(".config/nvim") is False

    backup_dir = tmp_path / "bak"
    (backup_dir / "configs" / ".config" / "nvim").mkdir(parents=True)
    (backup_dir / "configs" / ".config" / "nvim" / "init.lua").write_text("-- ok\n", encoding="utf-8")
    manifest_data = {
        "created_at": "2026-10-20T00:00:00",
        "version": "1.0.0",
        "system_info": {"distro_id": "arch", "distro_name": "Arch", "home_dir": "/home/olduser"},
        "packages": [],
        "configs": [{
            "id": "c_nvim",
            "name": "nvim",
            "category": "Editör",
            "source_path": "/home/olduser/.config/nvim",
            "rel_path": ".config/nvim",
            "is_selected": True,
        }],
        "custom_paths": [],
    }
    (backup_dir / "manifest.json").write_text(json.dumps(manifest_data), encoding="utf-8")

    target_home = tmp_path / "newuser"
    target_home.mkdir()
    restorecon_calls = []

    def fake_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "restorecon":
            restorecon_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("distronomad.restore.is_selinux_enforcing", lambda: True)
    monkeypatch.setattr("distronomad.restore.which_system_tool", lambda name, **kw: "/sbin/restorecon" if name == "restorecon" else None)
    monkeypatch.setattr("distronomad.restore.subprocess.run", fake_run)

    engine = RestoreEngine(backup_path=backup_dir, transaction_dir=tmp_path / "tx")
    manifest = engine.load_manifest()
    opts = RestoreOptions(
        target_home=str(target_home),
        selected_configs=manifest.configs,
        install_packages=False,
        restore_system_state=False,
    )
    res = engine.execute_restore(opts)

    assert len(restorecon_calls) == 1
    assert restorecon_calls[0][:3] == ["restorecon", "-RF", "--"]
    # Kullanıcı adı değişimi uyarısı (olduser -> newuser)
    assert any("olduser" in w for w in res["warnings"])


def test_standalone_restore_script_syntax_and_alpine_apk_doas(tmp_path):
    """restore.sh bash -n ile geçmeli ve Alpine apk + doas desteğini çalıştırmalıdır."""
    script_text = generate_standalone_restore_script()
    script_file = tmp_path / "restore.sh"
    script_file.write_text(script_text, encoding="utf-8")
    script_file.chmod(0o755)

    syn = subprocess.run(["bash", "-n", str(script_file)], capture_output=True, text=True)
    assert syn.returncode == 0, syn.stderr

    # İzole sahte apk + doas ortamı (sudo yok!)
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    sys_bin = tmp_path / "sys_bin"
    sys_bin.mkdir()
    import shutil as _shutil
    for util in ["bash", "sh", "grep", "cat", "echo", "mkdir", "cp", "rm", "date", "find", "dirname", "sed", "tr", "id", "stat"]:
        p = _shutil.which(util)
        if p:
            (sys_bin / util).symlink_to(p)

    apk_log = tmp_path / "apk.log"
    (fake_bin / "doas").write_text("#!/bin/sh\nexec \"$@\"\n", encoding="utf-8")
    (fake_bin / "doas").chmod(0o755)
    (fake_bin / "apk").write_text(f"#!/bin/sh\necho \"APK: $*\" >> \"{apk_log}\"\nexit 0\n", encoding="utf-8")
    (fake_bin / "apk").chmod(0o755)

    pkg_dir = tmp_path / "packages"
    pkg_dir.mkdir()
    (pkg_dir / "system_packages.txt").write_text("curl\ngit\n", encoding="utf-8")

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{sys_bin}"
    proc = subprocess.run(
        [str(script_file), "--packages-only", "--lang", "en", "--target-home", str(tmp_path / "home")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "APK: add -- curl git" in apk_log.read_text(encoding="utf-8")


def test_which_system_tool_handles_single_arg_mock():
    """which_system_tool tek argümanlı sahte shutil.which fonksiyonlarıyla TypeError üretmeden çalışmalıdır."""
    assert which_system_tool("mokutil", which_func=lambda name: None) is None
    assert which_system_tool("mokutil", which_func=lambda name: "/usr/sbin/mokutil" if name == "mokutil" else None) == "/usr/sbin/mokutil"


@pytest.mark.asyncio
async def test_tui_cross_distro_unselects_sensitive_configs_and_handles_var_home(tmp_path):
    """TUI farklı dağıtım ailesinde .bashrc'yi seçimsiz bırakmalı ve /var/home eşdeğerliğini ev içi saymalıdır."""
    from textual.widgets import Checkbox
    from distronomad.ui.app import DistroNomadApp

    backup_dir = tmp_path / "cross_backup"
    backup_dir.mkdir()
    manifest = BackupManifest(
        created_at="2026-10-20T00:00:00",
        version="1.0.0",
        system_info=SystemInfo(
            distro_id="fedora",
            distro_like="fedora",
            distro_name="Fedora Silverblue",
            home_dir="/home/demo",
            available_package_managers=["dnf"],
        ),
        packages=[],
        configs=[
            ConfigItem(id="c_pw", name="pipewire", category="Ses", source_path="/home/demo/.config/pipewire", rel_path=".config/pipewire"),
            ConfigItem(id="c_bash", name=".bashrc", category="Kabuk", source_path="/home/demo/.bashrc", rel_path=".bashrc"),
            ConfigItem(id="c_nvim", name="nvim", category="Editör", source_path="/home/demo/.config/nvim", rel_path=".config/nvim"),
        ],
        custom_paths=[
            CustomPathItem(path="/var/home/demo/Documents", label="Documents", is_dir=True),
        ],
        archive_format="dir",
    )
    (backup_dir / "manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")

    app = DistroNomadApp(home_dir=str(tmp_path / "target_home"))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.system_info = SystemInfo(
            distro_id="debian",
            distro_like="debian",
            distro_name="Debian",
            home_dir=str(tmp_path / "target_home"),
            available_package_managers=["apt"],
        )
        app._inspect_restore_with_password(backup_dir, None)
        await pilot.pause()

        by_rel = {c.rel_path: c.is_selected for c in app.restore_manifest_configs}
        assert by_rel[".config/pipewire"] is False
        assert by_rel[".bashrc"] is True
        assert by_rel[".config/nvim"] is True
        # /var/home/demo/Documents, source_home=/home/demo ile eşdeğer olduğundan ev dışı (external) sayılmamalı
        chk_ext = app.query_one("#chk-allow-external-paths", Checkbox)
        assert chk_ext.disabled is True

