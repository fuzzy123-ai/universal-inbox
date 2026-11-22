"""Read-only access to an explicitly configured local directory."""

from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from time import monotonic

from .import_catalog import CatalogStatus, _pack
from .import_contract import (
    BinaryContent, CatalogSnapshot, SourceCapabilities, SourceConnection, SourceItem, SourceRevision,
    _MAX_ITEMS, _target_path,
)
from .import_nextcloud import preview_limit


FILESYSTEM = "local_filesystem"
MAX_DEPTH = 64
MAX_SCANNED = 2 * _MAX_ITEMS
DEADLINE = 15
MAX_SAFE_INTEGER = (1 << 53) - 1
EXCLUSIONS = ("links", "sync_metadata", "unsupported")
_CAPABILITIES = SourceCapabilities(download_binary=True)
_SYNC_NAME = re.compile(
    r"\.(?:c?sync|_sync).*|(?:desktop\.ini|sync[_-]journal(?:\..*)?|\.(?:nextcloud|owncloud)sync\.log)"
)
_STATUS_CODE = {
    CatalogStatus.ACCESS_DENIED: ("import_filesystem_access_denied", 403),
    CatalogStatus.INCOMPLETE: ("import_filesystem_incomplete", 409),
    CatalogStatus.UNAVAILABLE: ("import_filesystem_unavailable", 409),
}


class FilesystemProblem(Exception):
    def __init__(self, status, scope, *, limit=False, conflict=False):
        self.catalog_status = status
        self.scope = scope
        if limit:
            self.code, self.status = "import_filesystem_limit", 422
        elif conflict:
            self.code, self.status = "import_conflict", 409
        else:
            self.code, self.status = _STATUS_CODE[status]


def _os_problem(error, scope):
    if isinstance(error, PermissionError):
        status = CatalogStatus.ACCESS_DENIED
    elif isinstance(error, (FileNotFoundError, NotADirectoryError)):
        status = CatalogStatus.UNAVAILABLE
    else:
        status = CatalogStatus.INCOMPLETE
    return FilesystemProblem(status, scope)


def _changed(scope):
    return FilesystemProblem(CatalogStatus.UNAVAILABLE, scope, conflict=True)


def _deadline(end, scope):
    if monotonic() > end:
        raise FilesystemProblem(CatalogStatus.INCOMPLETE, scope)


def _digest(*parts):
    return sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _component(name):
    _target_path(name)
    if "/" in name:
        raise ValueError("invalid directory entry")


def _absolute(path):
    path = Path(path)
    if ".." in path.parts or (path.anchor and not path.is_absolute()):
        raise ValueError("invalid local path")
    path = path.absolute()
    if os.name == "nt" and any(part.endswith((" ", ".")) for part in path.parts[1:]):
        # The native guard uses extended paths, while other CLI code uses
        # Win32 paths where these components can name a different object.
        raise ValueError("ambiguous Windows path component")
    return path


def _overlaps(root, target, permit_ancestor):
    return target.is_relative_to(root) or (not permit_ancestor and root.is_relative_to(target))


def can_preview(item):
    return 0 < item.content.byte_length <= preview_limit(item)


@dataclass(frozen=True, slots=True)
class Folder:
    parts: tuple = ()
    identities: tuple = ()


@dataclass(frozen=True, slots=True)
class Listing:
    folders: tuple = ()
    snapshot: CatalogSnapshot | None = None
    excluded: tuple = (0, 0, 0)
    failure: FilesystemProblem | None = None
    directory_facts: "_Facts | None" = None
    unreadable: int = 0

    @property
    def status(self):
        return self.failure.catalog_status if self.failure else CatalogStatus.AVAILABLE


@dataclass(frozen=True, slots=True)
class _Facts:
    identity: tuple
    kind: str
    size: int
    modified: int
    changed: int


@dataclass(frozen=True, slots=True)
class _Directory:
    path: Path
    handle: int
    facts: _Facts
    lookup: Path | None = None


