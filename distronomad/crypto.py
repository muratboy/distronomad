"""
DistroNomad - Güvenli AES-256 PBKDF2 Şifreleme ve Çözme Motoru (Crypto Engine).
Hassas SSH, GPG, kimlik bilgileri ve kişisel dosyalar için endüstri standardı şifreleme sağlar.
"""

from __future__ import annotations
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional

from distronomad.i18n import t
from distronomad.sysutil import clean_subprocess_env


# OpenSSL Salted Başlık Sabiti (Magic Header)
OPENSSL_SALTED_MAGIC = b"Salted__"

# Şifre çözülen verinin başında beklenen arşiv imzaları
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
GZIP_MAGIC = b"\x1f\x8b\x08"
TAR_MAGIC_OFFSET = 257
ARCHIVE_HEADER_PROBE_BYTES = 512

# Gerçek parola/biçim hatalarını sistem/G/Ç/kütüphane hatalarından ayırmak için belirteçler
_SYSTEM_ERROR_MARKERS = (
    "no space left",
    "permission denied",
    "read-only file system",
    "input/output error",
    "file too large",
    "unknown option",
    "unrecognized",
    "cannot open shared object",
    "relocation error",
    "symbol lookup error",
    "version 'openssl",
    "error writing output file",
    "broken pipe",
    "no such file or directory",
)
_BAD_PASSWORD_MARKERS = (
    "bad decrypt",
    "bad magic number",
    "wrong final block length",
    "evp_decryptfinal",
    "evp_cipherfinal",
    "bad padding",
    "pkcs7",
    "digital envelope routines",
)


def is_bad_password_stderr(stderr_text: str) -> bool:
    """
    OpenSSL stderr çıktısının gerçek bir parola/biçim hatasına mı yoksa sistem/G/Ç/kütüphane
    hatasına mı (disk dolu, izin, LibreSSL uyumsuzluğu, libcrypto hatası vb.) ait olduğunu ayırır.
    """
    low = (stderr_text or "").lower()
    if any(m in low for m in _SYSTEM_ERROR_MARKERS):
        return False
    return any(m in low for m in _BAD_PASSWORD_MARKERS)


def password_candidates(password: str) -> list[str]:
    """
    Çözme sırasında önce girilen parolayı birebir dener; başında/sonunda boşluk varsa
    eski TUI (.strip()) ile şifrelenmiş yedekler için kırpılmış biçimini de yedek aday sunar.
    """
    stripped = password.strip()
    if stripped and stripped != password:
        return [password, stripped]
    return [password]


def looks_like_archive(head: bytes) -> bool:
    """
    Şifresi çözülen verinin başı yedeklerin kullandığı bir arşiv biçimine (zstd, gzip veya tar) benziyor mu?
    AES-CBC kimlik doğrulamasız olduğu için yanlış parola yaklaşık 256'da bir geçerli dolgu üretir ve openssl hata
    vermez; o durumda çıkan baytlar rastgeledir ve bu denetim yanlış parolayı arşiv bozuk sanılmadan yakalar.
    """
    return (
        head.startswith(ZSTD_MAGIC)
        or head.startswith(GZIP_MAGIC)
        or head[TAR_MAGIC_OFFSET:TAR_MAGIC_OFFSET + 5] == b"ustar"
    )


