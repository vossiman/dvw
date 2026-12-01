from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.activity import ActivityObserver
from app.blueprint_store import BlueprintStore
from app.config import Settings
from app.deps import (
    get_activity_observer,
    get_blueprint_store,
    get_expected_mounts_cache,
    get_inspector,
    get_latest_image_cache,
    get_settings,
    get_store,
    get_stopper,
    invalidate_resolve_cache,
)
from app.main import create_app
from app.models import (
    CanonicalContainer,
    ContainerInspect,
    Orphan,
    WaitingWindow,
    WorkspaceStatus,
    WorkspaceWindows,
)
from app.stopper import Stopper
from app.store import CatalogStore


class FakeInspector:
    """In-memory docker stand-in. Tests set `.resolutions` / `.statuses` etc."""

    def __init__(self):
        self.alive = True
        self.resolutions: dict[str, CanonicalContainer] = {}
        self.inspections: dict[str, ContainerInspect] = {}
        self.statuses: dict[str, WorkspaceStatus] = {}
        self._orphans: list[Orphan] = []
        self.sibling_map: dict[str, list] = {}
        self.waiting: list[WaitingWindow] = []
        self.window_lists: list[WorkspaceWindows] = []

    def ping(self) -> bool:
        return self.alive

    def resolve(self, ws_id: str) -> CanonicalContainer:
        return self.resolutions.get(ws_id, CanonicalContainer(workspace_id=ws_id))

    def inspect(self, ws_id: str, latest=None, expected=None) -> ContainerInspect:
        return self.inspections.get(ws_id, ContainerInspect(workspace_id=ws_id))

    def siblings(self, ws_id: str) -> list:
        return self.sibling_map.get(ws_id, [])

    def status_many(self, ids, latest=None, expected=None):
        out = []
        for i in ids:
            s = self.statuses.get(i, WorkspaceStatus(id=i, liveness="absent"))
            s.latest_image = latest.ref if latest else None
            out.append(s)
        return out

    def orphans(self, catalog_ids):
        return self._orphans

    def waiting_windows(self) -> list:
        return self.waiting

    def windows_many(self) -> list:
        return self.window_lists


class FakeLatestImage:
    """No-network stand-in for LatestImageCache."""

    value: str | None = None

    def get_cached(self) -> str | None:
        return self.value


class FakeExpectedMounts:
    """No-network stand-in for ExpectedMountsCache."""

    value: frozenset[str] | None = None

    def get_cached(self) -> frozenset[str] | None:
        return self.value


@pytest.fixture(autouse=True)
def t3_envs(monkeypatch, tmp_path):
    """Never read the developer's own T3 environments."""
    root = tmp_path / "t3-envs"
    root.mkdir()
    monkeypatch.setenv("CATALOG_T3_ENVS_DIR", str(root))
    return root


@pytest.fixture
def settings(tmp_path):
    return Settings(
        data_dir=tmp_path,
        docker_host="unix:/nonexistent",
        token=None,
        fleet_proof_path="",
    )


@pytest.fixture
def store(settings):
    return CatalogStore(settings.catalog_path)


@pytest.fixture
def blueprint_store(settings):
    return BlueprintStore(
        effective_path=settings.blueprint_path,
        custom_path=settings.blueprint_custom_path,
        meta_path=settings.blueprint_meta_path,
        legacy_backup_path=settings.blueprint_legacy_backup_path,
    )


@pytest.fixture
def inspector():
    return FakeInspector()


@pytest.fixture
def latest_image():
    return FakeLatestImage()


@pytest.fixture
def client(settings, store, blueprint_store, inspector, latest_image):
    invalidate_resolve_cache()
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_blueprint_store] = lambda: blueprint_store
    app.dependency_overrides[get_inspector] = lambda: inspector
    app.dependency_overrides[get_latest_image_cache] = lambda: latest_image
    app.dependency_overrides[get_expected_mounts_cache] = FakeExpectedMounts
    observer = ActivityObserver()
    stopper = Stopper(observer, inspector, enforce=False)
    app.dependency_overrides[get_activity_observer] = lambda: observer
    app.dependency_overrides[get_stopper] = lambda: stopper
    # No context manager => lifespan is skipped => no real DockerInspector is
    # constructed. Routers use the overridden deps above.
    return TestClient(app)
