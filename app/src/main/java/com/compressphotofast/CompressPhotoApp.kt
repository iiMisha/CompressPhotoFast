package com.compressphotofast

import android.app.Application
import android.app.ActivityManager
import android.app.ApplicationExitInfo
import android.os.Build
import androidx.hilt.work.HiltWorkerFactory
import androidx.work.Configuration
import androidx.work.WorkManager
import com.compressphotofast.platform.NotificationUtil
import com.compressphotofast.util.LogUtil
import com.compressphotofast.data.TempFilesCleaner
import com.compressphotofast.data.MediaStoreUtil
import com.compressphotofast.data.BackupRecoveryHelper
import com.compressphotofast.data.OptimizedCacheUtil
import com.compressphotofast.data.SettingsManager
import com.compressphotofast.data.UriProcessingTracker
import com.compressphotofast.domain.CompressionWorkScheduler
import com.compressphotofast.service.MonitoringController
import com.compressphotofast.worker.GalleryReconciliationWorker
import com.compressphotofast.debug.DebugLogTools
import com.compressphotofast.di.ApplicationScope
import dagger.hilt.android.HiltAndroidApp
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import timber.log.Timber
import javax.inject.Inject
import java.util.concurrent.Executors

/**
 * Основной класс приложения, отвечающий за инициализацию компонентов.
 */
@HiltAndroidApp
class CompressPhotoApp : Application(), Configuration.Provider {

    @Inject
    lateinit var workerFactory: HiltWorkerFactory

    @Inject
    lateinit var settingsManager: SettingsManager

    @Inject
    @ApplicationScope
    lateinit var appScope: CoroutineScope

    override fun onCreate() {
        super.onCreate()

        // Настройка логирования
        // В релизе дерево не сажаем: Timber без деревьев — no-op, а вызовы
        // LogUtil вырезаются R8 (-assumenosideeffects в proguard-rules.pro)
        // Файловый журнал и отправка на сервер логов — только в debug (см. app/src/debug)
        if (BuildConfig.DEBUG) {
            Timber.plant(Timber.DebugTree())
            DebugLogTools.init(this)
        }

        // Каналы уведомлений (Android 8.0+) — несколько binder-вызовов, не на main.
        // Каждый путь показа уведомления сам вызывает createDefaultNotificationChannel
        appScope.launch(Dispatchers.IO) {
            NotificationUtil.createDefaultNotificationChannel(applicationContext)
        }

        // Инициализация WorkManager с конфигурацией
        // Проверяем, что WorkManager еще не инициализирован (например, в тестах)
        try {
            WorkManager.initialize(
                applicationContext,
                workManagerConfiguration
            )
        } catch (e: IllegalStateException) {
            // WorkManager уже инициализирован (например, в тестах с WorkManagerTestInitHelper)
            // Игнорируем ошибку и продолжаем
            Timber.w("WorkManager already initialized, skipping initialization")
        }

        logPreviousExitForDebug()

        // Одноразовая миграция: очередь per-URI работ (в т.ч. 17 тыс. ручного батча)
        // деградирует БД WorkManager — при первом старте новой версии отменяется
        // целиком; потерянные отложенные auto-работы догоняет HISTORY-скан.
        purgeLegacyBatchQueueOnce()

        // Холодный старт может быть вызван WorkManager/JobScheduler после LMK
        // (в т.ч. самим periodic reconciliation); лимит HISTORY (12 ч) проверяет schedule.
        // Сначала обеспечиваем Job, затем best-effort пробуем вернуть FGS.
        if (settingsManager.isAutoCompressionEnabled()) {
            GalleryReconciliationWorker.schedule(applicationContext, catchUp = true)
            MonitoringController.startMonitoring(applicationContext)
        }

        // Очистка и восстановление после непредвиденного закрытия приложения
        // (kill, OOM, crash, перезагрузка). Запускается при каждом холодном старте,
        // независимо от того, включено ли автосжатие (foreground-сервис может не работать).
        performPostCrashCleanup()
    }

    /**
     * Одноразовая отмена старой очереди работ сжатия (см. [CompressionWorkScheduler.purgeLegacyBatchQueue]).
     * Отметка HISTORY-скана сбрасывается, чтобы catch-up (ставится после очистки) нашёл
     * файлы, чьи отложенные auto-работы были отменены. Повторный вход исключает флаг.
     */
    private fun purgeLegacyBatchQueueOnce() {
        if (settingsManager.isLegacyBatchQueuePurged()) return
        appScope.launch(Dispatchers.IO) {
            val scheduler = CompressionWorkScheduler(
                applicationContext,
                WorkManager.getInstance(applicationContext),
                settingsManager,
                UriProcessingTracker.getInstance(applicationContext)
            )
            val purged = scheduler.purgeLegacyBatchQueue()
            if (purged) {
                settingsManager.setLegacyBatchQueuePurged(true)
                settingsManager.setLastHistoryScanTimestamp(0L)
                GalleryReconciliationWorker.schedule(applicationContext, catchUp = true)
            }
        }
    }

