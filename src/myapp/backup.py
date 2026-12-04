"""Back up the catalog and the live Qdrant collection, and restore them (#52).

Each backup is a `data-<UTC time>` folder in a Cloud Storage bucket, so a copy
outlives the VM and any one laptop. Run inside the jobs container:
    python -m myapp.backup create --upload      # needs BACKUP_GCS_BUCKET
    python -m myapp.backup create --out DIR     # a local copy only
    python -m myapp.backup list
    python -m myapp.backup restore latest       # or a tag, or --from-dir DIR
"""

import argparse
import hashlib
import sqlite3
import tarfile
import tempfile
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx2
from loguru import logger
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from myapp.config import IngestSettings
from myapp.ingest.catalog import backup as backup_catalog
from myapp.observability import setup_logging
from myapp.vectordb.collection import (
    QdrantSettings,
    current_target,
    get_client,
    next_version,
    point_alias,
    versioned_name,
)

CATALOG = "catalog.sqlite"
FILES = "data-files.tar.gz"  # everything else in /data: raw downloads, captures
SNAPSHOT = "qdrant.snapshot"
MANIFEST = "manifest.json"
NOT_PACKED = {
    CATALOG,
    f"{CATALOG}-wal",
    f"{CATALOG}-shm",
    f"{CATALOG}-journal",
    "backups",
}


class BackupError(RuntimeError):
    """A backup could not be made, or a copy failed its checks."""


class BackupSettings(BaseSettings):
    """Where backups go: the bucket and folder, tag prefix, how many to keep."""

    model_config = SettingsConfigDict(
        env_prefix="BACKUP_",
        env_file=".env",
        env_file_encoding="utf-8",
        str_strip_whitespace=True,
        extra="ignore",
        hide_input_in_errors=True,  # keeps a token out of startup errors
    )
    gcs_bucket: str | None = Field(
        default=None, pattern=r"^[a-z0-9][a-z0-9._-]{1,220}$"
    )
    gcs_prefix: str = Field(default="backups/", pattern=r"^([\w.-]+/)*$")
    # Unset on the VM, which uses its service account. Elsewhere, for one run:
    # BACKUP_GCS_TOKEN=$(gcloud auth print-access-token)
    gcs_token: SecretStr | None = None
    keep: int = Field(default=5, ge=1)  # newest backups kept by prune
    tag_prefix: str = Field(default="data-", min_length=1)
    timeout_s: float = Field(default=300.0, gt=0)

    @field_validator("gcs_bucket", "gcs_token", mode="before")
    @classmethod
    def blank_is_unset(cls, value: object) -> object:
        """Treat a blank BACKUP_GCS_BUCKET or BACKUP_GCS_TOKEN as unset."""
        return None if isinstance(value, str) and not value.strip() else value


class FileEntry(BaseModel):
    """One file in a backup, with its checksum and size."""

    sha256: str
    bytes: int


class Manifest(BaseModel):
    """What a backup holds, checked again before anything is restored."""

    created_at: str
    alias: str
    collection: str
    points: int
    embed_model: str | None
    catalog_schema: int
    provision_versions: int
    files: dict[str, FileEntry]


def sha256(path: Path) -> str:
    """Hex SHA-256 of a file, read in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def copy_catalog(src: Path, dest: Path, frozen: bool = False) -> None:
    """Copy with SQLite's backup API: a plain cp can catch a half-written WAL.

    ``frozen`` opens a backup file read-only, so it can come from a read-only mount.
    """
    source = f"file:{src}?mode=ro&immutable=1" if frozen else str(src)
    with (
        closing(sqlite3.connect(source, uri=frozen)) as con,
        closing(sqlite3.connect(dest)) as out,
    ):
        con.backup(out)


def check_catalog(path: Path) -> tuple[int, int]:
    """Return the schema version and provision version count; raise if damaged."""
    uri = f"file:{path}?mode=ro&immutable=1"  # a backup never changes; works read-only
    try:
        with closing(sqlite3.connect(uri, uri=True)) as con:
            result = con.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise BackupError(f"catalog failed its integrity check: {result}")
            schema = con.execute("SELECT max(version) FROM schema_migrations")
            count = con.execute("SELECT count(*) FROM provision_versions")
            return int(schema.fetchone()[0] or 0), int(count.fetchone()[0])
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"catalog in {path.parent} is unreadable: {exc}") from exc


def pack_data(data_dir: Path, dest: Path) -> None:
    """Archive the data directory's files into a gzip tarball at dest."""
    with tarfile.open(dest, "w:gz") as tar:
        for item in sorted(data_dir.iterdir()):
            if item.name not in NOT_PACKED:
                tar.add(item, arcname=item.name)


