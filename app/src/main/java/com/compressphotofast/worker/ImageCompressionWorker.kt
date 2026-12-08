package com.compressphotofast.worker

import android.app.RecoverableSecurityException
import android.app.ForegroundServiceStartNotAllowedException
import android.content.Context
import android.net.Uri
import androidx.hilt.work.HiltWorker
import androidx.work.CoroutineWorker
import androidx.work.ForegroundInfo
import androidx.work.WorkerParameters
import com.compressphotofast.R
import com.compressphotofast.domain.CompressImageUseCase
import com.compressphotofast.domain.CompressionWorkScheduler
import com.compressphotofast.util.Constants
import com.compressphotofast.data.UriProcessingTracker
import com.compressphotofast.data.PendingItemException
import com.compressphotofast.domain.CompressionException
import com.compressphotofast.platform.NotificationUtil
import com.compressphotofast.domain.ImageProcessingChecker
import com.compressphotofast.util.LogUtil
import com.compressphotofast.data.UriUtil
import com.compressphotofast.data.MediaStoreUtil
import com.compressphotofast.data.MediaItemSnapshot
import com.compressphotofast.data.ExifUtil
import com.compressphotofast.domain.CompressionBatchTracker
import com.compressphotofast.domain.CompressionEvents
import com.compressphotofast.domain.CompressionExecutionGate
import dagger.assisted.Assisted
import dagger.assisted.AssistedInject
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import kotlinx.coroutines.TimeoutCancellationException
import java.io.File

/**
 * Worker для сжатия изображений в фоновом режиме.
 *
 * Два режима:
 * - одиночный URI (auto, одиночная ручная работа, legacy per-URI) — [doWork] обрабатывает
 *   один URI, retry через [Result.retry];
 * - ручной батч (input содержит [Constants.WORK_BATCH_FILE]) — один WorkSpec идёт по
   * файлу списка URI с курсором; тысячи per-URI работ деградируют БД WorkManager.
 */
