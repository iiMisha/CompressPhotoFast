import os
import sys
from typing import Optional, List
from pathlib import Path
import concurrent.futures
import multiprocessing

import click
from rich.console import Console
from rich.table import Table, Column
from rich.progress import (
    Progress,
    SpinnerColumn,
    TextColumn,
    BarColumn,
    TaskProgressColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.panel import Panel

from .compression import ImageCompressor, CompressionResult
from .exif_handler import ExifHandler
from .file_utils import (
    FileInfo,
    find_image_files,
    format_size,
    is_already_small,
    ensure_output_directory,
    create_compressed_filename,
    get_unique_filename,
    get_total_folder_size,
)
from .constants import (
    COMPRESSION_QUALITY_LOW,
    COMPRESSION_QUALITY_MEDIUM,
    COMPRESSION_QUALITY_HIGH,
    DEFAULT_COMPRESSION_QUALITY,
    APP_DIRECTORY,
    SUPPORTED_EXTENSIONS,
)
from .stats import CompressionStats
from .multiprocessing_utils import (
    ProcessSafeStats,
    process_single_file,
    process_single_file_dry_run,
    process_single_file_date_fix,
)


console = Console()


@click.group()
def cli():
    """CompressPhotoFast CLI - Fast image compression tool for Linux/Windows"""
    pass


def show_confirmation(path: Path, quality: str, replace: bool, output_dir: Optional[str],
                      skip_screenshots: bool, skip_messenger: bool, force: bool,
                      dry_run: bool) -> None:
    """Display confirmation with all settings before compression."""
    table = Table.grid(padding=(0, 1))
    table.add_column("Parameter", style="cyan")
    table.add_column("Value", style="magenta")

    table.add_row("Path", str(path))
    table.add_row("Quality", quality)

    if replace:
        table.add_row("Mode", "Replace original files")
    elif output_dir:
        table.add_row("Output directory", str(output_dir))
    else:
        table.add_row("Mode", "Create copies in CompressPhotoFast/ folder")

    table.add_row("Skip screenshots", "Yes" if skip_screenshots else "No")
    table.add_row("Skip messenger photos", "Yes" if skip_messenger else "No")
    table.add_row("Force re-compression", "Yes" if force else "No")
    table.add_row("Dry run", "Yes" if dry_run else "No")

    console.print()
    console.print(Panel(table, title="[bold]Compression Settings[/bold]", border_style="cyan"))


@cli.command()
@click.argument("path", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--quality",
    "-q",
    type=click.Choice(["low", "medium", "high", "auto"]),
    default="medium",
    help="Compression quality",
)
@click.option(
    "--replace",
    "-r",
    is_flag=True,
    help="Replace original files (instead of creating copies)",
)
@click.option(
    "--output-dir",
    "-o",
    type=click.Path(),
    help="Output directory for compressed files",
)
@click.option("--skip-screenshots", "-s", is_flag=True, help="Skip screenshot files")
@click.option(
    "--skip-messenger", "-m", is_flag=True, help="Skip photos from messenger folders"
)
@click.option(
    "--force",
    "-f",
    is_flag=True,
    help="Force re-compression of already compressed files",
)
@click.option(
    "--dry-run",
    "-n",
    is_flag=True,
    help="Show what would be compressed without actually compressing",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompt",
)
def compress(
    path: Path,
    quality: str,
    replace: bool,
    output_dir: Optional[str],
    skip_screenshots: bool,
    skip_messenger: bool,
    force: bool,
    dry_run: bool,
    yes: bool,
):
    """Compress images in the specified path (file or directory)"""

    quality_map = {
        "low": COMPRESSION_QUALITY_LOW,
        "medium": COMPRESSION_QUALITY_MEDIUM,
        "high": COMPRESSION_QUALITY_HIGH,
        # auto — фиксированное качество по умолчанию, паритет с Android
        # (перебор quality удалён, соответствует COMPRESSION_QUALITY_MEDIUM)
        "auto": DEFAULT_COMPRESSION_QUALITY,
    }
    quality_value = quality_map[quality]

    # Show confirmation and ask for permission (unless --yes flag is set)
    show_confirmation(path, quality, replace, output_dir, skip_screenshots,
                      skip_messenger, force, dry_run)

    if not yes:
        if not click.confirm("Proceed with compression?"):
            console.print("[yellow]Operation cancelled by user[/yellow]")
            return
        console.print()

    # Проверка поддержки HEIC и информирование пользователя
    from .compression import HEIC_SUPPORT_AVAILABLE
    import platform

    if not HEIC_SUPPORT_AVAILABLE:
        system = platform.system()
        if system == "Windows":
            instructions = (
                "[yellow]⚠ HEIC/HEIF поддержка не доступна[/yellow]\n\n"
                "Для обработки HEIC файлов установите pillow-heif:\n"
                "  pip install --upgrade pillow-heif\n\n"
                "HEIC файлы будут [bold]пропущены[/bold] при обработке."
            )
        else:  # Linux, macOS
            instructions = (
                "[yellow]⚠ HEIC/HEIF поддержка не доступна[/yellow]\n\n"
                "Для обработки HEIC файлов установите:\n"
                "  1. sudo apt-get install libheif-dev libffi-dev  (Linux)\n"
                "  2. pip install --upgrade pillow-heif\n\n"
                "HEIC файлы будут [bold]пропущены[/bold] при обработке."
            )

        console.print(
            Panel(
                instructions,
                title="Warning",
                border_style="yellow"
            )
        )

    # Use process-safe stats for both compression and dry-run (both are now multi-process)
    # Create a multiprocessing.Manager for shared locks
    manager = multiprocessing.Manager()
    stats = ProcessSafeStats(manager_lock=manager.Lock())

    if path.is_file():
        if not ImageCompressor.is_supported_file(str(path)):
            console.print(f"[red]Error:[/red] Unsupported file format: {path}")
            return

        files = [
            FileInfo(str(path), path.name, path.stat().st_size, path.stat().st_mtime)
        ]
    else:
        console.print("[dim]Scanning for images...[/dim]")
        files = find_image_files(
            str(path),
            recursive=True,
            skip_screenshots=skip_screenshots,
            skip_messenger=skip_messenger,
        )

    stats.total = len(files)

    if stats.total == 0:
        console.print("[yellow]No images found to process[/yellow]")
        return

    # Папка назначения внутри обрабатываемого дерева не сканируется повторно:
    # иначе второй прогон пережимал бы собственные копии ещё раз
    if output_dir and not replace and not dry_run:
        out_prefix = os.path.normcase(os.path.abspath(output_dir)) + os.sep
        files = [f for f in files
                 if not os.path.normcase(os.path.abspath(f.path)).startswith(out_prefix)]
        stats.total = len(files)

    console.print(f"[dim]Found {stats.total} images[/dim]")
    console.print()

    # Создавать папку только если НЕ dry-run
    if not dry_run and not output_dir and not replace:
        output_dir = ensure_output_directory(str(path))
        console.print(f"[dim]Output directory:[/dim] {output_dir}")
    elif not dry_run and not replace:
        console.print(f"[dim]Output directory:[/dim] {output_dir}")

    # Сохранить обрабатываемый путь
    stats.processed_path = str(path)

    # Рассчитать размер папки до сжатия (сумма всех файлов)
    stats.folder_size_before = sum(f.size for f in files)

    # Рассчитать общий размер папки до сжатия (все файлы, включая не-изображения)
    if path.is_dir():
        stats.total_folder_size_before = get_total_folder_size(str(path), recursive=True)
    else:
        # Если это один файл, общий размер равен размеру файла
        stats.total_folder_size_before = stats.folder_size_before

    # Начать отсчет времени перед обработкой
    stats.start_timing()

    if dry_run:
        _run_dry_run(files, quality_value, force, stats)
    else:
        _run_compression(files, quality_value, replace, output_dir, force, stats)

    # Остановить отсчет времени после обработки
    stats.stop_timing()

    # Рассчитать размер папки после сжатия (только изображения)
    if stats.success > 0:
        # Размер несжатых файлов = общий размер - размер сжатых файлов (до сжатия)
        uncompressed_size = stats.folder_size_before - stats.original_size_total
        # Итоговый размер = несжатые файлы + сжатые файлы (после сжатия)
        stats.folder_size_after = uncompressed_size + stats.compressed_size_total
    else:
        # Если ничего не сжато, размер остается таким же
        stats.folder_size_after = stats.folder_size_before

    # Рассчитать общий размер папки после сжатия (все файлы)
    if stats.success > 0:
        # Экономия на изображениях
        images_saved = stats.original_size_total - stats.compressed_size_total
        # Общий размер после = общий размер до - экономия на изображениях
        stats.total_folder_size_after = stats.total_folder_size_before - images_saved
    else:
        # Если ничего не сжато, размер остается таким же
        stats.total_folder_size_after = stats.total_folder_size_before

    stats.print_summary()


def _run_dry_run(
    files: List[FileInfo], quality: int, force: bool, stats: CompressionStats
):
    """Show what would be compressed without actually compressing (multi-process)"""

    # Determine number of worker processes (use CPU cores for CPU-bound tasks)
    num_workers = os.cpu_count() or 1

    table = Table(title="Dry Run - Images to Compress")
    table.add_column("Filename", style="cyan")
    table.add_column("Before", style="magenta")
    table.add_column("After", style="magenta")
    table.add_column("Status", style="yellow")
    table.add_column("Reason")

    # Пропуски не печатаем строкой на файл (на 100+ тыс. файлов таблица
    # рендерится минутами) — считаем по причинам и выводим сводкой
    skip_counts: dict = {}

    # Create a fixed-width column for progress descriptions to prevent flickering
    description_column = Column(width=60, overflow="ellipsis")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}", table_column=description_column),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(
            f"Analyzing images... ({num_workers} processes)",
            total=len(files)
        )

        # Use ProcessPoolExecutor for parallel processing (CPU-bound task)
        executor = concurrent.futures.ProcessPoolExecutor(
            max_workers=num_workers,
            mp_context=multiprocessing.get_context('spawn')
        )
        
        try:
            # Submit all tasks
            future_to_file = {
                executor.submit(
                    process_single_file_dry_run,
                    file_info,
                    quality,
                    force
                ): file_info for file_info in files
            }

            # Process results as they complete
            for future in concurrent.futures.as_completed(future_to_file):
                file_info = future_to_file[future]

                try:
                    result_data = future.result()
                    file_info, should_process, skip_reason, test_result = result_data

                    # Add to stats
                    if should_process and test_result:
                        stats.add_result(test_result, skipped=False, reason="")
                    else:
                        stats.add_result(
                            CompressionResult(False, file_info.size, 0),
                            skipped=True,
                            reason=skip_reason,
                        )

                    # Add to table (only files to compress and errors)
                    if should_process:
                        compressed_size_str = "-"
                        if test_result and test_result.success:
                            compressed_size_str = format_size(test_result.compressed_size)

                        table.add_row(
                            file_info.name, format_size(file_info.size), compressed_size_str,
                            "[green]Will compress[/green]", skip_reason
                        )
                    else:
                        skip_counts[skip_reason] = skip_counts.get(skip_reason, 0) + 1

                except Exception as e:
                    # Future raised exception (shouldn't happen due to try/except in worker)
                    table.add_row(
                        file_info.name,
                        format_size(file_info.size),
                        "-",  # No compressed size on error
                        "[red]Error[/red]",
                        str(e)
                    )
                    stats.add_result(
                        CompressionResult(False, file_info.size, 0),
                        skipped=True,
                        reason=f"Error: {e}"
                    )

                # Update progress bar
                progress.update(
                    task,
                    advance=1,
                    description=f"Analyzing: {file_info.name[:50]}..."
                )
        except KeyboardInterrupt:
            # User interrupted - shutdown executor and show partial results
            console.print("\n[yellow]⚠ Interrupted by user. Showing partial results...[/yellow]")
        finally:
            # Always shutdown executor, cancel futures on interrupt
            executor.shutdown(wait=False, cancel_futures=True)

    console.print(table)

    if skip_counts:
        skip_table = Table(title="Dry Run - Skipped")
        skip_table.add_column("Reason", style="red")
        skip_table.add_column("Files", justify="right")
        for reason, count in sorted(skip_counts.items(), key=lambda item: -item[1]):
            skip_table.add_row(reason or "-", str(count))
        console.print(skip_table)