def unpack_data(archive: Path, data_dir: Path) -> None:
    """Extract a data archive into data_dir, refusing paths that leave it."""
    with tarfile.open(archive) as tar:
        tar.extractall(data_dir, filter="data")  # refuses absolute paths and ../


class Collections:
    """The Qdrant calls a backup needs. Snapshots stream over HTTP, never in memory."""

    def __init__(
        self, settings: QdrantSettings, transport: httpx2.BaseTransport | None = None
    ) -> None:
        """Connect to Qdrant with the given settings."""
        if settings.url is None:
            raise BackupError("QDRANT_URL is unset: an in-memory index has no backup")
        self.alias = settings.alias
        self.client = get_client(settings)
        headers = {}
        if settings.api_key is not None:
            headers["api-key"] = settings.api_key.get_secret_value()
        self._http = httpx2.Client(
            base_url=str(settings.url),
            headers=headers,
            timeout=httpx2.Timeout(300.0, connect=10.0),
            transport=transport,
        )

    def live(self) -> str:
        """Name of the collection the alias points at."""
        name = current_target(self.client, self.alias)
        if name is None:
            raise BackupError(
                f"alias {self.alias} points at nothing; nothing to back up"
            )
        return name

    def count(self, name: str) -> int:
        """Exact number of points in a collection."""
        return self.client.count(name, exact=True).count

    def embed_model(self, name: str) -> str | None:
        """The embedding model recorded on the collection's points, if any."""
        records, _ = self.client.scroll(name, limit=1, with_payload=["embed_model"])
        value = (records[0].payload or {}).get("embed_model") if records else None
        return value if isinstance(value, str) else None

    def next_name(self) -> str:
        """The next unused versioned collection name."""
        return versioned_name(self.alias, next_version(self.client, self.alias))

    def save(self, name: str, dest: Path) -> None:
        """Snapshot a collection and stream the file to dest."""
        snapshot = self.client.create_snapshot(name, wait=True)
        if snapshot is None:
            raise BackupError(f"Qdrant made no snapshot of {name}")
        try:
            url = f"collections/{name}/snapshots/{snapshot.name}"
            with self._http.stream("GET", url) as response, dest.open("wb") as out:
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    out.write(chunk)
        finally:
            self.client.delete_snapshot(
                name, snapshot.name
            )  # the file sits on the same disk

    def load(self, snapshot: Path, name: str) -> None:
        """Upload a snapshot file as a new collection called name."""
        with snapshot.open("rb") as f:
            response = self._http.post(
                f"collections/{name}/snapshots/upload",
                params={"priority": "snapshot", "wait": "true"},
                files={"snapshot": (snapshot.name, f, "application/octet-stream")},
            )
        response.raise_for_status()
        for leftover in self.client.list_snapshots(name):  # Qdrant keeps the upload
            self.client.delete_snapshot(name, leftover.name)

    def drop(self, name: str) -> None:
        """Delete a collection."""
        self.client.delete_collection(name)

    def activate(self, name: str) -> str | None:
        """Point the alias at name; return the collection it pointed at before."""
        return point_alias(self.client, self.alias, name)

    def close(self) -> None:
        """Close the HTTP and Qdrant clients."""
        self._http.close()
        self.client.close()


