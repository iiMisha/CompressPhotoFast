package com.compressphotofast.domain

import android.content.Context
import android.net.Uri
import androidx.work.BackoffPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequest
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.WorkInfo
import androidx.work.WorkManager
import androidx.work.await
import androidx.work.workDataOf
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withContext
import com.compressphotofast.worker.ImageCompressionWorker
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.TimeUnit
import javax.inject.Inject
import javax.inject.Singleton
import dagger.hilt.android.qualifiers.ApplicationContext
import com.compressphotofast.data.SettingsManager
import com.compressphotofast.data.UriProcessingTracker
import com.compressphotofast.util.Constants
import com.compressphotofast.util.LogUtil

enum class CompressionEnqueueResult {
    DURABLY_ACCEPTED,
    NOT_REQUIRED,
    /** Работа URI уже выполняется чужим батчем или авто-работой: её результат этому батчу не придёт */
    ALREADY_RUNNING,
    RETRYABLE_FAILURE
}

enum class CompressionOrigin { AUTO, MANUAL }

/** Постановка независимых durable работ для одного URI. */
@Singleton
class CompressionWorkScheduler @Inject constructor(
    @ApplicationContext private val context: Context,
    private val workManager: WorkManager,
    private val settingsManager: SettingsManager,
    private val uriProcessingTracker: UriProcessingTracker
) {
    suspend fun enqueue(
        uri: Uri,
        forceProcess: Boolean = false,
        batchId: String? = null,
        origin: CompressionOrigin = if (forceProcess) CompressionOrigin.MANUAL else CompressionOrigin.AUTO,
        discoveredAt: Long = System.currentTimeMillis()
    ): CompressionEnqueueResult {
        if (!forceProcess && !settingsManager.isAutoCompressionEnabled()) {
            return CompressionEnqueueResult.NOT_REQUIRED
        }

        return try {
            val quality = settingsManager.getCompressionQuality()
            val maxResolution = settingsManager.getMaxResolution()
            val data = buildInputData(uri, quality, forceProcess, batchId, origin, discoveredAt, maxResolution)
            // Повторное обнаружение (observer и content-trigger) при ожидающей auto-работе:
            // KEEP всё равно её не заменит, поэтому лишний enqueue не делаем
            val alreadyQueued = !forceProcess && hasPendingFinalWork(uri)
            if (forceProcess) {
                // Settle-работы ставились до версии с одной работой на URI
                workManager.cancelUniqueWork(settleName(uri)).await()
                // Отложенная auto-работа того же URI заменяется, иначе ручной батч
                // ждал бы её задержку и не получил бы отчёт; выполняющуюся не трогаем
                val running = workManager.getWorkInfosForUniqueWorkFlow(finalName(uri)).first()
                    .any { it.state == WorkInfo.State.RUNNING }
                if (running) {
                    // KEEP не создаст работу с этим batchId: отчёта батч не дождётся
                    return CompressionEnqueueResult.ALREADY_RUNNING
                }
                workManager.enqueueUniqueWork(
                    finalName(uri), ExistingWorkPolicy.REPLACE, buildFinalWorkRequest(uri, data, expedited = true)
                ).await()
            } else if (!alreadyQueued) {
                // Одна отложенная работа вместо settle → final: задержка даёт файлу
                // «устояться», KEEP схлопывает повторные обнаружения
                workManager.enqueueUniqueWork(
                    finalName(uri), ExistingWorkPolicy.KEEP, buildFinalWorkRequest(uri, data, delayed = true)
                ).await()
            }
            if (alreadyQueued) {
                LogUtil.processDebug("Durable enqueue пропущен: работа уже в очереди, uri=$uri")
            } else {
                LogUtil.processDebug(
                    "Durable enqueue: source=${origin.name}, uri=$uri, digest=${digest(uri)}, " +
                        "discoveredAt=$discoveredAt, enqueuedAt=${System.currentTimeMillis()}"
                )
            }
            CompressionEnqueueResult.DURABLY_ACCEPTED
        } catch (e: Exception) {
            LogUtil.error(uri, "DURABLE_ENQUEUE", "Не удалось поставить работу", e)
            CompressionEnqueueResult.RETRYABLE_FAILURE
        }
    }

    /**
     * Ждёт ли URI своей работы: ENQUEUED/BLOCKED (отложенная auto-работа) или RUNNING.
     * Только в этих состояниях KEEP-enqueue не меняет работу, так что его можно пропустить.
     */
    private suspend fun hasPendingFinalWork(uri: Uri): Boolean =
        workManager.getWorkInfosForUniqueWorkFlow(finalName(uri)).first().any {
            it.state == WorkInfo.State.ENQUEUED ||
                it.state == WorkInfo.State.BLOCKED ||
                it.state == WorkInfo.State.RUNNING
        }

    /**
     * Пакетная постановка ручного батча: один список URI и одна работа WorkManager.
     * Тысячи per-URI работ деградируют БД WorkManager (каждая операция становится
     * O(n): 17 тыс. работ — секунды на постановку, но воркер стартует раз в минуты),
     * поэтому батч живёт одним WorkSpec, который идёт по файлу списка с курсором.
     * URI под process-local lock в батч не попадают — их отчёт даёт владелец lock.
     *
     * @return число URI, записанных в список (результат от них придёт в батч)
     */
    suspend fun enqueueBatch(uris: List<Uri>, batchId: String): Int = withContext(Dispatchers.IO) {
        if (uris.isEmpty()) return@withContext 0

        val quality = settingsManager.getCompressionQuality()
        val maxResolution = settingsManager.getMaxResolution()
        val discoveredAt = System.currentTimeMillis()

        val listFile = batchListFile(context, batchId)
        listFile.parentFile?.mkdirs()
        var written = 0
        var alreadyRunning = 0
        val seen = HashSet<String>()
        try {
            listFile.bufferedWriter().use { out ->
                for (uri in uris) {
                    if (uriProcessingTracker.isProcessing(uri)) {
                        alreadyRunning++
                        LogUtil.processDebug("URI $uri уже обрабатывается, не ждём его в батче $batchId")
                        continue
                    }
                    if (!seen.add(digest(uri))) continue
                    out.append(uri.toString()).append('\n')
                    written++
                }
            }
            if (written > 0) {
                // Свежий список: курсор прошлой жизни этого имени не наследуется
                File(listFile.absolutePath + ".pos").delete()
                val data = buildBatchInputData(batchId, listFile, quality, maxResolution, discoveredAt)
                workManager.enqueueUniqueWork(
                    batchWorkName(batchId), ExistingWorkPolicy.KEEP, buildBatchWorkRequest(data)
                ).await()
            } else {
                listFile.delete()
            }
        } catch (e: Exception) {
            listFile.delete()
            LogUtil.error(null, "ПАКЕТНАЯ ПОСТАНОВКА", "Не удалось поставить батч $batchId", e)
            return@withContext 0
        }
        LogUtil.processInfo(
            "Пакетная постановка батча $batchId: принято $written из ${uris.size}, " +
                "уже обрабатывается $alreadyRunning"
        )
        written
    }

    /**
     * Проблемные URI пакетной работы уходят в одиночные работы с тем же [batchId]:
     * retry-семантика (backoff, bounded попытки) остаётся прежней, отчёт в батч
     * делает одиночная работа. Очередь остаётся короткой — только проблемные URI.
     * Выполняющуюся работу URI не трогаем: её отчёт уйдёт владельцу.
     */
    suspend fun enqueueRetryUris(
        uris: List<Uri>,
        batchId: String,
        quality: Int,
        maxResolution: Int,
        discoveredAt: Long
    ): Int = withContext(Dispatchers.IO) {
        var accepted = 0
        for (uri in uris) {
            try {
                val running = workManager.getWorkInfosForUniqueWorkFlow(finalName(uri)).first()
                    .any { it.state == WorkInfo.State.RUNNING }
                if (running || uriProcessingTracker.isProcessing(uri)) continue
                val data = buildInputData(
                    uri, quality, forceProcess = true, batchId = batchId,
                    origin = CompressionOrigin.MANUAL, discoveredAt = discoveredAt,
                    maxResolution = maxResolution
                )
                workManager.enqueueUniqueWork(
                    finalName(uri), ExistingWorkPolicy.REPLACE,
                    buildFinalWorkRequest(uri, data, expedited = true)
                ).await()
                accepted++
            } catch (e: Exception) {
                LogUtil.error(uri, "ПАКЕТНАЯ ПОСТАНОВКА", "Не удалось поставить retry-работу", e)
            }
        }
        if (uris.isNotEmpty()) {
            LogUtil.processInfo(
                "Retry-работы батча $batchId: принято $accepted из ${uris.size}"
            )
        }
        accepted
    }

    /**
     * Одноразовая миграция: очередь per-URI работ (включая 17 тыс. ручного батча
     * и отложенные auto-работы старой версии) отменяется целиком; отменённые
     * отложенные auto-работы заново находит HISTORY-catch-up после сброса отметки
     * в [com.compressphotofast.worker.GalleryReconciliationWorker.schedule].
     */
    suspend fun purgeLegacyBatchQueue(): Boolean = withContext(Dispatchers.IO) {
        try {
            workManager.cancelAllWorkByTag(Constants.WORK_TAG_COMPRESSION).await()
            workManager.pruneWork().await()
            LogUtil.processInfo("Одноразовая очистка старой очереди работ сжатия выполнена")
            true
        } catch (e: Exception) {
            LogUtil.error(null, "ОЧИСТКА ОЧЕРЕДИ", "Не удалось очистить старую очередь", e)
            false
        }
    }

    fun batchWorkName(batchId: String): String = "batch_$batchId"

    fun batchListFile(context: Context, batchId: String): File =
        File(File(context.filesDir, "batches"), "$batchId.uris")

    private fun buildBatchInputData(
        batchId: String,
        listFile: File,
        quality: Int,
        maxResolution: Int,
        discoveredAt: Long
    ) = workDataOf(
        Constants.WORK_BATCH_ID to batchId,
        Constants.WORK_BATCH_FILE to listFile.absolutePath,
        Constants.WORK_COMPRESSION_QUALITY to quality,
        Constants.WORK_MAX_RESOLUTION to maxResolution,
        Constants.WORK_ORIGIN to CompressionOrigin.MANUAL.name,
        Constants.WORK_DISCOVERED_AT to discoveredAt,
        Constants.WORK_ENQUEUED_AT to System.currentTimeMillis()
    )

    /** Дренаж legacy settle-работ ([com.compressphotofast.worker.ImageSettleWorker]). */
    suspend fun enqueueFinal(uri: Uri, inputData: androidx.work.Data, expedited: Boolean = false) {
        workManager.enqueueUniqueWork(finalName(uri), ExistingWorkPolicy.KEEP, buildFinalWorkRequest(uri, inputData, expedited)).await()
    }

    internal fun buildFinalWorkRequest(
        uri: Uri,
        inputData: androidx.work.Data,
        expedited: Boolean = false,
        delayed: Boolean = false
    ): OneTimeWorkRequest {
        val builder = OneTimeWorkRequestBuilder<ImageCompressionWorker>()
            .setInputData(inputData)
            .setBackoffCriteria(BackoffPolicy.LINEAR, 10, TimeUnit.SECONDS)
            .addTag(Constants.WORK_TAG_COMPRESSION)
            .addTag("image_compression_v2_${digest(uri)}")
        if (expedited) builder.setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
        if (delayed) builder.setInitialDelay(Constants.AUTO_COMPRESSION_INITIAL_DELAY_SECONDS, TimeUnit.SECONDS)
        return builder.build()
    }

    /** Работа пакетного батча: один WorkSpec на весь список URI, без per-URI тега. */
    internal fun buildBatchWorkRequest(inputData: androidx.work.Data): OneTimeWorkRequest =
        OneTimeWorkRequestBuilder<ImageCompressionWorker>()
            .setInputData(inputData)
            .setBackoffCriteria(BackoffPolicy.LINEAR, 10, TimeUnit.SECONDS)
            .addTag(Constants.WORK_TAG_COMPRESSION)
            .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
            .build()

    fun settleName(uri: Uri): String = "image_settle_v2_${digest(uri)}"

    fun finalName(uri: Uri): String = "image_compression_v2_${digest(uri)}"

    internal fun buildInputData(
        uri: Uri,
        quality: Int,
        forceProcess: Boolean,
        batchId: String?,
        origin: CompressionOrigin,
        discoveredAt: Long,
        maxResolution: Int = Constants.DEFAULT_MAX_RESOLUTION
    ) = workDataOf(
        Constants.WORK_INPUT_IMAGE_URI to uri.toString(),
        Constants.WORK_COMPRESSION_QUALITY to quality,
        Constants.WORK_MAX_RESOLUTION to maxResolution,
        Constants.WORK_ORIGIN to origin.name,
        Constants.WORK_DISCOVERED_AT to discoveredAt,
        Constants.WORK_ENQUEUED_AT to System.currentTimeMillis(),
        Constants.WORK_UNIQUE_DIGEST to digest(uri),
        *(if (batchId != null) arrayOf(Constants.WORK_BATCH_ID to batchId) else emptyArray())
    )

    companion object {
        private val HEX = "0123456789abcdef".toCharArray()

        /**
         * Имя работы по нормализованному ключу трекера: один файл, пришедший как
         * `external` и `external_primary`, получает одну unique work, а не две.
         */
        fun digest(uri: Uri): String {
            val bytes = MessageDigest.getInstance("SHA-256")
                .digest(UriProcessingTracker.keyOf(uri).toByteArray(Charsets.UTF_8))
            val out = CharArray(bytes.size * 2)
            bytes.forEachIndexed { i, b ->
                out[i * 2] = HEX[(b.toInt() shr 4) and 0xF]
                out[i * 2 + 1] = HEX[b.toInt() and 0xF]
            }
            return String(out)
        }
    }
}
