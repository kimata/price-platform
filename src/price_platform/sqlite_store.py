"""Shared SQLite store base classes and migration primitives."""

from __future__ import annotations

import collections.abc
import fcntl
import hashlib
import logging
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .platform import clock
from .platform import sqlite as platform_sqlite

logger = logging.getLogger(__name__)

MigrationFn = Callable[[sqlite3.Connection], None]


@dataclass(frozen=True)
class Migration:
    name: str
    apply: MigrationFn


class MigrationRunner:
    """Apply named SQLite migrations once per database."""

    def __init__(self, migrations: Sequence[Migration]):
        self._migrations = tuple(migrations)

    def planned_names(self) -> tuple[str, ...]:
        return tuple(migration.name for migration in self._migrations)

    def pending_names(self, conn: sqlite3.Connection) -> tuple[str, ...]:
        self._ensure_tracking_table(conn)
        applied = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        return tuple(migration.name for migration in self._migrations if migration.name not in applied)

    def apply(self, conn: sqlite3.Connection) -> tuple[str, ...]:
        """未適用のマイグレーションを適用する。

        同じ DB を開く複数プロセス（クローラーと Web サーバー等）が同時に起動しても、
        各マイグレーションが一度だけ実行されるようプロセス間で排他する。
        後から来たプロセスは先行プロセスの完了を待ち、適用済みとして読み飛ばす。
        """
        with _migration_lock(conn):
            return self._apply_locked(conn)

    def _apply_locked(self, conn: sqlite3.Connection) -> tuple[str, ...]:
        self._ensure_tracking_table(conn)
        applied = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        applied_now: list[str] = []
        for migration in self._migrations:
            if migration.name in applied:
                continue
            migration.apply(conn)
            conn.execute(
                "INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                (migration.name, clock.now().isoformat()),
            )
            # NOTE: ロックを保持している間に適用記録を確定させる。未コミットのままロックを
            # 手放すと、待っていた側から記録が見えず、同じマイグレーションを再実行してしまう。
            conn.commit()
            logger.info("Applied migration %s", migration.name)
            applied_now.append(migration.name)
        return tuple(applied_now)

    @staticmethod
    def _ensure_tracking_table(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )


def _database_file(conn: sqlite3.Connection) -> Path | None:
    """接続先のメイン DB ファイルを返す。インメモリ DB の場合は None。"""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


@contextmanager
def _migration_lock(conn: sqlite3.Connection) -> collections.abc.Iterator[None]:
    """マイグレーション適用をプロセス間で直列化するファイルロック。

    マイグレーション関数は内部で commit するため、SQLite のトランザクションでは
    「適用済みの確認〜適用〜記録」全体を保護できない。DB の隣のロックファイルに
    対する flock で排他する（プロセスが異常終了しても OS がロックを解放する）。
    """
    db_file = _database_file(conn)
    if db_file is None:
        yield
        return
    lock_path = db_file.with_name(f"{db_file.name}.migrate.lock")
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


@dataclass(frozen=True)
class SchemaMetadata:
    name: str
    source_path: Path

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.source_path.read_bytes()).hexdigest()


class SQLiteBootstrapper:
    """Bootstrap schema and migrations for a SQLite database."""

    def __init__(
        self,
        *,
        db_path: Path,
        schema_path: Path,
        locking_mode: platform_sqlite.LockingMode,
        migrations: Sequence[Migration],
    ) -> None:
        self._db_path = db_path
        self._schema_path = schema_path
        self._locking_mode: platform_sqlite.LockingMode = locking_mode
        self._migration_runner = MigrationRunner(migrations)
        self._schema_metadata = SchemaMetadata(name=schema_path.name, source_path=schema_path)

    def ensure_ready(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        if not self._schema_path.exists():
            raise FileNotFoundError(f"Schema file not found: {self._schema_path}")
        platform_sqlite.init_schema_from_file(
            self._db_path,
            self._schema_path,
            locking_mode=self._locking_mode,
        )
        with platform_sqlite.connect(self._db_path, locking_mode=self._locking_mode) as conn:
            conn.row_factory = sqlite3.Row
            # マイグレーション適用後にメタデータを記録する。
            # 逆順だと DDL が未反映のまま新スキーマの SHA-256 が記録され、
            # 整合性メタデータが実態と乖離する (B7)。
            self._migration_runner.apply(conn)
            self._record_schema_metadata(conn)

    @property
    def schema_metadata(self) -> SchemaMetadata:
        return self._schema_metadata

    @property
    def db_path(self) -> Path:
        return self._db_path

    def pending_migrations(self) -> tuple[str, ...]:
        if not self._db_path.exists():
            return self._migration_runner.planned_names()
        with platform_sqlite.connect(self._db_path, locking_mode=self._locking_mode) as conn:
            return self._migration_runner.pending_names(conn)

    def _record_schema_metadata(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        existing_name = conn.execute("SELECT value FROM schema_metadata WHERE key = 'schema_name'").fetchone()
        if existing_name is not None and existing_name[0] != self._schema_metadata.name:
            raise RuntimeError(
                f"Schema metadata mismatch: existing={existing_name[0]} current={self._schema_metadata.name}"
            )

        for key, value in (
            ("schema_name", self._schema_metadata.name),
            ("schema_sha256", self._schema_metadata.sha256),
            ("schema_path", str(self._schema_metadata.source_path)),
        ):
            conn.execute(
                """
                INSERT INTO schema_metadata (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
        conn.commit()


class SQLiteStoreBase:
    """Shared base for SQLite-backed stores."""

    def __init__(
        self,
        *,
        db_path: Path,
        schema_path: Path,
        locking_mode: platform_sqlite.LockingMode = "NORMAL",
        migrations: Sequence[Migration] = (),
        auto_initialize: bool = True,
    ) -> None:
        self._db_path = db_path
        self._schema_path = schema_path
        self._locking_mode: platform_sqlite.LockingMode = locking_mode
        self._bootstrapper = SQLiteBootstrapper(
            db_path=db_path,
            schema_path=schema_path,
            locking_mode=locking_mode,
            migrations=migrations,
        )
        if auto_initialize:
            self.initialize()

    def initialize(self) -> None:
        self._bootstrapper.ensure_ready()

    @contextmanager
    def connection(self) -> collections.abc.Iterator[sqlite3.Connection]:
        with platform_sqlite.connect(self._db_path, locking_mode=self._locking_mode) as conn:
            conn.row_factory = sqlite3.Row
            yield conn