def _run_compression(
    files: List[FileInfo],
    quality: int,
    replace: bool,
    output_dir: Optional[str],
    force: bool,
    stats: CompressionStats,
):
    """Run actual compression with process pool for multi-core support"""

    # Determine number of worker processes (use CPU cores for CPU-bound tasks)
    num_workers = os.cpu_count() or 1

    # Ensure stats is ProcessSafeStats for multi-process operation
    if not isinstance(stats, ProcessSafeStats):
        console.print("[yellow]Warning: Using non-process-safe stats in multi-process mode[/yellow]")
        # Fallback to sequential processing
        num_workers = 1

    # Create a fixed-width column for progress descriptions to prevent flickering
    description_column = Column(width=60, overflow="ellipsis")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}", table_column=description_column),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(
            f"Compressing images... ({num_workers} processes)",
            total=len(files)
        )

        # Use ProcessPoolExecutor for parallel processing (CPU-bound task)
        executor = concurrent.futures.ProcessPoolExecutor(
            max_workers=num_workers,
            mp_context=multiprocessing.get_context('spawn')
        )
        
        try:
            # Submit all tasks
            future_to_file = {
                executor.submit(
                    process_single_file,
                    file_info,
                    quality,
                    replace,
                    output_dir,
                    force
                ): file_info for file_info in files
            }

            # Process results as they complete
            for future in concurrent.futures.as_completed(future_to_file):
                file_info = future_to_file[future]

                try:
                    result_data = future.result()
                    file_info, result, skipped, skip_reason, error_msg = result_data

                    # Display result
                    if error_msg:
                        console.print(f"  [red]X[/red] {file_info.name}: {error_msg}")
                        # Add failure to stats
                        stats.add_result(
                            CompressionResult(False, file_info.size, 0, None, error_msg)
                        )
                    elif skipped:
                        console.print(f"  [yellow]-[/yellow] {file_info.name}: {skip_reason}")
                        stats.add_result(
                            CompressionResult(False, file_info.size, 0),
                            skipped=True,
                            reason=skip_reason,
                        )
                    elif result and result.success and result.saved_path is None:
                        # успешно, но без новой копии: маркер неэффективного сжатия
                        # или копия уже существует — это пропуск, а не сжатие
                        console.print(f"  [yellow]-[/yellow] {file_info.name}: {result.message}")
                        stats.add_result(
                            CompressionResult(False, file_info.size, 0),
                            skipped=True,
                            reason=result.message,
                        )
                    elif result and result.success and result.saved_path:
                        saved_percent = result.size_reduction
                        console.print(
                            f"  [green]+[/green] {file_info.name}: "
                            f"{format_size(result.original_size)} → "
                            f"{format_size(result.compressed_size)} "
                            f"([green]{saved_percent:.1f}%[/green])"
                        )

                        if hasattr(result, 'metadata_preserved') and not result.metadata_preserved:
                            if "PNG" in result.message:
                                console.print(f"    [yellow]![/yellow] PNG file saved without EXIF metadata")
                            else:
                                console.print(f"    [yellow]![/yellow] Metadata loss detected")
                                if hasattr(result, 'metadata_details') and result.metadata_details:
                                    lost_tags = [tag for tag, (src, tgt, eq) in result.metadata_details.items()
                                                if src and not tgt]
                                    if lost_tags:
                                        console.print(f"      Lost tags: {', '.join(lost_tags[:5])}...")

                        stats.add_result(result)
                    elif result:
                        # Compression failed
                        console.print(f"  [red]X[/red] {file_info.name}: {result.message}")
                        stats.add_result(result)

                except Exception as e:
                    # Future raised exception (shouldn't happen due to try/except in worker)
                    console.print(f"  [red]X[/red] {file_info.name}: Process error: {e}")
                    stats.add_result(
                        CompressionResult(False, file_info.size, 0, None, str(e))
                    )

                # Update progress bar
                progress.update(
                    task,
                    advance=1,
                    description=f"Processing: {file_info.name[:50]}..."
                )
        except KeyboardInterrupt:
            # User interrupted - shutdown executor and show partial results
            console.print("\n[yellow]⚠ Interrupted by user. Showing partial results...[/yellow]")
        finally:
            # Always shutdown executor, cancel futures on interrupt
            executor.shutdown(wait=False, cancel_futures=True)

    # No need to cleanup .lock files - not used in multiprocessing mode


