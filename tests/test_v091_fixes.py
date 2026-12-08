"""
DistroNomad 0.9.1 düzeltmeleri için regresyon testleri.
Test verileri uydurmadır; gerçek bir sistemden alınmış hiçbir veri içermez.
"""

from __future__ import annotations

import errno
import os
import tarfile
from pathlib import Path

import pytest

from distronomad.models import SystemInfo, CustomPathItem
from distronomad.backup import BackupEngine, Fat32LimitError
from distronomad.archive import open_archive_stream
from distronomad import crypto


def _sysinfo(home: Path) -> SystemInfo:
    return SystemInfo(
        distro_id="arch",
        distro_like="arch",
        distro_name="Arch Linux",
        distro_version="rolling",
        kernel_version="6.1.0",
        hostname="ornek-makine",
        username="ornekkullanici",
        home_dir=str(home),
    )


def _read_member(archive: Path, password: str, member_name: str) -> bytes:
    with open_archive_stream(archive, password=password) as stream:
        with tarfile.open(fileobj=stream, mode="r|*") as tar:
            for member in tar:
                if member.name == member_name:
                    f = tar.extractfile(member)
                    return f.read() if f else b""
    raise AssertionError(f"{member_name} arşivde yok")


# ============================================================================
# 1. Şifreli yedekte düz metin hedef diske (ör. USB) hiç yazılmamalı
# ============================================================================

MARKER = b"DUZ-METIN-ISARETI-7f3a91c2"


def _make_secret_home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    secret = home / "notlar.txt"
    secret.write_bytes(MARKER * 8)
    return home, secret


def test_sifreli_yedek_hedef_diske_duz_metin_yazmaz(tmp_path):
    home, secret = _make_secret_home(tmp_path)
    usb = tmp_path / "usb"
    usb.mkdir()
    leaks: list[str] = []

    def snapshot(update):
        # Her ilerleme bildiriminde hedef dizindeki tüm dosyalar düz metin için taranır
        for p in usb.rglob("*"):
            if p.is_file() and MARKER in p.read_bytes():
                leaks.append(f"{update.phase}:{p.relative_to(usb)}")

    # Sıkıştırmasız tar: düz metin ara dosyası olsaydı işaret baytları birebir görünürdü
    engine = BackupEngine(
        system_info=_sysinfo(home),
        packages=[],
        configs=[],
        custom_paths=[CustomPathItem(path=str(secret), is_dir=False, is_selected=True)],
        output_path=usb / "yedek",
        archive_format="tar",
        password="Ornek-Parola-123",
        progress_callback=snapshot,
    )
    final = engine.run()

    assert leaks == []
    # Hedefte yalnızca son şifreli arşiv kalır (meta veya ara dosya yok)
    assert sorted(p.name for p in usb.iterdir()) == [final.name]
    assert final.read_bytes().startswith(crypto.OPENSSL_SALTED_MAGIC)
    assert MARKER not in final.read_bytes()
    # İçerik bozulmadan geri okunur ve önbellekte geçici dosya kalmaz
    assert _read_member(final, "Ornek-Parola-123", "custom/home/notlar.txt") == MARKER * 8
    cache_tmp = Path(os.environ["XDG_CACHE_HOME"]) / "distronomad" / "tmp"
    assert not cache_tmp.exists() or list(cache_tmp.iterdir()) == []


@pytest.mark.parametrize("archive_format", ["tar.zst", "tar.gz"])
def test_sifreli_yedek_sikistirmali_bicimlerde_geri_okunur(tmp_path, archive_format):
    home, secret = _make_secret_home(tmp_path)
    usb = tmp_path / "usb"
    usb.mkdir()
    final = BackupEngine(
        system_info=_sysinfo(home),
        packages=[],
        configs=[],
        custom_paths=[CustomPathItem(path=str(secret), is_dir=False, is_selected=True)],
        output_path=usb / "yedek",
        archive_format=archive_format,
        password="Ornek-Parola-123",
    ).run()
    assert final.name.endswith(f".{archive_format}.enc")
    assert sorted(p.name for p in usb.iterdir()) == [final.name]
    assert _read_member(final, "Ornek-Parola-123", "custom/home/notlar.txt") == MARKER * 8
    # Akışla şifrelenen dosya, dosyadan şifrelenenle aynı biçimdedir: decrypt_archive de açar
    dec = tmp_path / "acik.bin"
    crypto.decrypt_archive(final, dec, "Ornek-Parola-123")
    assert dec.stat().st_size > 0


