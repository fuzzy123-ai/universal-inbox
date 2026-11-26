"""Private stdin/stdout helper for the pinned Paperless-ngx 3.4.2 container."""

import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
from uuid import UUID


VERSION = "3.4.2"
APP_ROOT = "/usr/src/paperless/src"
MAX_MESSAGE = 16_384
MAX_ORIGINAL = 50 * 1024**2
MAX_DERIVATIVE = 512 * 1024**2
HEX_32 = re.compile(r"[0-9a-f]{32}\Z")
HEX_64 = re.compile(r"[0-9a-f]{64}\Z")
SAFE_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
SAFE_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

SCOPE_KEYS = {"version", "instance", "owner", "reader"}
ITEM_KEYS = {"id", "filename", "sha256", "size_bytes"}
RECEIPT_KEYS = {"task_id", "document_id"}
SNAPSHOT_KEYS = {"scope", "item_id", "receipt", "revision", "media"}
MEDIA_KEYS = {"path", "dev", "ino", "size", "mtime_ns", "ctime_ns", "sha256"}


class Denied(Exception):
    pass


def require(condition):
    if not condition:
        raise Denied()


def exact_object(value, keys):
    require(type(value) is dict and value.keys() == keys)
    return value


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def pk(value):
    return type(value) is int and 0 < value < 2**63


def bounded_text(value, limit):
    return (
        isinstance(value, str)
        and 0 < len(value.encode("utf-8")) <= limit
        and all(ord(character) >= 32 and ord(character) != 127 for character in value)
    )


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def valid_uuid(value, *, compact=False):
    if not isinstance(value, str) or len(value) not in (32, 36):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return value == str(parsed) or (compact and value == parsed.hex)


def relative_path(value):
    require(bounded_text(value, 4096) and "\\" not in value)
    path = PurePosixPath(value)
    require(
        not path.is_absolute()
        and bool(path.parts)
        and ".." not in path.parts
        and path.as_posix() == value
    )
    return path


def media_record(record, limit):
    exact_object(record, MEDIA_KEYS)
    relative_path(record["path"])
    require(matches(HEX_64, record["sha256"]))
    require(all(type(record[key]) is int for key in MEDIA_KEYS - {"path", "sha256"}))
    require(
        record["dev"] >= 0
        and record["ino"] > 0
        and 0 < record["size"] <= limit
    )


def validate_snapshot(snapshot, scope, item, receipt):
    exact_object(snapshot, SNAPSHOT_KEYS)
    require(snapshot["scope"] == scope and snapshot["item_id"] == item["id"])
    require(snapshot["receipt"] == receipt and matches(HEX_64, snapshot["revision"]))
    media = exact_object(snapshot["media"], {"source", "archive", "thumbnail"})
    media_record(media["source"], MAX_ORIGINAL)
    media_record(media["thumbnail"], MAX_DERIVATIVE)
    if media["archive"] is not None:
        media_record(media["archive"], MAX_DERIVATIVE)
    require(media["thumbnail"]["path"] == f'{receipt["document_id"]:07}.webp')
    require(
        media["source"]["size"] == item["size_bytes"]
        and media["source"]["sha256"] == item["sha256"]
    )


def validate(request):
    require(type(request) is dict)
    op = request.get("op")
    if op == "scope":
        exact_object(request, {"op", "scope"})
        scope = exact_object(request["scope"], {"version", "instance", "owner_name", "reader_name"})
        require(bounded_text(scope["owner_name"], 512) and bounded_text(scope["reader_name"], 512))
        require(scope["owner_name"] != scope["reader_name"])
    else:
        require(op in ("bind", "check", "purge", "absent"))
        keys = {"op", "scope", "item", "receipt"}
        exact_object(request, keys if op == "bind" else keys | {"snapshot"})
        scope = exact_object(request["scope"], SCOPE_KEYS)
        require(pk(scope["owner"]) and pk(scope["reader"]) and scope["owner"] != scope["reader"])
        item = exact_object(request["item"], ITEM_KEYS)
        require(matches(HEX_32, item["id"]) and matches(HEX_64, item["sha256"]))
        require(bounded_text(item["filename"], 4096))
        require(type(item["size_bytes"]) is int and 0 < item["size_bytes"] <= MAX_ORIGINAL)
        receipt = exact_object(request["receipt"], RECEIPT_KEYS)
        require(valid_uuid(receipt["task_id"]) and pk(receipt["document_id"]))
        if op != "bind":
            validate_snapshot(request["snapshot"], scope, item, receipt)
    require(scope["version"] == VERSION and valid_uuid(scope["instance"], compact=True))


