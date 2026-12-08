"""
DistroNomad - Geri Yükleme Motoru (Restore Engine).
"""

import os
import errno
import shutil
import stat
import tarfile
import json
import subprocess
import tempfile
import re
import threading
import time
from pathlib import Path
from typing import Callable, Optional, List, Dict, Tuple, Any, Union
from datetime import datetime
import logging

logger = logging.getLogger(__name__)

from distronomad.models import (
    SystemInfo,
    PackageItem,
    BackupManifest,
    RestoreOptions,
    ProgressUpdate,
    format_bytes,
)
from distronomad.packagemap import (
    detect_distro_family,
    translate_package,
    get_install_command,
    is_valid_package_name,
    is_distro_specific_system_package,
    get_flatpak_id,
)
from distronomad.sysutil import (
    adapt_privilege_cmd,
    clean_subprocess_env,
    detect_immutable_system,
    detect_privilege_tool,
    is_root,
    is_selinux_enforcing,
    which_system_tool,
)
from distronomad.archive import (
    RUNTIME_SOCKET_NAMES,
    tar_extract_filter,
    safe_tar_extract,
    extract_tar_archive,
)
from distronomad.crypto import decrypt_archive, is_encrypted_file
from distronomad.backup import read_manifest_from_backup, safe_copytree
from distronomad.hardware import scan_hardware_profile
from distronomad import drivers
from distronomad.i18n import t


_RUNTIME_SOCKET_NAMES = RUNTIME_SOCKET_NAMES
_tar_extract_filter = tar_extract_filter
_safe_tar_extract = safe_tar_extract


_SUDO_AUTH_FAILURE_MARKERS = (
    "a password is required",
    "a terminal is required",
    "no tty present",
    "incorrect password attempt",
    "authentication failure",
    "is not in the sudoers file",
    "may not run sudo",
)


def _is_sudo_auth_failure(stderr_text: Optional[str]) -> bool:
    """Komut çıktısının sudo yetki/parola hatasına işaret edip etmediğini döndürür."""
    low = (stderr_text or "").lower()
    return any(marker in low for marker in _SUDO_AUTH_FAILURE_MARKERS)


# Geri yüklemenin geçici çalışma dizinleri. /tmp birçok dağıtımda (Debian 13 / Pardus 25, Fedora, Arch) RAM'de tutulan
# ve belleğin yarısıyla sınırlı bir tmpfs'tir; büyük bir yedek orada açılırken yer biter. Bu yüzden arşivler önce ev
# dizininin diskindeki önbellek dizininde açılır.
_WORK_DIR_PREFIXES = ("distronomad_restore_", "distronomad_merged_", "distronomad_chain_dec_")
_STALE_WORK_DIR_SECONDS = 24 * 3600
_SPACE_MARGIN_BYTES = 64 * 1024 * 1024


# Kimlik bilgisi dizinleri: ssh ve gpg grup/diğer kullanıcı erişimine izin vermez. Eski yedeklerden veya önceden yanlış
# izinle oluşmuş dizinlerden gelen izinler, geri yükleme bu dizinlere dokunduysa yalnızca sahibine açık hâle getirilir.
SENSITIVE_HOME_DIRS = (".ssh", ".gnupg", ".password-store", ".local/share/keyrings", ".local/share/kwalletd", ".pki")

# Farklı dağıtım aileleri arasında doğrudan taşındığında ses, ekran veya kullanıcı servisi bozulmasına yol açabilen ayarlar
CROSS_DISTRO_SENSITIVE_CONFIGS = frozenset({
    ".config/pipewire",
    ".config/wireplumber",
    ".config/pulse",
    ".config/systemd",
    ".config/monitors.xml",
    ".config/user-dirs.dirs",
    ".local/share/kscreen",
})

# Farklı dağıtım aileleri arasında kaynak dağıtıma özgü yol/komut içerebilen kabuk başlangıç dosyaları (uyarılır)
CROSS_DISTRO_SHELL_CONFIGS = frozenset({
    ".bashrc",
    ".bash_profile",
    ".profile",
    ".zshrc",
    ".zshenv",
    ".zprofile",
    ".config/fish",
})

# Dağıtım aileleri arasında sık değişen sistem grubu eşleştirmeleri (kullanıcı bilgilendirmesi için)
CROSS_DISTRO_GROUP_HINTS = {
    "wheel": "sudo",
    "sudo": "wheel",
    "uucp": "dialout",
    "dialout": "uucp",
    "network": "netdev",
    "netdev": "network",
}


def _normalize_rel_config_path(rel_path: str) -> str:
    norm = (rel_path or "").replace("\\", "/").rstrip("/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def is_cross_distro_sensitive_config(rel_path: str) -> bool:
    """Verilen göreli ayar yolunun çapraz dağıtım geçişlerinde ses/ekran/servis açısından hassas olup olmadığını döndürür."""
    norm = _normalize_rel_config_path(rel_path)
    if not norm:
        return False
    if norm in CROSS_DISTRO_SENSITIVE_CONFIGS:
        return True
    return any(norm.startswith(prefix + "/") for prefix in CROSS_DISTRO_SENSITIVE_CONFIGS)


def is_cross_distro_shell_config(rel_path: str) -> bool:
    """Verilen göreli ayar yolunun kabuk başlangıç dosyası olup olmadığını döndürür."""
    norm = _normalize_rel_config_path(rel_path)
    if not norm:
        return False
    if norm in CROSS_DISTRO_SHELL_CONFIGS:
        return True
    return any(norm.startswith(prefix + "/") for prefix in CROSS_DISTRO_SHELL_CONFIGS)


def _relabel_selinux_paths(target_home: Path, restored_paths: List[str]) -> None:
    """SELinux enforcing sistemlerde (Fedora/RHEL/openSUSE SELinux) geri yüklenen dosyaların bağlamını onarır."""
    if not restored_paths or not is_selinux_enforcing():
        return
    restorecon_bin = which_system_tool("restorecon", which_func=shutil.which)
    if not restorecon_bin:
        return
    targets: List[str] = []
    seen = set()
    try:
        home_res = target_home.resolve()
    except OSError:
        home_res = target_home
    for p_str in restored_paths:
        p = Path(p_str)
        if not p.exists() and not p.is_symlink():
            continue
        try:
            rel = p.resolve().relative_to(home_res)
            top = str(home_res / rel.parts[0]) if rel.parts else str(home_res)
        except Exception:
            top = str(p)
        if top not in seen:
            seen.add(top)
            targets.append(top)
    if not targets:
        return
    try:
        subprocess.run(
            ["restorecon", "-RF", "--"] + targets,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            env=clean_subprocess_env(include_sbin=True),
        )
    except Exception:
        pass


def _restrict_sensitive_dirs(target_home: Path, restored_paths: List[str]) -> None:
    """Geri yüklenen kimlik bilgisi dizinlerinde (ör. ~/.ssh, ~/.gnupg) grup ve diğer kullanıcı izinlerini kaldırır."""
    restored = [Path(p) for p in restored_paths]
    for rel in SENSITIVE_HOME_DIRS:
        sens = target_home / rel
        if sens.is_symlink() or not sens.is_dir():
            continue
        if not any(p == sens or sens in p.parents or p in sens.parents for p in restored):
            continue
        entries = [sens]
        for root, dirs, files in os.walk(sens):
            entries.extend(Path(root) / name for name in dirs + files)
        for entry in entries:
            try:
                st = os.lstat(entry)
            except OSError:
                continue
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                continue
            mode = stat.S_IMODE(st.st_mode)
            if mode & 0o077:
                try:
                    os.chmod(entry, mode & ~0o077)
                except OSError:
                    pass


def _work_base_dir() -> Path:
    """Geçici çalışma dizinlerinin varsayılan yeri: ~/.cache/distronomad/tmp (yedeğe ekleme ile aynı yer)."""
    return Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "distronomad" / "tmp"


def _free_bytes(path: Path) -> Optional[int]:
    """Dizinin bulunduğu dosya sisteminde kullanıcıya açık boş alan (bayt); okunamazsa None."""
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except OSError:
        return None


def _remove_stale_work_dirs(base: Path) -> None:
    """Çöken önceki çalıştırmalardan kalan, bir günden eski geçici dizinleri siler
    (önbellek dizini /tmp gibi açılışta temizlenmez)."""
    now = time.time()
    try:
        entries = list(base.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if (entry.name.startswith(_WORK_DIR_PREFIXES) and entry.is_dir() and not entry.is_symlink()
                    and now - entry.stat().st_mtime > _STALE_WORK_DIR_SECONDS):
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _make_work_dir(prefix: str, need_bytes: int = 0) -> Path:
    """
    Geçici çalışma dizini oluşturur: önce ev dizininin diskindeki önbellek dizini, yer yetmezse sistemin geçici
    dizini denenir. need_bytes biliniyorsa ve hiçbirinde yeterli boş alan yoksa arşiv açılmaya başlamadan
    anlaşılır bir hata verilir (yarıda kalan açma ve "No space left on device" yerine).
    """
    required = int(need_bytes * 1.02) + _SPACE_MARGIN_BYTES if need_bytes > 0 else 0
    best_free: Optional[int] = None
    best_base = ""
    cache_base = _work_base_dir()
    for base in (cache_base, Path(tempfile.gettempdir())):
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if base == cache_base:
            try:
                os.chmod(base, 0o700)
            except OSError:
                pass
            _remove_stale_work_dirs(base)
        free = _free_bytes(base)
        if required and free is not None and free < required:
            if best_free is None or free > best_free:
                best_free, best_base = free, str(base)
            continue
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(base)))
    if best_free is None:
        # Hiçbir dizin hazırlanamadı: sistemin varsayılanı denenir
        return Path(tempfile.mkdtemp(prefix=prefix))
    raise OSError(errno.ENOSPC, t(
        "restore_err_no_space_for_extract",
        need=format_bytes(need_bytes), free=format_bytes(best_free), path=best_base
    ))


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


SUDO_KEEPALIVE_INTERVAL: float = 60.0


def _make_sudo_cmd(cmd: List[str], noninteractive: bool = False) -> List[str]:
    """Root oturumu, doas veya sudo -n durumuna göre yetki yükseltme önekini uyarlar."""
    return adapt_privilege_cmd(cmd, noninteractive=noninteractive)


def _is_user_local_binary(name: str) -> bool:
    """Aracın kullanıcının ev dizini içinde kurulu olup olmadığını (nvm/fnm/volta vb.) denetler."""
    found = shutil.which(name)
    if not found:
        return False
    try:
        home_res = Path.home().resolve()
        return Path(found).resolve().is_relative_to(home_res)
    except Exception:
        return False