def test_sifreli_yedekte_hedef_disk_dolunca_fat32_hatasi_ve_ara_dosya_kalmaz(tmp_path, monkeypatch):
    home, secret = _make_secret_home(tmp_path)
    usb = tmp_path / "usb"
    usb.mkdir()

    def fail_write(self, chunk):
        raise OSError(errno.EFBIG, "File too large")

    monkeypatch.setattr(crypto.EncryptedArchiveWriter, "_write_out", fail_write)
    engine = BackupEngine(
        system_info=_sysinfo(home),
        packages=[],
        configs=[],
        custom_paths=[CustomPathItem(path=str(secret), is_dir=False, is_selected=True)],
        output_path=usb / "yedek",
        archive_format="tar.zst",
        password="Ornek-Parola-123",
        force=True,
    )
    with pytest.raises(Fat32LimitError):
        engine.run()
    assert list(usb.iterdir()) == []


def test_sifreleyici_akis_parolayi_argv_icinde_gecirmez(tmp_path, monkeypatch):
    import subprocess as sp
    captured = []
    real_popen = sp.Popen

    def spy_popen(cmd, *args, **kwargs):
        captured.append([str(c) for c in cmd])
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(crypto.subprocess, "Popen", spy_popen)
    import gzip
    pwd = "Cok-Gizli-Parola-998877"
    payload = gzip.compress(b"ornek icerik " * 1000)
    out = tmp_path / "veri.gz.enc"
    with crypto.EncryptedArchiveWriter(out, pwd) as w:
        w.write(payload)
    assert captured and all(pwd not in arg for cmd in captured for arg in cmd)
    dec = tmp_path / "veri.gz"
    crypto.decrypt_archive(out, dec, pwd)
    assert dec.read_bytes() == payload


# ============================================================================
# 2. restore.sh: ev dışı yol onay sorusu, döngünün dosya listesini yanıt diye okumamalı
# ============================================================================

