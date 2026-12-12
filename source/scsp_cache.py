"""Bounded inspection and safe cleanup for SCSP shared and thumbnail caches."""
from __future__ import annotations

import os
from pathlib import Path
import stat

import scsp_download as core

THUMBNAIL_BUDGET_BYTES = 64 * 1048576
TEMP_SUFFIXES = ('.part', '.tmp')


def _ensure_safe_entry(root: Path, path: Path):
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise core.DownloadError('缓存路径越界，拒绝访问')
    if path.is_symlink() or (path.exists() and getattr(path.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise core.DownloadError('缓存目录内含符号链接或联接，拒绝访问')
    return resolved


def _ensure_safe_dir(directory: Path):
    if directory.is_symlink() or (directory.exists() and getattr(directory.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise core.DownloadError('缓存根目录是符号链接或联接，拒绝访问')
    return directory.resolve()


def _scan_dir(directory: Path, temp_only_suffixes=TEMP_SUFFIXES):
    if not directory.exists():
        return [], []
    root = _ensure_safe_dir(directory)
    if not root.is_dir():
        raise core.DownloadError('缓存路径不是文件夹：' + str(directory))
    regular, temporary = [], []
    for item in root.iterdir():
        _ensure_safe_entry(root, item)
        if not item.is_file():
            # Nested unexpected directories are left untouched, but still checked against links.
            if item.is_dir():
                for current, dirs, files in os.walk(item, followlinks=False):
                    for name in dirs + files:
                        _ensure_safe_entry(root, Path(current) / name)
            continue
        st = item.stat()
        record = (item, st.st_size, st.st_mtime)
        if item.name.endswith(temp_only_suffixes):
            temporary.append(record)
        else:
            regular.append(record)
    return regular, temporary


def inspect_cache(cache_dir: Path, thumbnails_dir: Path | None = None):
    cache_dir = Path(cache_dir)
    regular, temporary = _scan_dir(cache_dir)
    cached_bytes = sum(size for _, size, _ in regular)
    temp_bytes = sum(size for _, size, _ in temporary)
    result = {
        'cache_path': str(cache_dir.resolve()),
        'exists': cache_dir.exists(),
        'cached_files': sum(p.suffix != '.sha256' for p, _, _ in regular),
        'cached_bytes': cached_bytes,
        'temp_files': len(temporary),
        'temp_bytes': temp_bytes,
        'total_bytes': cached_bytes + temp_bytes,
    }
    if thumbnails_dir is not None:
        thumbnails_dir = Path(thumbnails_dir)
        thumb_regular, thumb_temp = _scan_dir(thumbnails_dir)
        thumb_bytes = sum(size for _, size, _ in thumb_regular) + sum(size for _, size, _ in thumb_temp)
        result['thumbnails'] = {
            'path': str(thumbnails_dir.resolve()),
            'exists': thumbnails_dir.exists(),
            'files': len(thumb_regular) + len(thumb_temp),
            'bytes': thumb_bytes,
            'budget_bytes': THUMBNAIL_BUDGET_BYTES,
        }
    return result


def clear_cache(
    cache_dir: Path,
    mode: str = 'all',
    max_mb: float | None = None,
    include_thumbnails: bool = False,
    thumbnails_dir: Path | None = None,
):
    if mode not in ('all', 'budget', 'temp'):
        raise core.DownloadError('不支持的缓存清理模式')
    if type(include_thumbnails) is not bool:
        raise core.DownloadError('缩略图清理选项应为布尔值')
    if mode == 'budget':
        if type(max_mb) not in (int, float) or not 0 <= max_mb <= 1048576:
            raise core.DownloadError('缓存上限应为 0～1048576 MiB 之间的数字')

    cache_dir = Path(cache_dir)
    regular, temporary = _scan_dir(cache_dir)
    freed_bytes = 0
    removed_files = 0

    # Temporary .part/.tmp leftovers are always safe to purge when no tasks are active.
    for path, size, _ in temporary:
        path.unlink(missing_ok=True)
        freed_bytes += size
        removed_files += 1

    if mode == 'all':
        for path, size, _ in regular:
            path.unlink(missing_ok=True)
            freed_bytes += size
            removed_files += 1
    elif mode == 'budget':
        budget_bytes = int(max_mb * 1048576)
        total = sum(size for _, size, _ in regular)
        # Evict a payload and its local digest together.
        files = {path: size for path, size, _ in regular}
        for path, size, _ in sorted(regular, key=lambda item: (item[2], item[0].name)):
            if total <= budget_bytes:
                break
            if path.suffix == '.sha256' and path.with_suffix('') in files:
                continue
            for member in (path, path.with_name(path.name + '.sha256')):
                if member in files:
                    size = files.pop(member)
                    member.unlink(missing_ok=True)
                    total -= size
                    freed_bytes += size
                    removed_files += 1

    removed_thumbnails = 0
    freed_thumbnail_bytes = 0
    if include_thumbnails and thumbnails_dir is not None:
        thumbnails_dir = Path(thumbnails_dir)
        thumb_regular, thumb_temp = _scan_dir(thumbnails_dir)
        for path, size, _ in [*thumb_regular, *thumb_temp]:
            path.unlink(missing_ok=True)
            freed_thumbnail_bytes += size
            removed_thumbnails += 1

    return {
        'mode': mode,
        'freed_bytes': freed_bytes,
        'removed_files': removed_files,
        'removed_thumbnails': removed_thumbnails,
        'freed_thumbnail_bytes': freed_thumbnail_bytes,
        'stats': inspect_cache(cache_dir, thumbnails_dir),
    }
