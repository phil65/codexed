"""Codex app-server client."""

import logging
from typing import TYPE_CHECKING

from codexed.models import (
    FsCopyParams,
    FsCreateDirectoryParams,
    FsCreateUniqueDirectoryParams,
    FsCreateUniqueDirectoryResponse,
    FsGetMetadataParams,
    FsGetMetadataResponse,
    FsReadDirectoryParams,
    FsReadDirectoryResponse,
    FsReadFileParams,
    FsReadFileResponse,
    FsRemoveParams,
    FsUnwatchParams,
    FsWatchParams,
    FsWatchResponse,
    FsWriteFileParams,
)


if TYPE_CHECKING:
    from codexed.client import CodexClient
    from codexed.models import FsReadDirectoryEntry

logger = logging.getLogger(__name__)


class CodexFS:
    def __init__(self, client: CodexClient):
        self._client = client

    async def read_file(self, path: str) -> FsReadFileResponse:
        """Read a file from the host filesystem.

        Args:
            path: Absolute path to read.

        Returns:
            FsReadFileResponse with base64-encoded file contents.
        """
        params = FsReadFileParams(path=path)
        result = await self._client.dispatch.send_request("fs/readFile", params)
        return FsReadFileResponse.model_validate(result)

    async def write_file(self, path: str, data_base64: str) -> None:
        """Write a file on the host filesystem.

        Args:
            path: Absolute path to write.
            data_base64: File contents encoded as base64.
        """
        params = FsWriteFileParams(path=path, data_base64=data_base64)
        await self._client.dispatch.send_request("fs/writeFile", params)

    async def create_directory(self, path: str, *, recursive: bool | None = None) -> None:
        """Create a directory on the host filesystem.

        Args:
            path: Absolute directory path to create.
            recursive: Whether to create parent directories. Defaults to True server-side.
        """
        params = FsCreateDirectoryParams(path=path, recursive=recursive)
        await self._client.dispatch.send_request("fs/createDirectory", params)

    async def create_unique_directory(
        self,
        path: str,
        *,
        resolve_symlinks_through: str | None = None,
        subdirectories: list[str] | None = None,
    ) -> FsCreateUniqueDirectoryResponse:
        """Claim a fresh directory at a preferred path (experimental upstream).

        Missing ancestors are created. If ``path`` exists, the server tries ``path-2``
        through ``path-100``, then UUID suffixes. Retrying after a lost response can create
        a second directory.

        Args:
            path: Preferred absolute path; its last component can be up to 218 UTF-8 bytes.
            resolve_symlinks_through: Absolute ancestor of ``path`` through which symlinks
                may be resolved. By default no symlink in the path is followed.
            subdirectories: Up to 16 distinct immediate children to create afterwards.

        Returns:
            The claimed absolute ``path`` and ``subdirectories_created`` (False if a child
            could not be created; the directory and the other children are kept).
        """
        params = FsCreateUniqueDirectoryParams(
            path=path,
            resolve_symlinks_through=resolve_symlinks_through,
            subdirectories=subdirectories,
        )
        result = await self._client.dispatch.send_request("fs/createUniqueDirectory", params)
        return FsCreateUniqueDirectoryResponse.model_validate(result)

    async def get_metadata(self, path: str) -> FsGetMetadataResponse:
        """Get metadata for an absolute path.

        Args:
            path: Absolute path to inspect.

        Returns:
            FsGetMetadataResponse with isDirectory, isFile, and timestamps.
        """
        params = FsGetMetadataParams(path=path)
        result = await self._client.dispatch.send_request("fs/getMetadata", params)
        return FsGetMetadataResponse.model_validate(result)

    async def read_directory(
        self,
        path: str,
        *,
        recursive: bool = False,
    ) -> list[FsReadDirectoryEntry]:
        """List child entries for a directory.

        When ``recursive`` is True, nested entries carry their path relative to ``path``
        (e.g. ``a/__init__.py``), and directory symlinks are listed without recursing into
        them to avoid symlink loops.

        Args:
            path: Absolute directory path to read.
            recursive: If True, recursively list all descendant entries.

        Returns:
            List of directory entries with fileName, isDirectory, isFile.
        """
        return await self._read_directory(path, recursive=recursive, prefix="")

    async def _read_directory(
        self,
        path: str,
        *,
        recursive: bool,
        prefix: str,
    ) -> list[FsReadDirectoryEntry]:
        params = FsReadDirectoryParams(path=path)
        result = await self._client.dispatch.send_request("fs/readDirectory", params)
        entries = FsReadDirectoryResponse.model_validate(result).entries
        prefixed = [
            entry.model_copy(update={"file_name": f"{prefix}/{entry.file_name}"})
            if prefix
            else entry
            for entry in entries
        ]
        if not recursive:
            return prefixed
        all_entries = list(prefixed)
        base = path.rstrip("/")
        for entry, prefixed_entry in zip(entries, prefixed):
            if entry.is_directory:
                sub_path = f"{base}/{entry.file_name}"
                meta = await self.get_metadata(sub_path)
                if meta.is_symlink:
                    continue
                sub_entries = await self._read_directory(
                    sub_path, recursive=True, prefix=prefixed_entry.file_name
                )
                all_entries.extend(sub_entries)
        return all_entries

    async def remove(
        self,
        path: str,
        *,
        recursive: bool | None = None,
        force: bool | None = None,
    ) -> None:
        """Remove a file or directory from the host filesystem.

        Args:
            path: Absolute path to remove.
            recursive: Whether to recurse into directories. Defaults to True server-side.
            force: Whether to ignore missing paths. Defaults to True server-side.
        """
        params = FsRemoveParams(path=path, recursive=recursive, force=force)
        await self._client.dispatch.send_request("fs/remove", params)

    async def copy(self, source: str, destination: str, *, recursive: bool = False) -> None:
        """Copy a file or directory tree on the host filesystem.

        Args:
            source: Absolute source path.
            destination: Absolute destination path.
            recursive: Required for directory copies; ignored for file copies.
        """
        params = FsCopyParams(source_path=source, destination_path=destination, recursive=recursive)
        await self._client.dispatch.send_request("fs/copy", params)

    async def watch(self, path: str, watch_id: str) -> FsWatchResponse:
        """Start filesystem watch notifications for an absolute path.

        Args:
            path: Absolute file or directory path to watch.
            watch_id: Watch identifier to associate with the path.

        Returns:
            FsWatchResponse with watch_id and canonicalized path.
        """
        params = FsWatchParams(path=path, watch_id=watch_id)
        result = await self._client.dispatch.send_request("fs/watch", params)
        return FsWatchResponse.model_validate(result)

    async def unwatch(self, watch_id: str) -> None:
        """Stop filesystem watch notifications for a prior watch.

        Args:
            watch_id: Watch identifier returned by fs_watch.
        """
        params = FsUnwatchParams(watch_id=watch_id)
        await self._client.dispatch.send_request("fs/unwatch", params)