@contextlib.contextmanager
def media_parent(root, relative):
    parts = relative_path(relative).parts
    try:
        directory = os.open(root, SAFE_DIR)
    except FileNotFoundError:
        raise Denied() from None
    try:
        for component in parts[:-1]:
            child = os.open(component, SAFE_DIR, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory, parts[-1]
    finally:
        os.close(directory)


def file_identity(info):
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return {
        "dev": info.st_dev,
        "ino": info.st_ino,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
    }


def fingerprint(directory, name, relative, limit):
    descriptor = os.open(name, SAFE_FILE, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as file:
        identity = file_identity(os.fstat(file.fileno()))
        require(0 < identity["size"] <= limit)
        digest = hashlib.sha256()
        consumed = 0
        while chunk := file.read(1024 * 1024):
            consumed += len(chunk)
            require(consumed <= identity["size"])
            digest.update(chunk)
        require(consumed == identity["size"])
        require(identity == file_identity(os.fstat(file.fileno())))
    require(identity == file_identity(os.stat(name, dir_fd=directory, follow_symlinks=False)))
    return {"path": relative, **identity, "sha256": digest.hexdigest()}


def read_media(root, relative, limit):
    with media_parent(root, relative) as (directory, name):
        return fingerprint(directory, name, relative, limit)


def is_gone(root, relative):
    try:
        with media_parent(root, relative) as (directory, name):
            os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


def unlink_recorded(root, record, limit):
    try:
        with media_parent(root, record["path"]) as (directory, name):
            current = fingerprint(directory, name, record["path"], limit)
            require(current == record)
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
    except FileNotFoundError:
        return


def digest_json(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def execute(request):
    import django

    sys.path.insert(0, APP_ROOT)
    os.environ["DJANGO_SETTINGS_MODULE"] = "paperless.settings"
    django.setup()

    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from django.contrib.contenttypes.models import ContentType
    from django.db import connection, transaction
    from django.db.models import Q
    from django.db.models.expressions import RawSQL
    from filelock import FileLock
    from guardian.models import GroupObjectPermission, UserObjectPermission
    import tantivy

    from documents.models import (
        CustomFieldInstance,
        Document,
        Note,
        PaperlessTask,
        ShareLink,
        ShareLinkBundle,
    )
    from documents.search._backend import TantivyBackend
    from documents.search._schema import needs_rebuild
    from paperless.config import AIConfig
    from paperless.version import __full_version_str__

    require(__full_version_str__ == VERSION and connection.vendor == "postgresql")
    require(not AIConfig().llm_index_enabled and not settings.EMPTY_TRASH_DIR)
    user_model = get_user_model()
    scope = request["scope"]
    op = request["op"]

    def active_owner(users):
        return users.filter(is_active=True, is_superuser=False)

    if op == "scope":
        owner = active_owner(user_model.objects).get(username=scope["owner_name"])
        reader = user_model.objects.get(username=scope["reader_name"], is_active=True)
        require(owner.pk != reader.pk)
        return {
            "ok": True,
            "scope": {"version": VERSION, "instance": scope["instance"],
                      "owner": owner.pk, "reader": reader.pk},
        }

    item = request["item"]
    receipt = request["receipt"]
    snapshot = request.get("snapshot")
    document_id = receipt["document_id"]
    owner_id, reader_id = scope["owner"], scope["reader"]
    roots = {
        "source": Path(settings.ORIGINALS_DIR),
        "archive": Path(settings.ARCHIVE_DIR),
        "thumbnail": Path(settings.THUMBNAIL_DIR),
    }
    resolved_roots = [path.resolve(strict=True) for path in roots.values()]
    require(all(
        left != right and left not in right.parents and right not in left.parents
        for index, left in enumerate(resolved_roots)
        for right in resolved_roots[index + 1:]
    ))

    audit_model = None
    if settings.AUDIT_LOG_ENABLED:
        from auditlog.models import LogEntry

        audit_model = LogEntry

    tables = [
        user_model, Permission, ContentType, PaperlessTask, Document, Note, ShareLink,
        ShareLinkBundle, ShareLinkBundle.documents.through, CustomFieldInstance,
        UserObjectPermission, GroupObjectPermission,
    ]
    if audit_model is not None:
        tables.append(audit_model)

    @contextlib.contextmanager
    def locked_database():
        names = sorted({connection.ops.quote_name(model._meta.db_table) for model in tables})
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL synchronous_commit = 'on'")
                cursor.execute("SET LOCAL lock_timeout = '250ms'")
                cursor.execute("SET LOCAL statement_timeout = '2500ms'")
                cursor.execute("LOCK TABLE " + ", ".join(names) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")
            yield

    def proves_creation():
        require(active_owner(user_model.objects).filter(pk=owner_id).exists())
        require(user_model.objects.filter(pk=reader_id, is_active=True).exists())
        task = PaperlessTask.objects.get(task_id=receipt["task_id"], owner_id=owner_id)
        require(
            task.task_type == PaperlessTask.TaskType.CONSUME_FILE
            and task.trigger_source == PaperlessTask.TriggerSource.API_UPLOAD
            and task.status == PaperlessTask.Status.SUCCESS
        )
        result = exact_object(task.result_data, {"document_id"})
        require(type(result["document_id"]) is int and result["document_id"] == document_id)
        require(not PaperlessTask.objects.exclude(pk=task.pk).filter(
            Q(result_data__document_id=document_id)
            | Q(result_data__document_id=str(document_id))
            | Q(result_data__duplicate_of=document_id)
            | Q(result_data__duplicate_of=str(document_id))
        ).exists())

    content_type = ContentType.objects.get(app_label="documents", model="document")

    def users_with_grants():
        return UserObjectPermission.objects.filter(
            content_type_id=content_type.pk, object_pk=str(document_id),
        )

    def group_grants():
        return GroupObjectPermission.objects.filter(
            content_type_id=content_type.pk, object_pk=str(document_id),
        )

    def no_outside_references():
        links = CustomFieldInstance.objects.filter(value_document_ids__isnull=False)
        require(not any((
            Document.global_objects.filter(root_document_id=document_id).exists(),
            Note.global_objects.filter(document_id=document_id).exclude(user_id=owner_id).exists(),
            ShareLink.global_objects.filter(document_id=document_id).exists(),
            ShareLinkBundle.objects.filter(documents__id=document_id).exists(),
            group_grants().exists(),
            users_with_grants().exclude(
                Q(user_id=owner_id, permission__content_type_id=content_type.pk)
                | Q(user_id=reader_id, permission__content_type_id=content_type.pk,
                    permission__codename="view_document"),
            ).exists(),
            links.filter(document_id=document_id).exclude(value_document_ids=[]).exists(),
            links.filter(
                Q(value_document_ids__contains=[document_id])
                | Q(value_document_ids__contains=[str(document_id)])
            ).exists(),
        )))

    def no_media_aliases(media):
        others = Document.global_objects.exclude(pk=document_id)
        require(not others.filter(filename=media["source"]["path"]).exists())
        if media["archive"] is not None:
            require(not others.filter(archive_filename=media["archive"]["path"]).exists())

    def document_row():
        return (
            Document.global_objects.select_for_update(nowait=True)
            .annotate(broker_xmin=RawSQL("xmin::text", ()))
            .filter(pk=document_id).first()
        )

    def manifest(document):
        require(
            document is not None and document.owner_id == owner_id
            and document.root_document_id is None and document.version_index is None
            and document.deleted_at is None
        )
        source = str(document.filename) if document.filename else f"{document_id:07}{document.file_type}"
        archive = str(document.archive_filename) if document.has_archive_version else None
        media = {
            "source": read_media(roots["source"], source, MAX_ORIGINAL),
            "archive": read_media(roots["archive"], archive, MAX_DERIVATIVE) if archive else None,
            "thumbnail": read_media(roots["thumbnail"], f"{document_id:07}.webp", MAX_DERIVATIVE),
        }
        require(
            media["source"]["size"] == item["size_bytes"]
            and media["source"]["sha256"] == item["sha256"]
        )
        no_media_aliases(media)
        revision = digest_json({
            "xmin": document.broker_xmin,
            "added": document.added.isoformat(),
            "modified": document.modified.isoformat(),
            "checksum": document.checksum,
            "archive_checksum": document.archive_checksum,
            "media": media,
        })
        return {"scope": scope, "item_id": item["id"], "receipt": receipt,
                "revision": revision, "media": media}

    def checked_index():
        directory = Path(settings.INDEX_DIR)
        require(directory.is_dir() and not needs_rebuild(directory))
        index = tantivy.Index.open(str(directory))
        require(not needs_rebuild(directory))
        backend = TantivyBackend(path=directory)
        backend._raw_index = index
        backend._raw_schema = index.schema
        return backend

    def index_absent(backend):
        require(not needs_rebuild(Path(settings.INDEX_DIR)))
        backend._index.reload()
        query = tantivy.Query.term_query(backend._schema, "id", document_id)
        return not backend._index.searcher().search(query, limit=1).hits

    def audit_records():
        return audit_model.objects.filter(content_type_id=content_type.pk,
                                          object_pk=str(document_id))

    def document_absent():
        return not Document.global_objects.filter(
            Q(pk=document_id) | Q(root_document_id=document_id)
        ).exists()

    def all_absent(backend):
        return (
            document_absent()
            and not users_with_grants().exists()
            and (audit_model is None or not audit_records().exists())
            and all(
                record is None or is_gone(roots[kind], record["path"])
                for kind, record in snapshot["media"].items()
            )
            and index_absent(backend)
        )

    # Files remain intact until the exact hard-delete transaction commits.
    with FileLock(settings.MEDIA_LOCK, timeout=0):
        with locked_database():
            proves_creation()
            no_outside_references()
            document = document_row()
            if op == "bind":
                return {"ok": True, "snapshot": manifest(document)}
            if op == "check":
                require(manifest(document) == snapshot)
                return {"ok": True}
            backend = checked_index()
            no_media_aliases(snapshot["media"])
            if op == "absent":
                return {"ok": True, "absent": all_absent(backend)}
            if document is not None:
                require(manifest(document) == snapshot)
                document.hard_delete()
                require(document_absent())
            users_with_grants().delete()
            if audit_model is not None:
                audit_records().delete()

        # The private snapshot is durable before entering this helper. A
        # committed row deletion can therefore be followed by an exact retry.
        with locked_database():
            proves_creation()
            no_outside_references()
            require(document_absent())
            no_media_aliases(snapshot["media"])
            for kind, record in snapshot["media"].items():
                if record is not None:
                    limit = MAX_ORIGINAL if kind == "source" else MAX_DERIVATIVE
                    unlink_recorded(roots[kind], record, limit)

        with backend.batch_update(lock_timeout=0.25) as batch:
            batch.remove(document_id)

        with locked_database():
            proves_creation()
            no_outside_references()
            no_media_aliases(snapshot["media"])
            require(all_absent(backend))
        return {"ok": True, "absent": True}


def main():
    output = os.dup(1)
    sink = os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)
    try:
        os.dup2(sink, 1)
        os.dup2(sink, 2)
    finally:
        os.close(sink)
    logging.disable(logging.CRITICAL)

    try:
        raw = sys.stdin.buffer.read(MAX_MESSAGE + 1)
        require(0 < len(raw) <= MAX_MESSAGE)
        request = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        validate(request)
        reply = execute(request)
    except Denied:
        reply = {"ok": False, "reason": "denied"}
    except (ValueError, UnicodeError, RecursionError):
        reply = {"ok": False, "reason": "invalid_or_unavailable"}
    except Exception:
        reply = {"ok": False, "reason": "unavailable"}

    encoded = json.dumps(reply, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
    if len(encoded) > MAX_MESSAGE:
        encoded = b'{"ok":false,"reason":"unavailable"}\n'
    with os.fdopen(output, "wb") as result:
        result.write(encoded)


if __name__ == "__main__":
    main()
