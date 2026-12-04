"""Tests for backups: what a backup holds, its checks, restore, and the bucket."""

import io
import json
import sqlite3
import tarfile
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx2
import pytest
from pydantic import SecretStr

from myapp.backup import (
    CATALOG,
    FILES,
    MANIFEST,
    SNAPSHOT,
    BackupError,
    BackupSettings,
    Bucket,
    check_catalog,
    create,
    pack_data,
    restore,
    unpack_data,
    verify,
)
from myapp.ingest.catalog import migrate


class FakeCollections:
    """Collections whose snapshot file is just its point count."""

    alias = "provisions"

    def __init__(self, points: dict[str, int], live: str | None = None) -> None:
        self.points = points
        self.target = live
        self.dropped: list[str] = []
        self.short_by = 0  # make the next load come up short

    def live(self) -> str:
        if self.target is None:
            raise BackupError("alias points at nothing")
        return self.target

    def count(self, name: str) -> int:
        return self.points[name]

    def embed_model(self, name: str) -> str | None:
        return "BAAI/bge-small-en-v1.5"

    def next_name(self) -> str:
        return f"provisions_v{len(self.points) + 1}"

    def save(self, name: str, dest: Path) -> None:
        dest.write_text(str(self.points[name]))

    def load(self, snapshot: Path, name: str) -> None:
        self.points[name] = int(snapshot.read_text()) - self.short_by

    def drop(self, name: str) -> None:
        self.dropped.append(name)
        del self.points[name]

    def activate(self, name: str) -> str | None:
        previous, self.target = self.target, name
        return previous


def make_data_dir(root: Path, versions: int) -> Path:
    """A /data folder with a migrated catalog, some rows, and a raw download."""
    data = root / "data"
    migrate(data / CATALOG, data / "backups")
    with closing(sqlite3.connect(data / CATALOG)) as con:
        con.execute(
            "INSERT INTO provisions (provision_id, source, ordinal, authority) "
            "VALUES ('8 CFR 214.2(f)', 'ecfr', 1, 'regulation')"
        )
        for v in range(1, versions + 1):
            con.execute(
                "INSERT INTO provision_versions (provision_id, version, text, "
                "content_hash, status, valid_from, valid_to, source_document, "
                "fetch_id) VALUES "
                "('8 CFR 214.2(f)', ?, 't', 'h', 'in_force', NULL, ?, NULL, 1)",
                (v, None if v == versions else f"202{v}-01-01"),
            )
        con.commit()
    (data / "raw" / "ecfr").mkdir(parents=True)
    (data / "raw" / "ecfr" / "a.xml.gz").write_bytes(b"snapshot")
    return data


def versions_in(catalog: Path) -> int:
    with closing(sqlite3.connect(catalog)) as con:
        return int(con.execute("SELECT count(*) FROM provision_versions").fetchone()[0])


@pytest.fixture
def backup(tmp_path: Path) -> Path:
    source = make_data_dir(tmp_path / "source", versions=3)
    out = tmp_path / "backup"
    out.mkdir()
    create(out, source, FakeCollections({"provisions_v2": 3882}, live="provisions_v2"))
    return out


def test_backup_holds_catalog_files_snapshot_and_manifest(backup: Path) -> None:
    manifest = json.loads((backup / MANIFEST).read_text())

    assert sorted(p.name for p in backup.iterdir()) == sorted(
        [CATALOG, FILES, SNAPSHOT, MANIFEST]
    )
    assert manifest["collection"] == "provisions_v2"
    assert manifest["points"] == 3882
    assert manifest["provision_versions"] == 3
    assert manifest["catalog_schema"] >= 1
    assert set(manifest["files"]) == {CATALOG, FILES, SNAPSHOT}
    assert verify(backup).points == 3882


