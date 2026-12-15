"""Verify and unpack the official Yuanta SPARK SDK zip for CI.

Usage: python -I scripts/spark_unpack.py <zip> <sha256> <dest>

Refuses a checksum mismatch, absolute or parent paths, symlinks and oversized
archives. Prints the directory that holds YuantaSparkAPI.dll. The SDK is never
committed to the repository.
"""
import hashlib
import os
import shutil
import stat
import sys
import zipfile

MAX_FILES = 2000
MAX_TOTAL = 600 * 1024 * 1024


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_members(archive, dest):
    infos = archive.infolist()
    if len(infos) > MAX_FILES:
        raise ValueError("too many files in SDK archive")
    if sum(info.file_size for info in infos) > MAX_TOTAL:
        raise ValueError("SDK archive is too large when unpacked")
    root = os.path.realpath(dest)
    for info in infos:
        name = info.orig_filename  # ``filename`` silently drops anything after NUL.
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError("symlink in SDK archive")
        if any(ch in name for ch in "\r\n\0") or name.startswith(("/", "\\")) or ":" in name or ".." in name.replace("\\", "/").split("/"):
            raise ValueError("unsafe path in SDK archive")
        target = os.path.realpath(os.path.join(dest, name))
        if os.path.commonpath([root, target]) != root:
            raise ValueError("unsafe path in SDK archive")
    return infos


def unpack(zip_path, expected, dest):
    expected = expected.strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError("YUANTA_SPARK_SDK_SHA256 must be a 64-character hex digest")
    if sha256(zip_path) != expected:
        raise ValueError("SDK archive checksum mismatch")
    os.makedirs(dest, exist_ok=True)
    if os.listdir(dest):
        raise ValueError("destination must be empty")
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(dest, members=safe_members(archive, dest))
    found = [root for root, _, files in os.walk(dest) if "YuantaSparkAPI.dll" in files]
    if len(found) != 1:
        raise ValueError("expected exactly one YuantaSparkAPI.dll in the SDK archive")
    sdk_dir = os.path.realpath(found[0])
    add_crypto_alias(sdk_dir)
    return sdk_dir


# The SDK imports its certificate library as "YuantaCGCrypt", so .NET looks for
# libYuantaCGCrypt.so on Linux. The linux-x64 package (DLL v2.2026.1203.0) ships
# the same library as libCGCGCrypt.so only, and Login then cannot read the pfx.
CRYPTO_SHIPPED = "libCGCGCrypt.so"
CRYPTO_IMPORTED = "libYuantaCGCrypt.so"


def add_crypto_alias(sdk_dir):
    shipped = os.path.join(sdk_dir, CRYPTO_SHIPPED)
    imported = os.path.join(sdk_dir, CRYPTO_IMPORTED)
    if os.path.lexists(imported) or not os.path.isfile(shipped) or os.path.islink(shipped):
        return
    shutil.copyfile(shipped, imported)


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    try:
        print(unpack(*sys.argv[1:]))
    except (ValueError, zipfile.BadZipFile, OSError) as exc:
        raise SystemExit(f"SDK unpack refused: {exc}")