def _posix_facts(info):
    if stat.S_ISDIR(info.st_mode):
        kind = "folder"
    elif stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
        kind = "links"
    elif stat.S_ISREG(info.st_mode):
        kind = "file"
    else:
        kind = "unsupported"
    birth = getattr(info, "st_birthtime_ns", 0)
    return _Facts((info.st_dev, info.st_ino, birth), kind, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class _Posix:
    @staticmethod
    def directory(stack, path, parent):
        handle = os.open(path.name if parent else path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                         dir_fd=parent.handle if parent else None)
        stack.callback(os.close, handle)
        return _Directory(path, handle, _posix_facts(os.fstat(handle)))

    @staticmethod
    def verify(directory, parent):
        if parent is None:
            info = os.stat(directory.path, follow_symlinks=False)
        else:
            info = os.stat(directory.path.name, dir_fd=parent.handle, follow_symlinks=False)
        return _posix_facts(info)

    @staticmethod
    def entries(directory):
        return os.scandir(directory.handle)

    @staticmethod
    def stat(directory, name):
        return _posix_facts(os.stat(name, dir_fd=directory.handle, follow_symlinks=False))

    @staticmethod
    def data_file(stack, directory, name, expected, scope):
        if hasattr(os, "O_PATH"):
            # Linux can pin the leaf without opening the underlying device or
            # file contents. The kernel fd link then opens the same object.
            pin = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory.handle)
            stack.callback(os.close, pin)
            if _posix_facts(os.fstat(pin)) != expected:
                raise _changed(scope)
            handle = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_NONBLOCK)
        else:
            handle = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory.handle)
        stack.callback(os.close, handle)
        return handle

    @staticmethod
    def facts(handle):
        return _posix_facts(os.fstat(handle))

    read = staticmethod(os.read)

    @staticmethod
    def canonical(directory):
        return directory.path


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation", ctypes.c_int64), ("access", ctypes.c_int64), ("write", ctypes.c_int64),
            ("change", ctypes.c_int64), ("attributes", wintypes.DWORD),
        ]

    class _FileStandardInfo(ctypes.Structure):
        _fields_ = [
            ("allocation", ctypes.c_int64), ("size", ctypes.c_int64), ("links", wintypes.DWORD),
            ("delete_pending", ctypes.c_ubyte), ("directory", ctypes.c_ubyte),
        ]

    class _FileIdInfo(ctypes.Structure):
        _fields_ = [("volume", ctypes.c_uint64), ("file", ctypes.c_ubyte * 16)]

    class _FileIdValue(ctypes.Union):
        _fields_ = [("legacy", ctypes.c_int64), ("extended", ctypes.c_ubyte * 16)]

    class _FileIdDescriptor(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("kind", ctypes.c_int), ("value", _FileIdValue)]

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _open = _kernel.CreateFileW
    _open.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
        wintypes.HANDLE,
    )
    _open.restype = wintypes.HANDLE
    _open_by_id = _kernel.OpenFileById
    _open_by_id.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(_FileIdDescriptor), wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD,
    )
    _open_by_id.restype = wintypes.HANDLE
    _close = _kernel.CloseHandle
    _close.argtypes = (wintypes.HANDLE,)
    _close.restype = wintypes.BOOL
    _info = _kernel.GetFileInformationByHandleEx
    _info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _info.restype = wintypes.BOOL
    _read = _kernel.ReadFile
    _read.argtypes = (
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    )
    _read.restype = wintypes.BOOL
    _drive_type = _kernel.GetDriveTypeW
    _drive_type.argtypes = (wintypes.LPCWSTR,)
    _drive_type.restype = wintypes.UINT
    _final_path = _kernel.GetFinalPathNameByHandleW
    _final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    _final_path.restype = wintypes.DWORD
    _query_dos_device = _kernel.QueryDosDeviceW
    _query_dos_device.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    _query_dos_device.restype = wintypes.DWORD
    _invalid_handle = ctypes.c_void_p(-1).value
    _file_read_attributes = 0x80
    _file_read_data = 0x01
    _share_read, _share_write = 0x01, 0x02
    _open_existing = 3
    _extended_file_id_type = 2
    _volume_name_guid = 1
    _directory_flag, _no_follow, _no_recall = 0x02000000, 0x00200000, 0x00100000
    _offline_flags = 0x1000 | 0x40000 | 0x400000  # Offline, recall on open, recall on data access.
    _file_attribute_directory = 0x10
    _file_attribute_reparse = 0x400

    def _native_path(path):
        path = str(path)
        return path if path.startswith("\\\\?\\") else "\\\\?\\" + path

    def _win_open(stack, path, access, sharing):
        handle = _open(_native_path(path), access, sharing, None, _open_existing,
                       _directory_flag | _no_follow | _no_recall, None)
        if handle == _invalid_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        stack.callback(_close, handle)
        return handle

    def _win_info(handle, kind, result):
        if not _info(handle, kind, ctypes.byref(result), ctypes.sizeof(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    class _Windows:
        @staticmethod
        def _physical_drive(path):
            device = ctypes.create_unicode_buffer(32768)
            if not _query_dos_device(path.drive, device, len(device)):
                raise ctypes.WinError(ctypes.get_last_error())
            return re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+", device.value, re.IGNORECASE) is not None

        @staticmethod
        def canonical(directory):
            # Volume GUID and normalized name give the same namespace for
            # a physical path and a DOS alias such as a SUBST drive.
            result = ctypes.create_unicode_buffer(32768)
            length = _final_path(directory.handle, result, len(result), _volume_name_guid)
            if not length:
                raise ctypes.WinError(ctypes.get_last_error())
            if length >= len(result):
                raise ValueError("local path exceeds the limit")
            return Path(result.value)

        @staticmethod
        def facts(handle):
            basic = _win_info(handle, 0, _FileBasicInfo())
            # Recognize placeholders before requesting any file data.
            if basic.attributes & _file_attribute_reparse:
                return _Facts((), "links", 0, 0, 0)
            if basic.attributes & _offline_flags:
                return _Facts((), "unsupported", 0, 0, 0)
            file_id = _win_info(handle, 18, _FileIdInfo())
            info = _win_info(handle, 1, _FileStandardInfo())
            if info.delete_pending:
                kind = "unsupported"
            elif info.directory and basic.attributes & _file_attribute_directory:
                kind = "folder"
            else:
                kind = "file" if info.links == 1 else "links"
            return _Facts((file_id.volume, bytes(file_id.file).hex(), basic.creation), kind,
                          info.size, basic.write, basic.change)

        @classmethod
        def directory(cls, stack, path, parent):
            if parent is None and (
                re.fullmatch(r"[A-Za-z]:\\", path.anchor) is None
                or not cls._physical_drive(path)
                or _drive_type(path.anchor) != 3
            ):
                raise FileNotFoundError("physical local volume required")
            lookup = parent.lookup / path.name if parent else path
            pin = _win_open(stack, lookup, _file_read_attributes, _share_read | _share_write)
            facts = cls.facts(pin)
            if facts.kind != "folder":
                return _Directory(path, pin, facts)
            if parent is None:
                lookup = cls.canonical(_Directory(path, pin, facts))
                # A drive alias can hide directory components from the
                # ancestor walk. Confirm that the handle is a volume root.
                if lookup != Path(lookup.anchor):
                    raise FileNotFoundError("physical local volume required")
            # FILE_LIST_DIRECTORY participates in deny-delete sharing, unlike
            # a handle granted attribute access alone.
            handle = _win_open(stack, lookup, _file_read_attributes | _file_read_data, _share_read)
            facts_at_open = cls.facts(handle)
            if facts_at_open.identity != facts.identity or facts_at_open.kind != facts.kind:
                raise OSError("directory changed while opening")
            return _Directory(path, handle, facts_at_open, lookup)

        @classmethod
        def verify(cls, directory, _parent):
            # Every ancestor is kept open without delete sharing. Compare
            # attributes again so a reparse point cannot be accepted.
            return cls.facts(directory.handle)

        @staticmethod
        def entries(directory):
            return os.scandir(_native_path(directory.lookup))

        @classmethod
        def stat(cls, directory, name):
            with ExitStack() as stack:
                handle = _win_open(stack, directory.lookup / name, _file_read_attributes, _share_read | _share_write)
                return cls.facts(handle)

        @classmethod
        def data_file(cls, stack, directory, name, expected, scope):
            path = directory.lookup / name
            pin = _win_open(stack, path, _file_read_attributes, _share_read)
            if cls.facts(pin) != expected:
                raise _changed(scope)
            # Use the validated live handle to select the volume, and request
            # the same object by its kernel file ID without resolving its name.
            descriptor = _FileIdDescriptor(
                ctypes.sizeof(_FileIdDescriptor), _extended_file_id_type,
                _FileIdValue(extended=(ctypes.c_ubyte * 16).from_buffer_copy(bytes.fromhex(expected.identity[1]))),
            )
            handle = _open_by_id(pin, ctypes.byref(descriptor), _file_read_attributes | _file_read_data,
                                 _share_read, None, _no_follow | _no_recall)
            if handle == _invalid_handle:
                raise ctypes.WinError(ctypes.get_last_error())
            stack.callback(_close, handle)
            return handle

        @staticmethod
        def read(handle, size):
            chunk = ctypes.create_string_buffer(size)
            count = wintypes.DWORD()
            if not _read(handle, chunk, size, ctypes.byref(count), None):
                raise ctypes.WinError(ctypes.get_last_error())
            return chunk.raw[:count.value]

    _NATIVE = _Windows
else:
    _NATIVE = _Posix


class FilesystemImport:
    root_folder = Folder()

    def __init__(self, root, data_directory, *, launch_file=None):
        self._root = _absolute(root)
        self.label = self._root.name
        _component(self.label)
        self._root_identities = None
        with ExitStack() as stack:
            try:
                dirs = self._walk(self.root_folder, stack)
                self._root_identities = tuple(directory.facts.identity for directory in dirs)
                canonical_root = _NATIVE.canonical(dirs[-1])
                self._check_target(data_directory, stack, canonical_root)
                if launch_file is not None:
                    launch_file = _absolute(launch_file)
                    self._check_target(launch_file.parent, stack, canonical_root, permit_ancestor=True)
                    if launch_file == self._root or launch_file.with_name(launch_file.name + ".part") == self._root:
                        raise ValueError("overlapping local paths")
                self._verify(dirs, self.root_folder)
            except (FilesystemProblem, OSError):
                raise ValueError("local directory unavailable") from None
        self._scope = _digest(os.path.normcase(str(self._root)), self._root_identities)

    def _check_target(self, target, stack, canonical_root, *, permit_ancestor=False):
        target = _absolute(target)
        if _overlaps(self._root, target, permit_ancestor):
            raise ValueError("overlapping local paths")
        parent = None
        for path in (*reversed(target.parents), target):
            try:
                parent = _NATIVE.directory(stack, path, parent)
            except FileNotFoundError:
                break
            if parent.facts.kind != "folder" or parent.facts.identity == self._root_identities[-1]:
                raise ValueError("overlapping or unsafe local paths")
        if parent is None:
            raise ValueError("local target unavailable")
        suffix = target.relative_to(parent.path).parts
        canonical_target = _NATIVE.canonical(parent).joinpath(*suffix)
        if (_overlaps(canonical_root, canonical_target, permit_ancestor)
                or not suffix and not permit_ancestor and parent.facts.identity in self._root_identities):
            raise ValueError("overlapping local paths")

    def _scope_at(self, index, folder):
        return folder.parts[:max(0, index - len(self._root.parts) + 1)]

    def _walk(self, folder, stack):
        if len(folder.parts) != len(folder.identities) or len(folder.parts) > MAX_DEPTH:
            raise _changed(())
        for name in folder.parts:
            try:
                _component(name)
            except ValueError:
                raise _changed(()) from None
        paths = (*reversed(self._root.parents), self._root,
                 *(self._root.joinpath(*folder.parts[:i + 1]) for i in range(len(folder.parts))))
        expected = (*self._root_identities, *folder.identities) if self._root_identities is not None else None
        directories = []
        for index, path in enumerate(paths):
            scope = self._scope_at(index, folder)
            try:
                directory = _NATIVE.directory(stack, path, directories[-1] if directories else None)
            except OSError as error:
                raise _os_problem(error, scope) from None
            if directory.facts.kind != "folder" or expected and directory.facts.identity != expected[index]:
                raise _changed(scope)
            directories.append(directory)
        return directories

    def _verify(self, directories, folder):
        parent = None
        for index, directory in enumerate(directories):
            scope = self._scope_at(index, folder)
            try:
                facts = _NATIVE.verify(directory, parent)
            except OSError as error:
                raise _os_problem(error, scope) from None
            if facts.kind != "folder" or facts.identity != directory.facts.identity:
                raise _changed(scope)
            parent = directory
        return facts

    def connection(self, folder):
        return SourceConnection(FILESYSTEM, _digest(self._scope, folder.parts)[:32])

    @staticmethod
    def _revision(folder, facts):
        return _digest(folder.identities, facts.identity, facts.size, facts.modified, facts.changed)

    def list_folder(self, folder):
        try:
            end = monotonic() + DEADLINE
            with ExitStack() as stack:
                directories = self._walk(folder, stack)
                self._verify(directories, folder)
                listing = self._scan(directories[-1], folder, end)
                if self._verify(directories, folder) != directories[-1].facts:
                    raise FilesystemProblem(CatalogStatus.INCOMPLETE, folder.parts)
                _deadline(end, folder.parts)
                return replace(listing, directory_facts=directories[-1].facts)
        except FilesystemProblem as failure:
            return Listing(failure=failure)
        except OSError as error:
            return Listing(failure=_os_problem(error, folder.parts))

    def _scan(self, directory, folder, end):
        scope = folder.parts
        connection = self.connection(folder)
        children, items = [], []
        excluded = Counter()
        total_size = 0
        unreadable = 0
        with _NATIVE.entries(directory) as entries:
            for count, entry in enumerate(entries, 1):
                _deadline(end, scope)
                if count > MAX_SCANNED:
                    raise FilesystemProblem(CatalogStatus.INCOMPLETE, scope, limit=True)
                name = entry.name
                if _SYNC_NAME.fullmatch(name.casefold()):
                    excluded["sync_metadata"] += 1
                    continue
                try:
                    _component(name)
                except ValueError:
                    excluded["unsupported"] += 1
                    continue
                try:
                    facts = _NATIVE.stat(directory, name)
                except OSError:
                    unreadable += 1
                    continue
                if facts.identity and facts.identity[0] != directory.facts.identity[0]:
                    excluded["unsupported"] += 1
                elif facts.kind == "folder" and len(scope) < MAX_DEPTH:
                    children.append(Folder((*scope, name), (*folder.identities, facts.identity)))
                elif facts.kind == "file" and 0 <= facts.size <= MAX_SAFE_INTEGER:
                    source = SourceRevision(connection, _digest(name), self._revision(folder, facts))
                    items.append(SourceItem(source, name, BinaryContent(facts.size)))
                    total_size += facts.size
                else:
                    excluded["links" if facts.kind == "links" else "unsupported"] += 1
                if len(items) > _MAX_ITEMS or len(children) > _MAX_ITEMS or total_size > MAX_SAFE_INTEGER:
                    raise FilesystemProblem(CatalogStatus.INCOMPLETE, scope, limit=True)
        children.sort(key=lambda child: (child.parts[-1].casefold(), child.parts[-1]))
        folders = tuple(children)
        exclusions = tuple(excluded[key] for key in EXCLUSIONS)
        if unreadable:
            # The directory guard still verifies the listing before it can
            # expose these child handles. No partial file catalog is usable.
            return Listing(folders=folders, excluded=exclusions, unreadable=unreadable,
                           failure=FilesystemProblem(CatalogStatus.INCOMPLETE, scope))
        items.sort(key=lambda item: (item.name.casefold(), item.name))
        snapshot = CatalogSnapshot(connection, _CAPABILITIES, items)
        try:
            _pack(snapshot)
        except ValueError:
            raise FilesystemProblem(CatalogStatus.INCOMPLETE, scope, limit=True) from None
        return Listing(folders, snapshot, exclusions)

    def validate_listing(self, folder, listing):
        """Reject an observed directory that moved or changed before publication."""
        with ExitStack() as stack:
            directories = self._walk(folder, stack)
            if self._verify(directories, folder) != listing.directory_facts:
                raise _changed(folder.parts)

    def preview(self, folder, item):
        try:
            _component(item.name)
        except ValueError:
            raise _changed(folder.parts) from None
        if (item.source.connection != self.connection(folder) or item.source.item_id != _digest(item.name)
                or not can_preview(item)):
            raise _changed(folder.parts)
        end = monotonic() + DEADLINE
        scope = folder.parts
        try:
            with ExitStack() as stack:
                directories = self._walk(folder, stack)
                directory = directories[-1]
                self._verify(directories, folder)
                expected = _NATIVE.stat(directory, item.name)
                if (expected.kind != "file" or expected.identity[0] != directory.facts.identity[0]
                        or self._revision(folder, expected) != item.source.revision):
                    raise _changed(scope)
                handle = _NATIVE.data_file(stack, directory, item.name, expected, scope)
                self._verify(directories, folder)
                if _NATIVE.facts(handle) != expected or _NATIVE.stat(directory, item.name) != expected:
                    raise _changed(scope)
                data = bytearray()
                while len(data) < expected.size:
                    _deadline(end, scope)
                    chunk = _NATIVE.read(handle, min(1 << 20, expected.size - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                self._verify(directories, folder)
                if (len(data) != expected.size or _NATIVE.facts(handle) != expected
                        or _NATIVE.stat(directory, item.name) != expected):
                    raise _changed(scope)
                _deadline(end, scope)
                return bytes(data)
        except (FileNotFoundError, NotADirectoryError):
            raise _changed(scope) from None
        except OSError as error:
            raise _os_problem(error, scope) from None