def test_pack_leaves_out_the_live_catalog_and_old_backups(tmp_path: Path) -> None:
    data = make_data_dir(tmp_path, versions=1)
    (data / f"{CATALOG}-wal").write_bytes(b"wal")
    (data / "backups").mkdir(exist_ok=True)
    (data / "backups" / "old.sqlite").write_bytes(b"old")

    pack_data(data, tmp_path / FILES)

    with tarfile.open(tmp_path / FILES) as tar:
        names = tar.getnames()
    assert "raw/ecfr/a.xml.gz" in names
    assert not any(n.startswith((CATALOG, "backups")) for n in names)


def test_unpack_refuses_paths_outside_data(tmp_path: Path) -> None:
    archive = tmp_path / "evil.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("../escaped.txt")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"evil"))

    with pytest.raises(tarfile.FilterError):
        unpack_data(archive, tmp_path / "data")
    assert not (tmp_path / "escaped.txt").exists()


@pytest.mark.parametrize("damaged", [CATALOG, SNAPSHOT, FILES])
def test_verify_rejects_a_changed_file(backup: Path, damaged: str) -> None:
    with (backup / damaged).open("ab") as f:
        f.write(b"x")

    with pytest.raises(BackupError, match=damaged):
        verify(backup)


def test_verify_rejects_a_missing_manifest(backup: Path) -> None:
    (backup / MANIFEST).unlink()

    with pytest.raises(BackupError, match=MANIFEST):
        verify(backup)


def test_restore_onto_an_empty_machine(backup: Path, tmp_path: Path) -> None:
    """A fresh install: no catalog, no collections, then a working index."""
    data = tmp_path / "fresh" / "data"
    collections = FakeCollections({})

    lines = restore(backup, data, collections)

    assert versions_in(data / CATALOG) == 3
    assert (data / "raw" / "ecfr" / "a.xml.gz").read_bytes() == b"snapshot"
    assert collections.points == {"provisions_v1": 3882}
    assert collections.target == "provisions_v1"
    assert lines[-1] == "alias provisions: None -> provisions_v1"


def test_restore_keeps_what_was_there(backup: Path, tmp_path: Path) -> None:
    """Existing collections stay, and the replaced catalog is saved first."""
    data = make_data_dir(tmp_path / "live", versions=1)
    collections = FakeCollections({"provisions_v1": 10}, live="provisions_v1")

    restore(backup, data, collections)

    assert collections.points == {"provisions_v1": 10, "provisions_v2": 3882}
    assert collections.target == "provisions_v2"
    saved = list((data / "backups").glob("*-before-restore.sqlite"))
    assert len(saved) == 1
    assert versions_in(saved[0]) == 1
    assert versions_in(data / CATALOG) == 3


def test_restore_without_activate_leaves_the_alias(
    backup: Path, tmp_path: Path
) -> None:
    collections = FakeCollections({"provisions_v1": 10}, live="provisions_v1")

    restore(backup, tmp_path / "data", collections, activate=False)

    assert collections.target == "provisions_v1"
    assert "provisions_v2" in collections.points


def test_short_snapshot_is_dropped_and_nothing_else_changes(
    backup: Path, tmp_path: Path
) -> None:
    data = make_data_dir(tmp_path / "live", versions=1)
    collections = FakeCollections({"provisions_v1": 10}, live="provisions_v1")
    collections.short_by = 1

    with pytest.raises(BackupError, match="3881 points"):
        restore(backup, data, collections)

    assert collections.dropped == ["provisions_v2"]
    assert collections.target == "provisions_v1"
    assert versions_in(data / CATALOG) == 1


def test_a_damaged_backup_changes_nothing(backup: Path, tmp_path: Path) -> None:
    (backup / SNAPSHOT).write_text("1")
    data = make_data_dir(tmp_path / "live", versions=1)
    collections = FakeCollections({"provisions_v1": 10}, live="provisions_v1")

    with pytest.raises(BackupError):
        restore(backup, data, collections)

    assert collections.points == {"provisions_v1": 10}
    assert versions_in(data / CATALOG) == 1