@cli.command("fix-dates")
@click.argument("path", type=click.Path(exists=True, path_type=Path))
@click.option("--skip-screenshots", "-s", is_flag=True, help="Skip screenshot files")
@click.option(
    "--skip-messenger", "-m", is_flag=True, help="Skip photos from messenger folders"
)
@click.option(
    "--dry-run",
    "-n",
    is_flag=True,
    help="Show what would be fixed without actually writing",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompt",
)
def fix_dates(
    path: Path,
    skip_screenshots: bool,
    skip_messenger: bool,
    dry_run: bool,
    yes: bool,
):
    """Restore missing EXIF dates in images from filename, marker or mtime"""
    table = Table.grid(padding=(0, 1))
    table.add_column("Parameter", style="cyan")
    table.add_column("Value", style="magenta")
    table.add_row("Path", str(path))
    table.add_row("Skip screenshots", "Yes" if skip_screenshots else "No")
    table.add_row("Skip messenger photos", "Yes" if skip_messenger else "No")
    table.add_row("Dry run", "Yes" if dry_run else "No")

    console.print()
    console.print(Panel(table, title="[bold]Date Fix Settings[/bold]", border_style="cyan"))

    if not yes:
        if not click.confirm("Proceed with date fix?"):
            console.print("[yellow]Operation cancelled by user[/yellow]")
            return
        console.print()

    if path.is_file():
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            console.print(f"[red]Error:[/red] Unsupported file format: {path}")
            return
        files = [
            FileInfo(str(path), path.name, path.stat().st_size, path.stat().st_mtime)
        ]
    else:
        console.print("[dim]Scanning for images...[/dim]")
        files = find_image_files(
            str(path),
            recursive=True,
            skip_screenshots=skip_screenshots,
            skip_messenger=skip_messenger,
        )

    if not files:
        console.print("[yellow]No images found to process[/yellow]")
        return

    console.print(f"[dim]Found {len(files)} images[/dim]")
    console.print()

    _run_date_fix(files, dry_run)