def _harden_pm_install_cmd(pm: str, cmd: List[str], noninteractive: bool = False) -> List[str]:
    """Paket yöneticisi kurulum komutunu etkileşimsiz ve kilit-dayanıklı hâle getirir."""
    if not cmd:
        return []
    mgr = pm.lower()
    work = list(cmd)
    if mgr == "npm" and work[0] == "sudo" and _is_user_local_binary("npm"):
        work = work[1:]

    work = _make_sudo_cmd(work, noninteractive=noninteractive)
    if not work:
        return []

    if mgr in ("apt", "apt-get"):
        # debconf etkileşimli kilidini, dpkg kilit yarışını ve yapılandırma sorularını önle
        try:
            apt_idx = next(i for i, tok in enumerate(work) if tok in ("apt-get", "apt"))
        except StopIteration:
            apt_idx = -1
        if apt_idx >= 0:
            has_env_df = any(tok.startswith("DEBIAN_FRONTEND=") for tok in work[:apt_idx])
            if not has_env_df:
                work = work[:apt_idx] + ["env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=a"] + work[apt_idx:]
                apt_idx += 3
            if "install" in work[apt_idx:]:
                ins_idx = work.index("install", apt_idx)
                lock_flags = [
                    "-o", "DPkg::Lock::Timeout=60",
                    "-o", "Dpkg::Options::=--force-confdef",
                    "-o", "Dpkg::Options::=--force-confold",
                ]
                if "DPkg::Lock::Timeout=60" not in work:
                    work = work[:ins_idx] + lock_flags + work[ins_idx:]
    elif mgr == "zypper":
        try:
            z_idx = work.index("zypper")
            if "--non-interactive" not in work and "-n" not in work[z_idx + 1:z_idx + 3]:
                work.insert(z_idx + 1, "--non-interactive")
        except ValueError:
            pass
    elif mgr == "flatpak":
        if "install" in work and "--noninteractive" not in work:
            ins_idx = work.index("install")
            work.insert(ins_idx + 1, "--noninteractive")

    return work