class Bucket:
    """Backups in a Cloud Storage bucket, one folder per backup.

    A backup is ``<prefix><tag>/`` holding the four files, with the manifest written
    last: a folder without one is an unfinished upload and is never listed.
    """

    API = "https://storage.googleapis.com/storage/v1"
    UPLOAD = "https://storage.googleapis.com/upload/storage/v1"
    # The VM's service account; an IP, so it resolves from inside containers too.
    METADATA_TOKEN = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"

    def __init__(
        self, settings: BackupSettings, transport: httpx2.BaseTransport | None = None
    ) -> None:
        """Set up the HTTP client for the configured bucket."""
        if settings.gcs_bucket is None:
            raise BackupError("set BACKUP_GCS_BUCKET to use the backup bucket")
        self.bucket = settings.gcs_bucket
        self.root = settings.gcs_prefix
        self.prefix = settings.tag_prefix
        self._token = (
            settings.gcs_token.get_secret_value() if settings.gcs_token else None
        )
        self._http = httpx2.Client(
            headers={"User-Agent": "student-visa-guide-backup"},
            timeout=settings.timeout_s,
            transport=transport,
        )

    def where(self, tag: str = "") -> str:
        """The gs:// address of a backup, or of the backup folder."""
        return f"gs://{self.bucket}/{self.root}{tag}"

    def _auth(self) -> dict[str, str]:
        """An Authorization header; the token is fetched once per run."""
        if self._token is None:
            try:
                response = self._http.get(
                    self.METADATA_TOKEN,
                    headers={"Metadata-Flavor": "Google"},
                    timeout=5,
                )
                response.raise_for_status()
                self._token = str(response.json()["access_token"])
            except (httpx2.HTTPError, ValueError, KeyError) as exc:
                raise BackupError(
                    "no Google credentials: run on the VM or set BACKUP_GCS_TOKEN"
                ) from exc
        return {"Authorization": f"Bearer {self._token}"}

    def _call(self, method: str, url: str, **kwargs: Any) -> httpx2.Response:
        """Send one request to Cloud Storage; raise BackupError on an error status."""
        headers = self._auth() | kwargs.pop("headers", {})
        response = self._http.request(method, url, headers=headers, **kwargs)
        if response.is_error:
            raise BackupError(
                f"Cloud Storage answered {response.status_code} to {method} {url}"
            )
        return response

    def _object(self, name: str) -> str:
        """The API address of one object."""
        return f"{self.API}/b/{self.bucket}/o/{quote(name, safe='')}"

    def _objects(self, prefix: str) -> list[dict[str, Any]]:
        """Every object whose name starts with prefix, across result pages."""
        found: list[dict[str, Any]] = []
        params = {"prefix": prefix, "fields": "items(name,size),nextPageToken"}
        while True:
            page = self._call("GET", f"{self.API}/b/{self.bucket}/o", params=params)
            body = page.json()
            found.extend(body.get("items", []))
            if "nextPageToken" not in body:
                return found
            params["pageToken"] = body["nextPageToken"]

    def published(self) -> list[tuple[str, int]]:
        """Finished backups as (tag, total bytes), newest first."""
        sizes: dict[str, int] = {}
        finished: set[str] = set()
        for item in self._objects(self.root + self.prefix):
            tag, _, name = item["name"][len(self.root) :].partition("/")
            sizes[tag] = sizes.get(tag, 0) + int(item.get("size", 0))
            if name == MANIFEST:
                finished.add(tag)
        return sorted(
            ((tag, sizes[tag]) for tag in finished), key=lambda t: t[0], reverse=True
        )

    def find(self, tag: str) -> str:
        """The tag itself if that backup is finished, or the newest one for latest."""
        tags = [t for t, _ in self.published()]
        if tag == "latest":
            if not tags:
                raise BackupError(f"no {self.prefix}* backups in {self.where()}")
            return tags[0]
        if tag not in tags:
            raise BackupError(f"no finished backup {tag} in {self.where()}")
        return tag

    def publish(self, tag: str, folder: Path, names: Sequence[str]) -> str:
        """Upload the files, manifest last; on a failure delete what was uploaded."""
        ordered = sorted(names, key=lambda n: n == MANIFEST)  # False sorts first
        uploaded: list[str] = []
        try:
            for name in ordered:
                key = f"{self.root}{tag}/{name}"
                self._call(
                    "POST",
                    f"{self.UPLOAD}/b/{self.bucket}/o",
                    params={"uploadType": "media", "name": key},
                    headers={"Content-Type": "application/octet-stream"},
                    content=(folder / name).read_bytes(),
                )
                uploaded.append(key)
        except Exception:
            for key in uploaded:
                self._call("DELETE", self._object(key))
            raise
        return self.where(tag)

    def download(self, tag: str, dest: Path) -> None:
        """Download every file of a backup into dest."""
        for item in self._objects(f"{self.root}{tag}/"):
            name = item["name"].rsplit("/", 1)[1]
            with self._http.stream(
                "GET",
                self._object(item["name"]),
                params={"alt": "media"},
                headers=self._auth(),
            ) as response:
                if response.is_error:
                    raise BackupError(
                        f"download of {name} failed: {response.status_code}"
                    )
                with (dest / name).open("wb") as out:
                    for chunk in response.iter_bytes():
                        out.write(chunk)

    def prune(self, keep: int) -> list[str]:
        """Delete all but the newest `keep` backups."""
        removed = []
        for tag, _ in self.published()[keep:]:
            for item in self._objects(f"{self.root}{tag}/"):
                self._call("DELETE", self._object(item["name"]))
            removed.append(tag)
        return removed

    def close(self) -> None:
        """Close the HTTP client."""
        self._http.close()


