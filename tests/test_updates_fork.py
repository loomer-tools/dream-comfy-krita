from typing import cast

from ai_diffusion.backend.network import NetworkError, RequestManager
from ai_diffusion.model.updates import AutoUpdate, UpdateState, _is_newer

from .conftest import qtapp


class FakeNet:
    def __init__(self, response=None, error: NetworkError | None = None):
        self.response = response
        self.error = error
        self.urls: list[str] = []

    async def get(self, url: str, timeout: float | None = None):
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        return self.response


def _release(tag: str, digest: str | None = "sha256:" + "a" * 64, **flags) -> dict:
    asset = {
        "name": f"krita_ai_diffusion-{tag.lstrip('v')}.zip",
        "browser_download_url": f"https://example.invalid/{tag}.zip",
    }
    if digest is not None:
        asset["digest"] = digest
    return {"tag_name": tag, "draft": False, "prerelease": False, "assets": [asset], **flags}


def _updater(net: FakeNet, current: str = "2.0.1") -> AutoUpdate:
    updater = AutoUpdate(current_version=current)
    updater._request_manager = cast(RequestManager, net)
    return updater


def test_default_update_source_is_fork_releases():
    assert "loomer-tools/dream-comfy-krita" in AutoUpdate.default_api_url
    assert "interstice" not in AutoUpdate.default_api_url
    assert "Acly" not in AutoUpdate.default_api_url


@qtapp
async def test_no_releases_yet_is_treated_as_up_to_date():
    net = FakeNet(response=[])
    updater = _updater(net)
    await updater.check()
    assert updater.state is UpdateState.latest
    assert updater.error == ""
    assert updater.latest_version == "2.0.1"
    assert net.urls == [f"{AutoUpdate.default_api_url}?per_page=20"]


@qtapp
async def test_missing_releases_endpoint_is_treated_as_up_to_date():
    net = FakeNet(error=NetworkError(0, "Not Found", "https://api.github.com", 404))
    updater = _updater(net)
    await updater.check()
    assert updater.state is UpdateState.latest
    assert updater.error == ""


@qtapp
async def test_network_failure_still_reports_failed_check():
    net = FakeNet(error=NetworkError(0, "offline", "https://api.github.com", None))
    updater = _updater(net)
    await updater.check()
    assert updater.state is UpdateState.failed_check


@qtapp
async def test_newer_fork_release_is_available():
    net = FakeNet(response=[_release("v2.1.0"), _release("v2.0.1")])
    updater = _updater(net)
    await updater.check()
    assert updater.state is UpdateState.available
    assert updater.latest_version == "2.1.0"
    assert updater._package is not None
    assert updater._package.url == "https://example.invalid/v2.1.0.zip"
    assert updater._package.sha256 == "a" * 64


@qtapp
async def test_same_or_older_release_is_up_to_date():
    updater = _updater(FakeNet(response=[_release("v2.0.1")]))
    await updater.check()
    assert updater.state is UpdateState.latest

    updater = _updater(FakeNet(response=[_release("v1.53.0")]))
    await updater.check()
    assert updater.state is UpdateState.latest


@qtapp
async def test_releases_without_installable_zip_are_ignored():
    net = FakeNet(
        response=[
            _release("v3.0.0", digest=None),
            _release("v3.1.0", draft=True),
            _release("v3.2.0", prerelease=True),
        ]
    )
    updater = _updater(net)
    await updater.check()
    assert updater.state is UpdateState.latest
    assert updater.error == ""


def test_version_comparison():
    assert _is_newer("2.0.2", "2.0.1")
    assert _is_newer("v2.1", "2.0.9")
    assert not _is_newer("2.0.1", "2.0.1")
    assert not _is_newer("2.0.0", "2.0.1")