def _privilege_precheck_ok(cmd: List[str], noninteractive: bool = False) -> bool:
    """Yetki gerektiren komut için root/sudo/doas hazırlığını doğrular."""
    if is_root():
        return True
    if not cmd or cmd[0] not in ("sudo", "doas"):
        return True
    priv_bin = cmd[0]
    try:
        s_chk = subprocess.run(
            [priv_bin, "-n", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            env=clean_subprocess_env(),
        )
        return s_chk.returncode == 0
    except Exception:
        return False


class SudoKeepalive:
    """sudo_noninteractive modunda sudo biletinin süresinin dolmaması için
    periyodik olarak 'sudo -n -v' çalıştıran arka plan iş parçacığı."""

    def __init__(self, interval: Optional[float] = None):
        self._custom_interval = interval
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def interval(self) -> float:
        return self._custom_interval if self._custom_interval is not None else SUDO_KEEPALIVE_INTERVAL

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="sudo-keepalive", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop_event.wait(self.interval):
            if self._stop_event.is_set():
                break
            try:
                subprocess.run(
                    ["sudo", "-n", "-v"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


class RestoreEngine:
    """Yedekten yeni sisteme geri yükleme işlemlerini yürüten sınıf."""

    def __init__(
        self,
        backup_path: Path,
        password: Optional[str] = None,
        progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
        transaction_dir: Optional[Path] = None
    ):
        self.backup_path = Path(backup_path)
        self.password = password
        self.progress_callback = progress_callback
        self.transaction_dir = Path(transaction_dir) if transaction_dir else None
        self.temp_extracted_dir: Optional[Path] = None
        self.merged_extracted_dir: Optional[Path] = None
        self.decrypted_temp_file: Optional[Path] = None
        self.base_backup_path: Optional[Path] = None
        self.manifest: Optional[BackupManifest] = None
        self.source_dir: Optional[Path] = None

    def _notify(
        self,
        phase: str,
        message: str,
        current_item: str = "",
        processed_count: int = 0,
        total_count: int = 0,
        percent: float = 0.0
    ):
        if self.progress_callback:
            self.progress_callback(ProgressUpdate(
                phase=phase,
                message=message,
                current_item=current_item,
                processed_count=processed_count,
                total_count=total_count,
                percent=percent
            ))

    def _query_repo_packages(self, target_pm: str, package_names: List[str]) -> Optional[set]:
        """
        Hedef depoda aday paketlerin mevcut olup olmadığını sudo'suz sorgu komutuyla kontrol eder.
        Toplu sorgulama yapar. Sorgu komutu yoksa veya başarısız olursa None döner.
        """
        if not package_names:
            return set()

        mgr = target_pm.lower()
        cmd_prefix = None
        if mgr in ["apt", "apt-get"]:
            cmd_prefix = ["apt-cache", "show"]
        elif mgr in ["pacman", "yay", "paru"]:
            cmd_prefix = ["pacman", "-Si"]
        elif mgr in ["dnf"]:
            cmd_prefix = ["dnf", "info"]
        elif mgr in ["zypper"]:
            cmd_prefix = ["zypper", "--non-interactive", "info"]
        elif mgr in ["apk"]:
            cmd_prefix = ["apk", "info"]

        if not cmd_prefix:
            return None

        try:
            env = clean_subprocess_env({"LC_ALL": "C"})
            cmd = cmd_prefix + list(package_names)
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=120,
                env=env
            )
            found = set()
            if mgr == "apk":
                for line in (proc.stdout or "").splitlines():
                    line = line.strip()
                    if line and " description:" in line:
                        name_ver = line.split(" description:", 1)[0].strip()
                        for cand in package_names:
                            if name_ver == cand or name_ver.startswith(f"{cand}-"):
                                found.add(cand)
            else:
                for match in re.finditer(r"^(?:Name|Package|İsim)\s*:\s*(\S+)", proc.stdout, re.MULTILINE | re.IGNORECASE):
                    pkg_name = match.group(1).strip()
                    found.add(pkg_name)
                    if ":" in pkg_name:
                        found.add(pkg_name.split(":", 1)[0])

            # pacman -Si çıktısındaki Provides/Sağlananlar bilgisini de ekle
            for match in re.finditer(r"^(?:Provides|Sağlananlar)\s*:\s*(.+)$", proc.stdout, re.MULTILINE | re.IGNORECASE):
                for prov in match.group(1).split():
                    prov_clean = re.split(r"[=<>]", prov)[0].strip()
                    if prov_clean:
                        found.add(prov_clean)

            # Arch / pacman için: -Si sanal veya provides adlarını bulamadıysa, pacman -Sp ile provides çözümlemesi yap
            if mgr in ["pacman", "yay", "paru"]:
                unresolved = [p for p in package_names if p not in found and p.lower() not in {f.lower() for f in found}]
                for cand in unresolved:
                    try:
                        p_sp = subprocess.run(
                            ["pacman", "-Sp", "--", cand],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            timeout=30,
                            env=env
                        )
                        if p_sp.returncode == 0:
                            found.add(cand)
                    except Exception:
                        pass

            # Komut başarısız olduysa ve hiçbir paket bulunamadıysa:
            # "paket bulunamadı" mesajları gerçek bir sorgu hatası değil boş sonuç (set()) demektir.
            if proc.returncode != 0 and not found:
                combined_err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).lower()
                not_found_markers = (
                    "target not found",
                    "hedef bulunamadı",
                    "no packages found",
                    "unable to locate package",
                    "purely virtual",
                    "no installation candidate",
                    "no matching packages",
                    "error: no matching",
                    "not found",
                    "no matching items",
                    "no provider of",
                    "no such package",
                )
                if any(marker in combined_err for marker in not_found_markers):
                    return found
                return None

            return found
        except Exception as e:
            logger.warning(t("restore_warn_repo_query_error", pm=target_pm, error=str(e)))
            return None

    def ensure_extracted(self) -> Path:
        """Arşiv henüz geçici dizine açılmadıysa açar ve source_dir yolunu döndürür."""
        if self.source_dir and self.source_dir.exists():
            return self.source_dir

        if not self.backup_path.exists():
            raise FileNotFoundError(t("restore_err_backup_not_found", path=str(self.backup_path)))

        actual_path = self.backup_path
        if is_encrypted_file(self.backup_path):
            if not self.password:
                raise ValueError(t("restore_err_password_required"))
            if not self.decrypted_temp_file or not self.decrypted_temp_file.exists():
                temp_dec_dir = _make_work_dir("distronomad_restore_dec_", _file_size(self.backup_path))
                stem = self.backup_path.name
                if stem.endswith(".enc"):
                    stem = stem[:-4]
                self.decrypted_temp_file = temp_dec_dir / stem
                self._notify("şifre_çözme", t("restore_notify_decrypting"))
                decrypt_archive(self.backup_path, self.decrypted_temp_file, self.password)
            actual_path = self.decrypted_temp_file

        if actual_path.is_dir():
            self.source_dir = actual_path
        else:
            # Manifest biliniyorsa yedeğin açılmış boyutu için önceden yer denetlenir
            need_bytes = int(getattr(self.manifest, "total_bytes", 0) or 0) if self.manifest else 0
            self.temp_extracted_dir = _make_work_dir("distronomad_restore_", need_bytes)
            self.source_dir = self.temp_extracted_dir
            try:
                self._extract_archive(actual_path, self.temp_extracted_dir)
            except Exception as e:
                work_parent = str(self.temp_extracted_dir.parent)
                shutil.rmtree(self.temp_extracted_dir, ignore_errors=True)
                self.temp_extracted_dir = None
                self.source_dir = None
                if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                    raise OSError(errno.ENOSPC, t("restore_err_no_space_during_extract", path=work_parent)) from e
                raise
            finally:
                # Şifreli geçici arşivi açma tamamlanır tamamlanmaz sil: diskte aynı anda iki devasa kopya tutma
                if self.decrypted_temp_file is not None:
                    dec_parent = self.decrypted_temp_file.parent
                    try:
                        self.decrypted_temp_file.unlink(missing_ok=True)
                        if dec_parent.name.startswith("distronomad_restore_dec_"):
                            shutil.rmtree(dec_parent, ignore_errors=True)
                    except OSError:
                        pass
                    self.decrypted_temp_file = None

        return self.source_dir

    def load_manifest(self, password: Optional[str] = None, extract_files: bool = True) -> BackupManifest:
        """Yedek arşivini veya dizinini açarak manifest.json dosyasını yükler."""
        if password is not None:
            self.password = password

        if not self.backup_path.exists():
            raise FileNotFoundError(t("restore_err_backup_not_found", path=str(self.backup_path)))

        # Hızlı inceleme modu: Tüm arşivi diske açmadan doğrudan akıştan manifest.json oku
        if not extract_files and not self.backup_path.is_dir():
            manifest = read_manifest_from_backup(
                self.backup_path,
                password=self.password,
                raise_on_crypto_error=True,
            )
            if manifest is not None:
                self.manifest = manifest
                return self.manifest

        self.ensure_extracted()

        manifest_file = self.source_dir / "manifest.json"
        if not manifest_file.exists():
            raise ValueError(t("restore_err_manifest_not_found", path=str(self.source_dir)))

        with open(manifest_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        self.manifest = BackupManifest.from_dict(data)
        return self.manifest

    def _extract_archive(self, archive_file: Path, target_dir: Path):
        """tar.zst veya tar.gz/tar arşivini ara dosya oluşturmadan akış (stream) ile açar."""
        self._notify("açma", t("restore_notify_extracting", name=archive_file.name))
        extract_tar_archive(archive_file, target_dir)

    @staticmethod
    def _is_path_writable(dst: Path) -> bool:
        """Hedef yolun yazılabilir olup olmadığını kontrol eder (sudo kullanılmaz)."""
        try:
            if dst.exists() or dst.is_symlink():
                return os.access(dst, os.W_OK)
            parent = dst.parent
            while not parent.exists() and parent != parent.parent:
                parent = parent.parent
            return os.access(parent, os.W_OK)
        except Exception:
            return False

    def execute_restore(self, options: RestoreOptions, target_system_info: Optional[SystemInfo] = None) -> Dict[str, Any]:
        """
        Seçilen konfigürasyonları, özel dosyaları ve uygulamaları geri yükler.
        """
        if not self.manifest:
            self.load_manifest(extract_files=True)
        elif not self.source_dir or not self.source_dir.exists():
            self.ensure_extracted()

        current_sys = target_system_info or SystemInfo.current()
        target_home = Path(options.target_home or current_sys.home_dir)
        if not options.dry_run:
            target_home.mkdir(parents=True, exist_ok=True)

        # Eğer bu yedek bir artımlı (incremental) yedekse zinciri tam yedeğe kadar geriye izle ve birleştir
        if self.manifest.backup_type == "incremental":
            # 1. Zinciri en yeniden en eskiye doğru geriye doğru topla
            chain_backwards: List[Tuple[Path, BackupManifest]] = []
            seen_resolved_paths = {self.backup_path.resolve()}
            curr_path = self.backup_path
            curr_manifest = self.manifest
            first_hop = True

            while curr_manifest and curr_manifest.backup_type == "incremental":
                cand = None
                if first_hop and options.base_backup_path:
                    cand = Path(options.base_backup_path)
                elif curr_manifest.base_backup_name:
                    cand1 = curr_path.parent / curr_manifest.base_backup_name
                    if cand1.exists():
                        cand = cand1
                    else:
                        cand2 = self.backup_path.parent / curr_manifest.base_backup_name
                        if cand2.exists():
                            cand = cand2
                        else:
                            cand = cand1

                if not cand or not cand.exists():
                    base_desc = str(cand) if cand else (options.base_backup_path if first_hop else curr_manifest.base_backup_name) or t("value_unspecified")
                    raise FileNotFoundError(t("restore_err_base_not_found", base=base_desc))

                cand_res = cand.resolve()
                if cand_res in seen_resolved_paths:
                    raise ValueError(t("restore_err_chain_loop", name=cand.name))
                seen_resolved_paths.add(cand_res)

                cand_manifest = read_manifest_from_backup(cand, password=self.password)
                if cand_manifest is None:
                    if is_encrypted_file(cand) and not self.password:
                        raise ValueError(t("restore_err_base_encrypted", name=cand.name))
                    raise ValueError(t("restore_err_base_manifest_corrupted", name=cand.name))

                chain_backwards.append((cand, cand_manifest))
                curr_path = cand
                curr_manifest = cand_manifest
                first_hop = False

            # 2. Zinciri en eskiden en yeniye doğru (reversed) birleştir
            chain_need = int(getattr(self.manifest, "total_bytes", 0) or 0) + sum(
                int(getattr(m, "total_bytes", 0) or 0) for _, m in chain_backwards
            )
            self.merged_extracted_dir = _make_work_dir("distronomad_merged_", chain_need)
            temp_chain_cleanups: List[Path] = []

            def _apply_deletions(m_manifest: Optional[BackupManifest]):
                if not m_manifest or not self.merged_extracted_dir:
                    return
                merged_base = Path(os.path.abspath(self.merged_extracted_dir))

                def _safe_del(rel_k: str):
                    clean_rel = str(rel_k).lstrip("/")
                    try:
                        # B-7: resolve() sembolik bağları takip ettiği için os.path.abspath kullanılır
                        del_p = Path(os.path.abspath(self.merged_extracted_dir / clean_rel))
                        if os.path.commonpath([str(merged_base), str(del_p)]) != str(merged_base) or str(del_p) == str(merged_base):
                            return
                    except Exception:
                        return
                    if del_p.is_symlink():
                        del_p.unlink(missing_ok=True)
                    elif del_p.is_dir():
                        shutil.rmtree(del_p, ignore_errors=True)
                    elif del_p.exists():
                        del_p.unlink(missing_ok=True)

                for del_rel in getattr(m_manifest, "deleted_files", []) or []:
                    _safe_del(del_rel)
                if m_manifest.file_metadata:
                    for rel_k, meta_entry in m_manifest.file_metadata.items():
                        if isinstance(meta_entry, dict) and (meta_entry.get("deleted") is True or meta_entry.get("status") == "deleted"):
                            _safe_del(rel_k)
                if m_manifest.file_hashes:
                    for rel_k, hash_val in m_manifest.file_hashes.items():
                        if hash_val in ("__DELETED__", "deleted"):
                            _safe_del(rel_k)

            try:
                for member_path, member_manifest in reversed(chain_backwards):
                    self._notify("birleştirme", t("restore_notify_integrating_base", name=member_path.name))
                    _apply_deletions(member_manifest)
                    if member_path.is_dir():
                        safe_copytree(member_path, self.merged_extracted_dir, symlinks=True, dirs_exist_ok=True)
                    else:
                        archive_to_extract = member_path
                        member_dec_dir: Optional[Path] = None
                        if is_encrypted_file(member_path):
                            if not self.password:
                                raise ValueError(t("restore_err_base_encrypted", name=member_path.name))
                            member_dec_dir = _make_work_dir("distronomad_chain_dec_", _file_size(member_path))
                            temp_chain_cleanups.append(member_dec_dir)
                            stem = member_path.name[:-4] if member_path.name.endswith(".enc") else member_path.name
                            dec_file = member_dec_dir / stem
                            self._notify("şifre_çözme", t("restore_notify_decrypting_base", name=member_path.name))
                            decrypt_archive(member_path, dec_file, self.password)
                            archive_to_extract = dec_file

                        self._extract_archive(archive_to_extract, self.merged_extracted_dir)
                        if member_dec_dir and member_dec_dir.exists():
                            shutil.rmtree(member_dec_dir, ignore_errors=True)

                # Son olarak bu artımlı yedeğin (en güncel) dosyalarını üzerine yaz
                self._notify("birleştirme", t("restore_notify_integrating_inc", name=self.backup_path.name))
                _apply_deletions(self.manifest)
                safe_copytree(self.source_dir, self.merged_extracted_dir, symlinks=True, dirs_exist_ok=True)
                self.source_dir = self.merged_extracted_dir

            except Exception:
                if self.merged_extracted_dir and self.merged_extracted_dir.exists():
                    shutil.rmtree(self.merged_extracted_dir, ignore_errors=True)
                    self.merged_extracted_dir = None
                raise
            finally:
                for tmp in temp_chain_cleanups:
                    if tmp.exists():
                        shutil.rmtree(tmp, ignore_errors=True)

        results = {
            "restored_configs": [],
            "restored_files": [],
            "installed_packages": [],
            "failed_packages": [],
            "untranslated_packages": [],
            "skipped_driver_packages": [],
            "driver_report": {},
            "skipped_external_paths": [],
            "restored_system_state": [],
            "warnings": [],
            "is_dry_run": options.dry_run,
            "transaction_file": "",
            "operations_count": 0
        }

        total_steps = len(options.selected_configs) + len(options.selected_custom_paths)
        has_pkg_install = (options.install_packages and bool(options.selected_packages)) or options.install_drivers
        if has_pkg_install:
            total_steps += 1

        current_step = 0
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        transaction_ops: List[Dict[str, Any]] = []

        def _save_transaction_log() -> None:
            if not options.dry_run and transaction_ops:
                try:
                    if self.transaction_dir:
                        tx_dir = self.transaction_dir
                    elif options.target_home:
                        tx_dir = Path(options.target_home) / ".config" / "distronomad" / "transactions"
                    else:
                        home_dir = Path(os.environ.get("HOME") or Path.home())
                        tx_dir = home_dir / ".config" / "distronomad" / "transactions"

                    tx_dir.mkdir(parents=True, exist_ok=True)
                    tx_file = tx_dir / f"restore_{timestamp}.json"
                    last_tx_file = tx_dir / "last_restore.json"
                    tx_record = {
                        "timestamp": timestamp,
                        "created_at": datetime.now().isoformat(),
                        "backup_path": str(self.backup_path),
                        "target_home": str(target_home),
                        "operations": transaction_ops
                    }
                    with open(tx_file, "w", encoding="utf-8") as f:
                        json.dump(tx_record, f, indent=2, ensure_ascii=False)
                    with open(last_tx_file, "w", encoding="utf-8") as f:
                        json.dump(tx_record, f, indent=2, ensure_ascii=False)

                    results["transaction_file"] = str(tx_file)
                    results["operations_count"] = len(transaction_ops)
                except Exception:
                    pass

        keepalive = None
        try:
            # 1. Aşama: Konfigürasyonları Geri Yükle
            configs_src = self.source_dir / "configs"
            if configs_src.exists():
                for cfg in options.selected_configs:
                    current_step += 1
                    src_item = configs_src / cfg.rel_path
                    dst_item = target_home / cfg.rel_path

                    # Güvenlik doğrulaması: target_home dışına çıkışı engelle (Path traversal ve symlink kaçışı)
                    try:
                        resolved_home = str(target_home.resolve())
                        resolved_dst = str(dst_item.resolve())
                        is_safe = (
                            os.path.commonpath([resolved_home, resolved_dst]) == resolved_home
                            and resolved_dst != resolved_home
                        )
                    except Exception:
                        is_safe = False

                    if not is_safe:
                        warn_msg = t("restore_warn_traversal_blocked", src=str(cfg.rel_path), dst=str(dst_item))
                        logger.warning(warn_msg)
                        results["warnings"].append(warn_msg)
                        continue

                    self._notify(
                        "konfigürasyon",
                        t("restore_notify_restoring_config", name=cfg.name),
                        current_item=cfg.name,
                        processed_count=current_step,
                        total_count=total_steps
                    )
    
                    if not src_item.exists() and not src_item.is_symlink():
                        results["warnings"].append(t("restore_warn_not_found_in_backup", path=str(cfg.rel_path)))
                        continue
    
                    if options.dry_run:
                        results["restored_configs"].append(f"[DRY-RUN] {cfg.rel_path} -> {dst_item}")
                        continue
    
                    # Çakışma stratejisi ve İşlem Günlüğü (Transaction Log)
                    was_existing = dst_item.exists() or dst_item.is_symlink()
                    if was_existing:
                        if options.conflict_strategy == "skip":
                            results["warnings"].append(t("restore_warn_conflict_skipped", path=str(dst_item)))
                            continue
                        elif options.conflict_strategy == "backup":
                            bak_name = dst_item.parent / f"{dst_item.name}.bak.{timestamp}"
                            shutil.move(dst_item, bak_name)
                            transaction_ops.append({
                                "type": "replaced",
                                "path": str(dst_item),
                                "backup_path": str(bak_name),
                                "is_dir": bak_name.is_dir()
                            })
                        else:  # overwrite
                            transaction_ops.append({
                                "type": "overwritten",
                                "path": str(dst_item),
                                "backup_path": None,
                                "is_dir": dst_item.is_dir()
                            })
                    else:
                        transaction_ops.append({
                            "type": "created",
                            "path": str(dst_item),
                            "backup_path": None,
                            "is_dir": src_item.is_dir()
                        })
    
                    # Kopyala
                    dst_item.parent.mkdir(parents=True, exist_ok=True)
                    if src_item.is_dir() and not src_item.is_symlink():
                        # B-6: Hedefte dosya veya sembolik bağ varsa dizin kopyalamadan önce kaldır
                        if dst_item.is_symlink() or (dst_item.exists() and not dst_item.is_dir()):
                            dst_item.unlink(missing_ok=True)
                        safe_copytree(src_item, dst_item, symlinks=True, dirs_exist_ok=True)
                    else:
                        if dst_item.is_symlink() or dst_item.exists():
                            if dst_item.is_dir() and not dst_item.is_symlink():
                                shutil.rmtree(dst_item, ignore_errors=True)
                            else:
                                dst_item.unlink(missing_ok=True)
                        if src_item.is_symlink():
                            link_target = os.readlink(src_item)
                            os.symlink(link_target, dst_item)
                        else:
                            shutil.copy2(src_item, dst_item, follow_symlinks=False)
    
                    results["restored_configs"].append(str(dst_item))
    
            # 2. Aşama: Özel Dosyaları ve Klasörleri Geri Yükle
            custom_src = self.source_dir / "custom"
            if custom_src.exists():
                source_home = Path(self.manifest.system_info.home_dir) if self.manifest and self.manifest.system_info and self.manifest.system_info.home_dir else None

                for cp in options.selected_custom_paths:
                    current_step += 1
                    cp_path = Path(cp.path)
                    item_name = cp_path.name

                    # Ev dizinine göreli mi yoksa köke (root) göreli mi tespit et
                    is_home_rel = False
                    rel_path = None
                    if source_home:
                        try:
                            rel_path = cp_path.resolve().relative_to(source_home.resolve())
                            is_home_rel = True
                        except ValueError:
                            pass
                        if not is_home_rel:
                            try:
                                rel_path = cp_path.relative_to(source_home)
                                is_home_rel = True
                            except ValueError:
                                pass

                    if not is_home_rel:
                        try:
                            rel_path = cp_path.relative_to(Path.home())
                            is_home_rel = True
                        except ValueError:
                            pass

                    root_rel = Path(str(cp_path).lstrip("/"))
                    if is_home_rel and not (custom_src / "home" / rel_path).exists() and (custom_src / "root" / root_rel).exists():
                        is_home_rel = False
                        rel_path = root_rel
                    elif not is_home_rel:
                        if (custom_src / "home" / root_rel).exists():
                            is_home_rel = True
                            rel_path = root_rel
                        else:
                            rel_path = root_rel

                    if is_home_rel:
                        src_item = custom_src / "home" / rel_path
                        dst_item = target_home / rel_path

                        # Güvenlik doğrulaması: target_home dışına çıkışı engelle (Path traversal ve symlink kaçışı)
                        try:
                            resolved_home = str(target_home.resolve())
                            resolved_dst = str(dst_item.resolve())
                            is_safe = (
                                os.path.commonpath([resolved_home, resolved_dst]) == resolved_home
                                and resolved_dst != resolved_home
                            )
                        except Exception:
                            is_safe = False

                        if not is_safe:
                            warn_msg = t("restore_warn_traversal_blocked", src=str(cp.path), dst=str(dst_item))
                            logger.warning(warn_msg)
                            results["warnings"].append(warn_msg)
                            continue
                    else:
                        # B-2 ve Karar 3: Ev dizini dışındaki özel yollar (custom/root)
                        # Hedef ev dizini gerçek ev dizini değilse (--target-home vb.) asla köke/mutlak yola yazılmaz.
                        is_custom_target_home = False
                        try:
                            is_custom_target_home = (target_home.resolve() != Path.home().resolve())
                        except Exception:
                            is_custom_target_home = True

                        if is_custom_target_home:
                            if options.target_root and options.target_root != "/":
                                root_base = Path(options.target_root)
                                dst_item = root_base / rel_path
                                try:
                                    resolved_root = str(root_base.resolve())
                                    resolved_root_dst = str(dst_item.resolve())
                                    inside_root = (
                                        os.path.commonpath([resolved_root, resolved_root_dst]) == resolved_root
                                        and resolved_root_dst != resolved_root
                                    )
                                except Exception:
                                    inside_root = False
                                if not cp_path.is_absolute() or not inside_root:
                                    warn_msg = t("restore_warn_external_path_invalid", path=str(cp.path))
                                    logger.warning(warn_msg)
                                    results["warnings"].append(warn_msg)
                                    results["skipped_external_paths"].append(str(cp.path))
                                    continue
                            else:
                                warn_msg = t("restore_warn_root_write_blocked_custom_home", path=str(cp.path))
                                logger.warning(warn_msg)
                                results["warnings"].append(warn_msg)
                                results["skipped_external_paths"].append(str(cp.path))
                                continue
                        else:
                            # Karar 3: Ev dizini dışındaki özel yollar varsayılan ATLANIR ve listelenir; yalnızca açık onayla yazılır
                            can_restore_root = bool(getattr(options, "allow_external_paths", False) or getattr(options, "allow_root_paths", False))
                            if not can_restore_root:
                                warn_msg = t("restore_warn_external_path_skipped_no_confirm", path=str(cp.path))
                                logger.info(warn_msg)
                                results["warnings"].append(warn_msg)
                                results["skipped_external_paths"].append(str(cp.path))
                                continue

                            # Arşivden gelen yol güvenilmezdir: göreli yol çalışma dizinine, '..' içeren yol beklenmedik yere yazar
                            if not cp_path.is_absolute() or ".." in cp_path.parts:
                                warn_msg = t("restore_warn_external_path_invalid", path=str(cp.path))
                                logger.warning(warn_msg)
                                results["warnings"].append(warn_msg)
                                results["skipped_external_paths"].append(str(cp.path))
                                continue

                            dst_item = cp_path

                        src_item = custom_src / "root" / rel_path

                    self._notify(
                        "dosyalar",
                        t("restore_notify_restoring_file", name=item_name),
                        current_item=item_name,
                        processed_count=current_step,
                        total_count=total_steps
                    )

                    if not src_item.exists() and not src_item.is_symlink():
                        results["warnings"].append(t("restore_warn_not_found_in_backup", path=str(rel_path)))
                        continue

                    if not self._is_path_writable(dst_item):
                        warn_msg = t("restore_warn_target_not_writable", path=str(dst_item))
                        logger.warning(warn_msg)
                        results["warnings"].append(warn_msg)
                        continue

                    if options.dry_run:
                        results["restored_files"].append(f"[DRY-RUN] {item_name} -> {dst_item}")
                        continue

                    was_existing = dst_item.exists() or dst_item.is_symlink()
                    if was_existing:
                        if options.conflict_strategy == "skip":
                            results["warnings"].append(t("restore_warn_conflict_skipped", path=str(dst_item)))
                            continue
                        elif options.conflict_strategy == "backup":
                            bak_name = dst_item.parent / f"{dst_item.name}.bak.{timestamp}"
                            shutil.move(dst_item, bak_name)
                            transaction_ops.append({
                                "type": "replaced",
                                "path": str(dst_item),
                                "backup_path": str(bak_name),
                                "is_dir": bak_name.is_dir()
                            })
                        else:  # overwrite
                            transaction_ops.append({
                                "type": "overwritten",
                                "path": str(dst_item),
                                "backup_path": None,
                                "is_dir": dst_item.is_dir()
                            })
                    else:
                        transaction_ops.append({
                            "type": "created",
                            "path": str(dst_item),
                            "backup_path": None,
                            "is_dir": src_item.is_dir()
                        })

                    dst_item.parent.mkdir(parents=True, exist_ok=True)
                    if src_item.is_dir() and not src_item.is_symlink():
                        # B-6: Hedefte dosya veya sembolik bağ varsa dizin kopyalamadan önce kaldır
                        if dst_item.is_symlink() or (dst_item.exists() and not dst_item.is_dir()):
                            dst_item.unlink(missing_ok=True)
                        safe_copytree(src_item, dst_item, symlinks=True, dirs_exist_ok=True)
                    else:
                        if dst_item.is_symlink() or dst_item.exists():
                            if dst_item.is_dir() and not dst_item.is_symlink():
                                shutil.rmtree(dst_item, ignore_errors=True)
                            else:
                                dst_item.unlink(missing_ok=True)
                        if src_item.is_symlink():
                            link_target = os.readlink(src_item)
                            os.symlink(link_target, dst_item)
                        else:
                            shutil.copy2(src_item, dst_item, follow_symlinks=False)

                    results["restored_files"].append(str(dst_item))

            if not options.dry_run:
                all_restored_paths = results["restored_configs"] + results["restored_files"]
                _restrict_sensitive_dirs(target_home, all_restored_paths)
                _relabel_selinux_paths(target_home, all_restored_paths)

                # Kullanıcı adı / ev dizini yolu değiştiyse dosya içi mutlak yollara karşı bilgilendir
                if all_restored_paths and self.manifest.system_info and self.manifest.system_info.home_dir:
                    src_home_str = str(self.manifest.system_info.home_dir).rstrip("/")
                    tgt_home_str = str(target_home).rstrip("/")
                    src_user = Path(src_home_str).name if src_home_str else ""
                    tgt_user = Path(tgt_home_str).name if tgt_home_str else ""
                    if src_user and tgt_user and src_user != tgt_user and src_home_str != tgt_home_str:
                        results["warnings"].append(
                            t("restore_warn_home_path_changed", src_home=src_home_str, target_home=tgt_home_str)
                        )

                # Yerel tarayıcı profili geri yüklendiyse ancak hedefte Flatpak/Snap sürümü varsa uyar
                browser_sandbox_hints = [
                    (".mozilla/firefox", "firefox", target_home / ".var/app/org.mozilla.firefox", target_home / "snap/firefox"),
                    (".config/chromium", "chromium", target_home / ".var/app/org.chromium.Chromium", target_home / "snap/chromium"),
                    (".config/BraveSoftware", "brave-browser", target_home / ".var/app/com.brave.Browser", target_home / "snap/brave"),
                ]
                restored_cfg_set = set(results["restored_configs"])
                for rel_prof, bin_name, fp_dir, snap_dir in browser_sandbox_hints:
                    expected_dst = str(target_home / rel_prof)
                    if expected_dst in restored_cfg_set and (fp_dir.exists() or snap_dir.exists()):
                        alt_dir = str(fp_dir if fp_dir.exists() else snap_dir)
                        results["warnings"].append(
                            t("restore_warn_browser_profile_sandbox", app=bin_name, native_dir=expected_dst, sandbox_dir=alt_dir)
                        )

            # 3. Aşama: Uygulamaları ve Paketleri Kur
            if has_pkg_install:
                current_step += 1
                self._notify(
                    "paketler",
                    t("restore_notify_preparing_packages"),
                    processed_count=current_step,
                    total_count=total_steps
                )

                if options.sudo_noninteractive and not options.dry_run:
                    keepalive = SudoKeepalive()
                    keepalive.start()

                src_family = detect_distro_family(self.manifest.system_info.distro_id, self.manifest.system_info.distro_like)
                target_family = detect_distro_family(current_sys.distro_id, current_sys.distro_like)

                # Hedef sistemde mevcut ana sistem paket yöneticisini bul
                sys_pms = ["pacman", "yay", "paru", "apt", "apt-get", "dnf", "zypper", "apk"]
                target_sys_pm = None
                for pm_cand in (current_sys.available_package_managers or []):
                    if pm_cand in sys_pms:
                        target_sys_pm = pm_cand
                        break

                immutable_kind = detect_immutable_system()
                if immutable_kind and not options.dry_run:
                    imm_warn = t("restore_warn_immutable_system", kind=immutable_kind)
                    logger.warning(imm_warn)
                    results["warnings"].append(imm_warn)

                # Paketleri yöneticilere göre grupla
                pkgs_by_pm: Dict[str, List[str]] = {}
                cross_candidates_by_pm: Dict[str, List[Tuple[PackageItem, str]]] = {}
                # Yedekteki aynı aileden gelen sürücü paketleri; sürücü adımı başarılı olursa korumalı adımla kurulur
                deferred_driver_pkgs: List[str] = []
                target_fam_eff = target_family

                if options.install_packages and options.selected_packages:
                    for pkg in options.selected_packages:
                        # B-5: Katı izin listesi regex'iyle paket adı doğrulaması
                        target_name = pkg.app_id if pkg.manager == "flatpak" and pkg.app_id else pkg.name
                        if not is_valid_package_name(target_name, manager=pkg.manager):
                            warn_msg = t("restore_warn_invalid_package_name", name=target_name)
                            logger.warning(warn_msg)
                            results["warnings"].append(warn_msg)
                            results["failed_packages"].append(f"{pkg.manager}:{target_name} ({t('restore_invalid_pkg_tag')})")
                            continue

                        pm = pkg.manager
                        if pm in ["pacman", "yay", "paru", "apt", "apt-get", "dnf", "zypper", "apk"]:
                            target_pm = target_sys_pm or pm

                            # Dağıtım ailesini paket yöneticisine göre de tahmin et (distro_id bilinmiyorsa)
                            src_fam_eff = src_family
                            if src_fam_eff == "unknown":
                                if pm in ["pacman", "yay", "paru"]:
                                    src_fam_eff = "arch"
                                elif pm in ["apt", "apt-get"]:
                                    src_fam_eff = "debian"
                                elif pm in ["dnf"]:
                                    src_fam_eff = "fedora"
                                elif pm in ["zypper"]:
                                    src_fam_eff = "suse"
                                elif pm in ["apk"]:
                                    src_fam_eff = "alpine"

                            target_fam_eff = target_family
                            if target_fam_eff == "unknown":
                                if target_pm in ["pacman", "yay", "paru"]:
                                    target_fam_eff = "arch"
                                elif target_pm in ["apt", "apt-get"]:
                                    target_fam_eff = "debian"
                                elif target_pm in ["dnf"]:
                                    target_fam_eff = "fedora"
                                elif target_pm in ["zypper"]:
                                    target_fam_eff = "suse"
                                elif target_pm in ["apk"]:
                                    target_fam_eff = "alpine"

                            # Çekirdek sürücüsü paketleri (NVIDIA, Broadcom wl) açık kaynak sürücüyü kapatır; modül
                            # bu sistemin çekirdeği için derlenemezse açılışta siyah ekran olur. Bu yüzden diğer
                            # paketlerle kurulmazlar: aynı aileden gelenler sürücü adımı başarılı olursa korumalı
                            # adımla kurulur, farklı aileden gelenler (adları bu sistemde anlamsız) atlanır.
                            if drivers.is_kernel_driver_package(target_name):
                                if src_fam_eff == target_fam_eff or pm == target_pm:
                                    deferred_driver_pkgs.append(pkg.name)
                                else:
                                    results["skipped_driver_packages"].append(target_name)
                                continue

                            # Aynı dağıtım ailesi veya aynı paket yöneticisi ise paket adı olduğu gibi geçer
                            if src_fam_eff == target_fam_eff or pm == target_pm:
                                pkgs_by_pm.setdefault(target_pm, []).append(pkg.name)
                            else:
                                # Farklı dağıtım ailesi: kaynak dağıtıma özgü çekirdek/önyükleyici/meta paketleri ele
                                if is_distro_specific_system_package(pkg.name, src_fam_eff):
                                    results["untranslated_packages"].append(pkg.name)
                                    continue
                                # Eşleme varsa onu, yoksa kaynak adı aday al
                                translated_name = translate_package(pkg.name, src_fam_eff, target_fam_eff, fallback_to_source=False)
                                cand_name = translated_name if translated_name else pkg.name
                                cross_candidates_by_pm.setdefault(target_pm, []).append((pkg, cand_name))
                        elif pm == "flatpak":
                            flatpak_id = pkg.app_id or pkg.name
                            pkgs_by_pm.setdefault("flatpak", []).append(flatpak_id)
                        else:
                            pkgs_by_pm.setdefault(pm, []).append(pkg.name)

                    apt_updated = False
                    # Taze APT sistemlerinde apt-cache show boş indeks dönmesin diye çapraz sorgudan ÖNCE güncelle
                    if not options.dry_run and any(t_pm in ("apt", "apt-get") for t_pm in cross_candidates_by_pm):
                        update_cmd = _make_sudo_cmd(["sudo", "apt-get", "update"], options.sudo_noninteractive)
                        import sys as _sys_mod
                        _is_tty = bool(_sys_mod.stdin and hasattr(_sys_mod.stdin, "isatty") and _sys_mod.stdin.isatty())
                        if options.sudo_noninteractive:
                            _is_tty = False
                        if _privilege_precheck_ok(update_cmd, options.sudo_noninteractive) or _is_tty:
                            apt_updated = True
                            self._notify("kurulum", t("restore_notify_apt_update"))
                            try:
                                proc_up = subprocess.run(
                                    update_cmd,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,
                                    text=True,
                                    timeout=120,
                                    stdin=subprocess.DEVNULL if options.sudo_noninteractive else None,
                                    env=clean_subprocess_env({"DEBIAN_FRONTEND": "noninteractive"}),
                                )
                                if proc_up.returncode != 0:
                                    results["failed_packages"].append(f"apt update: {proc_up.stderr[:200]}")
                            except Exception as e:
                                results["failed_packages"].append(t("restore_err_update_error", pm="apt", error=str(e)))

                    # Farklı dağıtım ailesinden gelen aday paketleri hedef depoda toplu sorgula
                    for target_pm, cand_list in cross_candidates_by_pm.items():
                        cand_names = [cand for _, cand in cand_list]
                        avail_set = self._query_repo_packages(target_pm, cand_names)
                        if avail_set is None:
                            # Sorgu komutu yoksa/başarısız olursa adayları elemeden kuruluma gönder
                            for _, cand_name in cand_list:
                                pkgs_by_pm.setdefault(target_pm, []).append(cand_name)
                        else:
                            avail_lower = {name.lower() for name in avail_set}
                            for pkg, cand_name in cand_list:
                                if cand_name in avail_set or cand_name.lower() in avail_lower:
                                    pkgs_by_pm.setdefault(target_pm, []).append(cand_name)
                                else:
                                    # Depoda olmayanlar kurulumdan çıkarılıp raporlansın
                                    results["untranslated_packages"].append(pkg.name)

                    # Çevrilemeyen GUI uygulamaları için Flatpak alternatifi öner
                    if results["untranslated_packages"]:
                        fp_alts = []
                        for up_name in results["untranslated_packages"]:
                            fp_id = get_flatpak_id(up_name)
                            if fp_id and fp_id not in fp_alts:
                                fp_alts.append(f"{up_name} -> {fp_id}")
                        if fp_alts:
                            results["warnings"].append(
                                t("restore_warn_flatpak_alternatives", count=len(fp_alts), items=", ".join(fp_alts[:6]))
                            )
                else:
                    apt_updated = False

                # Canlı donanım taramasına göre sürücü paketleri: çekirdek modülü kurmayanlar (mikro kod, mesa)
                # diğer paketlerle birlikte kurulur; modül kuranlar aşağıda ayrı, denetimli ve doğrulamalı adımdadır.
                driver_plan = None
                if options.install_drivers:
                    if options.driver_plan is not None:
                        # Kullanıcıya gösterilip onaylanan plan kullanılır (denetimler arada değişmesin)
                        driver_plan = options.driver_plan
                    else:
                        live_hw = scan_hardware_profile()
                        fam_key, eff_pm = drivers.resolve_driver_target(current_sys)
                        driver_pkgs = live_hw.recommended_packages.get(fam_key, [])
                        if driver_pkgs and eff_pm:
                            driver_plan = drivers.build_driver_plan(driver_pkgs, fam_key, eff_pm)
                    if driver_plan is not None:
                        eff_pm = driver_plan.package_manager
                        for dpkg in driver_plan.plain_packages:
                            if dpkg not in pkgs_by_pm.setdefault(eff_pm, []):
                                pkgs_by_pm[eff_pm].append(dpkg)

                # Önce sistem paket yöneticileri (apt/pacman/dnf/zypper/apk), sonra flatpak/snap/pipx/cargo/npm/vscode
                _sys_pm_set = {"pacman", "apt", "apt-get", "dnf", "zypper", "apk", "yay", "paru"}
                ordered_pms = sorted(pkgs_by_pm.items(), key=lambda kv: (0 if kv[0] in _sys_pm_set else 1))

                for pm, pkg_list in ordered_pms:
                    if not pkg_list:
                        continue
                    cmd, desc = get_install_command(pm, pkg_list)
                    if not cmd:
                        continue

                    eff_cmd = _harden_pm_install_cmd(pm, cmd, options.sudo_noninteractive)

                    # B-9: sudo/doas gerektiren kurulumlardan önce yetki ön kontrolü yap (root ise atlanır)
                    needs_priv = bool(eff_cmd and eff_cmd[0] in ("sudo", "doas"))
                    if needs_priv and not is_root():
                        sudo_ok = _privilege_precheck_ok(eff_cmd, options.sudo_noninteractive)

                        import sys
                        is_interactive = bool(sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty())
                        if options.sudo_noninteractive:
                            is_interactive = False

                        if not sudo_ok and not is_interactive and not options.dry_run:
                            warn_msg = t("restore_warn_sudo_no_terminal", pm=pm)
                            logger.warning(warn_msg)
                            results["warnings"].append(warn_msg)
                            results["failed_packages"].append(f"{pm} ({t('restore_sudo_failed_tag')})")
                            continue

                    if pm in ["apt", "apt-get"] and not apt_updated:
                        if options.dry_run:
                            results["installed_packages"].append(t("restore_dry_run_apt_update"))
                        else:
                            apt_updated = True
                            self._notify("kurulum", t("restore_notify_apt_update"))
                            try:
                                proc_up = subprocess.run(
                                    _make_sudo_cmd(["sudo", "apt-get", "update"], options.sudo_noninteractive),
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,
                                    text=True,
                                    timeout=120,
                                    stdin=subprocess.DEVNULL if options.sudo_noninteractive else None,
                                    env=clean_subprocess_env({"DEBIAN_FRONTEND": "noninteractive"}),
                                )
                                if proc_up.returncode != 0:
                                    results["failed_packages"].append(f"{pm} update: {proc_up.stderr[:200]}")
                            except Exception as e:
                                results["failed_packages"].append(t("restore_err_update_error", pm=pm, error=str(e)))

                    cmd_str = " ".join(cmd)
                    if options.dry_run:
                        results["installed_packages"].append(f"[DRY-RUN] {desc}: {cmd_str}")
                    else:
                        self._notify("kurulum", t("restore_notify_installing_pkgs", desc=desc, count=len(pkg_list)))
                        timeout_sec = max(300, len(pkg_list) * 60)
                        run_env = clean_subprocess_env({"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"})
                        run_stdin = subprocess.DEVNULL if (options.sudo_noninteractive or not needs_priv) else None

                        # pipx install birçok sürümde tek seferde yalnızca tek paket kabul eder
                        if pm == "pipx" and len(pkg_list) > 1:
                            for single_pkg in pkg_list:
                                s_cmd, _ = get_install_command(pm, [single_pkg])
                                try:
                                    eff_s_cmd = _harden_pm_install_cmd(pm, s_cmd, options.sudo_noninteractive)
                                    s_proc = subprocess.run(
                                        eff_s_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, timeout=180, stdin=subprocess.DEVNULL, env=run_env
                                    )
                                    if s_proc.returncode == 0:
                                        results["installed_packages"].append(single_pkg)
                                    else:
                                        err_detail = s_proc.stderr[:200].strip() or t("restore_err_exit_code", code=s_proc.returncode)
                                        results["failed_packages"].append(f"{pm}:{single_pkg} ({err_detail})")
                                except FileNotFoundError:
                                    warn_msg = t("restore_warn_pm_not_installed", pm=pm)
                                    results["warnings"].append(warn_msg)
                                    results["failed_packages"].append(f"{pm} ({t('restore_pm_missing_tag')})")
                                    break
                                except subprocess.TimeoutExpired:
                                    results["failed_packages"].append(t("restore_err_single_pkg_timeout", pm=pm, pkg=single_pkg, sec=180))
                                except Exception as s_ex:
                                    results["failed_packages"].append(f"{pm}:{single_pkg} ({str(s_ex)})")
                            continue

                        try:
                            # 1. Adım: Toplu paket kurulumu dene
                            proc = subprocess.run(
                                eff_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, timeout=timeout_sec, stdin=run_stdin, env=run_env
                            )
                            if proc.returncode == 0:
                                results["installed_packages"].extend(pkg_list)
                            else:
                                # Toplu kurulum başarısız olduysa, hatalı paketleri ayıklamak için paket paket yeniden dene
                                self._notify("kurulum", t("restore_notify_batch_failed_trying_single", desc=desc))
                                consecutive_auth_or_timeout_failures = 0
                                for single_pkg in pkg_list:
                                    s_cmd, _ = get_install_command(pm, [single_pkg])
                                    try:
                                        eff_s_cmd = _harden_pm_install_cmd(pm, s_cmd, options.sudo_noninteractive)
                                        s_proc = subprocess.run(
                                            eff_s_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            text=True, timeout=120, stdin=run_stdin, env=run_env
                                        )
                                        if s_proc.returncode == 0:
                                            results["installed_packages"].append(single_pkg)
                                            consecutive_auth_or_timeout_failures = 0
                                        else:
                                            err_detail = s_proc.stderr[:200].strip() or t("restore_err_exit_code", code=s_proc.returncode)
                                            results["failed_packages"].append(f"{pm}:{single_pkg} ({err_detail})")
                                            # Yalnızca gerçek sudo yetki hataları sayılır; pacman/dnf "paket bulunamadı"
                                            # durumunda da 1 döndürdüğü için çıkış kodu tek başına ölçüt değildir.
                                            if _is_sudo_auth_failure(s_proc.stderr):
                                                consecutive_auth_or_timeout_failures += 1
                                            else:
                                                consecutive_auth_or_timeout_failures = 0
                                    except subprocess.TimeoutExpired:
                                        results["failed_packages"].append(t("restore_err_single_pkg_timeout", pm=pm, pkg=single_pkg, sec=120))
                                        consecutive_auth_or_timeout_failures += 1
                                    except Exception as s_ex:
                                        results["failed_packages"].append(f"{pm}:{single_pkg} ({str(s_ex)})")

                                    # B-9: Art arda yetki / zaman aşımı hatalarında erken çıkış (circuit breaker)
                                    if consecutive_auth_or_timeout_failures >= 3:
                                        cb_msg = t("restore_warn_consecutive_failures_exit", pm=pm)
                                        logger.warning(cb_msg)
                                        results["warnings"].append(cb_msg)
                                        break
                        except FileNotFoundError:
                            warn_msg = t("restore_warn_pm_not_installed", pm=pm)
                            logger.warning(warn_msg)
                            results["warnings"].append(warn_msg)
                            results["failed_packages"].append(f"{pm} ({t('restore_pm_missing_tag')})")
                        except subprocess.TimeoutExpired:
                            results["failed_packages"].append(t("restore_err_pkg_timeout", pm=pm, sec=timeout_sec))
                        except Exception as e:
                            results["failed_packages"].append(t("restore_err_pkg_error", pm=pm, error=str(e)))

                if driver_plan is not None and driver_plan.module_packages:
                    if options.install_module_drivers:
                        self._install_module_drivers(
                            driver_plan, results, options.dry_run, apt_updated,
                            sudo_noninteractive=options.sudo_noninteractive
                        )
                    else:
                        results["driver_report"] = {
                            "status": "skipped",
                            "message": t("driver_status_declined", pkgs=", ".join(driver_plan.module_packages)),
                            "packages": [],
                            "kernels": list(driver_plan.kernels),
                            "uncovered_kernels": [],
                            "removed": [],
                            "manual_command": "",
                        }

                # Ertelenen sürücü paketleri yalnızca sürücü kurulduysa ya da zaten varsa kurulur
                if deferred_driver_pkgs:
                    driver_status = (results.get("driver_report") or {}).get("status")
                    if driver_plan is not None and driver_status in ("installed", "already_present", "dry_run"):
                        self._install_deferred_driver_packages(
                            driver_plan, deferred_driver_pkgs, results, options.dry_run,
                            sudo_noninteractive=options.sudo_noninteractive
                        )
                    else:
                        results["skipped_driver_packages"].extend(deferred_driver_pkgs)

                if results["skipped_driver_packages"]:
                    results["skipped_driver_packages"] = sorted(set(results["skipped_driver_packages"]))
                    warn_msg = t(
                        "restore_warn_driver_pkgs_from_backup",
                        count=len(results["skipped_driver_packages"]),
                        pkgs=", ".join(results["skipped_driver_packages"])
                    )
                    logger.warning(warn_msg)
                    results["warnings"].append(warn_msg)

            # 4. Aşama: Sistem Durumu (dconf, crontab ve /etc referansları) Geri Yükleme
            state_src = self.source_dir / "system_state"
            if options.restore_system_state and state_src.exists():
                is_real_home = False
                try:
                    current_home = Path.home().resolve()
                    is_real_home = (target_home.resolve() == current_home)
                except Exception:
                    pass

                ref_dest = target_home / ".local" / "share" / "distronomad" / "system_state_reference"
                if options.dry_run:
                    results["restored_system_state"].append(f"[DRY-RUN] system_state -> {ref_dest}")
                else:
                    try:
                        ref_dest.parent.mkdir(parents=True, exist_ok=True)
                        safe_copytree(state_src, ref_dest, dirs_exist_ok=True)
                        results["restored_system_state"].append(str(ref_dest))
                    except Exception:
                        pass

                    # Çapraz dağıtım sistem grubu eşleşme ipucu (wheel <-> sudo, uucp <-> dialout, network <-> netdev)
                    groups_file = state_src / "user_groups.txt"
                    if groups_file.exists():
                        try:
                            src_fam_ss = detect_distro_family(self.manifest.system_info.distro_id, self.manifest.system_info.distro_like)
                            tgt_fam_ss = detect_distro_family(current_sys.distro_id, current_sys.distro_like)
                            if src_fam_ss != "unknown" and tgt_fam_ss != "unknown" and src_fam_ss != tgt_fam_ss:
                                saved_groups = [g.strip() for g in groups_file.read_text(encoding="utf-8", errors="ignore").splitlines() if g.strip()]
                                mapped_hints = [
                                    f"{g} -> {CROSS_DISTRO_GROUP_HINTS[g]}"
                                    for g in saved_groups
                                    if g in CROSS_DISTRO_GROUP_HINTS
                                ]
                                if mapped_hints:
                                    results["warnings"].append(
                                        t("restore_warn_group_name_diff", hints=", ".join(mapped_hints))
                                    )
                        except OSError:
                            pass

                    # Gerçek kullanıcı ev dizinine yükleniyorsa dconf ve crontab'ı da uygula
                    if is_real_home:
                        if self.transaction_dir:
                            tx_dir = self.transaction_dir
                        else:
                            tx_dir = target_home / ".config" / "distronomad" / "transactions"
                        tx_dir.mkdir(parents=True, exist_ok=True)

                        dconf_file = state_src / "dconf-settings.ini"
                        if dconf_file.exists() and shutil.which("dconf"):
                            bak_dconf_path = None
                            dconf_dump_ok = False
                            try:
                                proc_dump = subprocess.run(["dconf", "dump", "/"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
                                if proc_dump.returncode == 0:
                                    dconf_dump_ok = True
                                    dconf_bak_file = tx_dir / f"dconf_backup_{timestamp}.ini"
                                    dconf_bak_file.write_text(proc_dump.stdout, encoding="utf-8")
                                    bak_dconf_path = str(dconf_bak_file)
                                else:
                                    logger.warning(t("restore_warn_dconf_backup_code", code=proc_dump.returncode))
                            except Exception as ex:
                                logger.warning(t("restore_warn_dconf_backup_error", error=str(ex)))

                            # B-1: Geri yükleme öncesi anlık görüntü alınamazsa sistem durumu geri yüklemesini hiç yapma ve uyar
                            if not dconf_dump_ok:
                                warn_msg = t("restore_warn_dconf_snapshot_failed")
                                logger.warning(warn_msg)
                                results["warnings"].append(warn_msg)
                            else:
                                transaction_ops.append({
                                    "type": "system_state_dconf",
                                    "path": "dconf",
                                    "backup_path": bak_dconf_path,
                                    "is_dir": False
                                })

                                try:
                                    with open(dconf_file, "r", encoding="utf-8") as df:
                                        subprocess.run(["dconf", "load", "/"], stdin=df, timeout=10)
                                    results["restored_system_state"].append(t("restore_tag_dconf_settings"))
                                except Exception as e:
                                    results["warnings"].append(t("restore_warn_dconf_load_failed", error=str(e)))

                        cron_file = state_src / "crontab.txt"
                        if cron_file.exists() and shutil.which("crontab"):
                            bak_cron_path = None
                            cron_snapshot_ok = False
                            had_no_crontab = False
                            try:
                                proc_cron = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
                                if proc_cron.returncode == 0:
                                    cron_snapshot_ok = True
                                    cron_bak_file = tx_dir / f"crontab_backup_{timestamp}.txt"
                                    cron_bak_file.write_text(proc_cron.stdout, encoding="utf-8")
                                    bak_cron_path = str(cron_bak_file)
                                else:
                                    stderr_cron = ((proc_cron.stderr or "") + (proc_cron.stdout or "")).lower()
                                    if "no crontab" in stderr_cron:
                                        cron_snapshot_ok = True
                                        had_no_crontab = True
                                    else:
                                        logger.warning(t("restore_warn_crontab_backup_stderr", error=stderr_cron))
                            except Exception as ex:
                                logger.warning(t("restore_warn_crontab_backup_error", error=str(ex)))

                            # B-1: Geri yükleme öncesi anlık görüntü alınamazsa sistem durumu geri yüklemesini hiç yapma ve uyar
                            if not cron_snapshot_ok:
                                warn_msg = t("restore_warn_crontab_snapshot_failed")
                                logger.warning(warn_msg)
                                results["warnings"].append(warn_msg)
                            else:
                                transaction_ops.append({
                                    "type": "system_state_crontab",
                                    "path": "crontab",
                                    "backup_path": bak_cron_path,
                                    "had_no_crontab": had_no_crontab,
                                    "is_dir": False
                                })

                                try:
                                    subprocess.run(["crontab", str(cron_file)], timeout=5)
                                    results["restored_system_state"].append(t("restore_tag_crontab_settings"))
                                except Exception as e:
                                    results["warnings"].append(t("restore_warn_crontab_load_failed", error=str(e)))
    
            self._notify("tamamlandı", t("restore_notify_completed"), percent=100.0)
            return results
        finally:
            if keepalive:
                keepalive.stop()
            _save_transaction_log()

    def _install_module_drivers(
        self,
        plan: "drivers.DriverPlan",
        results: Dict[str, Any],
        dry_run: bool,
        apt_updated: bool,
        sudo_noninteractive: bool = False
    ) -> None:
        """
        Çekirdek modülü kuran sürücüleri (NVIDIA, Broadcom wl) ayrı bir adımda kurar:
        engel varsa hiç kurmaz, kurulumdan sonra modülün açılacak çekirdekler için oluştuğunu doğrular,
        oluşmadıysa yalnızca bu adımda gelen paketleri kaldırarak sistemi önceki haline döndürür.
        Böylece açık kaynak sürücü devre dışı kalıp yerine çalışan bir sürücü gelmemesi (siyah ekran) önlenir.
        """
        pm = plan.package_manager
        module_list = ", ".join(plan.module_packages)
        kernels_str = ", ".join(plan.kernels)
        report: Dict[str, Any] = {
            "status": "",
            "message": "",
            "packages": [],
            "kernels": list(plan.kernels),
            "uncovered_kernels": [],
            "removed": [],
            "manual_command": "",
        }
        results["driver_report"] = report

        def _skip(reasons: List[str]) -> None:
            msg = t("driver_status_skipped", pkgs=module_list, reasons=" ".join(reasons))
            if plan.distro_tool:
                msg = f"{msg} {t('driver_plan_distro_tool', tool=plan.distro_tool)}"
            report["status"] = "skipped"
            report["message"] = msg
            logger.warning(msg)

        def _mark_failed(reason: str) -> None:
            for mod_pkg in plan.module_packages:
                results["failed_packages"].append(f"{pm}:{mod_pkg} ({t('driver_failed_tag')})")
            logger.warning(reason)

        if plan.already_present:
            report["status"] = "already_present"
            report["message"] = t("driver_status_already", kernels=kernels_str)
            return

        if plan.blockers:
            _skip(plan.blockers)
            return

        if not dry_run and not drivers.sudo_ready(allow_prompt=not sudo_noninteractive):
            _skip([t("driver_block_sudo")])
            return

        # Paket listeleri güncel değilse depo denetiminden önce güncelle
        if pm in ("apt", "apt-get") and not apt_updated and not dry_run:
            self._notify("kurulum", t("restore_notify_apt_update"))
            try:
                subprocess.run(
                    _make_sudo_cmd(["sudo", "apt-get", "update"], sudo_noninteractive),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120
                )
            except Exception as e:
                logger.warning(t("restore_err_update_error", pm=pm, error=str(e)))

        required = plan.module_packages + plan.header_packages
        missing = [p for p in required if drivers.package_available(pm, p) is not True]
        if missing:
            _skip([t("driver_block_not_in_repo", pkgs=", ".join(missing))])
            return
        optional = [p for p in plan.optional_packages if drivers.package_available(pm, p) is True]

        to_install = required + optional
        cmd, desc = drivers.driver_install_command(pm, to_install)
        if not cmd:
            _skip([t("driver_block_family")])
            return
        report["packages"] = list(to_install)

        if dry_run:
            results["installed_packages"].append(f"[DRY-RUN] {desc}: {' '.join(cmd)}")
            report["status"] = "dry_run"
            report["message"] = t("driver_status_dry_run", kernels=kernels_str)
            return

        before = drivers.installed_package_set(pm)
        if before is None:
            _skip([t("driver_block_pkg_list")])
            return

        self._notify("sürücü", t("driver_notify_installing", pkgs=", ".join(to_install)))
        install_error = ""
        eff_cmd = _make_sudo_cmd(cmd, sudo_noninteractive)
        try:
            proc = subprocess.run(
                eff_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                timeout=drivers.DRIVER_INSTALL_TIMEOUT
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                install_error = detail[-300:] if detail else t("restore_err_exit_code", code=proc.returncode)
        except subprocess.TimeoutExpired:
            install_error = t("driver_err_timeout", sec=drivers.DRIVER_INSTALL_TIMEOUT)
        except Exception as e:
            install_error = str(e)

        # Fedora'da akmods modülü arka planda derler; doğrulamadan önce derlemeyi bekle
        if not install_error and pm == "dnf" and shutil.which("akmods"):
            self._notify("sürücü", t("driver_notify_building"))
            for kver in plan.kernels:
                try:
                    akmods_cmd = _make_sudo_cmd(["sudo", "akmods", "--force", "--kernels", kver], sudo_noninteractive)
                    subprocess.run(
                        akmods_cmd,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                        timeout=drivers.DRIVER_INSTALL_TIMEOUT
                    )
                except Exception as e:
                    logger.warning(str(e))

        after = drivers.installed_package_set(pm)
        removed = sorted(before - after) if after is not None else []

        self._notify("sürücü", t("driver_notify_verifying"))
        missing_kernels = [
            k for k in plan.kernels
            if not all(drivers.module_present(k, grp) for grp in plan.module_groups)
        ]
        if not install_error and not missing_kernels:
            results["installed_packages"].extend(to_install)
            report["status"] = "installed"
            msg = t("driver_status_installed", kernels=kernels_str)
            uncovered = [
                k for k in getattr(plan, "extra_kernels", [])
                if not all(drivers.module_present(k, grp) for grp in plan.module_groups)
            ]
            report["uncovered_kernels"] = uncovered
            if uncovered:
                msg = f"{msg} {t('driver_warn_uncovered_kernels', kernels=', '.join(uncovered))}"
            if removed:
                msg = f"{msg} {t('driver_note_packages_replaced', pkgs=', '.join(removed))}"
            report["message"] = msg
            return

        if install_error:
            reason = t("driver_reason_install_failed", error=install_error)
        else:
            reason = t("driver_reason_module_missing", kernels=", ".join(missing_kernels))
        _mark_failed(reason)
        report.update(self._rollback_new_packages(pm, before, after, to_install, reason, sudo_noninteractive))

    def _rollback_new_packages(
        self,
        pm: str,
        before: set,
        after: Optional[set],
        to_install: List[str],
        reason: str,
        sudo_noninteractive: bool = False
    ) -> Dict[str, Any]:
        """
        Başarısız korumalı kurulumu geri alır: yalnızca o adımda gelen paketleri kaldırır, adımın kaldırdığı
        ya da yerine koyduğu paketleri geri kurar. Dönen sözlük: status, message, manual_command, removed.
        """
        report: Dict[str, Any] = {"status": "", "message": "", "manual_command": "", "removed": []}

        if after is None:
            # Bu adımda neyin kurulduğu bilinemiyor: kaldırma komutu kullanıcıya gösterilir
            manual = " ".join(drivers.removal_command(pm, to_install))
            report["status"] = "rollback_failed"
            report["manual_command"] = manual
            report["message"] = t("driver_status_rollback_failed", reason=reason, cmd=manual)
            logger.error(report["message"])
            return report

        new_pkgs = sorted(after - before)
        removed = sorted(before - after)
        if not new_pkgs and not removed:
            report["status"] = "failed"
            report["message"] = t("driver_status_failed", reason=reason)
            return report

        rm_ok = True
        rm_cmd: List[str] = []
        if new_pkgs:
            rm_cmd = drivers.removal_command(pm, new_pkgs)
            self._notify("sürücü", t("driver_notify_removing", count=len(new_pkgs)))
            eff_rm_cmd = _make_sudo_cmd(rm_cmd, sudo_noninteractive)
            try:
                rm_proc = subprocess.run(eff_rm_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600)
                rm_ok = rm_proc.returncode == 0
            except Exception as e:
                logger.warning(str(e))
                rm_ok = False

        if rm_ok:
            if removed:
                reinstall_cmd, _ = drivers.driver_install_command(pm, removed)
                eff_reinstall_cmd = _make_sudo_cmd(reinstall_cmd, sudo_noninteractive)
                self._notify("sürücü", t("driver_notify_reinstalling", pkgs=", ".join(removed)))
                reinstall_ok = False
                if eff_reinstall_cmd:
                    try:
                        reinstall_proc = subprocess.run(
                            eff_reinstall_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            timeout=drivers.DRIVER_INSTALL_TIMEOUT
                        )
                        reinstall_ok = reinstall_proc.returncode == 0
                    except Exception as e:
                        logger.warning(str(e))
                if reinstall_ok:
                    report["status"] = "rolled_back"
                    report["removed"] = new_pkgs
                    base_msg = t("driver_status_rolled_back", reason=reason, count=len(new_pkgs)) if new_pkgs else t("driver_status_failed", reason=reason)
                    report["message"] = f"{base_msg} {t('driver_note_packages_restored', pkgs=', '.join(removed))}"
                else:
                    manual_parts = [" ".join(rm_cmd)] if rm_cmd else []
                    if reinstall_cmd:
                        manual_parts.append(" ".join(reinstall_cmd))
                    manual = " && ".join(manual_parts)
                    report["status"] = "rollback_failed"
                    report["manual_command"] = manual
                    report["message"] = t("driver_status_rollback_failed", reason=reason, cmd=manual)
                    logger.error(report["message"])
            else:
                report["status"] = "rolled_back"
                report["removed"] = new_pkgs
                report["message"] = t("driver_status_rolled_back", reason=reason, count=len(new_pkgs))
        else:
            manual_parts = [" ".join(rm_cmd)] if rm_cmd else []
            if removed:
                reinstall_cmd, _ = drivers.driver_install_command(pm, removed)
                if reinstall_cmd:
                    manual_parts.append(" ".join(reinstall_cmd))
            manual = " && ".join(manual_parts)
            report["status"] = "rollback_failed"
            report["manual_command"] = manual
            report["message"] = t("driver_status_rollback_failed", reason=reason, cmd=manual)
            logger.error(report["message"])
        return report

    def _install_deferred_driver_packages(
        self,
        plan: "drivers.DriverPlan",
        packages: List[str],
        results: Dict[str, Any],
        dry_run: bool,
        sudo_noninteractive: bool = False
    ) -> None:
        """
        Yedek listesinden ertelenen sürücü paketlerini (ör. nvidia-settings) sürücü kurulduktan ya da zaten
        var olduğu anlaşıldıktan sonra aynı korumayla kurar: kurulumdan sonra modül zorunlu çekirdeklerde
        yoksa yalnızca bu adımda gelen paketler kaldırılır, adımın kaldırdığı paketler geri kurulur.
        """
        pm = plan.package_manager
        report = results.setdefault("driver_report", {})

        available = [p for p in packages if drivers.package_available(pm, p) is True]
        results["skipped_driver_packages"].extend(p for p in packages if p not in available)
        if not available:
            return

        cmd, desc = drivers.driver_install_command(pm, available)
        if not cmd:
            results["skipped_driver_packages"].extend(available)
            return
        if dry_run:
            results["installed_packages"].append(f"[DRY-RUN] {desc}: {' '.join(cmd)}")
            return

        before = drivers.installed_package_set(pm)
        if before is None:
            results["skipped_driver_packages"].extend(available)
            return

        self._notify("sürücü", t("driver_notify_installing_deferred", pkgs=", ".join(available)))
        install_error = ""
        try:
            proc = subprocess.run(
                _make_sudo_cmd(cmd, sudo_noninteractive), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=drivers.DRIVER_INSTALL_TIMEOUT
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                install_error = detail[-300:] if detail else t("restore_err_exit_code", code=proc.returncode)
        except subprocess.TimeoutExpired:
            install_error = t("driver_err_timeout", sec=drivers.DRIVER_INSTALL_TIMEOUT)
        except Exception as e:
            install_error = str(e)

        after = drivers.installed_package_set(pm)
        missing_kernels = [
            k for k in plan.kernels
            if not all(drivers.module_present(k, grp) for grp in plan.module_groups)
        ]
        if not install_error and not missing_kernels:
            results["installed_packages"].extend(available)
            report["deferred_installed"] = list(available)
            note = t("driver_note_deferred_installed", pkgs=", ".join(available))
            report["message"] = f"{report.get('message', '')} {note}".strip()
            return

        if install_error:
            reason = t("driver_reason_install_failed", error=install_error)
        else:
            reason = t("driver_reason_module_missing", kernels=", ".join(missing_kernels))
        for name in available:
            results["failed_packages"].append(f"{pm}:{name} ({t('driver_failed_tag')})")
        logger.warning(reason)

        outcome = self._rollback_new_packages(pm, before, after, available, reason, sudo_noninteractive)
        report["deferred_status"] = outcome["status"]
        note = t("driver_note_deferred_failed", msg=outcome["message"])
        report["message"] = f"{report.get('message', '')} {note}".strip()
        if outcome["status"] == "rollback_failed":
            # Sistem tutarsız kalmış olabilir: genel durum da kritik gösterilir
            report["status"] = "rollback_failed"
            report["manual_command"] = outcome["manual_command"]

    def cleanup(self):
        """Geçici açılan dizini ve şifresi çözülmüş geçici dosyaları temizler."""
        if self.temp_extracted_dir and self.temp_extracted_dir.exists():
            shutil.rmtree(self.temp_extracted_dir, ignore_errors=True)
            self.temp_extracted_dir = None
        if self.merged_extracted_dir and self.merged_extracted_dir.exists():
            shutil.rmtree(self.merged_extracted_dir, ignore_errors=True)
            self.merged_extracted_dir = None
        if self.decrypted_temp_file and self.decrypted_temp_file.parent.exists():
            shutil.rmtree(self.decrypted_temp_file.parent, ignore_errors=True)
            self.decrypted_temp_file = None


def _same_transaction_records(target_tx: Path, data: Dict[str, Any]) -> List[Tuple[Path, Dict[str, Any]]]:
    """
    Bir geri yükleme işlemi iki dosyaya kaydedilir (restore_<zaman>.json ve last_restore.json). Açılan dosya dışında
    aynı işlemi (aynı zaman damgası ve oluşturulma anı) kaydeden diğer dosyayı ve içeriğini döndürür.
    """
    ts = data.get("timestamp")
    if not ts:
        return []
    records: List[Tuple[Path, Dict[str, Any]]] = []
    for cand in (target_tx.parent / "last_restore.json", target_tx.parent / f"restore_{ts}.json"):
        try:
            if not cand.exists() or cand.resolve() == target_tx.resolve():
                continue
            with open(cand, "r", encoding="utf-8") as f:
                other = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(other, dict) and other.get("timestamp") == ts and other.get("created_at") == data.get("created_at"):
            records.append((cand, other))
    return records


def rollback_restore(
    transaction_file: Optional[Path] = None,
    progress_callback: Optional[Callable[[ProgressUpdate], None]] = None,
    transaction_dir: Optional[Path] = None,
    target_home: Optional[Union[Path, str]] = None
) -> Dict[str, Any]:
    """
    En son yapılan veya belirtilen geri yükleme işlemini geri alır (Rollback / Undo Restore).
    Yedeğe alınmış (.bak) dosyaları orijinal yerlerine taşır ve yeni oluşturulan dosyaları kaldırır.
    """
    if transaction_file is None:
        if transaction_dir:
            target_tx = Path(transaction_dir) / "last_restore.json"
        elif target_home:
            target_tx = Path(target_home) / ".config" / "distronomad" / "transactions" / "last_restore.json"
        else:
            home = Path(os.environ.get("HOME") or Path.home())
            target_tx = home / ".config" / "distronomad" / "transactions" / "last_restore.json"
    else:
        target_tx = Path(transaction_file)

    if not target_tx.exists():
        raise FileNotFoundError(t("restore_err_tx_log_not_found", path=str(target_tx)))

    with open(target_tx, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Aynı işlem ikinci kez geri alınırsa, ilk geri almadan sonra aynı yollarda oluşturulan
    # kullanıcı dosyaları ("created" kayıtları) silinir ve crontab yeniden kaldırılır; bu yüzden engellenir.
    # İşlem iki dosyada kayıtlı olduğundan diğer dosyadaki işaret de denetlenir.
    sibling_records = _same_transaction_records(target_tx, data)
    already_rolled_back = data.get("rolled_back_at") or next(
        (other.get("rolled_back_at") for _, other in sibling_records if other.get("rolled_back_at")), None
    )
    if already_rolled_back:
        raise RuntimeError(t("restore_err_already_rolled_back", time=already_rolled_back))

    operations = data.get("operations", [])
    reverted_files = []
    removed_created = []
    unrecoverable_files = []
    warnings = []
    errors = []

    total_ops = len(operations)
    for idx, op in enumerate(reversed(operations), 1):
        op_type = op.get("type")
        orig_path = Path(op["path"])
        bak_path = Path(op["backup_path"]) if op.get("backup_path") else None

        if progress_callback:
            progress_callback(ProgressUpdate(
                phase="geri_alma",
                message=t("restore_notify_rollback_item", name=orig_path.name),
                current_item=orig_path.name,
                processed_count=idx,
                total_count=total_ops,
                percent=(idx / total_ops) * 100 if total_ops > 0 else 100.0
            ))

        try:
            if op_type == "replaced" and bak_path and bak_path.exists():
                if orig_path.is_dir() and not orig_path.is_symlink():
                    shutil.rmtree(orig_path, ignore_errors=True)
                elif orig_path.exists() or orig_path.is_symlink():
                    orig_path.unlink(missing_ok=True)
                shutil.move(bak_path, orig_path)
                reverted_files.append(str(orig_path))

            elif op_type == "created":
                if orig_path.is_dir() and not orig_path.is_symlink():
                    shutil.rmtree(orig_path, ignore_errors=True)
                elif orig_path.exists() or orig_path.is_symlink():
                    orig_path.unlink(missing_ok=True)
                removed_created.append(str(orig_path))

            elif op_type == "overwritten":
                # B-8: 'overwrite' stratejisinde ezilen dosyalar rollback sonucunda 'geri alınamadı' olarak raporlanır
                msg = t("restore_err_rollback_overwritten", path=str(orig_path))
                errors.append(msg)
                unrecoverable_files.append(str(orig_path))
                logger.warning(msg)

            elif op_type == "system_state_dconf":
                if bak_path and Path(bak_path).exists() and shutil.which("dconf"):
                    with open(bak_path, "r", encoding="utf-8") as bf:
                        subprocess.run(["dconf", "load", "/"], stdin=bf, timeout=10)
                    Path(bak_path).unlink(missing_ok=True)
                    reverted_files.append("dconf")
                else:
                    # B-1: Rollback hiçbir koşulda dconf reset -f / çalıştırmaz, yalnızca uyarır
                    warn_msg = t("restore_warn_rollback_dconf_no_snapshot")
                    logger.warning(warn_msg)
                    warnings.append(warn_msg)

            elif op_type == "system_state_crontab":
                if bak_path and Path(bak_path).exists() and shutil.which("crontab"):
                    subprocess.run(["crontab", str(bak_path)], timeout=5)
                    Path(bak_path).unlink(missing_ok=True)
                    reverted_files.append("crontab")
                elif op.get("had_no_crontab") is True and shutil.which("crontab"):
                    # B-1: Yalnızca geri yükleme öncesinde gerçekten hiç crontab olmadığı kesin olarak kaydedildiyse crontab -r çalıştırılır
                    subprocess.run(["crontab", "-r"], timeout=5)
                    removed_created.append("crontab")
                else:
                    warn_msg = t("restore_warn_rollback_crontab_no_snapshot")
                    logger.warning(warn_msg)
                    warnings.append(warn_msg)

        except Exception as e:
            errors.append(f"{orig_path}: {str(e)}")

    data["rolled_back_at"] = datetime.now().isoformat()
    try:
        with open(target_tx, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass
    for sibling_path, other in sibling_records:
        other["rolled_back_at"] = data["rolled_back_at"]
        try:
            with open(sibling_path, "w", encoding="utf-8") as f:
                json.dump(other, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    return {
        "success": len(errors) == 0,
        "reverted_files": reverted_files,
        "removed_created": removed_created,
        "unrecoverable_files": unrecoverable_files,
        "errors": errors,
        "warnings": warnings,
        "transaction_file": str(target_tx)
    }