    /**
     * Запускает фоновую очистку orphan temp-файлов, stale IS_PENDING записей MediaStore
     * и восстановление повреждённых файлов из orphan backup'ов.
     *
     * Ранее эти операции выполнялись только из [BackgroundMonitoringService], что
     * оставляло окно уязвимости при выключенном автосжатии: orphan `exif_backup_*` /
     * `replace_backup_*` файлы копились в cacheDir бесконечно, а stale pending-записи
     * засоряли MediaStore. Теперь очистка гарантированно выполняется при холодном старте.
     */
    private fun performPostCrashCleanup() {
        val processStartMs = System.currentTimeMillis()
        // Порядок важен: восстановление из backup'ов строго ДО очистки временных
        // файлов, иначе cleaner мог бы удалить backup, нужный для восстановления.
        appScope.launch(Dispatchers.IO) {
            try {
                MediaStoreUtil.cleanupStalePendingEntries(applicationContext)
            } catch (e: Exception) {
                LogUtil.errorWithException("APP_STALE_PENDING_CLEANUP", e)
            }
            try {
                BackupRecoveryHelper.recoverPendingBackups(applicationContext, processStartMs)
            } catch (e: Exception) {
                LogUtil.errorWithException("APP_BACKUP_RECOVERY", e)
            }
            try {
                TempFilesCleaner.cleanupTempFiles(applicationContext)
            } catch (e: Exception) {
                LogUtil.errorWithException("APP_POST_CRASH_CLEANUP", e)
            }
        }
    }

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        if (level >= TRIM_MEMORY_RUNNING_LOW) {
            OptimizedCacheUtil.evictAll()
        }
    }

    /** Диагностика последнего завершения процесса только в debug-сборке. */
    private fun logPreviousExitForDebug() {
        if (!BuildConfig.DEBUG || Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return
        try {
            val activityManager = getSystemService(ActivityManager::class.java)
            val exit = activityManager.getHistoricalProcessExitReasons(packageName, 0, 1)
                .firstOrNull() ?: return
            LogUtil.processDebug(
                "ApplicationExitInfo: reason=${exit.reason}(${exitReasonName(exit.reason)}), timestamp=${exit.timestamp}, " +
                    "pss=${exit.pss}KB, rss=${exit.rss}KB"
            )
        } catch (e: Exception) {
            LogUtil.warning(null, "CompressPhotoApp", "Не удалось прочитать ApplicationExitInfo: ${e.message}")
        }
    }

    private fun exitReasonName(reason: Int): String = when (reason) {
        ApplicationExitInfo.REASON_LOW_MEMORY -> "LOW_MEMORY"
        ApplicationExitInfo.REASON_CRASH -> "CRASH"
        ApplicationExitInfo.REASON_ANR -> "ANR"
        ApplicationExitInfo.REASON_USER_REQUESTED -> "USER_REQUESTED"
        ApplicationExitInfo.REASON_INITIALIZATION_FAILURE -> "INITIALIZATION_FAILURE"
        ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE -> "EXCESSIVE_RESOURCE_USAGE"
        ApplicationExitInfo.REASON_DEPENDENCY_DIED -> "DEPENDENCY_DIED"
        else -> "OTHER"
    }

    /**
     * Конфигурация для WorkManager с поддержкой Hilt.
     * Создаётся один раз: иначе каждое обращение порождало бы новые пулы потоков.
     */
    override val workManagerConfiguration: Configuration by lazy {
        Configuration.Builder()
            .setWorkerFactory(workerFactory)
            .setMinimumLoggingLevel(android.util.Log.INFO)
            .setDefaultProcessName("com.compressphotofast")
            .setExecutor(Executors.newFixedThreadPool(2))
            .setTaskExecutor(Executors.newFixedThreadPool(2))
            .setSchedulingExceptionHandler { e -> handleSchedulingFailure(e) }
            .build()
    }

    /**
     * Лимит JobScheduler (150 заданий) исчерпан «осиротевшими» заданиями WorkManager:
     * без обработчика исключение в ForceStopRunnable роняет процесс на каждом старте.
     * Снимаем все задания SystemJobService; флаг needsReschedule остаётся, и WorkManager
     * перепланирует работы из своей БД при следующем старте процесса.
     */
    private fun handleSchedulingFailure(e: Throwable) {
        LogUtil.errorWithException("APP_WM_SCHEDULING", e as? Exception ?: Exception(e))
        try {
            val scheduler = getSystemService(android.app.job.JobScheduler::class.java)
            val wmService = "androidx.work.impl.background.systemjob.SystemJobService"
            scheduler.allPendingJobs
                .filter { it.service.className == wmService }
                .forEach { scheduler.cancel(it.id) }
        } catch (ex: Exception) {
            LogUtil.errorWithException("APP_WM_JOB_CLEANUP", ex)
        }
    }
}
