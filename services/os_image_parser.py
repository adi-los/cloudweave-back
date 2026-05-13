"""
os_image_parser.py — Parse OS name, version, family, and arch from ISO/template filenames.

Examples handled:
  archlinux-x86_64.iso              → Arch Linux, rolling, linux, x86_64
  ubuntu-22.04.3-live-server-amd64.iso → Ubuntu, 22.04.3, linux, amd64
  debian-12.5.0-amd64-netinst.iso   → Debian, 12.5.0, linux, amd64
  CentOS-Stream-9-latest-x86_64.iso → CentOS Stream, 9, linux, x86_64
  Rocky-9.3-x86_64-dvd1.iso         → Rocky Linux, 9.3, linux, x86_64
  AlmaLinux-9.3-x86_64-dvd.iso      → AlmaLinux, 9.3, linux, x86_64
  proxmox-ve_8.2-1.iso              → Proxmox VE, 8.2, linux, x86_64
  Windows10_22H2_x64.iso            → Windows 10, 22H2, windows, x64
  win11_24H2_x64.iso                → Windows 11, 24H2, windows, x64
  FreeBSD-14.0-RELEASE-amd64.iso    → FreeBSD, 14.0, bsd, amd64
"""
from __future__ import annotations

import re


# ── Known OS family mappings ───────────────────────────────────────────────────

_WINDOWS_PATTERNS = [
    (r"win(?:dows)?[\s_-]?11",   "Windows 11",  "windows"),
    (r"win(?:dows)?[\s_-]?10",   "Windows 10",  "windows"),
    (r"win(?:dows)?[\s_-]?server[\s_-]?2022", "Windows Server 2022", "windows"),
    (r"win(?:dows)?[\s_-]?server[\s_-]?2019", "Windows Server 2019", "windows"),
    (r"win(?:dows)?[\s_-]?server[\s_-]?2016", "Windows Server 2016", "windows"),
    (r"win(?:dows)?[\s_-]?server[\s_-]?2012", "Windows Server 2012", "windows"),
    (r"win(?:dows)?[\s_-]?xp",   "Windows XP",  "windows"),
    (r"win(?:dows)?[\s_-]?7",    "Windows 7",   "windows"),
]

_LINUX_PATTERNS = [
    (r"ubuntu",          "Ubuntu",         "linux"),
    (r"debian",          "Debian",         "linux"),
    (r"centos.?stream",  "CentOS Stream",  "linux"),
    (r"centos",          "CentOS",         "linux"),
    (r"rocky",           "Rocky Linux",    "linux"),
    (r"almalinux",       "AlmaLinux",      "linux"),
    (r"fedora",          "Fedora",         "linux"),
    (r"archlinux|arch[\s_-]linux", "Arch Linux", "linux"),
    (r"opensuse.?leap",  "openSUSE Leap",  "linux"),
    (r"opensuse.?tumbleweed", "openSUSE Tumbleweed", "linux"),
    (r"opensuse",        "openSUSE",       "linux"),
    (r"mint",            "Linux Mint",     "linux"),
    (r"kali",            "Kali Linux",     "linux"),
    (r"proxmox.?ve|pve", "Proxmox VE",    "linux"),
    (r"manjaro",         "Manjaro",        "linux"),
    (r"pop.?os",         "Pop!_OS",        "linux"),
    (r"elementary",      "elementary OS",  "linux"),
    (r"zorin",           "Zorin OS",       "linux"),
    (r"nixos",           "NixOS",          "linux"),
    (r"void",            "Void Linux",     "linux"),
    (r"gentoo",          "Gentoo",         "linux"),
    (r"slackware",       "Slackware",      "linux"),
    (r"rhel|redhat",     "RHEL",           "linux"),
    (r"oracle.?linux",   "Oracle Linux",   "linux"),
    (r"cloudlinux",      "CloudLinux",     "linux"),
]