def _run_date_fix(files: List[FileInfo], dry_run: bool) -> None:
    """Run date fix (or dry-run) with process pool for multi-core support."""
    num_workers = os.cpu_count() or 1

    counts = {"fixed": 0, "already_ok": 0, "heic": 0, "no_source": 0, "failed": 0}
    plans = []

    summary = Table(title="Date Fix Results")
    summary.add_column("Metric", style="cyan")
    summary.add_column("Value", style="magenta")

    description_column = Column(width=60, overflow="ellipsis")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}", table_column=description_column),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(
            f"{'Analyzing' if dry_run else 'Fixing dates'}... ({num_workers} processes)",
            total=len(files),
        )

        executor = concurrent.futures.ProcessPoolExecutor(
            max_workers=num_workers,
            mp_context=multiprocessing.get_context("spawn"),
        )

        try:
            future_to_file = {
                executor.submit(process_single_file_date_fix, file_info, dry_run): file_info
                for file_info in files
            }

            for future in concurrent.futures.as_completed(future_to_file):
                file_info = future_to_file[future]

                try:
                    _, status, source, date_str, error_msg = future.result()
                    counts[status] = counts.get(status, 0) + 1

                    if dry_run and status == "fixed":
                        plans.append((str(file_info.path), source, date_str))
                    elif error_msg:
                        console.print(f"  [red]X[/red] {file_info.path}: {error_msg}")
                    elif status == "fixed":
                        console.print(
                            f"  [green]+[/green] {file_info.path}: "
                            f"{source} → {date_str}"
                        )

                except Exception as e:
                    counts["failed"] += 1
                    console.print(
                        f"  [red]X[/red] {file_info.name}: Process error: {e}"
                    )

                progress.update(
                    task,
                    advance=1,
                    description=(
                        f"{'Analyzing' if dry_run else 'Fixing'}: {file_info.name[:50]}..."
                    ),
                )
        except KeyboardInterrupt:
            # User interrupted - shutdown executor and show partial results
            console.print("\n[yellow]⚠ Interrupted by user. Showing partial results...[/yellow]")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    if dry_run and plans:
        plans_table = Table(title="Date Fix Plan (dry run)")
        plans_table.add_column("File", style="cyan", overflow="fold")
        plans_table.add_column("Source", style="magenta")
        plans_table.add_column("Date", style="yellow")
        for name, source, date_str in plans:
            plans_table.add_row(name, source, date_str)
        console.print(plans_table)

    summary.add_row("Scanned", str(len(files)))
    summary.add_row("Fixed", str(counts["fixed"]))
    summary.add_row("Already have dates", str(counts["already_ok"]))
    summary.add_row("HEIC skipped", str(counts["heic"]))
    summary.add_row("No source", str(counts["no_source"]))
    summary.add_row("Failed", str(counts["failed"]))
    console.print(summary)


