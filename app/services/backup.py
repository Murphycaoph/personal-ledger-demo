"""备份与恢复：数据库 + 本地附件 + 清单校验。

备份目录结构：

    backup-YYYYmmdd-HHMMSS/
      ledger.db
      attachments/...
      manifest.json   # 数据库与每个附件的 SHA-256、alembic revision、记录数

恢复流程（审计 A06）：先校验 manifest 摘要，再把数据库与附件复制到目标
目录之外的独立 staging 目录，在 staging 上执行 SQLite integrity_check、
foreign_key_check、附件引用/摘要核对、manifest 记录数与迁移版本核对；
全部通过后才发布：既有目标库先备份为 *.pre-restore-<时间戳>，再用
os.replace 原子替换，附件目录按同样方式切换。

任一步失败时目标库与附件目录保持原样，staging 目录保留供诊断，错误信息
带出 staging 路径。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from .errors import ValidationError

MANIFEST_NAME = "manifest.json"
STAGING_PREFIX = ".restore-staging-"
#: manifest 记录计数的表；只用于核对恢复结果与备份时一致。
COUNTED_TABLES = (
    "ledgers",
    "accounts",
    "accounting_periods",
    "vouchers",
    "voucher_entries",
    "attachments",
)
#: staging 校验必须存在的表；缺一即视为不可发布。
REQUIRED_TABLES = (
    "alembic_version",
    "vouchers",
    "voucher_entries",
    "accounting_periods",
)


@dataclass(frozen=True)
class BackupResult:
    path: Path
    files: int
    db_sha256: str


@dataclass(frozen=True)
class RestoreResult:
    database: Path
    attachments: Path | None
    files: int
    #: 恢复库的 alembic 版本，供发布后与当前代码 head 对照。
    migration: str | None = None
    #: 发布前对既有目标库/附件目录所做的 *.pre-restore-* 备份。
    database_backup: Path | None = None
    attachments_backup: Path | None = None


def _sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _readonly_connection(db_path: Path) -> sqlite3.Connection:
    """以只读 URI 打开数据库，避免校验过程在 staging 留下写文件。"""
    uri = "file:" + Path(db_path).resolve().as_posix() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def _alembic_revision(db_path: Path) -> str | None:
    # 备份目标由本进程独占，用读写连接读取；关闭时 SQLite 会清掉 WAL 旁路
    # 文件，保证备份目录只留 ledger.db + manifest.json。
    try:
        connection = sqlite3.connect(str(db_path))
    except sqlite3.Error:
        return None
    try:
        row = connection.execute("select version_num from alembic_version").fetchone()
    except sqlite3.Error:
        row = None
    finally:
        connection.close()
    return row[0] if row else None


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _count_rows(connection: sqlite3.Connection, table: str) -> int:
    if table not in COUNTED_TABLES:
        raise ValueError(f"不支持计数的表：{table}")
    row = connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
    return int(row[0]) if row else 0


def _normalize_relative(value: object) -> str | None:
    """把 manifest/数据库里的相对路径规范化为 POSIX 相对路径。"""
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(text)
    if path.is_absolute() or path.drive:
        return None
    parts = [part for part in path.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _resolve_inside(root: Path, relative: object) -> Path | None:
    """解析 root 内的相对路径；越界（绝对路径或 ..）返回 None。"""
    normalized = _normalize_relative(relative)
    if normalized is None:
        return None
    root = Path(root)
    candidate = (root / normalized).resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        return None
    return candidate


def _database_counts(db_path: Path) -> dict[str, int] | None:
    """读取备份库的记录数，供恢复时核对；读不到则记为 None。"""
    try:
        connection = sqlite3.connect(str(db_path))
    except sqlite3.Error:
        return None
    try:
        counts = {
            table: _count_rows(connection, table)
            for table in COUNTED_TABLES
            if _table_exists(connection, table)
        }
        return counts or None
    except sqlite3.Error:
        return None
    finally:
        connection.close()


def _copy_database(source: Path, destination: Path) -> None:
    """把备份库复制进 staging；测试可替换此函数注入复制损坏。"""
    shutil.copy2(source, destination)


def _copy_attachments(source_dir: Path, destination_dir: Path) -> int:
    """把备份附件复制进 staging 并返回文件数；只写 staging，不碰目标。"""
    shutil.copytree(source_dir, destination_dir)
    return sum(1 for path in destination_dir.rglob("*") if path.is_file())


def _staging_dir(parent: Path, kind: str) -> Path:
    """在目标目录之外创建全新 staging 目录（与目标同卷，便于原子替换）。"""
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{STAGING_PREFIX}{kind}-", dir=str(parent)))


def create_backup(
    db_path: Path,
    attachments_dir: Path | None,
    target_dir: Path,
) -> BackupResult:
    """用 SQLite 在线备份 API 复制数据库，保证快照一致。"""
    db_path = Path(db_path)
    if not db_path.exists():
        raise ValidationError(f"数据库不存在：{db_path}")
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    backup_dir = target_dir / f"backup-{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=False)

    destination = backup_dir / "ledger.db"
    source_connection = sqlite3.connect(str(db_path))
    target_connection = sqlite3.connect(str(destination))
    try:
        source_connection.backup(target_connection)
    finally:
        target_connection.close()
        source_connection.close()

    attachments: list[dict[str, object]] = []
    source_attachments = Path(attachments_dir) if attachments_dir else None
    if source_attachments is not None and source_attachments.exists():
        copied = backup_dir / "attachments"
        shutil.copytree(source_attachments, copied)
        for path in sorted(copied.rglob("*")):
            if path.is_file():
                attachments.append(
                    {
                        "path": path.relative_to(backup_dir).as_posix(),
                        "sha256": _sha256(path),
                        "size": path.stat().st_size,
                    }
                )

    # 先读完迁移版本与记录数，再算摘要，确保 manifest 记录的是最终文件。
    revision = _alembic_revision(destination)
    counts = _database_counts(destination)
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "database": {
            "path": "ledger.db",
            "sha256": _sha256(destination),
            "alembic_revision": revision,
        },
        "counts": counts,
        "attachments": attachments,
    }
    (backup_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return BackupResult(
        path=backup_dir,
        files=len(attachments),
        db_sha256=manifest["database"]["sha256"],
    )


def verify_backup(backup_dir: Path) -> list[str]:
    """返回问题清单；空列表表示备份完整。"""
    backup_dir = Path(backup_dir)
    manifest_path = backup_dir / MANIFEST_NAME
    if not manifest_path.exists():
        return ["缺少 manifest.json"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"manifest.json 无法解析：{exc}"]
    if not isinstance(manifest, dict):
        return ["manifest.json 结构无效"]

    errors: list[str] = []
    database = manifest.get("database")
    if not isinstance(database, dict):
        errors.append("manifest 缺少 database 段")
        database = {}
    db_path = _resolve_inside(backup_dir, database.get("path", "ledger.db"))
    if db_path is None:
        errors.append("数据库路径越界")
    elif not db_path.exists():
        errors.append("数据库文件缺失")
    elif _sha256(db_path) != database.get("sha256"):
        errors.append("数据库文件摘要不一致")

    items = manifest.get("attachments", [])
    if not isinstance(items, list):
        errors.append("附件清单格式无效")
        items = []
    for item in items:
        if not isinstance(item, dict):
            errors.append("附件清单条目格式无效")
            continue
        relative = item.get("path")
        path = _resolve_inside(backup_dir, relative)
        if path is None:
            errors.append(f"附件路径越界：{relative}")
        elif not path.exists():
            errors.append(f"附件缺失：{relative}")
        elif _sha256(path) != item.get("sha256"):
            errors.append(f"附件摘要不一致：{relative}")
    return errors


def _load_manifest(backup_dir: Path) -> dict:
    try:
        manifest = json.loads(
            (backup_dir / MANIFEST_NAME).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(
            f"备份校验失败：manifest.json 无法解析：{exc}"
        ) from exc
    if not isinstance(manifest, dict):
        raise ValidationError("备份校验失败：manifest.json 结构无效")
    return manifest


def _manifest_attachment_files(
    manifest: dict, errors: list[str]
) -> dict[str, dict]:
    files: dict[str, dict] = {}
    items = manifest.get("attachments", [])
    if not isinstance(items, list):
        errors.append("manifest 附件清单格式无效")
        return files
    for item in items:
        if not isinstance(item, dict):
            errors.append("manifest 附件清单条目格式无效")
            continue
        raw = str(item.get("path", ""))
        if not raw.startswith("attachments/"):
            errors.append(f"manifest 附件路径不在 attachments/ 下：{raw}")
            continue
        relative = _normalize_relative(raw[len("attachments/") :])
        if relative is None:
            errors.append(f"manifest 附件路径越界：{raw}")
            continue
        if relative in files:
            errors.append(f"manifest 附件路径重复：{raw}")
            continue
        files[relative] = item
    return files


def _check_manifest_attachment_files(
    staged_dir: Path, files: dict[str, dict], errors: list[str]
) -> None:
    for relative, item in files.items():
        path = _resolve_inside(staged_dir, relative)
        if path is None:
            errors.append(f"附件路径越界：attachments/{relative}")
            continue
        if not path.is_file():
            errors.append(f"附件复制缺失：attachments/{relative}")
            continue
        if _sha256(path) != str(item.get("sha256") or ""):
            errors.append(f"附件摘要不一致：attachments/{relative}")
            continue
        size = item.get("size")
        if isinstance(size, int) and path.stat().st_size != size:
            errors.append(f"附件大小不一致：attachments/{relative}")


def _check_attachment_references(
    connection: sqlite3.Connection,
    staged_dir: Path,
    manifest_files: dict[str, dict],
    errors: list[str],
) -> None:
    if not _table_exists(connection, "attachments"):
        return
    rows = connection.execute(
        "SELECT relative_path, sha256, size_bytes FROM attachments"
    ).fetchall()
    for relative_path, digest, size_bytes in rows:
        relative = _normalize_relative(relative_path)
        if relative is None:
            errors.append(f"数据库附件路径无效：{relative_path}")
            continue
        path = _resolve_inside(staged_dir, relative)
        if path is None or not path.is_file():
            errors.append(f"数据库引用的附件文件缺失：{relative}")
            continue
        if _sha256(path) != str(digest or ""):
            errors.append(f"数据库附件摘要不一致：{relative}")
            continue
        if isinstance(size_bytes, int) and path.stat().st_size != size_bytes:
            errors.append(f"数据库附件大小不一致：{relative}")
            continue
        item = manifest_files.get(relative)
        if item is None:
            errors.append(f"manifest 未记录数据库引用的附件：{relative}")
            continue
        if str(item.get("sha256") or "") != str(digest or ""):
            errors.append(f"数据库附件摘要与 manifest 不一致：{relative}")


def _check_migration_version(
    connection: sqlite3.Connection, database_meta: dict, errors: list[str]
) -> str | None:
    rows = connection.execute(
        "SELECT version_num FROM alembic_version"
    ).fetchall()
    if len(rows) != 1:
        errors.append(f"alembic_version 应有 1 行，实际 {len(rows)} 行")
        return None
    revision = str(rows[0][0] or "")
    if not revision:
        errors.append("alembic_version 为空")
        return None
    expected = database_meta.get("alembic_revision")
    if expected and str(expected) != revision:
        errors.append(f"迁移版本不一致：manifest {expected}，恢复库 {revision}")
    return revision


def _check_record_counts(
    connection: sqlite3.Connection, manifest: dict, errors: list[str]
) -> None:
    counts = {
        table: _count_rows(connection, table)
        for table in COUNTED_TABLES
        if _table_exists(connection, table)
    }
    expected = manifest.get("counts")
    if expected is None:
        return
    if not isinstance(expected, dict):
        errors.append("manifest 记录数格式无效")
        return
    for table, value in expected.items():
        if table not in counts:
            continue
        try:
            expected_count = int(value)
        except (TypeError, ValueError):
            errors.append(f"manifest 记录数无效：{table}={value!r}")
            continue
        if counts[table] != expected_count:
            errors.append(
                f"{table} 记录数不一致：备份 {expected_count}，恢复 {counts[table]}"
            )


def _check_voucher_integrity(
    connection: sqlite3.Connection, errors: list[str]
) -> None:
    unbalanced = connection.execute(
        "SELECT v.id, COALESCE(SUM(e.debit_minor), 0), "
        "COALESCE(SUM(e.credit_minor), 0) "
        "FROM vouchers v LEFT JOIN voucher_entries e ON e.voucher_id = v.id "
        "GROUP BY v.id "
        "HAVING COALESCE(SUM(e.debit_minor), 0) "
        "!= COALESCE(SUM(e.credit_minor), 0) "
        "ORDER BY v.id LIMIT 5"
    ).fetchall()
    if unbalanced:
        ids = "、".join(str(row[0]) for row in unbalanced)
        errors.append(f"凭证借贷不平：{len(unbalanced)} 张（示例 ID {ids}）")

    invalid = connection.execute(
        "SELECT id FROM voucher_entries WHERE debit_minor < 0 "
        "OR credit_minor < 0 "
        "OR (debit_minor > 0 AND credit_minor > 0) "
        "OR (debit_minor = 0 AND credit_minor = 0) LIMIT 5"
    ).fetchall()
    if invalid:
        ids = "、".join(str(row[0]) for row in invalid)
        errors.append(f"分录金额无效：{len(invalid)} 条（示例 ID {ids}）")

    mismatched = connection.execute(
        "SELECT v.id FROM vouchers v "
        "JOIN accounting_periods p ON p.id = v.period_id "
        "WHERE p.ledger_id != v.ledger_id "
        "OR p.year != CAST(strftime('%Y', v.posting_date) AS INTEGER) "
        "OR p.month != CAST(strftime('%m', v.posting_date) AS INTEGER) "
        "LIMIT 5"
    ).fetchall()
    if mismatched:
        ids = "、".join(str(row[0]) for row in mismatched)
        errors.append(f"凭证与期间不一致：{len(mismatched)} 张（示例 ID {ids}）")


def _check_period_integrity(
    connection: sqlite3.Connection, errors: list[str]
) -> None:
    invalid = connection.execute(
        "SELECT id FROM accounting_periods "
        "WHERE status NOT IN ('open', 'closed') "
        "OR month < 1 OR month > 12 LIMIT 5"
    ).fetchall()
    if invalid:
        ids = "、".join(str(row[0]) for row in invalid)
        errors.append(f"期间状态/月份无效：{len(invalid)} 个（示例 ID {ids}）")

    closed_with_drafts = connection.execute(
        "SELECT p.id FROM accounting_periods p "
        "JOIN vouchers v ON v.period_id = p.id AND v.status = 'draft' "
        "WHERE p.status = 'closed' LIMIT 5"
    ).fetchall()
    if closed_with_drafts:
        ids = "、".join(str(row[0]) for row in closed_with_drafts)
        errors.append(
            f"已关账期间仍有草稿：{len(closed_with_drafts)} 个（示例 ID {ids}）"
        )


@dataclass(frozen=True)
class _StagedCheck:
    migration: str | None


def _validate_staged_restore(
    staged_db: Path,
    staged_attachments: Path | None,
    manifest: dict,
) -> _StagedCheck:
    """在 staging 上做完所有校验；不通过抛 ValidationError，不发布。"""
    errors: list[str] = []
    database_meta = manifest.get("database")
    if not isinstance(database_meta, dict):
        database_meta = {}

    expected_sha = str(database_meta.get("sha256") or "")
    if expected_sha and _sha256(staged_db) != expected_sha:
        errors.append("staging 数据库摘要与 manifest 不一致")

    manifest_files = _manifest_attachment_files(manifest, errors)
    if staged_attachments is None:
        if manifest_files:
            errors.append("备份包含附件文件，但未指定附件恢复目录")
    else:
        _check_manifest_attachment_files(staged_attachments, manifest_files, errors)

    migration: str | None = None
    try:
        connection = _readonly_connection(staged_db)
    except sqlite3.Error as exc:
        errors.append(f"无法打开 staging 数据库：{exc}")
        connection = None
    if connection is not None:
        try:
            try:
                row = connection.execute("PRAGMA integrity_check").fetchone()
            except sqlite3.Error as exc:
                errors.append(f"integrity_check 无法执行：{exc}")
            else:
                if row is None or str(row[0]).lower() != "ok":
                    errors.append(
                        f"integrity_check 未通过：{row[0] if row else '无结果'}"
                    )
            try:
                problems = connection.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
            except sqlite3.Error as exc:
                errors.append(f"foreign_key_check 无法执行：{exc}")
            else:
                if problems:
                    errors.append(
                        f"外键检查发现 {len(problems)} 条悬空引用"
                        f"（第一条：{tuple(problems[0])}）"
                    )

            missing = [
                name
                for name in REQUIRED_TABLES
                if not _table_exists(connection, name)
            ]
            if missing:
                errors.append("缺少数据表：" + "、".join(missing))
            else:
                migration = _check_migration_version(
                    connection, database_meta, errors
                )
                _check_record_counts(connection, manifest, errors)
                _check_voucher_integrity(connection, errors)
                _check_period_integrity(connection, errors)
                if staged_attachments is not None:
                    _check_attachment_references(
                        connection, staged_attachments, manifest_files, errors
                    )
                elif _table_exists(connection, "attachments"):
                    row = connection.execute(
                        "SELECT COUNT(*) FROM attachments"
                    ).fetchone()
                    referenced = int(row[0]) if row else 0
                    if referenced:
                        errors.append(
                            f"数据库引用 {referenced} 个附件，"
                            "但未指定附件恢复目录"
                        )
        except sqlite3.Error as exc:
            errors.append(f"staging 数据库校验失败：{exc}")
        finally:
            connection.close()

    if errors:
        raise ValidationError("恢复校验失败：" + "；".join(errors))
    return _StagedCheck(migration=migration)


def _unique_sidecar(target: Path, stamp: str) -> Path:
    candidate = target.with_name(f"{target.name}.pre-restore-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = target.with_name(
            f"{target.name}.pre-restore-{stamp}-{counter}"
        )
        counter += 1
    return candidate


def _publish_database(
    staged_db: Path, target_db: Path, stamp: str
) -> Path | None:
    """既有目标库先复制备份，再用 os.replace 原子替换。"""
    target_db.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    if target_db.exists():
        backup_path = _unique_sidecar(target_db, stamp)
        shutil.copy2(target_db, backup_path)
    os.replace(staged_db, target_db)
    return backup_path


def _rollback_attachments(
    target_dir: Path, backup_path: Path | None, *, published: bool
) -> bool:
    """发布失败时把附件目录恢复到发布前状态；失败返回 False。"""
    try:
        if published and target_dir.exists():
            # 已切换成恢复副本，先清掉它再放回原目录。
            shutil.rmtree(target_dir)
        if (
            backup_path is not None
            and backup_path.exists()
            and not target_dir.exists()
        ):
            os.replace(backup_path, target_dir)
        return True
    except OSError:
        return False


def restore_backup(
    backup_dir: Path,
    target_db_path: Path,
    target_attachments_dir: Path | None,
) -> RestoreResult:
    """先恢复到独立 staging 校验，全部通过后才发布到目标位置。

    失败时目标数据库与附件目录保持不变，staging 目录保留供诊断，错误信息
    中带出 staging 路径。
    """
    backup_dir = Path(backup_dir)
    target_db_path = Path(target_db_path)
    target_attachments_dir = (
        Path(target_attachments_dir) if target_attachments_dir else None
    )

    problems = verify_backup(backup_dir)
    if problems:
        raise ValidationError("备份校验失败：" + "；".join(problems))
    manifest = _load_manifest(backup_dir)
    database_meta = manifest.get("database")
    if not isinstance(database_meta, dict):
        raise ValidationError("备份校验失败：manifest 缺少 database 段")
    source_db = _resolve_inside(
        backup_dir, database_meta.get("path", "ledger.db")
    )
    if source_db is None or not source_db.is_file():
        raise ValidationError("备份校验失败：数据库路径无效")

    if target_db_path.exists() and not target_db_path.is_file():
        raise ValidationError(f"目标数据库路径不是文件：{target_db_path}")
    if (
        target_attachments_dir is not None
        and target_attachments_dir.exists()
        and not target_attachments_dir.is_dir()
    ):
        raise ValidationError(f"目标附件路径不是目录：{target_attachments_dir}")

    source_attachments = backup_dir / "attachments"
    has_source_attachments = source_attachments.is_dir()
    if (
        has_source_attachments
        and manifest.get("attachments")
        and target_attachments_dir is None
    ):
        raise ValidationError(
            "恢复校验失败：备份包含附件文件，但未指定附件恢复目录"
        )

    staging_dirs: list[Path] = []
    staged_db: Path
    staged_attachments: Path | None = None
    files = 0
    try:
        db_staging = _staging_dir(target_db_path.parent, "db")
        staging_dirs.append(db_staging)
        staged_db = db_staging / "ledger.db"
        _copy_database(source_db, staged_db)

        if has_source_attachments and target_attachments_dir is not None:
            attachment_staging = _staging_dir(
                target_attachments_dir.parent, "attachments"
            )
            staging_dirs.append(attachment_staging)
            staged_attachments = attachment_staging / "attachments"
            files = _copy_attachments(source_attachments, staged_attachments)

        check = _validate_staged_restore(staged_db, staged_attachments, manifest)
    except ValidationError as exc:
        retained = "、".join(str(path) for path in staging_dirs)
        suffix = f"；staging 保留于：{retained}" if retained else ""
        raise ValidationError(f"{exc}{suffix}") from exc
    except OSError as exc:
        retained = "、".join(str(path) for path in staging_dirs)
        suffix = f"；staging 保留于：{retained}" if retained else ""
        raise ValidationError(f"恢复失败：{exc}{suffix}") from exc

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    database_backup: Path | None = None
    attachments_backup: Path | None = None
    attachments_moved = False
    attachments_published = False
    try:
        if staged_attachments is not None:
            target_attachments_dir.parent.mkdir(parents=True, exist_ok=True)
            if target_attachments_dir.exists():
                attachments_backup = _unique_sidecar(
                    target_attachments_dir, stamp
                )
                os.replace(target_attachments_dir, attachments_backup)
                attachments_moved = True
            os.replace(staged_attachments, target_attachments_dir)
            attachments_published = True
        database_backup = _publish_database(staged_db, target_db_path, stamp)
    except OSError as exc:
        rollback_ok = True
        if attachments_moved or attachments_published:
            rollback_ok = _rollback_attachments(
                target_attachments_dir,
                attachments_backup,
                published=attachments_published,
            )
        detail = "目标数据库未替换"
        if attachments_published:
            detail += (
                "，附件目录"
                + ("已回滚" if rollback_ok else "回滚失败，请人工检查")
            )
        retained = "、".join(str(path) for path in staging_dirs)
        raise ValidationError(
            f"恢复发布失败：{exc}；{detail}；staging 保留于：{retained}"
        ) from exc

    for path in staging_dirs:
        shutil.rmtree(path, ignore_errors=True)

    return RestoreResult(
        database=target_db_path,
        attachments=(
            target_attachments_dir if staged_attachments is not None else None
        ),
        files=files,
        migration=check.migration,
        database_backup=database_backup,
        attachments_backup=attachments_backup,
    )
