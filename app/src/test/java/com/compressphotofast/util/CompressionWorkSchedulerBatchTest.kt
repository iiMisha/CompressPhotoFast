package com.compressphotofast.util

import android.content.Context
import android.net.Uri
import androidx.test.core.app.ApplicationProvider
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequest
import androidx.work.WorkManager
import com.compressphotofast.data.SettingsManager
import com.compressphotofast.data.UriProcessingTracker
import com.compressphotofast.domain.CompressionWorkScheduler
import com.compressphotofast.test.TestApplication
import io.mockk.every
import io.mockk.verify
import io.mockk.mockk
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File

/** Пакетная постановка ручного батча: один список URI и одна работа WorkManager. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [29], application = TestApplication::class)
class CompressionWorkSchedulerBatchTest {

    private val context: Context = ApplicationProvider.getApplicationContext()

    @Before
    fun setUp() {
        SettingsManager.getInstance(context).setAutoCompression(true)
    }

    private fun scheduler(workManager: WorkManager, tracker: UriProcessingTracker) =
        CompressionWorkScheduler(
            context, workManager, SettingsManager.getInstance(context), tracker
        )

    @Test
    fun `батч ставит одну работу со списком URI`() = runBlocking {
        val workManager = WorkManager.getInstance(context)
        val tracker = UriProcessingTracker.getInstance(context)
        val batch = scheduler(workManager, tracker)
        val uris = (1..3).map { Uri.parse("content://media/external/images/media/$it") }

        val enqueued = batch.enqueueBatch(uris, "batch_1")

        assertEquals(3, enqueued)
        val listFile = batch.batchListFile(context, "batch_1")
        assertTrue(listFile.exists())
        assertEquals(3, listFile.readLines().filter { it.isNotBlank() }.size)

        val infos = workManager.getWorkInfosForUniqueWork(batch.batchWorkName("batch_1")).get()
        assertEquals(1, infos.size)
        assertTrue(infos[0].tags.contains(Constants.WORK_TAG_COMPRESSION))
        // per-URI работ больше не ставится
        assertEquals(
            0,
            workManager.getWorkInfosByTag("${Constants.WORK_TAG_COMPRESSION}_${CompressionWorkScheduler.digest(uris[0])}").get().size
        )
    }

    @Test
    fun `URI под process-local lock пропускается и не попадает в список`() = runBlocking {
        val workManager = mockk<WorkManager>(relaxed = true)
        // await() у Operation идёт через result-future: слушатель должен выполниться сразу,
        // иначе relaxed-мок зависает навсегда
        val immediateFuture = mockk<com.google.common.util.concurrent.ListenableFuture<androidx.work.Operation.State.SUCCESS>> {
            every { isDone } returns true
            every { isCancelled } returns false
            every { get() } returns mockk()
            every { get(any(), any()) } returns mockk()
            every { cancel(any()) } returns true
            every { addListener(any<Runnable>(), any()) } answers { firstArg<Runnable>().run() }
        }
        val operation = mockk<androidx.work.Operation> {
            every { result } returns immediateFuture
        }
        every {
            workManager.enqueueUniqueWork(any<String>(), any<ExistingWorkPolicy>(), any<OneTimeWorkRequest>())
        } returns operation
        val tracker = UriProcessingTracker.getInstance(context)
        val locked = Uri.parse("content://media/external/images/media/77")
        tracker.addProcessingUriSafe(locked, "test")
        try {
            val uris = listOf(
                Uri.parse("content://media/external/images/media/78"),
                locked
            )

            val enqueued = scheduler(workManager, tracker).enqueueBatch(uris, "batch_2")

            assertEquals(1, enqueued)
            verify(exactly = 1) {
                workManager.enqueueUniqueWork(any<String>(), any<ExistingWorkPolicy>(), any<OneTimeWorkRequest>())
            }
            val listFile = scheduler(workManager, tracker).batchListFile(context, "batch_2")
            assertEquals(listOf(uris[0].toString()), listFile.readLines().filter { it.isNotBlank() })
        } finally {
            tracker.removeProcessingUriSafe(locked)
        }
    }

    @Test
    fun `повторные URI дедуплицируются по digest`() = runBlocking {
        val workManager = WorkManager.getInstance(context)
        val tracker = UriProcessingTracker.getInstance(context)
        val batch = scheduler(workManager, tracker)
        val uri = Uri.parse("content://media/external/images/media/80")
        val sameKey = Uri.parse("content://media/external_primary/images/media/80")

        val enqueued = batch.enqueueBatch(listOf(uri, sameKey), "batch_4")

        assertEquals(1, enqueued)
        assertEquals(
            1,
            batch.batchListFile(context, "batch_4").readLines().filter { it.isNotBlank() }.size
        )
    }

    @Test
    fun `enqueueRetryUris ставит одиночные работы с batchId`() = runBlocking {
        val workManager = WorkManager.getInstance(context)
        val tracker = UriProcessingTracker.getInstance(context)
        val batch = scheduler(workManager, tracker)
        val uri = Uri.parse("content://media/external/images/media/81")

        val enqueued = batch.enqueueRetryUris(listOf(uri), "batch_5", 70, 0, 123L)

        assertEquals(1, enqueued)
        val infos = workManager.getWorkInfosForUniqueWork(batch.finalName(uri)).get()
        assertEquals(1, infos.size)
        assertTrue(infos[0].tags.contains(Constants.WORK_TAG_COMPRESSION))
    }

    @Test
    fun `повторный батч с тем же именем перезаписывает stale-список`() = runBlocking {
        val workManager = WorkManager.getInstance(context)
        val tracker = UriProcessingTracker.getInstance(context)
        val batch = scheduler(workManager, tracker)
        val listFile = batch.batchListFile(context, "batch_7")
        listFile.parentFile?.mkdirs()
        listFile.writeText("content://stale/1\ncontent://stale/2\n")
        File(listFile.absolutePath + ".pos").writeText("2")

        val uri = Uri.parse("content://media/external/images/media/82")
        val enqueued = batch.enqueueBatch(listOf(uri), "batch_7")

        assertEquals(1, enqueued)
        assertEquals(listOf(uri.toString()), listFile.readLines().filter { it.isNotBlank() })
    }
}