class FakeStorage:
    """Just enough of the Cloud Storage JSON API and the metadata server."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = objects or {}
        self.calls: list[str] = []
        self.tokens_issued = 0
        self.fail_upload_of: str | None = None
        self.page_size = 2  # small, so listing has to follow nextPageToken

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        method = request.method
        path = request.url.raw_path.decode().split("?")[0]
        params = request.url.params
        if request.url.host == "169.254.169.254":
            assert request.headers["Metadata-Flavor"] == "Google"
            self.tokens_issued += 1
            return httpx2.Response(200, json={"access_token": "vm-token"})
        assert request.headers["Authorization"].startswith("Bearer ")
        if path.startswith("/upload/"):
            name = params["name"]
            self.calls.append(f"UPLOAD {name}")
            if self.fail_upload_of and name.endswith(self.fail_upload_of):
                return httpx2.Response(503)
            self.objects[name] = request.content
            return httpx2.Response(200, json={"name": name})
        if "/o/" in path:
            name = unquote(path.split("/o/", 1)[1])
            self.calls.append(f"{method} {name}")
            if name not in self.objects:
                return httpx2.Response(404)
            if method == "DELETE":
                del self.objects[name]
                return httpx2.Response(204)
            return httpx2.Response(200, content=self.objects[name])
        names = sorted(n for n in self.objects if n.startswith(params["prefix"]))
        start = int(params.get("pageToken", 0))
        page = names[start : start + self.page_size]
        body: dict[str, Any] = {
            "items": [{"name": n, "size": str(len(self.objects[n]))} for n in page]
        }
        if start + self.page_size < len(names):
            body["nextPageToken"] = str(start + self.page_size)
        return httpx2.Response(200, json=body)


def bucket(fake: FakeStorage, token: str | None = None) -> Bucket:
    settings = BackupSettings(
        _env_file=None,
        gcs_bucket="visa-backups",
        gcs_token=SecretStr(token) if token else None,
    )
    return Bucket(settings, transport=httpx2.MockTransport(fake))


def finished(*tags: str) -> dict[str, bytes]:
    """Stored objects for finished backups: a snapshot and a manifest each."""
    objects = {}
    for tag in tags:
        objects[f"backups/{tag}/{SNAPSHOT}"] = b"s" * 3
        objects[f"backups/{tag}/{MANIFEST}"] = b"{}"
    return objects


def test_published_lists_only_finished_backups_newest_first() -> None:
    objects = finished("data-20261101T000000Z", "data-20261103T000000Z")
    objects["backups/data-20261105T000000Z/catalog.sqlite"] = b"x"  # no manifest yet
    objects["backups/other/manifest.json"] = b"{}"
    objects["elsewhere/data-20261109T000000Z/manifest.json"] = b"{}"

    found = bucket(FakeStorage(objects)).published()

    assert found == [("data-20261103T000000Z", 5), ("data-20261101T000000Z", 5)]


def test_latest_is_the_newest_finished_backup() -> None:
    fake = FakeStorage(finished("data-20261101T000000Z", "data-20261102T000000Z"))

    assert bucket(fake).find("latest") == "data-20261102T000000Z"
    assert bucket(fake).find("data-20261101T000000Z") == "data-20261101T000000Z"


def test_missing_backups_are_clear_errors() -> None:
    with pytest.raises(BackupError, match="no data-\\* backups in gs://visa-backups"):
        bucket(FakeStorage()).find("latest")
    with pytest.raises(BackupError, match="no finished backup data-x"):
        bucket(FakeStorage(finished("data-y"))).find("data-x")


def test_publish_uploads_the_manifest_last(backup: Path) -> None:
    fake = FakeStorage()
    names = [MANIFEST, CATALOG, FILES, SNAPSHOT]

    where = bucket(fake).publish("data-20261106T000000Z", backup, names)

    assert where == "gs://visa-backups/backups/data-20261106T000000Z"
    uploads = [c.removeprefix("UPLOAD ") for c in fake.calls]
    assert uploads[-1] == f"backups/data-20261106T000000Z/{MANIFEST}"
    assert len(uploads) == 4
    stored = fake.objects[f"backups/data-20261106T000000Z/{SNAPSHOT}"]
    assert stored == (backup / SNAPSHOT).read_bytes()


def test_failed_upload_deletes_what_was_uploaded(backup: Path) -> None:
    fake = FakeStorage()
    fake.fail_upload_of = SNAPSHOT

    with pytest.raises(BackupError, match="503"):
        bucket(fake).publish("data-x", backup, [CATALOG, SNAPSHOT, MANIFEST])

    assert fake.objects == {}
    assert f"UPLOAD backups/data-x/{MANIFEST}" not in fake.calls


def test_download_brings_back_a_backup_that_verifies(
    backup: Path, tmp_path: Path
) -> None:
    fake = FakeStorage()
    store = bucket(fake)
    store.publish("data-x", backup, [CATALOG, FILES, SNAPSHOT, MANIFEST])
    dest = tmp_path / "down"
    dest.mkdir()

    store.download("data-x", dest)

    assert sorted(p.name for p in dest.iterdir()) == sorted(
        [CATALOG, FILES, SNAPSHOT, MANIFEST]
    )
    verify(dest)


def test_prune_keeps_the_newest_and_deletes_every_file_of_the_rest() -> None:
    fake = FakeStorage(finished(*(f"data-2026110{d}T000000Z" for d in range(1, 8))))

    removed = bucket(fake).prune(keep=5)

    assert removed == ["data-20261102T000000Z", "data-20261101T000000Z"]
    assert not any("data-20261101" in n or "data-20261102" in n for n in fake.objects)
    assert len(fake.objects) == 10


def test_the_vm_token_is_fetched_once_and_a_set_token_skips_it() -> None:
    fake = FakeStorage(finished("data-a"))
    store = bucket(fake)
    store.published()
    store.find("latest")
    assert fake.tokens_issued == 1

    bucket(fake, token="from-gcloud").published()
    assert fake.tokens_issued == 1


def test_no_credentials_is_a_clear_error() -> None:
    def offline(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route", request=request)

    settings = BackupSettings(_env_file=None, gcs_bucket="visa-backups")
    store = Bucket(settings, transport=httpx2.MockTransport(offline))

    with pytest.raises(BackupError, match="BACKUP_GCS_TOKEN"):
        store.published()


def test_the_bucket_must_be_set() -> None:
    with pytest.raises(BackupError, match="BACKUP_GCS_BUCKET"):
        Bucket(BackupSettings(_env_file=None))


def test_blank_settings_are_unset_and_a_set_token_stays_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BACKUP_GCS_BUCKET", " ")
    monkeypatch.setenv("BACKUP_GCS_TOKEN", " ")
    settings = BackupSettings(_env_file=None)
    assert settings.gcs_bucket is None
    assert settings.gcs_token is None

    monkeypatch.setenv("BACKUP_GCS_TOKEN", "ya29.secret")
    assert "ya29.secret" not in repr(BackupSettings(_env_file=None))


def test_an_unreadable_catalog_is_a_backup_error(backup: Path) -> None:
    (backup / CATALOG).write_bytes(b"not a database")

    with pytest.raises(BackupError, match="unreadable"):
        check_catalog(backup / CATALOG)


def test_a_failure_after_loading_puts_everything_back(
    backup: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = make_data_dir(tmp_path / "live", versions=1)
    collections = FakeCollections({"provisions_v1": 10}, live="provisions_v1")

    def broken(archive: Path, data_dir: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("myapp.backup.unpack_data", broken)

    with pytest.raises(OSError, match="disk full"):
        restore(backup, data, collections)

    assert collections.dropped == ["provisions_v2"]
    assert collections.target == "provisions_v1"
    assert versions_in(data / CATALOG) == 1


def test_a_failed_restore_onto_an_empty_machine_leaves_no_catalog(
    backup: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "fresh" / "data"
    collections = FakeCollections({})

    def broken(archive: Path, data_dir: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("myapp.backup.unpack_data", broken)

    with pytest.raises(OSError, match="disk full"):
        restore(backup, data, collections)

    assert collections.points == {}
    assert not (data / CATALOG).exists()