def test_restore_sh_ev_disi_yol_onayi_dosya_listesini_yutmaz(tmp_path):
    import subprocess
    from distronomad.standalone_script import generate_standalone_restore_script

    backup_dir = tmp_path / "yedek"
    backup_dir.mkdir()
    script = backup_dir / "restore.sh"
    script.write_text(generate_standalone_restore_script(), encoding="utf-8")

    target = tmp_path / "harici_hedef"
    target.mkdir()
    root_src = backup_dir / "custom" / "root" / str(target).lstrip("/")
    root_src.mkdir(parents=True)
    # Sonunda boşluk olan ad da doğru aktarılmalı
    names = ["a.conf", "b.conf", "c d.conf", "son-bosluk.conf "]
    for n in names:
        (root_src / n).write_text(f"icerik {n}", encoding="utf-8")

    home = tmp_path / "ev"
    home.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    # Menüde 3 (yalnızca özel dosyalar), ardından her ev dışı yol sorusuna "y"
    proc = subprocess.run(
        ["bash", str(script)], cwd=str(backup_dir), env=env,
        input="3\n" + "y\n" * 200, capture_output=True, text=True
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    for n in names:
        assert (target / n).read_text(encoding="utf-8") == f"icerik {n}", f"{n!r} geri yüklenmedi:\n{proc.stdout}"


# ============================================================================
# 3. openSUSE: zypper ile kullanıcının kurduğu paketler taranmalı
# ============================================================================

ZYPPER_TABLE = (
    "S  | Name            | Summary                 | Type\n"
    "---+-----------------+-------------------------+--------\n"
    "i+ | ornek-editor    | Ornek duzenleyici       | package\n"
    "i  | libornek1       | Ornek kutuphane         | package\n"
    "i+ | ornek-araclar   | Ornek arac takimi       | package\n"
    "v  | ornek-baska     | Baska surumu kurulu     | package\n"
)


def test_zypper_kullanicinin_kurdugu_paketleri_tarar(monkeypatch):
    from distronomad.discovery import SystemScanner

    calls = []

    def fake_run(self, cmd, manager, timeout=15, action_noun="paket"):
        calls.append(list(cmd))
        return ZYPPER_TABLE if cmd[0] == "zypper" else None

    monkeypatch.setattr(SystemScanner, "_run_scan_cmd", fake_run)
    res = SystemScanner().scan_installed_packages(pms_to_scan=["zypper"])

    # Yalnızca kullanıcının isteğiyle kurulanlar (i+); bağımlılıklar (i) ve diğer durumlar alınmaz
    assert [(p.name, p.manager) for p in res] == [("ornek-editor", "zypper"), ("ornek-araclar", "zypper")]
    assert all(p.is_selected for p in res)
    # Ağdan depo yenilemesi yapılmaz
    assert calls and calls[0][0] == "zypper" and "--no-refresh" in calls[0]


def test_zypper_paketleri_sistem_paket_listesine_yazilir(tmp_path):
    from distronomad.models import PackageItem

    home = tmp_path / "home"
    home.mkdir()
    engine = BackupEngine(
        system_info=_sysinfo(home),
        packages=[PackageItem(name="ornek-editor", manager="zypper", is_selected=True)],
        configs=[],
        custom_paths=[],
        output_path=tmp_path / "out",
        archive_format="dir",
    )
    out = tmp_path / "pkgs"
    out.mkdir()
    engine._write_package_lists(out)
    assert "ornek-editor" in (out / "system_packages.txt").read_text(encoding="utf-8")


# ============================================================================
# 4. İngilizce arayüz: sudo uyarısı ve çeviri dışında kalan metinler
# ============================================================================

def test_cli_ingilizce_modda_sudo_uyarisi_gosterilir(tmp_path, monkeypatch, capsys):
    from distronomad.cli import build_parser, cmd_restore
    from distronomad.models import BackupManifest
    from distronomad.i18n import t

    fake_backup = tmp_path / "backup.tar.zst"
    fake_backup.write_bytes(b"x")
    manifest = BackupManifest(
        created_at="2026-01-01", version="0.9.0",
        system_info=SystemInfo(distro_id="arch", home_dir=str(tmp_path))
    )

    def fake_execute(self, options, **kwargs):
        # Motor gerçek akıştaki gibi etkin dilde (burada İngilizce) etiket üretir
        return {
            "restored_configs": [], "restored_files": [], "installed_packages": [],
            "failed_packages": [f"pacman ({t('restore_sudo_failed_tag')})"],
            "untranslated_packages": [],
            "warnings": [t("restore_warn_sudo_no_terminal", pm="pacman")],
        }

    monkeypatch.setattr("distronomad.cli.RestoreEngine.load_manifest", lambda self, **kw: manifest)
    monkeypatch.setattr("distronomad.cli.RestoreEngine.execute_restore", fake_execute)
    monkeypatch.setattr("distronomad.cli.RestoreEngine.cleanup", lambda self: None)
    args = build_parser().parse_args(["restore", "--src", str(fake_backup), "--dry-run", "--lang", "en"])
    cmd_restore(args)
    out = capsys.readouterr().out
    assert "Privileges could not be obtained" in out


def test_asama_etiketleri_etkin_dilde_gosterilir():
    from distronomad.i18n import phase_label, set_current_language

    set_current_language("en", persist=False)
    assert phase_label("tarama") == "SCAN"
    assert phase_label("şifre_çözme") == "DECRYPT"
    assert phase_label("bilinmeyen") == "BILINMEYEN"
    set_current_language("tr", persist=False)
    assert phase_label("tarama") == "TARAMA"
    assert phase_label("analiz") == "ANALİZ"


def test_kodda_kullanilan_tum_asamalarin_cevirisi_var():
    import re
    import distronomad
    from distronomad.i18n import PHASE_LABEL_KEYS, TRANSLATIONS

    phases = set()
    for f in Path(distronomad.__file__).parent.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        phases |= set(re.findall(r'_notify\(\s*"([^"]+)"', text))
        phases |= set(re.findall(r'phase="([^"]+)"', text))
    assert "tarama" in phases and "geri_alma" in phases
    missing = phases - set(PHASE_LABEL_KEYS)
    assert not missing, f"Çevirisi olmayan aşamalar: {missing}"
    assert all(key in TRANSLATIONS for key in PHASE_LABEL_KEYS.values())


def test_cli_ilerleme_satiri_ingilizce_asama_etiketi_kullanir(tmp_path, monkeypatch, capsys):
    from distronomad.cli import build_parser, cmd_backup
    from distronomad.models import ProgressUpdate

    out_dir = tmp_path / "out"

    def fake_run(self):
        self.progress_callback(ProgressUpdate(phase="tarama", message="Scanning files..."))
        return out_dir

    monkeypatch.setattr(BackupEngine, "run", fake_run)
    args = build_parser().parse_args(["backup", "--dest", str(out_dir), "--format", "dir", "--force", "--lang", "en"])
    cmd_backup(args)
    out = capsys.readouterr().out
    assert "[SCAN] Scanning files..." in out
    assert "[TARAMA]" not in out


def test_tarayici_uyarilari_ve_eklenti_kategorisi_ingilizce(monkeypatch, caplog):
    import subprocess
    from distronomad.discovery import SystemScanner
    from distronomad.i18n import set_current_language

    set_current_language("en", persist=False)

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pacman", timeout=1)

    monkeypatch.setattr("distronomad.discovery.subprocess.run", boom)
    with caplog.at_level("WARNING"):
        assert SystemScanner()._run_scan_cmd(["pacman", "-Qet"], manager="pacman") is None
    assert "pacman package scan timed out" in caplog.text
    assert "zaman aşımı" not in caplog.text

    seen = []
    scanner = SystemScanner()
    monkeypatch.setattr(scanner, "_scan_vscode", lambda binary, manager, category: seen.append(category) or [])
    scanner.scan_installed_packages(pms_to_scan=["code", "codium"])
    assert sorted(seen) == ["VS Code Extension", "VSCodium Extension"]


def _write_incremental_dir_backup_without_base(path: Path, home: Path) -> None:
    import json
    from distronomad.models import BackupManifest

    path.mkdir()
    manifest = BackupManifest(
        created_at="2026-01-01T00:00:00", version="1.0.0", system_info=_sysinfo(home),
        archive_format="dir", backup_type="incremental", base_backup_name=""
    )
    (path / "manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")


def test_taban_adi_bos_artimli_yedek_mesajlari_ingilizce(tmp_path):
    from distronomad.i18n import set_current_language
    from distronomad.verify import verify_backup
    from distronomad.restore import RestoreEngine
    from distronomad.models import RestoreOptions

    home = tmp_path / "home"
    home.mkdir()
    backup = tmp_path / "artimli"
    _write_incremental_dir_backup_without_base(backup, home)
    set_current_language("en", persist=False)

    res = verify_backup(backup)
    assert res.error_message and "unspecified" in res.error_message
    assert "belirtilmemiş" not in res.error_message

    engine = RestoreEngine(backup_path=backup)
    with pytest.raises(FileNotFoundError) as exc:
        engine.execute_restore(
            RestoreOptions(target_home=str(home), dry_run=True, install_packages=False),
            target_system_info=_sysinfo(home)
        )
    engine.cleanup()
    assert "unspecified" in str(exc.value) and "belirtilmemiş" not in str(exc.value)


def test_dolu_hedef_dizin_hatasi_ingilizce(tmp_path):
    from distronomad.i18n import set_current_language

    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "dolu"
    target.mkdir()
    (target / "var.txt").write_text("x", encoding="utf-8")
    staging = tmp_path / "staging"
    staging.mkdir()
    engine = BackupEngine(
        system_info=_sysinfo(home), packages=[], configs=[], custom_paths=[],
        output_path=target, archive_format="dir"
    )
    set_current_language("en", persist=False)
    with pytest.raises(FileExistsError, match="already exists and is not empty"):
        engine._finalize_archive(staging)


# ============================================================================
# 5. Dizin izinleri (ör. ~/.ssh ve ~/.gnupg 0700) yedekten geri yüklemeye korunmalı
# ============================================================================

import stat as _stat


@pytest.fixture
def umask_022():
    # umask 077 olsaydı yeni dizinler zaten 0700 olurdu ve hata görünmezdi
    old = os.umask(0o022)
    yield
    os.umask(old)


def _mode(p: Path) -> int:
    return _stat.S_IMODE(p.stat().st_mode)


def _make_sensitive_home(home: Path):
    from distronomad.models import ConfigItem

    ssh = home / ".ssh"
    ssh.mkdir()
    os.chmod(ssh, 0o700)
    (ssh / "id_ornek").write_text("UYDURMA-ANAHTAR", encoding="utf-8")
    os.chmod(ssh / "id_ornek", 0o600)
    (ssh / "config").write_text("Host ornek\n", encoding="utf-8")
    os.chmod(ssh / "config", 0o644)
    gnupg = home / ".gnupg"
    gnupg.mkdir()
    os.chmod(gnupg, 0o700)
    pk = gnupg / "private-keys-v1.d"
    pk.mkdir()
    os.chmod(pk, 0o700)
    (pk / "ornek.key").write_text("UYDURMA", encoding="utf-8")
    os.chmod(pk / "ornek.key", 0o600)
    # Güvenlik ağına girmeyen sıradan bir dizin: izni olduğu gibi korunmalı
    app = home / ".config" / "ornek-uygulama"
    (app / "ozel").mkdir(parents=True)
    os.chmod(app / "ozel", 0o750)
    (app / "ozel" / "ayar.ini").write_text("a=1\n", encoding="utf-8")
    return [
        ConfigItem(id="ssh", name="SSH", category="Guvenlik", source_path=str(ssh), rel_path=".ssh", is_sensitive=True),
        ConfigItem(id="gnupg", name="GnuPG", category="Guvenlik", source_path=str(gnupg), rel_path=".gnupg", is_sensitive=True),
        ConfigItem(id="app", name="Ornek", category="Diger", source_path=str(app), rel_path=".config/ornek-uygulama"),
    ]


def _restore_configs(backup: Path, target: Path, configs) -> None:
    from distronomad.restore import RestoreEngine
    from distronomad.models import RestoreOptions

    engine = RestoreEngine(backup_path=backup)
    try:
        engine.execute_restore(
            RestoreOptions(target_home=str(target), selected_configs=configs, install_packages=False),
            target_system_info=_sysinfo(target)
        )
    finally:
        engine.cleanup()


def _archive_dir_modes(archive: Path) -> dict:
    modes = {}
    with open_archive_stream(archive) as stream:
        with tarfile.open(fileobj=stream, mode="r|*") as tar:
            for m in tar:
                if m.isdir():
                    modes[m.name] = m.mode & 0o777
    return modes


@pytest.mark.parametrize("archive_format", ["tar.zst", "dir"])
def test_yedek_dizin_izinlerini_kaydeder_ve_geri_yukleme_uygular(tmp_path, umask_022, archive_format):
    home = tmp_path / "home"
    home.mkdir()
    configs = _make_sensitive_home(home)
    final = BackupEngine(
        system_info=_sysinfo(home), packages=[], configs=configs, custom_paths=[],
        output_path=tmp_path / "yedek", archive_format=archive_format
    ).run()

    # Yedeğin kendisi dizin izinlerini taşır
    if archive_format == "dir":
        assert _mode(final / "configs" / ".ssh") == 0o700
        assert _mode(final / "configs" / ".gnupg" / "private-keys-v1.d") == 0o700
        assert _mode(final / "configs" / ".config" / "ornek-uygulama" / "ozel") == 0o750
    else:
        modes = _archive_dir_modes(final)
        assert modes.get("configs/.ssh") == 0o700
        assert modes.get("configs/.gnupg/private-keys-v1.d") == 0o700
        assert modes.get("configs/.config/ornek-uygulama/ozel") == 0o750

    target = tmp_path / "yeni_ev"
    target.mkdir()
    _restore_configs(final, target, configs)
    assert _mode(target / ".ssh") == 0o700
    assert _mode(target / ".gnupg") == 0o700
    assert _mode(target / ".gnupg" / "private-keys-v1.d") == 0o700
    assert _mode(target / ".ssh" / "id_ornek") == 0o600
    assert _mode(target / ".config" / "ornek-uygulama" / "ozel") == 0o750


def test_eski_yedekte_bozuk_izinler_geri_yuklemede_duzeltilir(tmp_path, umask_022):
    home = tmp_path / "home"
    home.mkdir()
    configs = _make_sensitive_home(home)
    final = BackupEngine(
        system_info=_sysinfo(home), packages=[], configs=configs, custom_paths=[],
        output_path=tmp_path / "yedek", archive_format="dir"
    ).run()
    # Eski sürümlerin ürettiği yedek gibi: dizinler 0755, anahtar herkesçe okunur
    os.chmod(final / "configs" / ".ssh", 0o755)
    os.chmod(final / "configs" / ".ssh" / "id_ornek", 0o644)
    os.chmod(final / "configs" / ".gnupg", 0o755)

    target = tmp_path / "yeni_ev"
    target.mkdir()
    _restore_configs(final, target, configs)
    assert _mode(target / ".ssh") == 0o700
    assert _mode(target / ".ssh" / "id_ornek") == 0o600
    assert _mode(target / ".gnupg") == 0o700
    # Güvenlik ağı yalnızca kimlik bilgisi dizinlerine uygulanır
    assert _mode(target / ".config" / "ornek-uygulama" / "ozel") == 0o750


def test_restore_sh_dizin_izinlerini_uygular_ve_hassas_dizinleri_korur(tmp_path, umask_022):
    import subprocess

    home = tmp_path / "home"
    home.mkdir()
    configs = _make_sensitive_home(home)
    final = BackupEngine(
        system_info=_sysinfo(home), packages=[], configs=configs, custom_paths=[],
        output_path=tmp_path / "yedek", archive_format="dir"
    ).run()
    os.chmod(final / "configs" / ".ssh" / "id_ornek", 0o644)  # güvenlik ağı da sınansın

    target = tmp_path / "yeni_ev"
    target.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    proc = subprocess.run(
        ["bash", str(final / "restore.sh"), "--configs-only", "--target-home", str(target)],
        cwd=str(final), env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert _mode(target / ".ssh") == 0o700
    assert _mode(target / ".gnupg" / "private-keys-v1.d") == 0o700
    assert _mode(target / ".ssh" / "id_ornek") == 0o600
    assert _mode(target / ".config" / "ornek-uygulama" / "ozel") == 0o750


def test_yedege_ekleme_dizin_izinlerini_kaydeder(tmp_path, umask_022):
    home = tmp_path / "home"
    home.mkdir()
    configs = _make_sensitive_home(home)
    note = home / "not.txt"
    note.write_text("ornek", encoding="utf-8")
    base = BackupEngine(
        system_info=_sysinfo(home), packages=[], configs=[],
        custom_paths=[CustomPathItem(path=str(note), is_dir=False, is_selected=True)],
        output_path=tmp_path / "yedek", archive_format="tar.zst"
    ).run()
    appended = BackupEngine(
        system_info=_sysinfo(home), packages=[], configs=configs, custom_paths=[],
        output_path=base, archive_format="tar.zst", backup_mode="append"
    ).run()
    modes = _archive_dir_modes(appended)
    assert modes.get("configs/.ssh") == 0o700
    assert modes.get("configs/.gnupg/private-keys-v1.d") == 0o700
    assert modes.get("configs/.config/ornek-uygulama/ozel") == 0o750


def test_salt_okunur_kaynak_dizin_gecici_dizinleri_silinemez_yapmaz(tmp_path, umask_022):
    from distronomad.restore import RestoreEngine
    from distronomad.models import RestoreOptions

    home = tmp_path / "home"
    home.mkdir()
    projects = home / "projeler"
    ro = projects / "modcache" / "ornek@v1"
    ro.mkdir(parents=True)
    (ro / "kaynak.txt").write_text("veri", encoding="utf-8")
    os.chmod(ro, 0o555)  # Go modül önbelleği gibi salt okunur dizin
    try:
        cp = CustomPathItem(path=str(projects), is_dir=True, is_selected=True)
        final = BackupEngine(
            system_info=_sysinfo(home), packages=[], configs=[], custom_paths=[cp],
            output_path=tmp_path / "yedek", archive_format="tar.zst"
        ).run()
        # Grup/diğer bitleri korunur, sahibin yazma izni açık tutulur
        assert _archive_dir_modes(final).get("custom/home/projeler/modcache/ornek@v1") == 0o755

        target = tmp_path / "yeni_ev"
        target.mkdir()
        engine = RestoreEngine(backup_path=final)
        try:
            engine.execute_restore(
                RestoreOptions(target_home=str(target), selected_custom_paths=[cp], install_packages=False),
                target_system_info=_sysinfo(target)
            )
        finally:
            engine.cleanup()
        assert (target / "projeler" / "modcache" / "ornek@v1" / "kaynak.txt").read_text(encoding="utf-8") == "veri"
        cache_tmp = Path(os.environ["XDG_CACHE_HOME"]) / "distronomad" / "tmp"
        assert not cache_tmp.exists() or list(cache_tmp.iterdir()) == []
    finally:
        os.chmod(ro, 0o755)


# ============================================================================
# 6. Yanlış parola geçerli dolgu üretse de (~1/256) "hatalı parola" denmeli
# ============================================================================

def _encrypted_garbage(tmp_path: Path, name: str, password: str) -> Path:
    # Yanlış parolanın geçerli dolgu ürettiği durumun birebir karşılığı: openssl hata vermeden çözer ama
    # çıkan baytlar arşiv değildir. Kalıcı ve belirlenimci olarak üretmek için arşiv olmayan veri şifrelenir.
    raw = tmp_path / "rastgele.bin"
    raw.write_bytes(bytes((i * 37 + 11) % 256 for i in range(4096)))
    return crypto.encrypt_archive(raw, tmp_path / name, password)


def test_gecerli_dolgulu_yanlis_parola_akista_hatali_parola_der(tmp_path):
    from distronomad.i18n import t

    enc = _encrypted_garbage(tmp_path, "yedek.tar.zst.enc", "Parola-1")
    with pytest.raises(ValueError, match=t("archive_err_bad_password_or_corrupt")):
        with open_archive_stream(enc, password="Parola-1") as stream:
            stream.read(1)


def test_gecerli_dolgulu_yanlis_parola_dogrulamada_ve_dosya_cozmede_hatali_parola_der(tmp_path):
    from distronomad.verify import verify_backup

    enc = _encrypted_garbage(tmp_path, "yedek.tar.zst.enc", "Parola-1")
    res = verify_backup(enc, password="Parola-1")
    assert res.is_valid is False
    assert res.error_message and "Hatalı parola" in res.error_message

    out = tmp_path / "cozulen.bin"
    with pytest.raises(ValueError):
        crypto.decrypt_archive(enc, out, "Parola-1")
    assert not out.exists()


def test_sifreli_duz_tar_imzasi_dogru_taninir(tmp_path):
    home, secret = _make_secret_home(tmp_path)
    final = BackupEngine(
        system_info=_sysinfo(home), packages=[], configs=[],
        custom_paths=[CustomPathItem(path=str(secret), is_dir=False, is_selected=True)],
        output_path=tmp_path / "yedek", archive_format="tar", password="Parola-1"
    ).run()
    dec = tmp_path / "cozulen.tar"
    crypto.decrypt_archive(final, dec, "Parola-1")
    assert tarfile.is_tarfile(dec)
    assert _read_member(final, "Parola-1", "custom/home/notlar.txt") == MARKER * 8


# ============================================================================
# 7. Sürüm tek kaynaktan (distronomad/__init__.py) gelmeli
# ============================================================================

def test_surum_tek_kaynaktan_gelir():
    import re
    import distronomad
    from distronomad import __version__
    from distronomad.i18n import HELP_MARKDOWN_TR, HELP_MARKDOWN_EN

    pkg_dir = Path(distronomad.__file__).parent
    pyproject = (pkg_dir.parent / "pyproject.toml").read_text(encoding="utf-8")
    project_section = pyproject.split("[project]", 1)[1].split("\n[", 1)[0]
    assert re.search(r'^dynamic\s*=\s*\["version"\]', project_section, re.M)
    assert not re.search(r"^version\s*=", project_section, re.M), "Sürüm pyproject.toml içinde elle yazılmamalı"
    assert re.search(r'^version\s*=\s*\{\s*attr\s*=\s*"distronomad\.__version__"\s*\}', pyproject, re.M)

    assert f"(Sürüm {__version__})" in HELP_MARKDOWN_TR
    assert f"(Version {__version__})" in HELP_MARKDOWN_EN
    # Paket kaynağında sürüm başka bir yerde elle tekrarlanmaz
    for f in pkg_dir.rglob("*.py"):
        if f.name == "__init__.py" and f.parent == pkg_dir:
            continue
        assert __version__ not in f.read_text(encoding="utf-8"), f"Sürüm elle yazılmış: {f.name}"


# ============================================================================
# 8. Aynı geri yükleme iki işlem günlüğü dosyası üzerinden ikinci kez geri alınamamalı
# ============================================================================

def _restore_one_config(tmp_path: Path):
    import json
    from distronomad.models import BackupManifest, ConfigItem, RestoreOptions
    from distronomad.restore import RestoreEngine

    backup_dir = tmp_path / "backup"
    conf_dir = backup_dir / "configs" / ".config" / "ornekapp"
    conf_dir.mkdir(parents=True)
    (conf_dir / "app.conf").write_text("YEDEKTEN", encoding="utf-8")
    home = tmp_path / "ev"
    home.mkdir()
    manifest = BackupManifest(
        created_at="2026-01-01", version="1.0.0", system_info=SystemInfo(home_dir=str(home)),
        configs=[ConfigItem(id="ornekapp", name="ornekapp", category="Diger", source_path="",
                            rel_path=".config/ornekapp/app.conf", is_directory=False)],
        archive_format="dir"
    )
    (backup_dir / "manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
    engine = RestoreEngine(backup_path=backup_dir)
    res = engine.execute_restore(RestoreOptions(target_home=str(home), selected_configs=manifest.configs, install_packages=False))
    engine.cleanup()
    return home, Path(res["transaction_file"])


@pytest.mark.parametrize("first", ["last_restore", "zaman_damgali"])
def test_ayni_geri_yukleme_diger_gunluk_dosyasiyla_ikinci_kez_geri_alinamaz(tmp_path, first):
    from distronomad.restore import rollback_restore

    home, tx_file = _restore_one_config(tmp_path)
    last_tx = tx_file.parent / "last_restore.json"
    assert tx_file != last_tx and last_tx.exists()
    conf = home / ".config" / "ornekapp" / "app.conf"
    assert conf.exists()

    first_tx, second_tx = (last_tx, tx_file) if first == "last_restore" else (tx_file, last_tx)
    assert rollback_restore(transaction_file=first_tx)["success"] is True
    assert not conf.exists()

    # Kullanıcı ilk geri almadan sonra aynı yolda yeni bir dosya oluşturur: ikinci geri alma onu silmemeli
    conf.write_text("KULLANICININ YENI DOSYASI", encoding="utf-8")
    with pytest.raises(RuntimeError):
        rollback_restore(transaction_file=second_tx)
    assert conf.read_text(encoding="utf-8") == "KULLANICININ YENI DOSYASI"


def test_eski_surumun_tek_dosyaya_yazdigi_geri_alma_isareti_de_taninir(tmp_path):
    import json
    from distronomad.restore import rollback_restore

    home, tx_file = _restore_one_config(tmp_path)
    last_tx = tx_file.parent / "last_restore.json"
    data = json.loads(last_tx.read_text(encoding="utf-8"))
    data["rolled_back_at"] = "2026-11-20T10:00:00"
    last_tx.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(RuntimeError):
        rollback_restore(transaction_file=tx_file)
    assert (home / ".config" / "ornekapp" / "app.conf").exists()
