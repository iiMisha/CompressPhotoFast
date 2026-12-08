package com.compressphotofast.worker

import android.content.Context
import android.net.Uri
import androidx.test.core.app.ApplicationProvider
import androidx.work.ListenableWorker
import androidx.work.WorkerFactory
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import androidx.work.testing.TestListenableWorkerBuilder
import com.compressphotofast.data.MediaItemSnapshot
import com.compressphotofast.data.UriProcessingTracker
import com.compressphotofast.domain.CompressImageUseCase
import com.compressphotofast.domain.CompressionBatchTracker
import com.compressphotofast.domain.CompressionEvents
import com.compressphotofast.domain.CompressionExecutionGate
import com.compressphotofast.domain.CompressionWorkScheduler
import com.compressphotofast.domain.ImageProcessingChecker
import com.compressphotofast.test.TestApplication
import com.compressphotofast.util.Constants
import io.mockk.coEvery
import io.mockk.coVerify
import io.mockk.every
import io.mockk.mockk
import io.mockk.mockkObject
import io.mockk.unmockkObject
import io.mockk.verify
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

/**
 * Пакетный режим [ImageCompressionWorker]: один WorkSpec идёт по файлу списка URI
 * с курсором; transient-сбои уходят в одиночные retry-работы.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [29], application = TestApplication::class)
class ImageCompressionWorkerBatchTest {

    private val context: Context = ApplicationProvider.getApplicationContext()
    private val tracker = UriProcessingTracker.getInstance(context)
    private val batchTracker = mockk<CompressionBatchTracker>(relaxed = true)
    private val scheduler = mockk<CompressionWorkScheduler>()
    private val gate = CompressionExecutionGate()

    @Before
    fun setUp() {
        coEvery {
            scheduler.enqueueRetryUris(any(), any(), any(), any(), any())
        } answers { firstArg<List<Uri>>().size }
    }

    private val batchesDir get() = File(context.filesDir, "batches")

    private fun buildWorker(
        inputData: androidx.work.Data,
        checker: ImageProcessingChecker = mockk(relaxed = true)
    ): ImageCompressionWorker =
        TestListenableWorkerBuilder<ImageCompressionWorker>(context, inputData)
            .setWorkerFactory(object : WorkerFactory() {
                override fun createWorker(
                    appContext: Context,
                    workerClassName: String,
                    workerParameters: WorkerParameters
                ): ListenableWorker = ImageCompressionWorker(
                    appContext,
                    workerParameters,
                    tracker,
                    batchTracker,
                    gate,
                    checker,
                    mockk<CompressionEvents>(relaxed = true),
                    mockk<CompressImageUseCase>(relaxed = true),
                    scheduler
                )
            })
            .build()

    private fun batchInput(listFile: File, batchId: String) = workDataOf(
        Constants.WORK_BATCH_ID to batchId,
        Constants.WORK_BATCH_FILE to listFile.absolutePath,
        Constants.WORK_COMPRESSION_QUALITY to 70,
        Constants.WORK_MAX_RESOLUTION to 0,
        Constants.WORK_ORIGIN to "MANUAL",
        Constants.WORK_DISCOVERED_AT to 123L,
        Constants.WORK_ENQUEUED_AT to 124L
    )

    private fun writeList(batchId: String, uris: List<Uri>): File {
        batchesDir.mkdirs()
        val listFile = File(batchesDir, "$batchId.uris")
        listFile.writeText(uris.joinToString("\n") { it.toString() })
        return listFile
    }

    @Test
    fun `батч отчитывает каждый URI и удаляет файлы списка`() = runBlocking {
        val uris = (1..3).map { Uri.parse("content://media/external/images/media/$it") }
        val listFile = writeList("wb1", uris)

        val result = buildWorker(batchInput(listFile, "wb1")).doWork()

        assertEquals(ListenableWorker.Result.success(), result)
        // URI нет в MediaStore: ранние проверки дают FAILED без тяжёлой фазы
        verify(exactly = 3) { batchTracker.addResult(any(), any(), any(), any(), any(), any(), any(), CompressionBatchTracker.Status.FAILED) }
        assertFalse("список удалён после полного прохода", listFile.exists())
        assertFalse("курсор удалён после полного прохода", File(listFile.absolutePath + ".pos").exists())
        coVerifyNoRetryEnqueue()
    }

    @Test
    fun `курсор возобновляет проход с середины списка`() = runBlocking {
        val uris = (1..3).map { Uri.parse("content://media/external/images/media/${it + 10}") }
        val listFile = writeList("wb2", uris)
        File(listFile.absolutePath + ".pos").writeText("1")

        val result = buildWorker(batchInput(listFile, "wb2")).doWork()

        assertEquals(ListenableWorker.Result.success(), result)
        // обработаны только URI с позиции 1 (0-based): 2 шт., первый пропущен курсором
        verify(exactly = 2) { batchTracker.addResult(any(), any(), any(), any(), any(), any(), any(), CompressionBatchTracker.Status.FAILED) }
        assertFalse(listFile.exists())
    }

    @Test
    fun `transient-сбой уходит в retry-работу и не блокирует список`() = runBlocking {
        // IOException классифицируется как transient: URI ставится в одиночную
        // retry-работу (отчёт в батч даст она), проход по списку продолжается.
        // Существующие файлы имитируются моком снимка MediaStore.
        val snapshot = MediaItemSnapshot(
            uri = Uri.EMPTY, displayName = "a.jpg", relativePath = null,
            mimeType = "image/jpeg", size = 1000L, isPendingRaw = false,
            dateAddedSec = null, dateModifiedSec = null
        )
        mockkObject(MediaItemSnapshot.Companion)
        coEvery { MediaItemSnapshot.query(any(), any()) } answers {
            snapshot.copy(uri = secondArg())
        }
        val checker = mockk<ImageProcessingChecker>()
        coEvery { checker.isProcessingRequired(any(), any(), any(), any()) } throws java.io.IOException("test transient")
        val uris = listOf(
            Uri.parse("content://media/external/images/media/998"),
            Uri.parse("content://media/external/images/media/999")
        )
        val listFile = writeList("wb3", uris)
        try {
            val result = buildWorker(batchInput(listFile, "wb3"), checker).doWork()

            assertEquals(ListenableWorker.Result.success(), result)
            uris.forEach { uri ->
                coVerify(exactly = 1) {
                    scheduler.enqueueRetryUris(listOf(uri), "wb3", any(), any(), any())
                }
            }
            // retry-URI отчёта в батч при возврате из пакетной работы не даёт
            coVerify(exactly = 0) {
                batchTracker.addResult(any(), any(), any(), any(), any(), any(), any(), any())
            }
            assertTrue("курсор дошёл до конца", !File(listFile.absolutePath + ".pos").exists())
        } finally {
            unmockkObject(MediaItemSnapshot.Companion)
        }
    }

    @Test
    fun `нечитаемый список - failure без исключения`() = runBlocking {
        val listFile = writeList("wb4", listOf(Uri.parse("content://media/external/images/media/1")))
        listFile.delete()

        val result = buildWorker(batchInput(listFile, "wb4")).doWork()

        assertEquals(ListenableWorker.Result.failure(), result)
    }

    private fun coVerifyNoRetryEnqueue() {
        coVerify(exactly = 0) { scheduler.enqueueRetryUris(any(), any(), any(), any(), any()) }
    }
}