def create(out: Path, data_dir: Path, collections: Collections) -> Manifest:
    """Write the catalog, the rest of /data, a snapshot and a manifest to `out`."""
    copy_catalog(data_dir / CATALOG, out / CATALOG)
    schema, versions = check_catalog(out / CATALOG)
    pack_data(data_dir, out / FILES)
    name = collections.live()
    points = collections.count(name)
    collections.save(name, out / SNAPSHOT)
    manifest = Manifest(
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        alias=collections.alias,
        collection=name,
        points=points,
        embed_model=collections.embed_model(name),
        catalog_schema=schema,
        provision_versions=versions,
        files={
            f: FileEntry(sha256=sha256(out / f), bytes=(out / f).stat().st_size)
            for f in (CATALOG, FILES, SNAPSHOT)
        },
    )
    (out / MANIFEST).write_text(manifest.model_dump_json(indent=2))
    return manifest


def verify(folder: Path) -> Manifest:
    """Check every file against the manifest before anything is replaced."""
    try:
        manifest = Manifest.model_validate_json((folder / MANIFEST).read_text())
    except (OSError, ValueError) as exc:
        raise BackupError(f"no readable {MANIFEST} in {folder}") from exc
    for name, entry in manifest.files.items():
        path = folder / name
        if not path.is_file() or sha256(path) != entry.sha256:
            raise BackupError(f"{name} is missing or does not match the manifest")
    if check_catalog(folder / CATALOG) != (
        manifest.catalog_schema,
        manifest.provision_versions,
    ):
        raise BackupError("catalog schema or row count does not match the manifest")
    return manifest


