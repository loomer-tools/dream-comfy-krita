import hashlib
import os
import shutil
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from PyQt6.QtCore import QObject, pyqtSignal

from .. import __version__, eventloop
from ..backend.network import NetworkError, RequestManager
from ..platform_tools import ZipFile
from ..util import client_logger as log
from .properties import ObservableProperties, Property


class UpdateState(Enum):
    unknown = 1
    checking = 2
    available = 3
    latest = 4
    downloading = 5
    installing = 6
    restart_required = 7
    failed_check = 8
    failed_update = 9


class UpdatePackage(NamedTuple):
    version: str
    url: str
    sha256: str


# Dream fork: updates come from this repository's GitHub Releases, never from the
# upstream Acly/krita-ai-diffusion distribution (api.interstice.cloud), so an
# automatic update can not overwrite the fork with an upstream build.
update_repository = "loomer-tools/dream-comfy-krita"


def _parse_version(version: str) -> tuple[int, ...] | None:
    core = version.strip().lstrip("vV").split("-")[0].split("+")[0]
    try:
        return tuple(int(part) for part in core.split("."))
    except ValueError:
        return None


def _is_newer(candidate: str, current: str) -> bool:
    a, b = _parse_version(candidate), _parse_version(current)
    if a is None or b is None:
        return candidate.strip().lstrip("vV") != current.strip().lstrip("vV")
    size = max(len(a), len(b))
    return a + (0,) * (size - len(a)) > b + (0,) * (size - len(b))


def _package_from_release(release: dict) -> UpdatePackage | None:
    """Pick the plugin zip from a GitHub release, or None if it is not installable."""
    if release.get("draft") or release.get("prerelease"):
        return None
    version = str(release.get("tag_name") or "").strip().lstrip("vV")
    if not version:
        return None
    assets = [a for a in release.get("assets") or [] if str(a.get("name", "")).endswith(".zip")]
    preferred = [a for a in assets if str(a.get("name", "")).startswith("krita_ai_diffusion")]
    asset = next(iter(preferred or assets), None)
    if asset is None:
        return None
    digest = str(asset.get("digest") or "")
    sha256 = digest.split(":", 1)[1] if digest.startswith("sha256:") else ""
    url = str(asset.get("browser_download_url") or "")
    if not url or not sha256:
        return None
    return UpdatePackage(version=version, url=url, sha256=sha256)


class AutoUpdate(QObject, ObservableProperties):
    default_api_url = os.getenv(
        "DREAM_COMFY_KRITA_UPDATE_URL",
        f"https://api.github.com/repos/{update_repository}/releases",
    )

    state = Property(UpdateState.unknown)
    latest_version = Property("")
    error = Property("")

    state_changed = pyqtSignal(UpdateState)
    latest_version_changed = pyqtSignal(str)
    error_changed = pyqtSignal(str)

    def __init__(
        self,
        plugin_dir: Path | None = None,
        current_version: str | None = None,
        api_url: str | None = None,
    ):
        super().__init__()
        self.plugin_dir = plugin_dir or Path(__file__).parent.parent.parent
        self.current_version = current_version or __version__
        self.api_url = api_url or self.default_api_url
        self._package: UpdatePackage | None = None
        self._temp_dir: TemporaryDirectory | None = None
        self._request_manager: RequestManager | None = None

    def check(self):
        return eventloop.run(
            self._handle_errors(
                self._check, UpdateState.failed_check, "Failed to check for new plugin version"
            )
        )

    def _mark_latest(self, reason: str):
        log.info(reason)
        self.latest_version = self.current_version
        self.error = ""
        self._package = None
        self.state = UpdateState.latest

    async def _fetch_releases(self) -> list:
        url = self.api_url
        if "?" not in url:
            url = f"{url}?per_page=20"
        try:
            result = await self._net.get(url, timeout=10)
        except NetworkError as e:
            if e.status == 404:
                return []  # repository has no releases (or is unreachable as such)
            raise
        if isinstance(result, dict):
            return [result]  # e.g. a /releases/latest response
        if isinstance(result, list):
            return result
        return []

    async def _check(self):
        if self.state is UpdateState.restart_required:
            return

        self.state = UpdateState.checking
        log.info(f"Checking for latest plugin version at {self.api_url}")
        releases = await self._fetch_releases()
        packages = [
            p for p in (_package_from_release(r) for r in releases if isinstance(r, dict)) if p
        ]
        if not packages:
            self._mark_latest(f"No published plugin release found in {update_repository}")
            return

        newest = packages[0]
        for package in packages[1:]:
            if _is_newer(package.version, newest.version):
                newest = package
        self.latest_version = newest.version

        if not _is_newer(newest.version, self.current_version):
            log.info("Plugin is up to date!")
            self._package = None
            self.state = UpdateState.latest
        else:
            log.info(f"New plugin version available: {self.latest_version}")
            self._package = newest
            self.state = UpdateState.available

    def run(self):
        return eventloop.run(
            self._handle_errors(self._run, UpdateState.failed_update, "Failed to update plugin")
        )

    async def _run(self):
        assert self.latest_version and self._package

        self._temp_dir = TemporaryDirectory()
        archive_path = Path(self._temp_dir.name) / f"krita_ai_diffusion-{self.latest_version}.zip"
        log.info(f"Downloading plugin update {self._package.url}")
        self.state = UpdateState.downloading
        archive_data = await self._net.download(self._package.url)

        sha256 = hashlib.sha256(archive_data).hexdigest()
        if sha256 != self._package.sha256:
            log.error(f"Update package hash mismatch: {sha256} != {self._package.sha256}")
            raise RuntimeError("Downloaded plugin package is corrupted or incomplete")

        archive_path.write_bytes(archive_data)
        source_dir = Path(self._temp_dir.name) / f"krita_ai_diffusion-{self.latest_version}"
        log.info(f"Extracting plugin archive into {source_dir}")
        self.state = UpdateState.installing
        with ZipFile(archive_path) as zip_file:
            zip_file.extractall(source_dir)

        log.info(f"Installing new plugin version to {self.plugin_dir}")
        shutil.copytree(source_dir, self.plugin_dir, dirs_exist_ok=True)
        self.current_version = self.latest_version
        self.state = UpdateState.restart_required

    @property
    def is_available(self):
        return self.latest_version is not None and self.latest_version != self.current_version

    @property
    def _net(self):
        if self._request_manager is None:
            self._request_manager = RequestManager()
        return self._request_manager

    async def _handle_errors(self, func, error_state: UpdateState, message: str):
        try:
            return await func()
        except Exception as e:
            log.exception(e)
            self.error = f"{message}: {e}"
            self.state = error_state
            return None