class EncryptedArchiveWriter:
    """
    Yazılan baytları AES-256-CBC ve PBKDF2 (100.000 iterasyon) ile şifreleyip doğrudan hedef dosyaya yazan akış.
    encrypt_archive ile aynı biçimi üretir, ancak düz metin hiçbir diske yazılmaz.

    Parola ayrı bir borudan aktarılır (argv'de görünmez). Şifreli çıktıyı openssl değil bu süreç yazar; böylece
    hedef diskteki yazma hataları (FAT32'de EFBIG, dolu diskte ENOSPC) gerçek errno değeriyle yükselir.
    """

    _CHUNK_SIZE = 1024 * 1024

    def __init__(self, output_file: Path | str, password: str):
        if not password:
            raise ValueError(t("crypto_err_password_required_for_encryption"))
        if not shutil.which("openssl"):
            raise RuntimeError(t("crypto_err_openssl_required_for_encryption"))

        self.target = Path(output_file)
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self._closed = False
        self._bytes_written = 0
        self._pump_error: Optional[BaseException] = None
        self._stderr_text = ""

        # 0o600 ile önceden oluştur (umask'tan bağımsız)
        self._out = os.fdopen(os.open(self.target, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "wb")
        pw_read, pw_write = os.pipe()
        try:
            self._proc = subprocess.Popen(
                [
                    "openssl", "enc", "-aes-256-cbc",
                    "-pbkdf2", "-iter", "100000",
                    "-md", "sha256",
                    "-salt",
                    "-pass", f"fd:{pw_read}"
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(pw_read,),
                env=clean_subprocess_env()
            )
        except BaseException:
            os.close(pw_write)
            self._out.close()
            raise
        finally:
            os.close(pw_read)

        try:
            os.write(pw_write, password.encode("utf-8") + b"\n")
        except OSError:
            pass  # openssl hemen sonlandıysa nedeni close()/write() sırasında stderr'den bildirilir
        finally:
            os.close(pw_write)

        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _write_out(self, chunk: bytes) -> None:
        self._out.write(chunk)

    def _pump(self) -> None:
        """openssl'in şifreli çıktısını hedef dosyaya aktarır."""
        stdout = self._proc.stdout
        try:
            while True:
                chunk = stdout.read1(self._CHUNK_SIZE)
                if not chunk:
                    break
                self._write_out(chunk)
            self._out.flush()
        except BaseException as e:
            self._pump_error = e
            # Okuma ucu kapanınca openssl yazamayıp sonlanır, ana akış da BrokenPipeError alır
            try:
                stdout.close()
            except Exception:
                pass

    def _shutdown(self, kill: bool) -> None:
        """openssl sürecini ve aktarım iş parçacığını sonlandırır, hata metnini saklar."""
        try:
            self._proc.stdin.close()
        except (OSError, ValueError):
            pass
        if kill:
            try:
                self._proc.kill()
            except OSError:
                pass
        self._thread.join()
        self._proc.wait()
        try:
            self._stderr_text = self._proc.stderr.read().decode("utf-8", errors="replace").strip()
            self._proc.stderr.close()
        except (OSError, ValueError):
            pass
        try:
            self._out.close()
        except OSError as e:
            if self._pump_error is None:
                self._pump_error = e

    def _raise_failure(self) -> None:
        if self._pump_error is not None:
            raise self._pump_error
        raise RuntimeError(t("crypto_err_encryption_failed", error=self._stderr_text))

    @property
    def closed(self) -> bool:
        return self._closed

    def writable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._bytes_written

    def write(self, data) -> int:
        if self._closed:
            raise ValueError("I/O operation on closed file.")
        try:
            self._proc.stdin.write(data)
        except BrokenPipeError:
            self._closed = True
            self._shutdown(kill=True)
            self._raise_failure()
        n = memoryview(data).nbytes
        self._bytes_written += n
        return n

    def flush(self) -> None:
        if self._closed:
            return
        try:
            self._proc.stdin.flush()
        except BrokenPipeError:
            self._closed = True
            self._shutdown(kill=True)
            self._raise_failure()

    def close(self) -> None:
        """Akışı bitirir; şifreleme veya hedef dosyaya yazma başarısızsa hatayı yükseltir."""
        if self._closed:
            return
        self._closed = True
        self._shutdown(kill=False)
        if self._pump_error is not None or self._proc.returncode != 0:
            self._raise_failure()

    def __enter__(self) -> "EncryptedArchiveWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.close()
        elif not self._closed:
            # Akış yarıda kaldı: openssl beklenmeden sonlandırılır (yarım dosyayı çağıran siler)
            self._closed = True
            self._shutdown(kill=True)
        return False


def is_encrypted_file(file_path: Path | str) -> bool:
    """Verilen dosyanın AES-256 şifreli olup olmadığını kontrol eder."""
    p = Path(file_path)
    if not p.exists() or p.is_dir():
        return False

    if str(p).endswith(".enc"):
        return True

    # Dosya başlığını (Magic Bytes) kontrol et
    try:
        with open(p, "rb") as f:
            header = f.read(8)
            return header == OPENSSL_SALTED_MAGIC
    except Exception:
        return False


def encrypt_archive(source_file: Path, output_file: Optional[Path], password: str) -> Path:
    """
    Belirtilen arşivi veya dosyayı AES-256-CBC ve PBKDF2 (100.000 iterasyon) ile şifreler.
    Çıktı uzantısı varsayılan olarak .enc olur.
    """
    if not password:
        raise ValueError(t("crypto_err_password_required_for_encryption"))

    src = Path(source_file)
    if not src.exists():
        raise FileNotFoundError(t("crypto_err_source_not_found", path=str(src)))

    if output_file is None:
        target = Path(f"{src}.enc")
    else:
        target = Path(output_file)

    target.parent.mkdir(parents=True, exist_ok=True)
    # 0o600 ile önceden oluştur (umask'tan bağımsız)
    fd = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    os.close(fd)

    if not shutil.which("openssl"):
        raise RuntimeError(t("crypto_err_openssl_required_for_encryption"))

    cmd = [
        "openssl", "enc", "-aes-256-cbc",
        "-pbkdf2", "-iter", "100000",
        "-md", "sha256",
        "-salt",
        "-in", str(src),
        "-out", str(target),
        "-pass", "stdin"
    ]

    res = subprocess.run(
        cmd,
        input=password.encode("utf-8") + b"\n",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=clean_subprocess_env(),
    )
    if res.returncode != 0:
        err_text = res.stderr.decode("utf-8", errors="replace").strip() if isinstance(res.stderr, (bytes, bytearray)) else str(res.stderr).strip()
        raise RuntimeError(t("crypto_err_encryption_failed", error=err_text))

    try:
        os.chmod(target, 0o600)
    except OSError:
        pass

    return target


def decrypt_archive(encrypted_file: Path, output_file: Optional[Path], password: str) -> Path:
    """
    AES-256 ile şifrelenmiş arşivi çözer.
    Parola yanlışsa ValueError fırlatır.
    """
    if not password:
        raise ValueError(t("crypto_err_password_required_for_decryption"))

    enc = Path(encrypted_file)
    if not enc.exists():
        raise FileNotFoundError(t("crypto_err_encrypted_not_found", path=str(enc)))

    if output_file is None:
        # .enc uzantısını kaldır
        name = enc.name[:-4] if enc.name.endswith(".enc") else f"{enc.name}.dec"
        target = enc.parent / name
    else:
        target = Path(output_file)

    target.parent.mkdir(parents=True, exist_ok=True)
    # 0o600 ile önceden oluştur (umask'tan bağımsız)
    fd = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    os.close(fd)

    if not shutil.which("openssl"):
        raise RuntimeError(t("crypto_err_openssl_required_for_decryption"))

    cmd = [
        "openssl", "enc", "-d", "-aes-256-cbc",
        "-pbkdf2", "-iter", "100000",
        "-md", "sha256",
        "-in", str(enc),
        "-out", str(target),
        "-pass", "stdin"
    ]

    last_bad_pwd_exc: Optional[ValueError] = None
    for cand_pwd in password_candidates(password):
        # 0o600 ile önceden oluştur (umask'tan bağımsız, her aday denemesinde garanti et)
        fd = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        os.close(fd)
        res = subprocess.run(
            cmd,
            input=cand_pwd.encode("utf-8") + b"\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=clean_subprocess_env(),
        )
        if res.returncode != 0:
            if target.exists():
                target.unlink(missing_ok=True)
            err = (
                res.stderr.decode("utf-8", errors="replace").strip()
                if isinstance(res.stderr, (bytes, bytearray))
                else str(res.stderr).strip()
            )
            if is_bad_password_stderr(err):
                last_bad_pwd_exc = ValueError(t("archive_err_bad_password_or_corrupt"))
                continue
            raise RuntimeError(t("crypto_err_decryption_failed", error=err))

        # Yanlış parola bazen geçerli dolgu üretir ve openssl başarılı döner: çıktı bir arşiv değilse parola hatalıdır
        try:
            with open(target, "rb") as f:
                head = f.read(ARCHIVE_HEADER_PROBE_BYTES)
        except OSError:
            head = b""
        if not looks_like_archive(head):
            target.unlink(missing_ok=True)
            last_bad_pwd_exc = ValueError(t("archive_err_bad_password_or_corrupt"))
            continue

        return target

    if last_bad_pwd_exc is not None:
        raise last_bad_pwd_exc
    raise ValueError(t("archive_err_bad_password_or_corrupt"))