def restore(
    folder: Path, data_dir: Path, collections: Collections, activate: bool = True
) -> list[str]:
    """Load a verified backup. Existing collections are never overwritten.

    The snapshot goes into the next `<alias>_v<N>` and is counted before anything
    else changes. The current catalog is copied to /data/backups first, so both
    halves can be rolled back.
    """
    manifest = verify(folder)
    lines = [f"verified backup of {manifest.collection} from {manifest.created_at}"]
    target = collections.next_name()
    collections.load(folder / SNAPSHOT, target)
    if (got := collections.count(target)) != manifest.points:
        collections.drop(target)
        raise BackupError(f"{target} has {got} points, the backup {manifest.points}")
    lines.append(f"loaded {target}: {manifest.points} points")
    data_dir.mkdir(parents=True, exist_ok=True)
    live = data_dir / CATALOG
    saved: Path | None = None
    try:
        if live.exists():
            with closing(sqlite3.connect(live)) as con:
                saved = backup_catalog(con, data_dir / "backups", "restore")
            lines.append(f"saved the current catalog to {saved}")
        copy_catalog(folder / CATALOG, live, frozen=True)
        unpack_data(folder / FILES, data_dir)
        lines.append(f"restored the catalog: {manifest.provision_versions} versions")
        if activate:
            previous = collections.activate(target)
            lines.append(f"alias {collections.alias}: {previous} -> {target}")
    except Exception:
        collections.drop(target)  # a half restore leaves things as they were
        if saved is not None:
            copy_catalog(saved, live)
        else:
            live.unlink(missing_ok=True)  # there was no catalog before
        raise
    return lines


def main(argv: Sequence[str] | None = None) -> None:
    """Create, list or restore backups from the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("create", help="back up the catalog and the live collection")
    make.add_argument("--out", type=Path, help="also keep the files in this folder")
    make.add_argument(
        "--upload", action="store_true", help="upload it to the backup bucket"
    )
    sub.add_parser("list", help="show the backups in the bucket, newest first")
    back = sub.add_parser(
        "restore", help="restore a backup from the bucket or a local folder"
    )
    back.add_argument("tag", nargs="?", default="latest")
    back.add_argument("--from-dir", type=Path, help="a folder made by create --out")
    back.add_argument(
        "--no-activate", action="store_true", help="leave the alias alone"
    )
    args = parser.parse_args(argv)
    setup_logging(json_lines=False)

    settings = BackupSettings()
    if args.command == "list":
        try:
            listing = Bucket(settings)
        except BackupError as exc:
            raise SystemExit(f"error: {exc}") from exc
        try:
            for tag, size in listing.published():
                logger.info("{}  {} MB  {}", tag, size // 1_000_000, listing.where(tag))
        except BackupError as exc:
            raise SystemExit(f"error: {exc}") from exc
        finally:
            listing.close()
        return
    if args.command == "create" and not args.upload and args.out is None:
        parser.error("create needs --upload, --out DIR, or both")
    needs_bucket = (
        args.command == "create"
        and args.upload
        or (args.command == "restore" and args.from_dir is None)
    )
    try:
        bucket = Bucket(settings) if needs_bucket else None  # before any work starts
    except BackupError as exc:
        raise SystemExit(f"error: {exc}") from exc
    data_dir = IngestSettings().data_dir
    collections = Collections(QdrantSettings())
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            if args.command == "create":
                folder = args.out or work
                folder.mkdir(parents=True, exist_ok=True)
                manifest = create(folder, data_dir, collections)
                logger.info(
                    "backed up {} ({} points)", manifest.collection, manifest.points
                )
                if bucket is not None:
                    tag = f"{settings.tag_prefix}{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
                    names = [CATALOG, FILES, SNAPSHOT, MANIFEST]
                    logger.info("published {}", bucket.publish(tag, folder, names))
                    for gone in bucket.prune(settings.keep):
                        logger.info("pruned {}", gone)
                return
            folder = args.from_dir or work
            if bucket is not None:
                tag = bucket.find(args.tag)
                logger.info("downloading {}", bucket.where(tag))
                bucket.download(tag, work)
            for line in restore(folder, data_dir, collections, not args.no_activate):
                logger.info(line)
    except BackupError as exc:
        raise SystemExit(f"error: {exc}") from exc
    finally:
        collections.close()
        if bucket is not None:
            bucket.close()


if __name__ == "__main__":
    main()
