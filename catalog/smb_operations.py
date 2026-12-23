import time
import hashlib
import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from uuid import uuid4

from django.conf import settings
from smbprotocol import Dialects
from smbprotocol.connection import Connection
from smbprotocol.exceptions import (
    DeletePending,
    NoSuchFile,
    ObjectNameNotFound,
    ObjectPathNotFound,
    SMBException,
)
from smbprotocol.file_info import (
    FileAttributes,
    FileDispositionInformation,
    FileInternalInformation,
    FileRenameInformation,
    FileStandardInformation,
)
from smbprotocol.open import (
    CreateDisposition,
    CreateOptions,
    DirectoryAccessMask,
    FilePipePrinterAccessMask,
    ImpersonationLevel,
    Open,
    ShareAccess,
    SMB2QueryInfoRequest,
    SMB2QueryInfoResponse,
    SMB2SetInfoRequest,
)
from smbprotocol.session import Session
from smbprotocol.tree import TreeConnect

from .operation_paths import OperationConflict, OperationRetry

MISSING = (NoSuchFile, ObjectNameNotFound, ObjectPathNotFound)
READ = ShareAccess.FILE_SHARE_READ
WRITE = ShareAccess.FILE_SHARE_WRITE
DELETE = ShareAccess.FILE_SHARE_DELETE
ATTRIBUTES = FilePipePrinterAccessMask.FILE_READ_ATTRIBUTES


def transmit(handle, request):
    response = handle.connection.send(
        request,
        handle.tree_connect.session.session_id,
        handle.tree_connect.tree_connect_id,
    )
    return handle.connection.receive(
        response, timeout=30, resolve_symlinks=False
    )


def query_info(handle, info):
    request = SMB2QueryInfoRequest()
    request["info_type"] = info.INFO_TYPE
    request["file_info_class"] = info.INFO_CLASS
    request["output_buffer_length"] = len(info)
    request["file_id"] = handle.file_id
    response = SMB2QueryInfoResponse()
    response.unpack(transmit(handle, request)["data"].get_value())
    try:
        info.unpack(response["buffer"].get_value())
    except (TypeError, ValueError) as error:
        raise OperationConflict("SMB 返回的文件信息无法核实") from error
    return info


def set_info(handle, info):
    request = SMB2SetInfoRequest()
    request["info_type"] = info.INFO_TYPE
    request["file_info_class"] = info.INFO_CLASS
    request["file_id"] = handle.file_id
    request["buffer"] = info.pack()
    transmit(handle, request)


class VerifiedFile:
    def __init__(self, handle, identity):
        self.handle = handle
        self.identity = identity

    def move(self, destination):
        data = FileRenameInformation()
        data["replace_if_exists"] = False
        data["file_name"] = "\\".join(destination)
        set_info(self.handle, data)

    def delete(self):
        data = FileDispositionInformation()
        data["delete_pending"] = True
        set_info(self.handle, data)