_BSD_PATTERNS = [
    (r"freebsd",   "FreeBSD",   "bsd"),
    (r"openbsd",   "OpenBSD",   "bsd"),
    (r"netbsd",    "NetBSD",    "bsd"),
    (r"truenas",   "TrueNAS",   "bsd"),
    (r"pfsense",   "pfSense",   "bsd"),
    (r"opnsense",  "OPNsense",  "bsd"),
]

_OTHER_PATTERNS = [
    (r"esxi|vmware",   "VMware ESXi",  "other"),
    (r"vyos",          "VyOS",         "other"),
    (r"mikrotik",      "MikroTik",     "other"),
]

_ALL_PATTERNS = _WINDOWS_PATTERNS + _LINUX_PATTERNS + _BSD_PATTERNS + _OTHER_PATTERNS

# ── Architecture detection ─────────────────────────────────────────────────────

_ARCH_PATTERNS = [
    (r"aarch64|arm64",          "arm64"),
    (r"x86[_-]64|amd64|x64",   "x86_64"),
    (r"i[3-6]86|i386|x86(?!_64)", "x86"),
    (r"armhf|armv[67]",         "armhf"),
    (r"ppc64(?:le)?",           "ppc64"),
    (r"s390x",                  "s390x"),
    (r"mips(?:el)?",            "mips"),
    (r"riscv64",                "riscv64"),
]

# ── Version extraction ─────────────────────────────────────────────────────────

_VERSION_RE = re.compile(
    r"[\-_v]?"                               # optional separator
    r"(\d{1,4}[.\-]\d{1,4}(?:[.\-]\d{1,4})?)"  # x.y or x.y.z
    r"(?:[.\-][a-zA-Z]\w*)?",               # optional suffix
    re.IGNORECASE,
)

_WINDOWS_VERSION_RE = re.compile(
    r"((?:22H2|23H2|24H2|21H2|20H2|1903|1909|2004|19041|19042|19043|19044|19045))",
    re.IGNORECASE,
)


def parse(filename: str) -> dict:
    """
    Parse OS metadata from an ISO/template filename.
    Returns dict with keys: os_name, os_version, os_family, arch.
    All values may be None if not detected.
    """
    name_lower = filename.lower()
    # Strip path prefix if any
    base = filename.rsplit("/", 1)[-1]
    base_lower = base.lower()

    os_name: str | None = None
    os_family: str | None = None
    os_version: str | None = None
    arch: str | None = None

    # ── Detect OS ─────────────────────────────────────────────────────────────
    for pattern, label, family in _ALL_PATTERNS:
        if re.search(pattern, base_lower, re.IGNORECASE):
            os_name = label
            os_family = family
            break

    if os_name is None:
        # Generic fallback: use the base filename (minus extension) as name
        os_name = re.sub(r"\.(iso|img|qcow2|tgz|tar\.gz|tar\.xz)$", "", base, flags=re.IGNORECASE)
        os_name = re.sub(r"[\-_]", " ", os_name).strip().title()
        os_family = None

    # ── Detect architecture ────────────────────────────────────────────────────
    for pattern, label in _ARCH_PATTERNS:
        if re.search(pattern, base_lower, re.IGNORECASE):
            arch = label
            break

    # ── Detect version ────────────────────────────────────────────────────────
    if os_family == "windows":
        # Windows: look for version codes like 22H2, 24H2, or year like 2022
        m = _WINDOWS_VERSION_RE.search(base)
        if m:
            os_version = m.group(1)
        else:
            # Look for server year
            m2 = re.search(r"(20\d\d)", base)
            if m2:
                os_version = m2.group(1)
    else:
        # For Arch Linux (rolling): no version
        if os_name == "Arch Linux":
            os_version = "rolling"
        else:
            m = _VERSION_RE.search(base)
            if m:
                os_version = m.group(1).lstrip("-_v")

    return {
        "os_name":    os_name,
        "os_version": os_version,
        "os_family":  os_family,
        "arch":       arch,
    }