@HiltWorker
class ImageCompressionWorker @AssistedInject constructor(
    @Assisted private val context: Context,
    @Assisted workerParams: WorkerParameters,
    private val uriProcessingTracker: UriProcessingTracker,
    private val compressionBatchTracker: CompressionBatchTracker,
    private val executionGate: CompressionExecutionGate,
    private val imageProcessingChecker: ImageProcessingChecker,
    private val compressionEvents: CompressionEvents,
    private val compressImage: CompressImageUseCase,
    private val compressionWorkScheduler: CompressionWorkScheduler
) : CoroutineWorker(context, workerParams) {

    companion object {
        private const val MAX_TRANSIENT_ATTEMPTS = 5
        internal const val MAX_OOM_ATTEMPTS = 2

        /** Причины, при которых файл не сжимается повторно и отчитывается как SKIPPED */
        internal val ALREADY_HANDLED_REASONS = setOf(
            ImageProcessingChecker.ProcessingSkipReason.ALREADY_COMPRESSED,
            ImageProcessingChecker.ProcessingSkipReason.COMPRESSED_VERSION_EXISTS,
            ImageProcessingChecker.ProcessingSkipReason.IN_APP_DIRECTORY,
            ImageProcessingChecker.ProcessingSkipReason.ALREADY_SMALL,
        )

        /** Разрешён ли ещё один запуск после попытки [runAttemptCount] (0-based). */
        internal fun shouldRetry(runAttemptCount: Int, maxAttempts: Int = MAX_TRANSIENT_ATTEMPTS): Boolean =
            runAttemptCount + 1 < maxAttempts

        /**
         * Foreground (setForeground) нужен только одиночной ручной работе: автоматические
         * и работы батча идут без него. Тысячи коротких setForeground гоняют
         * SystemForegroundService в stop/start и роняли процесс
         * (ForegroundServiceDidNotStartInTimeException); приоритет процесса держит FGS
         * мониторинга, прогресс батча — в подписи FAB.
         */
        internal fun shouldShowForeground(workOrigin: String?, batchId: String?): Boolean =
            workOrigin == "MANUAL" && batchId.isNullOrEmpty()
    }

    // Переопределяем поле applicationContext для удобного доступа
    private val appContext: Context
        get() = context

    // Качество сжатия (получаем из входных данных)
    private val compressionQuality = inputData.getInt(Constants.WORK_COMPRESSION_QUALITY, Constants.COMPRESSION_QUALITY_MEDIUM)

    // Максимальное разрешение по большей стороне (0 — исходное разрешение)
    private val maxResolution = inputData.getInt(Constants.WORK_MAX_RESOLUTION, Constants.DEFAULT_MAX_RESOLUTION)

    // ID батча для группировки результатов (может быть null для старых задач)
    private val batchId = inputData.getString(Constants.WORK_BATCH_ID)
    private val workOrigin = inputData.getString(Constants.WORK_ORIGIN)
        ?: if (batchId.isNullOrEmpty()) "AUTO" else "MANUAL"

    /**
     * Состояние обработки одного URI: отчёт в батч выполняется ровно раз за попытку,
     * пометка «недавно обработан» и имя файла из последнего снимка MediaStore —
     * локальны для URI (в пакетном режиме URI много).
     */
    private class UriRunState(val batchId: String?) {
        var batchOutcomeReported = false
        var markRecentlyProcessed = false
        var snapshotDisplayName: String? = null
    }

    /** Итог обработки одного URI. */
    private sealed class UriOutcome {
        /** Попытка завершена; отчёт в батч уже сделан (или не требуется). */
        class Finished(val result: Result) : UriOutcome()

        /** Transient-сбой: одиночная работа повторяет попытку, в батче ставится retry-работа. */
        class Retry(
            val reason: String,
            val error: Throwable?,
            val maxAttempts: Int = MAX_TRANSIENT_ATTEMPTS
        ) : UriOutcome()
    }

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val batchFilePath = inputData.getString(Constants.WORK_BATCH_FILE)
        if (batchFilePath != null) {
            return@withContext processBatch(batchFilePath)
        }
        val discoveredAt = inputData.getLong(Constants.WORK_DISCOVERED_AT, 0L)
        val enqueuedAt = inputData.getLong(Constants.WORK_ENQUEUED_AT, 0L)
        LogUtil.processDebug(
            "ImageCompressionWorker.doWork() НАЧАЛО: uri=${inputData.getString(Constants.WORK_INPUT_IMAGE_URI)}, " +
                "origin=$workOrigin, discoveredAt=$discoveredAt, enqueuedAt=$enqueuedAt, attempt=$runAttemptCount"
        )
        val state = UriRunState(batchId)
        val imageUri = inputData.getString(Constants.WORK_INPUT_IMAGE_URI)?.let(Uri::parse)
        val outcome = try {
            if (imageUri == null) {
                LogUtil.processInfo("URI не задан")
                reportBatchOutcome(CompressionBatchTracker.Status.FAILED, null, state)
                UriOutcome.Finished(Result.failure())
            } else {
                processUri(imageUri, runAttemptCount, state)
            }
        } catch (e: kotlinx.coroutines.CancellationException) {
            // Отмена корутины (WorkManager отменил задачу / shutdown).
            // WorkManager интерпретирует это как отмену, а не как failure.
            // Батч отчитывается сразу, иначе ждёт таймаут 120 с.
            LogUtil.processDebug("Сжатие отменено (CancellationException) для $imageUri")
            reportBatchOutcome(CompressionBatchTracker.Status.FAILED, imageUri, state)
            throw e
        }
        when (outcome) {
            is UriOutcome.Finished -> outcome.result
            is UriOutcome.Retry -> retryResult(imageUri, outcome, state, runAttemptCount)
        }
    }

    /**
     * Одиночный режим: маппит [UriOutcome.Retry] в bounded retry WorkManager.
     * При исчерпании попыток батч получает FAILED.
     */
    private fun retryResult(
        uri: Uri?,
        outcome: UriOutcome.Retry,
        state: UriRunState,
        baseAttempt: Int
    ): Result {
        val attempt = baseAttempt + 1
        if (shouldRetry(baseAttempt, outcome.maxAttempts)) {
            LogUtil.warning(uri, "Сжатие", "Transient attempt $attempt/${outcome.maxAttempts}: ${outcome.reason}")
            outcome.error?.let { LogUtil.error(uri, "Сжатие", "Transient detail", it) }
            return Result.retry()
        }
        LogUtil.warning(uri, "Сжатие", "Transient retry исчерпан ($attempt): ${outcome.reason}")
        outcome.error?.let { LogUtil.error(uri, "Сжатие", "Transient detail", it) }
        reportBatchOutcome(CompressionBatchTracker.Status.FAILED, uri, state)
        return Result.failure()
    }

    /**
     * Пакетный режим: идёт по файлу списка URI, каждый обрабатывает той же логикой
     * [processUri]. Курсор сохраняется после каждого URI — после отмены/kill работа
     * продолжается с места остановки. Transient-сбои уходят в одиночные retry-работы
     * с тем же batchId (отчёт в батч делают они), поэтому очередь WorkManager
     * остаётся короткой.
     */
    private suspend fun processBatch(batchFilePath: String): Result = withContext(Dispatchers.IO) {
        val listFile = File(batchFilePath)
        val posFile = File("$batchFilePath.pos")
        val lines = try {
            listFile.readLines().filter { it.isNotBlank() }
        } catch (e: Exception) {
            LogUtil.error(null, "ПАКЕТНЫЙ БАТЧ", "Не удалось прочитать список URI: $batchFilePath", e)
            listFile.delete()
            posFile.delete()
            return@withContext Result.failure()
        }
        var cursor = if (posFile.exists()) {
            posFile.readText().trim().toIntOrNull() ?: 0
        } else 0
        LogUtil.processInfo(
            "Пакетная работа: с $cursor по ${lines.size} из $batchFilePath " +
                "(batch=$batchId, origin=$workOrigin)"
        )
        val discoveredAt = inputData.getLong(Constants.WORK_DISCOVERED_AT, 0L)
        try {
            while (cursor < lines.size) {
                ensureActive()
                val imageUri = Uri.parse(lines[cursor])
                LogUtil.processDebug(
                    "ImageCompressionWorker.doWork() НАЧАЛО: uri=$imageUri, origin=$workOrigin, " +
                        "batch=$batchId, позиция ${cursor + 1}/${lines.size}, attempt=0"
                )
                val state = UriRunState(batchId)
                val outcome = try {
                    processUri(imageUri, 0, state)
                } catch (e: kotlinx.coroutines.CancellationException) {
                    LogUtil.processDebug("Сжатие отменено (CancellationException) для $imageUri")
                    reportBatchOutcome(CompressionBatchTracker.Status.FAILED, imageUri, state)
                    throw e
                }
                when (outcome) {
                    is UriOutcome.Finished -> {}
                    is UriOutcome.Retry -> {
                        LogUtil.warning(imageUri, "Сжатие", "Transient: ${outcome.reason}; ставлю retry-работу")
                        compressionWorkScheduler.enqueueRetryUris(
                            listOf(imageUri), batchId.orEmpty(),
                            compressionQuality, maxResolution, discoveredAt
                        )
                    }
                }
                cursor += 1
                writeBatchCursor(posFile, cursor)
            }
        } finally {
            if (cursor >= lines.size) {
                listFile.delete()
                posFile.delete()
            }
        }
        Result.success()
    }

    /** Курсор пакетной работы: позиция следующего необработанного URI. */
    private fun writeBatchCursor(posFile: File, cursor: Int) {
        try {
            posFile.writeText(cursor.toString())
        } catch (e: Exception) {
            LogUtil.warning(null, "ПАКЕТНЫЙ БАТЧ", "Не удалось сохранить курсор: ${e.message}")
        }
    }

    /**
     * Обработка одного URI. Все [Result] имеют смысл только для одиночного режима —
     * в пакетном используется сам факт [UriOutcome.Finished]/[UriOutcome.Retry].
     */
    private suspend fun processUri(
        imageUri: Uri,
        baseAttempt: Int,
        state: UriRunState
    ): UriOutcome {
        var isLockOwner = false
        var isExecutionGateOwner = false
        try {
            // Durable enqueue не владеет process-local lock. Владелец определяется
            // только фактическим Worker, включая legacy WorkSpec.
            val addedToProcessing = uriProcessingTracker.addProcessingUriSafe(imageUri, "ImageCompressionWorker")

            isLockOwner = addedToProcessing
            if (!addedToProcessing) {
                LogUtil.processDebug("URI уже обрабатывается другим потоком, пропускаем Worker: $imageUri")
                // Результат за этот URI даёт владелец lock; батч получает SKIPPED, а не ждёт таймаут
                reportBatchOutcome(CompressionBatchTracker.Status.SKIPPED, imageUri, state)
                return UriOutcome.Finished(Result.success()) // success чтобы не блокировать цепочку WorkManager
            }

            // Существование, pending и остальные метаданные — одним запросом MediaStore
            val preGateSnapshot = try {
                MediaItemSnapshot.query(appContext, imageUri)
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (e: Exception) {
                LogUtil.error(imageUri, "Ранняя проверка", "Ошибка при проверке существования", e)
                reportBatchOutcome(CompressionBatchTracker.Status.FAILED, imageUri, state)
                return UriOutcome.Finished(Result.failure())
            }
            state.snapshotDisplayName = preGateSnapshot?.displayName
            val exists = preGateSnapshot?.exists == true

            // Если URI помечен как недоступный, проверяем его повторно перед выходом
            if (uriProcessingTracker.isUriUnavailable(imageUri)) {
                if (exists && !UriUtil.isPendingEffective(appContext, preGateSnapshot!!)) {
                    uriProcessingTracker.removeUnavailable(imageUri)
                } else {
                    reportBatchOutcome(CompressionBatchTracker.Status.FAILED, imageUri, state)
                    return UriOutcome.Finished(Result.failure())
                }
            }

            // Ранняя проверка существования файла перед любыми операциями
            if (!exists) {
                LogUtil.warning(imageUri, "Ранняя проверка", "Файл не существует")
                uriProcessingTracker.markUriUnavailable(imageUri)
                reportBatchOutcome(CompressionBatchTracker.Status.FAILED, imageUri, state)
                return UriOutcome.Finished(Result.failure())
            }

            // Дешёвую проверку pending выполняем до gate, чтобы один пишущийся
            // файл не удерживал тяжёлую фазу соседних URI.
            if (UriUtil.isPendingEffective(appContext, preGateSnapshot!!)) {
                LogUtil.skipImage(imageUri, "Файл находится в процессе записи, планирую retry")
                return UriOutcome.Retry("pending before execution gate", null)
            }

            // Один permit на тяжёлую фазу. Не меняем глобальный executor WorkManager.
            executionGate.acquire()
            isExecutionGateOwner = true

            // Повторная проверка после входа в gate закрывает race legacy/v2
            // и изменения EXIF между discovery и фактическим запуском.
            // Свежий снимок и одно чтение EXIF: маркер идёт в проверку, теги — в сжатие.
            val gatedSnapshot = MediaItemSnapshot.query(appContext, imageUri)
            gatedSnapshot?.displayName?.let { state.snapshotDisplayName = it }
            val sourceExif = ExifUtil.readSourceExif(appContext, imageUri, gatedSnapshot)
            val gatedProcessingCheck = imageProcessingChecker.isProcessingRequired(
                imageUri,
                forceProcess = true,
                snapshot = gatedSnapshot,
                precomputedMarker = sourceExif?.marker
            )
            // Повтор постановки (retry, kill, повторный ручной батч) не должен давать
            // вторую копию: все «уже обработано / слишком мало» причины останавливают работу
            if (!gatedProcessingCheck.processingRequired && gatedProcessingCheck.reason in ALREADY_HANDLED_REASONS) {
                LogUtil.processDebug("Пропуск $imageUri: ${gatedProcessingCheck.reason}")
                // Гарантия дат для новых мелких файлов: observer/Job/Share не фильтруют
                // по размеру, а скан-водяной знак уже позади бэклога — этот хук
                // единственная точка, где мелкий файл без дат получит их автоматически.
                // HEIC остаётся без дат (ExifInterface не сохраняет HEIF) — задокументированное
                // ограничение. Best-effort: сбой записи не меняет исход работы.
                if (gatedProcessingCheck.reason == ImageProcessingChecker.ProcessingSkipReason.ALREADY_SMALL) {
                    writeDatesForSmallFile(imageUri, gatedSnapshot, sourceExif?.data)
                }
                updateForegroundForMode("🖼️ ${appContext.getString(R.string.notification_skipping_compressed)}")
                reportBatchOutcome(CompressionBatchTracker.Status.SKIPPED, imageUri, state)
                state.markRecentlyProcessed = true
                return UriOutcome.Finished(Result.success())
            }

            // Для batch-обработки используем тихий режим для предотвращения спама уведомлений
            updateForegroundForMode("🔧 ${appContext.getString(R.string.notification_compression_in_progress)}")

            val outcome = compressImage(
                imageUri,
                CompressImageUseCase.Params(compressionQuality, maxResolution),
                snapshot = gatedSnapshot,
                preloadedExif = sourceExif?.data
            )
            // Тяжёлая фаза закончена: уведомления и статистика не должны держать permit соседних URI
            executionGate.release()
            isExecutionGateOwner = false
            return handleOutcome(outcome, imageUri, state)
        } catch (e: TimeoutCancellationException) {
            LogUtil.warning(imageUri, "Сжатие", "Превышен лимит времени, планирую retry")
            return UriOutcome.Retry("timeout", e)
        } catch (e: OutOfMemoryError) {
            // Голый OOM — не Exception, мимо catch ниже он бы не дошёл до отчёта батча
            LogUtil.error(imageUri, "Сжатие", "OutOfMemoryError", e)
            return UriOutcome.Retry("OutOfMemoryError", e, MAX_OOM_ATTEMPTS)
        } catch (e: Exception) {
            LogUtil.error(imageUri, "Сжатие", "Ошибка при сжатии изображения", e)

            // OOM может быть следствием давления на heap от других компонентов
            // процесса (Coil, UI): одна повторная попытка, а не весь transient-бюджет.
            if (e is CompressionException.OutOfMemory) {
                return UriOutcome.Retry("OutOfMemory: ${e.message}", e, MAX_OOM_ATTEMPTS)
            }

            // Все transient-ветки используют единый bounded retry.
            val isTransient = e is java.io.IOException ||
                e is PendingItemException ||
                e is RecoverableSecurityException ||
                e is CompressionException.InsufficientMemory ||
                e is ForegroundServiceStartNotAllowedException ||
                e is SecurityException ||
                (e is IllegalStateException && e.message?.contains("foreground", ignoreCase = true) == true)
            if (isTransient) {
                return UriOutcome.Retry("${e.javaClass.simpleName}: ${e.message}", e)
            }

            reportBatchOutcome(CompressionBatchTracker.Status.FAILED, imageUri, state)
            updateForegroundAfterReport("❌ ${appContext.getString(R.string.notification_compression_failed)}")
            return UriOutcome.Finished(Result.failure())
        } finally {
            if (isExecutionGateOwner) executionGate.release()
            if (isLockOwner) {
                // Снятие lock не должно прерываться отменой: иначе URI до stale-порога (30 мин) игнорируется
                withContext(NonCancellable) {
                    uriProcessingTracker.removeProcessingUriSafe(imageUri)
                }
                if (state.markRecentlyProcessed) {
                    uriProcessingTracker.addRecentlyProcessedUri(imageUri)
                }
            }
        }
    }

    /**
     * Переводит результат сжатия в итог попытки, foreground-статус и уведомления.
     */
    private suspend fun handleOutcome(outcome: CompressImageUseCase.Outcome, imageUri: Uri, state: UriRunState): UriOutcome {
        when (outcome) {
            is CompressImageUseCase.Outcome.Compressed -> {
                outcome.dailyStats?.let { NotificationUtil.updateBackgroundServiceNotification(appContext, it) }
                sendCompressionStatusNotification(
                    imageUri, state,
                    outcome.fileName, outcome.originalSize, outcome.compressedSize, outcome.sizeReduction, false
                )
                updateForegroundAfterReport("✅ ${appContext.getString(R.string.notification_compression_completed)}")
            }
            is CompressImageUseCase.Outcome.CompressedOriginalKept -> {
                outcome.dailyStats?.let { NotificationUtil.updateBackgroundServiceNotification(appContext, it) }
                NotificationUtil.showErrorNotification(
                    context = appContext,
                    title = "Ошибка удаления оригинала",
                    message = "Сжатый файл сохранён, но не удалось удалить оригинал. Возможен дубликат."
                )
                reportBatchOutcome(CompressionBatchTracker.Status.COMPRESSED, imageUri, state)
                updateForegroundAfterReport("⚠️ Ошибка удаления оригинала")
            }
            is CompressImageUseCase.Outcome.SkippedInefficient -> {
                updateForegroundAfterReport("📉 ${appContext.getString(R.string.notification_skipping_inefficient)}")
                sendCompressionStatusNotification(
                    imageUri, state,
                    outcome.fileName, outcome.originalSize, outcome.estimatedCompressedSize, outcome.estimatedReduction, true
                )
            }
            CompressImageUseCase.Outcome.SkippedInvalidSize -> {
                reportBatchOutcome(CompressionBatchTracker.Status.SKIPPED, imageUri, state)
                updateForegroundAfterReport("📏 ${appContext.getString(R.string.notification_skipping_invalid_size)}")
            }
            is CompressImageUseCase.Outcome.Failed -> {
                reportBatchOutcome(CompressionBatchTracker.Status.FAILED, imageUri, state)
                outcome.saveFailure?.let { notifySaveFailure(it) }
                updateForegroundAfterReport("❌ ${appContext.getString(R.string.notification_compression_failed)}")
                return UriOutcome.Finished(Result.failure())
            }
        }
        state.markRecentlyProcessed = true
        return UriOutcome.Finished(Result.success())
    }

    /**
     * Сообщает финальный исход ручного батча для исходов без размеров
     * (пропуск/ошибка): без этого батч не набирает expectedCount и UI не получает итог.
     * Не вызывается при retry — отчитается следующая попытка.
     */
    private fun reportBatchOutcome(status: CompressionBatchTracker.Status, uri: Uri?, state: UriRunState) {
        if (state.batchId.isNullOrEmpty() || state.batchOutcomeReported) return
        state.batchOutcomeReported = true
        val fileName = state.snapshotDisplayName ?: uri?.let {
            try {
                UriUtil.getFileNameFromUri(appContext, it)
            } catch (_: Exception) {
                null
            } ?: it.lastPathSegment
        } ?: "unknown"
        compressionBatchTracker.addResult(
            batchId = state.batchId,
            fileName = fileName,
            originalSize = 0L,
            compressedSize = 0L,
            sizeReduction = 0f,
            skipped = status != CompressionBatchTracker.Status.COMPRESSED,
            status = status
        )
    }

    /**
     * Создает информацию для foreground сервиса
     */
    private fun createForegroundInfo(notificationTitle: String): ForegroundInfo {
        return NotificationUtil.createForegroundInfo(
            context = appContext,
            notificationTitle = notificationTitle,
            notificationId = Constants.NOTIFICATION_ID_COMPRESSION
        )
    }

    /**
     * Обновляет foreground-уведомление в зависимости от режима обработки.
     *
     * Foreground и заметное уведомление с [singleModeText] — только для одиночных ручных работ;
     * автоматические и ручной батч идут без setForeground (см. [shouldShowForeground]).
     */
    private suspend fun updateForegroundForMode(singleModeText: String) {
        if (shouldShowForeground(workOrigin, batchId)) {
            setForeground(createForegroundInfo(singleModeText))
        }
    }

    /**
     * Дописывает `DateTime` + `DateTimeDigitized` из mtime в мелкий файл (ALREADY_SMALL)
     * без дат, не-HEIC. Best-effort: любой сбой только логируется — исход работы
     * (SKIPPED/success) не меняется, retry-пути для мелких файлов нет. Воркер уже под
     * gate и URI-lock; [ExifUtil.writeMissingDates] перепроверяет даты на свежем
     * дескрипторе, восстанавливает mtime и инвалидирует кэши — хук идемпотентен.
     */
    private suspend fun writeDatesForSmallFile(
        uri: Uri,
        snapshot: MediaItemSnapshot?,
        sourceExifData: Map<String, Any>?
    ) {
        try {
            val isHeic = snapshot?.mimeType?.let { UriUtil.isHeicMimeType(it) } ?: false
            if (isHeic || ExifUtil.hasAnyDateTag(sourceExifData)) return
            val dateSourceMs = snapshot?.dateModifiedMs?.takeIf { it > 0L }
                ?: UriUtil.getFileLastModified(appContext, uri)
            val written = ExifUtil.writeMissingDates(
                appContext, uri, dateSourceMs, includeDateTimeOriginal = false
            )
            if (written) {
                LogUtil.processInfo("Дописаны даты в мелкий файл без сжатия: $uri")
            }
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            LogUtil.warning(uri, "Даты мелкого файла", "Не удалось дописать даты: ${e.message}")
        }
    }

    /**
     * Foreground-статус после того, как исход уже записан в батч. Сбой здесь не должен
     * давать retry: повторная попытка увидит маркер и отчитает тот же файл второй раз.
     */
    private suspend fun updateForegroundAfterReport(singleModeText: String) {
        try {
            updateForegroundForMode(singleModeText)
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            LogUtil.warning(null, "Сжатие", "Не удалось обновить уведомление после результата: ${e.message}")
        }
    }

    /**
     * Показывает уведомление о завершении или пропуске сжатия с информацией о результате
     */
    private fun sendCompressionStatusNotification(
        uri: Uri,
        state: UriRunState,
        fileName: String,
        originalSize: Long,
        compressedSize: Long,
        sizeReduction: Float,
        skipped: Boolean,
        skipReason: String? = null
    ) {
        try {
            // Если есть batch ID, добавляем результат в батч-трекер вместо показа индивидуального Toast
            if (!state.batchId.isNullOrEmpty()) {
                if (!state.batchOutcomeReported) {
                    state.batchOutcomeReported = true
                    compressionBatchTracker.addResult(
                        batchId = state.batchId,
                        fileName = fileName,
                        originalSize = originalSize,
                        compressedSize = compressedSize,
                        sizeReduction = sizeReduction,
                        skipped = skipped,
                        skipReason = skipReason
                    )
                }
            } else {
                // Задачи без batch ID (автосжатие): индивидуальный результат
                compressionEvents.emit(
                    CompressionEvents.Event.Result(
                        uri = uri,
                        fileName = fileName,
                        originalSize = originalSize,
                        compressedSize = compressedSize,
                        sizeReduction = sizeReduction,
                        skipped = skipped
                    )
                )
                NotificationUtil.showCompressionResultNotification(
                    context = appContext,
                    fileName = fileName,
                    originalSize = originalSize,
                    compressedSize = compressedSize,
                    sizeReduction = sizeReduction,
                    skipped = skipped
                )
            }

            // Для задач с batch ID уведомления будут показаны через CompressionBatchTracker
        } catch (e: Exception) {
            LogUtil.error(Uri.EMPTY, "Отправка уведомления", "Критическая ошибка при отправке уведомления: ${e.message}", e)
            // Fallback: показываем error notification
            NotificationUtil.showErrorNotification(
                context = appContext,
                title = "Ошибка уведомления",
                message = "Не удалось отправить уведомление. Проверьте настройки."
            )
        }
    }

    /**
     * Сообщает пользователю о сбоях сохранения, требующих его внимания.
     */
    private fun notifySaveFailure(reason: MediaStoreUtil.SaveFailure) {
        val message = when (reason) {
            MediaStoreUtil.SaveFailure.CORRUPTED_OUTPUT ->
                "Сжатый файл был повреждён и удалён"
            MediaStoreUtil.SaveFailure.ROLLBACK_FAILED ->
                "Не удалось восстановить оригинал. Копия сохранена и будет восстановлена при следующем запуске приложения."
            MediaStoreUtil.SaveFailure.OTHER -> return
        }
        NotificationUtil.showErrorNotification(appContext, "Ошибка сохранения", message)
    }
}