class WindowsSMB:
    def __init__(self):
        try:
            credentials = json.loads(
                settings.PHOTO_SMB_SECRET.read_text(encoding="utf-8")
            )
            self.username = credentials["username"]
            self.password = credentials["password"]
            if not all(
                isinstance(value, str) and value
                for value in (self.username, self.password)
            ):
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise OperationRetry(
                "执行服务无法读取 Windows 操作账号凭据"
            ) from error
        self.connections = {}
        self.trees = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for connection, _ in self.connections.values():
            try:
                connection.disconnect(timeout=5)
            except (SMBException, OSError):
                pass

    def tree(self, root):
        address = (root.server, root.share)
        if address not in self.trees:
            if root.server not in self.connections:
                connection = Connection(
                    uuid4(), root.server, require_signing=True
                )
                try:
                    connection.connect(dialect=Dialects.SMB_3_1_1, timeout=10)
                    session = Session(
                        connection,
                        self.username,
                        self.password,
                        require_encryption=True,
                    )
                    session.connect()
                except Exception:
                    connection.disconnect(close=False)
                    raise
                self.connections[root.server] = (connection, session)
            _, session = self.connections[root.server]
            tree = TreeConnect(
                session, "\\\\" + root.server + "\\" + root.share
            )
            tree.connect()
            if tree.is_dfs_share:
                raise OperationConflict("照片文件操作需要直连 Windows 共享")
            self.trees[address] = tree
        return self.trees[address]

    @contextmanager
    def opened(
        self, root, path, *, access, sharing, directory=False, create=False
    ):
        handle = Open(self.tree(root), "\\".join(path))
        request, finish = handle.create(
            ImpersonationLevel.Impersonation,
            access,
            (
                FileAttributes.FILE_ATTRIBUTE_DIRECTORY
                if directory
                else FileAttributes.FILE_ATTRIBUTE_NORMAL
            ),
            sharing,
            (
                CreateDisposition.FILE_OPEN_IF
                if create
                else CreateDisposition.FILE_OPEN
            ),
            CreateOptions.FILE_OPEN_REPARSE_POINT
            | (
                CreateOptions.FILE_DIRECTORY_FILE
                if directory
                else CreateOptions.FILE_NON_DIRECTORY_FILE
            ),
            send=False,
        )
        sent = handle.connection.send(
            request,
            handle.tree_connect.session.session_id,
            handle.tree_connect.tree_connect_id,
        )
        finish(sent)
        try:
            if (
                handle.file_attributes
                & FileAttributes.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise OperationConflict("照片路径含重解析点，需要复核")
            yield handle
        finally:
            handle.close()

    @contextmanager
    def directories(self, root, path, create_from=None):
        # 持有每级目录直到文件完成，避免校验后父目录被移动或替换。
        with ExitStack() as handles:
            for depth in range(1, len(path) + 1):
                handles.enter_context(
                    self.opened(
                        root,
                        path[:depth],
                        access=DirectoryAccessMask.FILE_READ_ATTRIBUTES,
                        sharing=READ | WRITE,
                        directory=True,
                        create=create_from is not None
                        and depth >= create_from,
                    )
                )
            yield

    def exists(self, root, path):
        for attempt in range(6):
            try:
                with self.directories(root, path[:-1]):
                    with self.opened(
                        root,
                        path,
                        access=ATTRIBUTES,
                        sharing=READ | WRITE | DELETE,
                    ):
                        return True
            except MISSING:
                return False
            except DeletePending:
                if attempt == 5:
                    raise OperationRetry("Windows 正在完成删除，请稍后复核")
                time.sleep(0.4)

    @contextmanager
    def verified(
        self, root, path, size, digest, *, mutable=False
    ) -> Iterator[VerifiedFile]:
        access = ATTRIBUTES | FilePipePrinterAccessMask.FILE_READ_DATA
        if mutable:
            access |= FilePipePrinterAccessMask.DELETE
        with self.directories(root, path[:-1]):
            with self.opened(
                root, path, access=access, sharing=READ
            ) as handle:
                standard = query_info(handle, FileStandardInformation())
                index = query_info(handle, FileInternalInformation())[
                    "index_number"
                ].get_value()
                if (
                    not index
                    or standard["end_of_file"].get_value() != size
                    or standard["number_of_links"].get_value() != 1
                    or standard["delete_pending"].get_value()
                ):
                    raise OperationConflict(
                        "文件大小、硬链接数或删除状态已变化"
                    )
                checksum = hashlib.sha256()
                offset = 0
                while offset < size:
                    data = handle.read(
                        offset,
                        min(
                            size - offset,
                            1024 * 1024,
                            handle.connection.max_read_size,
                        ),
                    )
                    if not data:
                        raise OperationConflict("读取长度与已审批文件不一致")
                    checksum.update(data)
                    offset += len(data)
                if checksum.hexdigest() != digest:
                    raise OperationConflict("SHA-256 与审核时的文件不一致")
                yield VerifiedFile(handle, str(index))
