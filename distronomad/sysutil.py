"""
DistroNomad - Sistem Ortamı, Alt Süreç İzolasyonu ve Dağıtım Yardımcıları.
PyInstaller LD_LIBRARY_PATH sızıntılarını temizler, /usr/sbin yollarını destekler,
yetki yükseltme aracı (root / sudo / doas), SELinux ve salt-okunur (immutable)
sistem tespiti sağlar.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional


_SBIN_DIRS = ("/usr/sbin", "/sbin")
_BASIC_TTY_TERMS = frozenset({"linux", "dumb", "vt100", "vt220", "cons25"})


def clean_subprocess_env(
    extra: Optional[Dict[str, str]] = None,
    *,
    include_sbin: bool = False,
) -> Dict[str, str]:
    """
    Harici sistem ikilileri (openssl, apt-get, dnf, pacman, zypper, flatpak, dconf vb.)
    için temiz ortam sözlüğü üretir.
    - PyInstaller (--onefile) ikilisinin LD_LIBRARY_PATH başına eklediği _MEIPASS dizinini
      temizleyerek sistem ikililerinin paketlenmiş eski libcrypto/libstdc++ yüklemesini önler.
    - include_sbin=True ise Debian/Pardus/openSUSE/Slackware gibi /usr/sbin'i normal kullanıcı
      PATH'ine almayan sistemler için /usr/sbin ve /sbin yollarını PATH sonuna ekler.
    """
    env = dict(os.environ)

    if getattr(sys, "frozen", False) or "LD_LIBRARY_PATH_ORIG" in env:
        orig_ld = env.get("LD_LIBRARY_PATH_ORIG")
        if orig_ld is not None:
            if orig_ld:
                env["LD_LIBRARY_PATH"] = orig_ld
            else:
                env.pop("LD_LIBRARY_PATH", None)
        else:
            meipass = getattr(sys, "_MEIPASS", None)
            cur_ld = env.get("LD_LIBRARY_PATH", "")
            if meipass and cur_ld:
                meipass_norm = os.path.normpath(str(meipass))
                kept = [
                    p for p in cur_ld.split(os.pathsep)
                    if p and os.path.normpath(p) != meipass_norm
                    and not os.path.normpath(p).startswith(meipass_norm + os.sep)
                ]
                if kept:
                    env["LD_LIBRARY_PATH"] = os.pathsep.join(kept)
                else:
                    env.pop("LD_LIBRARY_PATH", None)

    if include_sbin:
        cur_path = env.get("PATH", "")
        parts = [p for p in cur_path.split(os.pathsep) if p]
        for sbin in _SBIN_DIRS:
            if sbin not in parts:
                parts.append(sbin)
        env["PATH"] = os.pathsep.join(parts)

    if extra:
        env.update(extra)

    return env


def which_system_tool(
    name: str,
    *,
    which_func=None,
    include_sbin: bool = True,
) -> Optional[str]:
    """
    Bir sistem aracını PATH üzerinde ve (gerekirse) /usr/sbin:/sbin altında arar.
    Testlerde tek argümanlı sahte shutil.which geçirilirse TypeError üretmeden uyumlu kalır.
    """
    finder = which_func or shutil.which
    found = finder(name)
    if found or not include_sbin:
        return found
    cur_path = os.environ.get("PATH", "")
    extra_parts = [d for d in _SBIN_DIRS if d not in cur_path.split(os.pathsep)]
    if not extra_parts:
        return None
    sbin_path = os.pathsep.join(extra_parts)
    try:
        return finder(name, path=sbin_path)
    except TypeError:
        return None


def is_root() -> bool:
    """Süreç etkin olarak root (UID 0) yetkisiyle mi çalışıyor?"""
    return hasattr(os, "geteuid") and os.geteuid() == 0


def detect_privilege_tool(which_func=None) -> Optional[str]:
    """
    Yetki yükseltme aracını döndürür:
    - '' (boş dize): Süreç zaten root, önek gerekmez.
    - 'sudo' veya 'doas': Kullanılabilir yükseltme aracı.
    - None: Hiçbiri bulunamadı.
    """
    if is_root():
        return ""
    finder = which_func or shutil.which
    if finder("sudo"):
        return "sudo"
    if finder("doas"):
        return "doas"
    return None


def adapt_privilege_cmd(
    cmd: List[str],
    *,
    noninteractive: bool = False,
    which_func=None,
) -> List[str]:
    """
    'sudo ...' ile başlayan komutları çalışma ortamına uyarlar:
    - Root (UID 0) iken gereksiz 'sudo' önekini kaldırır (sudo kurulu olmayan sistemlerde çalışır).
    - 'sudo' yoksa ve 'doas' varsa 'doas' (noninteractive ise 'doas -n') kullanır.
    - 'sudo' varsa noninteractive modda '-n' ekler.
    """
    if not cmd:
        return []
    out = list(cmd)
    if out[0] != "sudo":
        return out

    rest = out[1:]
    if rest and rest[0] == "-n":
        rest = rest[1:]

    if is_root():
        return rest

    priv = detect_privilege_tool() if which_func is None else detect_privilege_tool(which_func=which_func)
    if priv == "doas":
        return (["doas", "-n"] if noninteractive else ["doas"]) + rest

    if noninteractive:
        return ["sudo", "-n"] + rest
    return ["sudo"] + rest


def detect_immutable_system(root: Path = Path("/")) -> Optional[str]:
    """
    Hedef sistemin salt-okunur/atomik (immutable) olup olmadığını tespit eder.
    Döndürür: 'ostree', 'nixos', 'transactional' veya None.
    """
    try:
        if (root / "run" / "ostree-booted").exists():
            return "ostree"
        if (root / "etc" / "NIXOS").exists():
            return "nixos"
        if (
            (root / "usr" / "sbin" / "transactional-update").exists()
            or (root / "sbin" / "transactional-update").exists()
        ):
            return "transactional"
    except OSError:
        pass
    return None


def is_selinux_enforcing(enforce_path: Path = Path("/sys/fs/selinux/enforce")) -> bool:
    """SELinux'un Enforcing modunda etkin olup olmadığını döndürür."""
    try:
        return enforce_path.read_text(encoding="utf-8", errors="replace").strip() == "1"
    except OSError:
        return False


def is_basic_tty() -> bool:
    """Saf Linux sanal konsolu (TERM=linux) veya renksiz/temel terminal mi?"""
    term = os.environ.get("TERM", "").strip().lower()
    return term in _BASIC_TTY_TERMS or bool(os.environ.get("NO_COLOR"))
