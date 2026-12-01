import os
from pathlib import Path
from typing import List, Tuple, Optional

from .constants import (
    APP_DIRECTORY,
    COMPRESSED_FILE_SUFFIX,
    SUPPORTED_EXTENSIONS,
    OPTIMUM_FILE_SIZE,
    MIN_FILE_SIZE,
    MAX_FILE_SIZE,
)
from .exif_handler import has_heic_compressed_suffix


class FileInfo:
    def __init__(
        self, path: str, name: str, size: int, mtime: float, is_supported: bool = True
    ):
        self.path = path
        self.name = name
        self.size = size
        self.mtime = mtime
        self.is_supported = is_supported
        self.extension = os.path.splitext(name)[1].lower()


def format_size(size: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


def format_duration(seconds: float) -> str:
    """
    Форматирует продолжительность времени в читаемый формат.

    Примеры:
    - 45.3 -> "45.3s"
    - 125.0 -> "2m 5s"
    - 3665.0 -> "1h 1m 5s"

    Args:
        seconds: Продолжительность в секундах (может быть float)

    Returns:
        Отформатированная строка времени
    """
    if seconds < 60:
        return f"{seconds:.1f}s"
    elif seconds < 3600:
        minutes = int(seconds // 60)
        secs = seconds % 60
        return f"{minutes}m {secs:.0f}s"
    else:
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = seconds % 60
        return f"{hours}h {minutes}m {secs:.0f}s"


def is_screenshot(filename: str) -> bool:
    name_lower = filename.lower()
    return (
        "screenshot" in name_lower
        or "screen_shot" in name_lower
        or name_lower.startswith("scr_")
        or ("screen" in name_lower and "shot" in name_lower)
    )


def is_messenger_photo(path: str) -> bool:
    path_lower = path.lower()
    if "/documents/" in path_lower:
        return False
    return (
        "/whatsapp/" in path_lower
        or "/telegram/" in path_lower
        or "/viber/" in path_lower
        or "/messenger/" in path_lower
        or "/messages/" in path_lower
        or "pictures/messages" in path_lower
    )


def find_image_files(
    root_path: str,
    recursive: bool = True,
    skip_screenshots: bool = False,
    skip_messenger: bool = False,
    skip_app_dir: bool = True,
) -> List[FileInfo]:
    root = Path(root_path)
    if not root.exists():
        return []

    files = []

    def scan_directory(directory: Path):
        """Scan a single directory using os.scandir for better performance."""
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_file():
                        file_path = entry.path

                        # только реальная папка CompressPhotoFast в пути, а не подстрока
                        # в имени файла (…_com.compressphotofast.jpg)
                        if skip_app_dir and any(
                            part.lower() == APP_DIRECTORY.lower()
                            for part in Path(file_path).parts
                        ):
                            continue

                        if skip_messenger and is_messenger_photo(file_path):
                            continue

                        filename = entry.name
                        if skip_screenshots and is_screenshot(filename):
                            continue

                        ext = os.path.splitext(filename)[1].lower()
                        if ext not in SUPPORTED_EXTENSIONS:
                            continue

                        # HEIC с суффиксом _compressed — уже помечен как сжатый
                        # (rename-маркер, соответствует CompressionMarker в Android)
                        if has_heic_compressed_suffix(filename):
                            continue

                        try:
                            stat = entry.stat()
                        except OSError:
                            continue

                        # Фильтры размера на этапе скана
                        # (соответствует GalleryScanUtil в Android)
                        if stat.st_size < MIN_FILE_SIZE or stat.st_size > MAX_FILE_SIZE:
                            continue

                        files.append(FileInfo(file_path, filename, stat.st_size, stat.st_mtime))
                    elif recursive and entry.is_dir():
                        # Recursively scan subdirectories
                        scan_directory(Path(entry.path))
        except (OSError, PermissionError):
            # Skip directories we can't access
            pass

    scan_directory(root)
    return files


def create_compressed_filename(original_name: str, replace_mode: bool = False) -> str:
    if replace_mode:
        return original_name

    name, ext = os.path.splitext(original_name)
    return f"{name}{COMPRESSED_FILE_SUFFIX}{ext}"


def ensure_output_directory(base_path: str, output_dir: Optional[str] = None) -> str:
    if output_dir is None:
        # If base_path is a file, use its parent directory
        if os.path.isfile(base_path):
            base_path = os.path.dirname(base_path)
        output_path = os.path.join(base_path, APP_DIRECTORY)
    else:
        output_path = output_dir
    
    os.makedirs(output_path, exist_ok=True)
    return output_path


def get_unique_filename(directory: str, base_name: str, extension: str) -> str:
    filename = f"{base_name}{extension}"
    filepath = os.path.join(directory, filename)

    counter = 1
    while os.path.exists(filepath):
        filename = f"{base_name}_{counter}{extension}"
        filepath = os.path.join(directory, filename)
        counter += 1

    return filepath


def is_already_small(size: int) -> bool:
    return size < OPTIMUM_FILE_SIZE


def get_total_folder_size(root_path: str, recursive: bool = True) -> int:
    """
    Calculate total size of all files in a folder (including non-image files).

    Args:
        root_path: Path to the folder
        recursive: Whether to include subdirectories (default: True)

    Returns:
        Total size in bytes
    """
    root = Path(root_path)
    if not root.exists() or not root.is_dir():
        return 0

    total_size = 0

    def scan_directory(directory: Path):
        """Scan a single directory using os.scandir for better performance."""
        nonlocal total_size
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_file():
                        try:
                            total_size += entry.stat().st_size
                        except OSError:
                            continue
                    elif recursive and entry.is_dir():
                        # Recursively scan subdirectories
                        scan_directory(Path(entry.path))
        except (OSError, PermissionError):
            # Skip directories we can't access
            pass

    scan_directory(root)
    return total_size