@cli.command()
@click.argument("path", type=click.Path(exists=True, path_type=Path))
@click.option("--skip-screenshots", "-s", is_flag=True, help="Skip screenshot files")
@click.option(
    "--skip-messenger", "-m", is_flag=True, help="Skip photos from messenger folders"
)
def stats(path: Path, skip_screenshots: bool, skip_messenger: bool):
    """Show statistics about images in the specified path"""

    console.print(f"[bold cyan]Image Statistics[/bold cyan]")
    console.print(f"[dim]Path:[/dim] {path}")
    console.print()

    files = find_image_files(
        str(path),
        recursive=True,
        skip_screenshots=skip_screenshots,
        skip_messenger=skip_messenger,
    )

    if not files:
        console.print("[yellow]No images found[/yellow]")
        return

    total_size = sum(f.size for f in files)
    compressed_count = 0
    uncompressed_count = 0

    for file_info in files:
        if ExifHandler.is_image_compressed(file_info.path):
            compressed_count += 1
        else:
            uncompressed_count += 1

    table = Table(title="Statistics")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", style="magenta")

    # Общий размер папки (все файлы)
    if path.is_dir():
        total_folder_size = get_total_folder_size(str(path), recursive=True)
        table.add_row("Total folder size", format_size(total_folder_size))
        # Добавить пустую строку для визуального разделения
        table.add_row("", "")

    table.add_row("Total images", str(len(files)))
    table.add_row("Images size", format_size(total_size))
    table.add_row("Compressed", str(compressed_count))
    table.add_row("Uncompressed", str(uncompressed_count))
    table.add_row("Compressed %", f"{(compressed_count / len(files) * 100):.1f}%")

    console.print(table)


@cli.command()
def version():
    """Show version information"""
    console.print("[bold cyan]CompressPhotoFast CLI[/bold cyan]")
    console.print("[dim]Version 1.0.0[/dim]")
    console.print("[dim]Cross-platform image compression tool[/dim]")


if __name__ == "__main__":
    cli()
