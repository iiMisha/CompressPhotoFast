package com.compressphotofast.domain

import android.content.ContentUris
import android.content.Context
import android.net.Uri
import android.provider.MediaStore
import androidx.exifinterface.media.ExifInterface
import com.compressphotofast.data.CompressionMarker
import com.compressphotofast.data.ExifUtil
import com.compressphotofast.data.FileNameDateParser
import com.compressphotofast.data.MediaItemSnapshot
import com.compressphotofast.data.UriUtil
import com.compressphotofast.util.LogUtil
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.withContext
import java.util.concurrent.atomic.AtomicInteger
import javax.inject.Inject
import javax.inject.Singleton

/**
 * Достраивает в файлах неполный набор из трёх тегов дат (`DateTimeOriginal`,
 * `DateTime`, `DateTimeDigitized`) — MediaStore и галереи читают дату съёмки
 * только из `DateTimeOriginal`.
 * Даты есть, но не все: недостающие теги получают значение имеющейся.
 * Дат нет: имя файла (настоящая дата съёмки), затем timestamp маркера сжатия
 * (дата сжатия, не съёмки), затем mtime файла (последний fallback).
 * `noSource` — дат нет и ни один источник не дал дату.
 *
 * Чтение EXIF и запись дат сериализуются с сжатием через [CompressionExecutionGate]
 * на каждый файл (сжатие работает с EXIF под тем же gate) — отдельная проверка
 * «файл сейчас сжимается» не нужна.
 */
@Singleton
class ExifDateFixUseCase @Inject constructor(
    private val executionGate: CompressionExecutionGate
) {

    data class Outcome(
        val scanned: Int,
        val fixed: Int,
        val noSource: Int,
        val failed: Int
    )

    /**
     * Прогресс прохода для UI (диалог прогресса). [total] == 0 — идёт скан
     * галереи (indeterminate). null — проход не выполняется.
     */
    data class Progress(
        val scanned: Int,
        val total: Int,
        val fixed: Int,
        val noSource: Int,
        val failed: Int
    )

    private val _progress = MutableStateFlow<Progress?>(null)
    val progress: StateFlow<Progress?> = _progress.asStateFlow()

    /**
     * Снапшот итога на момент завершения: при отмене coroutine из-за сброса
     * [progress] в finally воркер уже не прочитает StateFlow — частичный итог
     * забирается отсюда.
     */
    @Volatile
    var lastOutcome: Progress? = null
        private set

    /**
     * Номер активного прохода. REPLACE-политика воркера может запустить новый
     * проход до фактической остановки старого (отмена срабатывает на ближайшей
     * suspend-точке); без генерационной проверки старый проход в `finally`
     * обнулял бы прогресс нового — диалог «мигал» нулём.
     */
    private val passGeneration = AtomicInteger(0)

    /** Для тестов: фактический номер активного/последнего прохода. */
    internal val currentGeneration: Int get() = passGeneration.get()

    suspend fun fixAll(context: Context): Outcome = withContext(Dispatchers.IO) {
        val generation = passGeneration.incrementAndGet()
        try {
            fixAllInner(context, generation)
        } finally {
            if (passGeneration.get() == generation) _progress.value = null
        }
    }

    private suspend fun fixAllInner(context: Context, generation: Int): Outcome {
        val uris = mutableListOf<Uri>()
        try {
            context.contentResolver.query(
                MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                MediaItemSnapshot.PROJECTION,
                "${MediaStore.MediaColumns.IS_PENDING}=0",
                null,
                null
            )?.use { cursor ->
                val idColumn = cursor.getColumnIndexOrThrow(MediaStore.MediaColumns._ID)
                val columns = MediaItemSnapshot.Columns(cursor)
                while (cursor.moveToNext()) {
                    uris += ContentUris.withAppendedId(
                        MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                        cursor.getLong(idColumn)
                    )
                }
            }
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            LogUtil.errorWithException("Восстановление дат EXIF", e)
        }

        var scanned = 0
        var fixed = 0
        var noSource = 0
        var failed = 0

        _progress.value = Progress(0, uris.size, 0, 0, 0)

        for (uri in uris) {
            currentCoroutineContext().ensureActive()
            scanned++
            _progress.value = Progress(scanned, uris.size, fixed, noSource, failed)
            try {
                executionGate.acquire()
                try {
                    // Свежий снимок под gate: TOCTOU между сканом и записью
                    val snapshot = MediaItemSnapshot.query(context, uri)
                    if (snapshot == null || !snapshot.exists) continue
                    if (UriUtil.isPendingEffective(context, snapshot)) continue

                    // HEIC: ExifInterface.saveAttributes не поддерживается — пропуск
                    if (UriUtil.isHeicMimeType(snapshot.mimeType)) {
                        LogUtil.processDebug("Восстановление дат: HEIC пропущен: $uri")
                        continue
                    }

                    val exif = ExifUtil.getExifInterface(context, uri)
                    if (exif == null) {
                        LogUtil.processDebug("Восстановление дат: EXIF не прочитан: $uri")
                        failed++
                        continue
                    }
                    // Какие из трёх тегов дат реально в файле: неполный набор
                    // (например, DateTime и DateTimeDigitized без DateTimeOriginal)
                    // MediaStore и галереи показывают по времени изменения
                    val present = ExifUtil.dateTagsPresent(context, uri) ?: continue
                    if (present.size == ExifUtil.DATE_TAGS.size) continue
                    val hasAnyDate = ExifUtil.hasAnyDate(exif)
                    if (present.isEmpty() && hasAnyDate) continue

                    // Даты есть, но не все — недостающие берутся из имеющихся;
                    // дат нет вовсе — имя файла → маркер сжатия → mtime файла
                    val dateSourceMs: Long = if (present.isNotEmpty()) {
                        0L
                    } else {
                        val fromFileName = FileNameDateParser.parseDateMs(snapshot.displayName)
                        val marker = CompressionMarker.parse(exif.getAttribute(ExifInterface.TAG_USER_COMMENT))
                        fromFileName
                            ?: marker?.timestamp?.takeIf { it > 0L }
                            // mtime — последний fallback (ручной проход, пользователь запускает явно)
                            ?: snapshot.dateModifiedMs
                            ?: 0L
                    }
                    if (dateSourceMs <= 0L && present.isEmpty()) {
                        noSource++
                        continue
                    }

                    if (ExifUtil.writeMissingDates(context, uri, dateSourceMs)) {
                        fixed++
                    } else {
                        failed++
                    }
                } finally {
                    executionGate.release()
                }
            } catch (e: kotlinx.coroutines.CancellationException) {
                if (passGeneration.get() == generation) {
                    lastOutcome = Progress(scanned, uris.size, fixed, noSource, failed)
                }
                throw e
            } catch (e: Exception) {
                LogUtil.error(uri, "Восстановление дат EXIF", e)
                failed++
            }
        }

        val outcome = Outcome(scanned, fixed, noSource, failed)
        lastOutcome = Progress(scanned, uris.size, fixed, noSource, failed)
        LogUtil.processInfo("Восстановление дат EXIF: сканов=${outcome.scanned}, записано=${outcome.fixed}, " +
            "без источников=${outcome.noSource}, ошибок=${outcome.failed}")
        return outcome
    }
}
