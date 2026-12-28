#!/usr/bin/env python3
"""Install or remove Valve's native ARM64 Steam public beta client."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import time
import urllib.request
import urllib.response
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, NoReturn


HOME = Path.home()
SCRIPT_DIR = Path(__file__).resolve().parent
XDG_DATA_HOME = Path(
    os.environ.get("XDG_DATA_HOME", HOME / ".local/share")
).expanduser()
XDG_CACHE_HOME = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")).expanduser()
STEAM_ROOT = Path(
    os.environ.get("STEAMROOT", XDG_DATA_HOME / "Steam")
).expanduser()
DOWNLOAD_ROOT = Path(
    os.environ.get("STEAM_DOWNLOAD_DIR", XDG_CACHE_HOME / "steam-arm64-install")
).expanduser()

MANIFEST_NAME = "steam_client_publicbeta_linuxarm64"
MANIFEST_URL = f"https://client-update.steamstatic.com/{MANIFEST_NAME}"
PACKAGE_BASE_URL = "https://client-update.steamstatic.com"
MANIFEST_DIR = DOWNLOAD_ROOT / "manifests"
MANIFEST_FILE = MANIFEST_DIR / MANIFEST_NAME
STAGING_CACHE_ROOT = DOWNLOAD_ROOT / "bootstrap-packages"
SEED_CACHE_ROOT = DOWNLOAD_ROOT / "bootstrap-seed"
ICON_CACHE_DIR = DOWNLOAD_ROOT / "icons"
RECEIPT_FILE = STEAM_ROOT / "package/steam-arm64-python-installer-files.json"
STAGED_PACKAGE_RECEIPT = STEAM_ROOT / "package/steam-arm64-python-staged-packages.json"
ICON_URL = "https://upload.wikimedia.org/wikipedia/commons/8/83/Steam_icon_logo.svg"
BUNDLED_ICON = SCRIPT_DIR / "steam.svg"

REQUIRED_SEED_PACKAGES = {
    "bins_linuxarm64_linuxarm64",
    "bins_sdk_linuxarm64_linuxarm64",
}
RUNTIME_SEED_PACKAGES = (
    "runtime_steamrtarm64_linuxarm64",
    "runtime_steamrt_linuxarm64",
)
PROTECTED_TOP_LEVEL = {"config", "steamapps", "userdata"}
ARM32_DRIVER_QUERIES = ("gldriverquery", "vulkandriverquery")
STEAM_EXECUTABLES = (
    "steam",
    "steamwebhelper",
    "steamwebhelper.sh",
    "reaper",
    "steam_monitor",
    "steamerrorreporter",
    "steamsysinfo",
    "gldriverquery",
    "vulkandriverquery",
    "fossilize_replay",
    "streaming_client",
    "gameoverlayui",
)
HTTP_TIMEOUT = 60
DOWNLOAD_ATTEMPTS = 4
CHUNK_SIZE = 1024 * 1024
TOKEN_PATTERN = re.compile(r'"((?:\\.|[^"\\])*)"|([{}])')


@dataclass(frozen=True)
class Archive:
    filename: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Package:
    name: str
    seed: Archive
    bootstrap: Archive


def log(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr, flush=True)


def fail(message: str) -> NoReturn:
    raise SystemExit(f"Error: {message}")


def ensure_safe_roots() -> None:
    root = Path("/").resolve()
    home = HOME.resolve()
    steam_root = STEAM_ROOT.resolve(strict=False)
    download_root = DOWNLOAD_ROOT.resolve(strict=False)
    forbidden_steam = {root, home, home / ".local", home / ".local/share"}
    if steam_root in forbidden_steam:
        fail(f"unsafe STEAMROOT: {STEAM_ROOT}")
    if download_root in {root, home}:
        fail(f"unsafe download root: {DOWNLOAD_ROOT}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_matches(path: Path, archive: Archive) -> bool:
    return (
        path.is_file()
        and path.stat().st_size == archive.size
        and sha256_file(path) == archive.sha256
    )


def copy_or_link(source: Path, destination: Path) -> None:
    if source.resolve() == destination.resolve():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    temporary.unlink(missing_ok=True)
    try:
        try:
            os.link(source, temporary)
        except OSError:
            shutil.copy2(source, temporary)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def write_bytes_atomic(path: Path, value: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(value)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json_atomic(path: Path, value: object) -> None:
    payload = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    write_bytes_atomic(path, payload.encode("utf-8"))


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def replace_symlink(location: Path, target: Path | str) -> None:
    if location.is_symlink():
        location.unlink()
    elif location.exists():
        fail(f"cannot replace non-symlink path: {location}")
    location.parent.mkdir(parents=True, exist_ok=True)
    location.symlink_to(target)


def remove_matching_symlink(location: Path, target: Path | str) -> None:
    try:
        if location.is_symlink() and os.readlink(location) == os.fspath(target):
            location.unlink()
    except OSError:
        pass


def add_user_execute(path: Path) -> None:
    if not path.is_file():
        fail(f"expected executable is missing: {path}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def request_url(
    url: str, headers: dict[str, str] | None = None
) -> urllib.response.addinfourl:
    request_headers = {"User-Agent": "steam-arm64-python-installer/1"}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, headers=request_headers)
    return urllib.request.urlopen(request, timeout=HTTP_TIMEOUT)


def retry_download(action, description: str):
    last_error: Exception | None = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            return action()
        except (OSError, ValueError, http.client.HTTPException) as error:
            last_error = error
            if attempt < DOWNLOAD_ATTEMPTS:
                time.sleep(min(2 ** attempt, 8))
    raise OSError(f"failed to {description}: {last_error}")


def fetch_bytes(url: str) -> bytes:
    def read() -> bytes:
        with request_url(url) as response:
            data = response.read()
        if not data:
            raise OSError("downloaded file is empty")
        return data

    return retry_download(read, f"download {url}")


def fetch_manifest() -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    previous = MANIFEST_FILE.read_bytes() if MANIFEST_FILE.is_file() else None
    try:
        data = fetch_bytes(MANIFEST_URL)
    except OSError as error:
        if previous is not None:
            warn(f"unable to refresh manifest ({error}); using cached copy")
            return
        raise
    if data == previous:
        log("Manifest is already current")
        return
    write_bytes_atomic(MANIFEST_FILE, data)
    log(f"Saved manifest: {MANIFEST_FILE}")


def download_file(url: str, destination: Path, archive: Archive | None = None) -> Path:
    if archive is not None and file_matches(destination, archive):
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.part")
    expected_size = archive.size if archive else None
    expected_sha256 = archive.sha256 if archive else None
    display = archive.filename if archive else destination.name

    if expected_size is not None and temporary.is_file():
        if temporary.stat().st_size == expected_size and (
            expected_sha256 is None
            or sha256_file(temporary) == expected_sha256
        ):
            temporary.replace(destination)
            log(f"Downloaded {display}")
            return destination
        if temporary.stat().st_size >= expected_size:
            temporary.unlink(missing_ok=True)

    if temporary.is_file() and temporary.stat().st_size > 0:
        log(f"Resuming {display}")
    else:
        log(f"Downloading {display}")

    def download_once() -> None:
        existing = temporary.stat().st_size if temporary.is_file() else 0
        headers: dict[str, str] = {}
        if expected_size is not None and 0 < existing < expected_size:
            headers["Range"] = f"bytes={existing}-"
        elif existing:
            temporary.unlink(missing_ok=True)
            existing = 0

        with request_url(url, headers) as response:
            resumed = bool(headers) and response.status == 206
            if resumed:
                content_range = response.headers.get("Content-Range", "")
                if not content_range.startswith(f"bytes {existing}-"):
                    raise OSError(
                        f"invalid resume range: {content_range!r}"
                    )
            total = existing if resumed else 0
            next_mark = 25
            if expected_size and total:
                next_mark = (total * 100 // expected_size // 25 + 1) * 25

            mode = "ab" if resumed else "wb"
            with temporary.open(mode) as output:
                for block in iter(lambda: response.read(CHUNK_SIZE), b""):
                    output.write(block)
                    total += len(block)
                    if expected_size is not None and total > expected_size:
                        raise OSError(
                            f"size mismatch: expected {expected_size}, got {total}"
                        )
                    if expected_size:
                        percent = min(total * 100 // expected_size, 100)
                        while next_mark <= 100 and percent >= next_mark:
                            log(f"  {display}: {next_mark}%")
                            next_mark += 25

        if total == 0:
            raise OSError("downloaded file is empty")
        if expected_size is not None and total != expected_size:
            raise OSError(f"size mismatch: expected {expected_size}, got {total}")
        if expected_sha256 and sha256_file(temporary) != expected_sha256:
            temporary.unlink(missing_ok=True)
            raise OSError("SHA-256 mismatch")
        temporary.replace(destination)

    try:
        retry_download(download_once, f"download {display}")
    except BaseException:
        if temporary.is_file() and expected_size is not None:
            if temporary.stat().st_size > expected_size:
                temporary.unlink(missing_ok=True)
        raise
    log(f"Downloaded {display}")
    return destination


def parse_vdf(text: str) -> dict[str, object]:
    tokens = [
        match.group(1) if match.group(1) is not None else match.group(2)
        for match in TOKEN_PATTERN.finditer(text)
    ]

    def unescape(value: str) -> str:
        return re.sub(r"\\(.)", lambda match: match.group(1), value)

    def parse_object(index: int, expect_close: bool) -> tuple[dict[str, object], int]:
        result: dict[str, object] = {}
        while index < len(tokens):
            token = tokens[index]
            if token == "}":
                if not expect_close:
                    fail("unexpected closing brace in manifest")
                return result, index + 1
            if token == "{":
                fail("unexpected opening brace in manifest")
            key = token
            index += 1
            if index >= len(tokens):
                fail(f"missing value for manifest key {key!r}")
            value = tokens[index]
            index += 1
            if value == "{":
                nested, index = parse_object(index, True)
                result[key] = nested
            elif value == "}":
                fail(f"missing value for manifest key {key!r}")
            else:
                result[key] = unescape(value)
        if expect_close:
            fail("unterminated object in manifest")
        return result, index

    parsed, final_index = parse_object(0, False)
    if final_index != len(tokens):
        fail("trailing data in manifest")
    return parsed


def manifest_integer(value: object, field: str) -> int:
    if not isinstance(value, str) or not value.isdigit():
        raise ValueError(f"invalid manifest numeric field: {field}")
    return int(value)


def manifest_checksum(value: object, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError(f"invalid manifest checksum: {field}")
    return value.lower()


def manifest_filename(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or any(c in value for c in "/\\") or ".." in value:
        raise ValueError(f"invalid manifest filename: {field}")
    return value


def load_manifest() -> tuple[str, list[Package]]:
    fetch_manifest()

    document = parse_vdf(MANIFEST_FILE.read_text(encoding="utf-8"))
    linux = document.get("linuxarm64")
    if not isinstance(linux, dict):
        fail("manifest is missing the linuxarm64 section")
    version = linux.get("version")
    if not isinstance(version, str) or not version.isdigit():
        fail("manifest is missing a numeric linuxarm64 version")

    packages: list[Package] = []
    for name, data in linux.items():
        if name == "version":
            continue
        if not isinstance(name, str) or not isinstance(data, dict):
            continue
        try:
            filename = manifest_filename(data["file"], f"{name}.file")
            seed = Archive(
                filename,
                manifest_integer(data["size"], f"{name}.size"),
                manifest_checksum(data["sha2"], f"{name}.sha2"),
            )
            zipvz = data.get("zipvz")
            sha2vz = data.get("sha2vz")
            if zipvz is None and sha2vz is None:
                bootstrap = seed
            elif isinstance(zipvz, str) and isinstance(sha2vz, str):
                encoded_size = zipvz.rsplit("_", 1)[-1]
                bootstrap = Archive(
                    manifest_filename(zipvz, f"{name}.zipvz"),
                    manifest_integer(encoded_size, f"{name}.encoded_size"),
                    manifest_checksum(sha2vz, f"{name}.sha2vz"),
                )
            else:
                raise ValueError("incomplete zipvz metadata")
        except (KeyError, ValueError) as error:
            fail(f"invalid manifest package {name}: {error}")
        packages.append(Package(name, seed, bootstrap))

    if not packages:
        fail("manifest contains no ARM64 packages")
    return version, packages


def resolve_archive(
    archive: Archive,
    cache_dir: Path,
    local_sources: Iterable[Path] = (),
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / archive.filename
    if file_matches(cached, archive):
        return cached
    for candidate_dir in cache_dir.parent.iterdir():
        candidate = candidate_dir / archive.filename
        if (
            candidate != cached
            and candidate_dir.is_dir()
            and file_matches(candidate, archive)
        ):
            copy_or_link(candidate, cached)
            log(f"Reused {archive.filename} from {candidate_dir}")
            return cached
    for source_root in local_sources:
        source = source_root / archive.filename
        if file_matches(source, archive):
            copy_or_link(source, cached)
            log(f"Reused {archive.filename} from {source_root}")
            return cached
    return download_file(
        f"{PACKAGE_BASE_URL}/{archive.filename}",
        cached,
        archive,
    )


def stage_bootstrap_packages(version: str, packages: list[Package]) -> None:
    package_dir = STEAM_ROOT / "package"
    cache_dir = STAGING_CACHE_ROOT / version
    package_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    staged: list[str] = []
    for package in packages:
        archive_path = resolve_archive(
            package.bootstrap, cache_dir, (package_dir,)
        )
        target = package_dir / package.bootstrap.filename
        if not file_matches(target, package.bootstrap):
            copy_or_link(archive_path, target)
        staged.append(package.bootstrap.filename)

    manifest = MANIFEST_FILE.read_bytes()
    manifest_target = package_dir / MANIFEST_NAME
    if not manifest_target.is_file() or manifest_target.read_bytes() != manifest:
        write_bytes_atomic(manifest_target, manifest)
    write_json_atomic(
        STAGED_PACKAGE_RECEIPT,
        {
            "manifest": MANIFEST_NAME,
            "version": version,
            "files": sorted(set(staged)),
        },
    )
    log(f"Staged {len(staged)} bootstrap packages for manifest version {version}")


def select_seed_packages(packages: list[Package]) -> list[Package]:
    by_name = {package.name: package for package in packages}
    available = set(by_name)
    missing = REQUIRED_SEED_PACKAGES - available
    runtime_name = next(
        (name for name in RUNTIME_SEED_PACKAGES if name in available),
        None,
    )
    if missing or runtime_name is None:
        fail("manifest is missing one or more ARM64 bootstrap seed packages")
    selected_names = REQUIRED_SEED_PACKAGES | {runtime_name}
    return [package for package in packages if package.name in selected_names]


def bootstrap_seed_is_present() -> bool:
    core_present = (
        (STEAM_ROOT / "steamrtarm64/steam").is_file()
        and (STEAM_ROOT / "linuxarm64/steam-launch-wrapper").is_file()
    )
    runtime_present = (
        (STEAM_ROOT / "steamrt64/steam").is_file()
        or (STEAM_ROOT / "steamrt64/pv-run.sh").is_file()
    )
    return core_present and runtime_present


def install_bootstrap_seed(version: str, packages: list[Package]) -> None:
    selected = select_seed_packages(packages)
    cache_dir = SEED_CACHE_ROOT / version
    extracted: set[str] = set()
    log(f"Installing bootstrap seed ({len(selected)} packages)")
    for package in selected:
        log(f"  {package.name}")
        archive = resolve_archive(package.seed, cache_dir)
        extracted.update(extract_zip_linux_paths(archive, STEAM_ROOT))
    write_json_atomic(
        RECEIPT_FILE,
        {
            "manifest": MANIFEST_NAME,
            "version": version,
            "paths": sorted(extracted),
            "scope": "bootstrap-seed",
        },
    )
    log(f"Installed bootstrap seed ({len(extracted)} paths)")


def normalized_member_path(member_name: str) -> PurePosixPath:
    normalized = member_name.replace("\\", "/")
    candidate = PurePosixPath(normalized)
    if candidate.is_absolute() or any(part == ".." for part in candidate.parts):
        raise ValueError(f"unsafe archive member: {member_name}")
    parts = [part for part in candidate.parts if part not in ("", ".")]
    if not parts:
        return PurePosixPath(".")
    return PurePosixPath(*parts)


def safe_symlink_target(
    destination: Path, link_target: str, destination_root: Path
) -> PurePosixPath:
    target = PurePosixPath(link_target.replace("\\", "/"))
    if target.is_absolute():
        raise ValueError(f"unsafe absolute symlink target: {link_target}")
    root = destination_root.resolve()
    resolved = (destination.parent / Path(*target.parts)).resolve(strict=False)
    if os.path.commonpath((root, resolved)) != os.fspath(root):
        raise ValueError(f"unsafe symlink target: {link_target}")
    return target


def ensure_parent_directories(root: Path, destination: Path) -> None:
    relative_parent = destination.parent.relative_to(root)
    current = root
    for part in relative_parent.parts:
        current /= part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise ValueError(f"unsafe archive parent path: {current}")
        current.mkdir(exist_ok=True)


def replace_non_directory(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        raise ValueError(f"refusing to replace directory with file: {path}")


def extract_zip_linux_paths(archive: Path, destination_root: Path) -> list[str]:
    destination_root.mkdir(parents=True, exist_ok=True)
    destination_root = destination_root.resolve()
    extracted: list[str] = []
    with zipfile.ZipFile(archive) as zip_file:
        for info in zip_file.infolist():
            relative = normalized_member_path(info.filename)
            if relative == PurePosixPath("."):
                continue
            destination = destination_root.joinpath(*relative.parts)
            ensure_parent_directories(destination_root, destination)
            file_type = (info.external_attr >> 16) & 0o170000

            if file_type == stat.S_IFLNK:
                link_target = zip_file.read(info).decode("utf-8")
                target = safe_symlink_target(
                    destination, link_target, destination_root
                )
                destination.parent.mkdir(parents=True, exist_ok=True)
                replace_non_directory(destination)
                destination.symlink_to(target)
            elif info.is_dir():
                if destination.is_symlink() or (
                    destination.exists() and not destination.is_dir()
                ):
                    raise ValueError(
                        f"refusing to replace file with directory: {destination}"
                    )
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                replace_non_directory(destination)
                temporary = destination.with_name(
                    f".{destination.name}.{os.getpid()}.extract"
                )
                try:
                    with zip_file.open(info) as source, temporary.open("wb") as output:
                        shutil.copyfileobj(source, output, CHUNK_SIZE)
                    permissions = (info.external_attr >> 16) & 0o777
                    if permissions:
                        os.chmod(temporary, permissions)
                    temporary.replace(destination)
                finally:
                    temporary.unlink(missing_ok=True)

            extracted.append(os.fspath(relative))
    return extracted


def ensure_libvpx_compatibility() -> None:
    multiarch = sysconfig.get_config_var("MULTIARCH")
    directories: list[Path] = []
    if multiarch:
        directories.extend(
            (Path("/usr/lib") / multiarch, Path("/lib") / multiarch)
        )
    directories.extend(
        (
            Path("/usr/local/lib64"),
            Path("/usr/local/lib"),
            Path("/usr/lib64"),
            Path("/usr/lib"),
            Path("/lib64"),
            Path("/lib"),
        )
    )
    directories.extend(
        Path(entry)
        for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":")
        if entry
    )
    directories = list(dict.fromkeys(directories))
    if any(
        (directory / "libvpx.so.6").exists()
        or (directory / "libvpx.so.6").is_symlink()
        for directory in directories
    ):
        return
    source = next(
        (
            directory / "libvpx.so.9"
            for directory in directories
            if (directory / "libvpx.so.9").exists()
        ),
        None,
    )
    if source is None:
        fail("neither libvpx.so.6 nor libvpx.so.9 was found")
    compatibility = source.with_name("libvpx.so.6")
    try:
        compatibility.symlink_to(source.name)
    except PermissionError:
        log("Creating the system libvpx compatibility symlink with sudo")
        subprocess.run(
            ["sudo", "ln", "-s", str(source), str(compatibility)],
            check=True,
        )


def ensure_user_tree_permissions(tree_root: Path) -> None:
    if not tree_root.is_dir():
        return
    for path in [tree_root, *tree_root.rglob("*")]:
        if path.is_symlink():
            continue
        mode = path.stat().st_mode
        os.chmod(path, mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)


def ensure_arm32_driver_query_compatibility() -> None:
    steamrtarm64 = STEAM_ROOT / "steamrtarm64"
    if not steamrtarm64.is_dir():
        return
    arm32_compat = STEAM_ROOT / "steamrtarm32"
    arm32_compat.mkdir(parents=True, exist_ok=True)
    for name in ARM32_DRIVER_QUERIES:
        source = steamrtarm64 / name
        if not source.is_file():
            fail(
                f"ARM32 driver-query source is missing: {source}; "
                "the Steam ARM64 seed appears incomplete"
            )
        replace_symlink(arm32_compat / name, Path("../steamrtarm64") / name)
    marker = arm32_compat / ".steam-arm64-driver-query-compat"
    marker.write_text("1\n", encoding="utf-8")


def install_icons() -> None:
    scalable = XDG_DATA_HOME / "icons/hicolor/scalable/apps/steam.svg"
    cached = ICON_CACHE_DIR / "steam.svg"
    if not cached.is_file() or cached.stat().st_size == 0:
        cached.parent.mkdir(parents=True, exist_ok=True)
        for source in (BUNDLED_ICON, scalable):
            if source.is_file() and source.stat().st_size > 0:
                shutil.copy2(source, cached)
                break
        else:
            download_file(ICON_URL, cached)
    scalable.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cached, scalable)


def desktop_exec_arg(path: Path) -> str:
    value = str(path)
    value = value.replace("\\", "\\\\")
    value = value.replace('"', '\\"')
    value = value.replace("`", "\\`")
    value = value.replace("$", "\\$")
    value = value.replace("%", "%%")
    return f'"{value}"'


def install_desktop_entry() -> None:
    executable = STEAM_ROOT / "steamrtarm64/steam"
    destination = XDG_DATA_HOME / "applications/steam.desktop"
    contents = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Steam (arm64)\n"
        f"Exec={desktop_exec_arg(executable)} -disablelauncherservice\n"
        "Icon=steam\n"
        "Terminal=false\n"
        "Categories=Game;\n"
    )
    write_bytes_atomic(destination, contents.encode("utf-8"))


def finish_installation() -> None:
    steamrtarm64 = STEAM_ROOT / "steamrtarm64"
    steamrt64 = STEAM_ROOT / "steamrt64"
    linuxarm64 = STEAM_ROOT / "linuxarm64"
    for directory in (steamrtarm64, steamrt64, linuxarm64):
        if not directory.is_dir():
            fail(f"required runtime directory is missing: {directory}")
        ensure_user_tree_permissions(directory)

    package_dir = STEAM_ROOT / "package"
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "beta").write_text("publicbeta\n", encoding="utf-8")
    ensure_arm32_driver_query_compatibility()
    (STEAM_ROOT / ".steam-enable-steamrt64-client").touch()

    steam_compat = HOME / ".steam"
    steam_compat.mkdir(parents=True, exist_ok=True)
    for name, target in (
        ("steam", STEAM_ROOT),
        ("root", STEAM_ROOT),
        ("sdkarm64", linuxarm64),
    ):
        replace_symlink(steam_compat / name, target)
    for name in STEAM_EXECUTABLES:
        add_user_execute(steamrtarm64 / name)

    install_icons()
    install_desktop_entry()


def install() -> None:
    if platform.machine().lower() not in {"aarch64", "arm64"}:
        fail("this installer requires a native ARM64 system")
    ensure_safe_roots()
    ensure_libvpx_compatibility()

    for directory in (
        STEAM_ROOT,
        MANIFEST_DIR,
        STAGING_CACHE_ROOT,
        SEED_CACHE_ROOT,
        ICON_CACHE_DIR,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    version, packages = load_manifest()
    stage_bootstrap_packages(version, packages)
    if bootstrap_seed_is_present():
        log("Bootstrap seed is already installed")
    else:
        install_bootstrap_seed(version, packages)
    finish_installation()
    log("Installation completed.")
    log(
        f"Launch Steam with: {STEAM_ROOT}/steamrtarm64/steam "
        "-disablelauncherservice"
    )


def read_json_file(path: Path) -> dict[str, object] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def remove_receipt_paths() -> None:
    receipt = read_json_file(RECEIPT_FILE)
    if receipt is None:
        return
    paths = receipt.get("paths")
    if not isinstance(paths, list):
        return

    safe_paths: list[tuple[PurePosixPath, Path]] = []
    for value in paths:
        if not isinstance(value, str):
            continue
        try:
            relative = normalized_member_path(value)
        except ValueError:
            continue
        if relative == PurePosixPath(".") or relative.parts[0] in PROTECTED_TOP_LEVEL:
            continue
        safe_paths.append((relative, STEAM_ROOT.joinpath(*relative.parts)))

    for _, path in sorted(safe_paths, key=lambda item: len(item[0].parts), reverse=True):
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
    for _, path in sorted(safe_paths, key=lambda item: len(item[0].parts), reverse=True):
        if path.is_dir() and not path.is_symlink():
            try:
                path.rmdir()
            except OSError:
                pass


def remove_staged_package_links() -> None:
    receipt = read_json_file(STAGED_PACKAGE_RECEIPT)
    if receipt is None:
        return
    filenames = receipt.get("files")
    if not isinstance(filenames, list):
        return
    package_dir = STEAM_ROOT / "package"
    for value in filenames:
        if (
            isinstance(value, str)
            and value
            and "/" not in value
            and "\\" not in value
            and ".." not in value
        ):
            (package_dir / value).unlink(missing_ok=True)
    STAGED_PACKAGE_RECEIPT.unlink(missing_ok=True)


def uninstall() -> None:
    ensure_safe_roots()
    log("Uninstalling the Steam ARM64 client/runtime")

    steam_compat = HOME / ".steam"
    for name, target in (
        ("steam", STEAM_ROOT),
        ("root", STEAM_ROOT),
        ("sdkarm64", STEAM_ROOT / "linuxarm64"),
    ):
        remove_matching_symlink(steam_compat / name, target)
    try:
        steam_compat.rmdir()
    except OSError:
        pass

    desktop = XDG_DATA_HOME / "applications/steam.desktop"
    if desktop.is_file():
        contents = desktop.read_text(encoding="utf-8", errors="replace")
        executable = STEAM_ROOT / "steamrtarm64/steam"
        legacy_exec = f"Exec={executable}"
        if f"Exec={desktop_exec_arg(executable)}" in contents or legacy_exec in contents:
            desktop.unlink()
        else:
            log(f"Preserving launcher not owned by this installer: {desktop}")

    icon_root = XDG_DATA_HOME / "icons/hicolor"
    icon_paths = [icon_root / "scalable/apps/steam.svg"]
    icon_paths.extend(
        icon_root / f"{pixels}x{pixels}/apps/steam.png"
        for pixels in (32, 48, 64, 96, 128, 512)
    )
    for path in icon_paths:
        path.unlink(missing_ok=True)

    arm32_compat = STEAM_ROOT / "steamrtarm32"
    arm32_marker = arm32_compat / ".steam-arm64-driver-query-compat"
    if arm32_marker.is_file():
        for name in ARM32_DRIVER_QUERIES:
            remove_matching_symlink(
                arm32_compat / name, Path("../steamrtarm64") / name
            )
        arm32_marker.unlink()
        try:
            arm32_compat.rmdir()
        except OSError:
            pass

    remove_receipt_paths()
    remove_staged_package_links()
    remove_path(STEAM_ROOT / "steamrtarm64")
    remove_path(STEAM_ROOT / "steamrt64")

    package_dir = STEAM_ROOT / "package"
    beta_file = package_dir / "beta"
    if (
        beta_file.is_file()
        and beta_file.read_text(encoding="utf-8").strip() == "publicbeta"
    ):
        beta_file.unlink()
    for suffix in ("installed", "pending"):
        (package_dir / f"{MANIFEST_NAME}.{suffix}").unlink(missing_ok=True)
    (package_dir / MANIFEST_NAME).unlink(missing_ok=True)
    RECEIPT_FILE.unlink(missing_ok=True)
    STAGED_PACKAGE_RECEIPT.unlink(missing_ok=True)
    (STEAM_ROOT / ".steam-enable-steamrt64-client").unlink(missing_ok=True)

    log("Steam ARM64 has been uninstalled.")
    log(f"Preserved games and user data under: {STEAM_ROOT}")
    log(f"Preserved download cache under: {DOWNLOAD_ROOT}")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Install or remove the native Steam ARM64 public beta client"
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=("install", "uninstall"),
        default="install",
    )
    return parser.parse_args()


def main() -> None:
    arguments = parse_arguments()
    try:
        if arguments.action == "uninstall":
            uninstall()
        else:
            install()
    except KeyboardInterrupt:
        fail("interrupted; partial downloads are retained for resume")
    except (
        OSError,
        ValueError,
        http.client.HTTPException,
        zipfile.BadZipFile,
    ) as error:
        fail(str(error))
    except subprocess.CalledProcessError as error:
        fail(f"command failed with exit status {error.returncode}: {error.cmd}")


if __name__ == "__main__":
    main()
