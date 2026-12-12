package com.compressphotofast.data

import android.content.Context
import android.net.Uri
import androidx.exifinterface.media.ExifInterface
import androidx.test.core.app.ApplicationProvider
import com.compressphotofast.BaseUnitTest
import com.compressphotofast.data.BackupRegistry
import com.compressphotofast.data.ExifUtil
import com.compressphotofast.data.ImageIntegrityUtil
import com.compressphotofast.data.MediaStoreDateUtil
import com.compressphotofast.data.OptimizedCacheUtil
import com.compressphotofast.data.UriUtil
import com.compressphotofast.util.FileIoUtil
import io.mockk.coEvery
import io.mockk.coVerify
import io.mockk.every
import io.mockk.mockkObject
import io.mockk.unmockkAll
import io.mockk.verify
import kotlinx.coroutines.test.runTest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File

/**
 * Восстановление отсутствующих EXIF-дат: все три тега из любого источника,
 * при существующей дате запись не выполняется, mtime восстановлен, кэши
 * инвалидированы, запись под backup.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [29])
class WriteMissingDatesTest : BaseUnitTest() {

    private lateinit var context: Context
    private lateinit var target: File
    private lateinit var targetUri: Uri

    @Before
    override fun setUp() {
        super.setUp()
        context = ApplicationProvider.getApplicationContext()
        target = File(context.filesDir, "missing_dates.jpg")
        javaClass.classLoader!!.getResourceAsStream("test_images/test_image_medium.jpg")!!.use { input ->
            target.outputStream().use { input.copyTo(it) }
        }
        stripDates()
        targetUri = Uri.fromFile(target)

        mockkObject(UriUtil, ImageIntegrityUtil, BackupRegistry, FileIoUtil)
        mockkObject(ExifUtil, OptimizedCacheUtil, MediaStoreDateUtil)
        // ExifInterface по FileDescriptor недоступен на JVM — пишем по пути
        // (эмуляция прод-семантики: свежая перепроверка дат, три тега, mtime до записи)
        coEvery {
            ExifUtil.writeDatesInPlace(any(), any(), any())
        } answers {
            val path = File(secondArg<Uri>().path!!).absolutePath
            val dateSourceMs = args[2] as Long
            val exif = ExifInterface(path)
            if (dateSourceMs <= 0L) return@answers null
            if (listOfNotNull(
                    exif.getAttribute(ExifInterface.TAG_DATETIME_ORIGINAL),
                    exif.getAttribute(ExifInterface.TAG_DATETIME),
                    exif.getAttribute(ExifInterface.TAG_DATETIME_DIGITIZED)
                ).isNotEmpty()
            ) {
                return@answers null
            }
            val mtime = target.lastModified()
            val formatted = java.text.SimpleDateFormat("yyyy:MM:dd HH:mm:ss").format(java.util.Date(dateSourceMs))
            for (tag in listOf(
                ExifInterface.TAG_DATETIME, ExifInterface.TAG_DATETIME_DIGITIZED, ExifInterface.TAG_DATETIME_ORIGINAL
            )) {
                exif.setAttribute(tag, formatted)
            }
            exif.saveAttributes()
            mtime
        }
        coEvery { ImageIntegrityUtil.verifyImageIntegrity(any(), any()) } returns true
        coEvery { UriUtil.getFileLastModified(any(), any()) } answers { File(secondArg<Uri>().path!!).lastModified() }
    }

    @After
    override fun tearDown() {
        unmockkAll()
        BackupRegistry.getPendingBackups(context).keys.forEach { File(it).delete() }
        target.delete()
        super.tearDown()
    }

    private fun stripDates() {
        ExifInterface(target.absolutePath).apply {
            setAttribute(ExifInterface.TAG_DATETIME_ORIGINAL, null)
            setAttribute(ExifInterface.TAG_DATETIME, null)
            setAttribute(ExifInterface.TAG_DATETIME_DIGITIZED, null)
            setAttribute(ExifInterface.TAG_GPS_DATESTAMP, null)
            saveAttributes()
        }
    }

    private fun readExif() = ExifInterface(target.absolutePath)

    @Test
    fun `дата из имени файла пишет три тега, mtime и datetaken восстановлены, кэши инвалидированы`() = runTest {
        val dateSourceMs = 1_700_000_123_456L
        val knownMtime = 1_600_000_000_000L
        target.setLastModified(knownMtime)
        val expected = java.text.SimpleDateFormat("yyyy:MM:dd HH:mm:ss").format(java.util.Date(dateSourceMs))

        assertTrue(ExifUtil.writeMissingDates(context, targetUri, dateSourceMs))

        val exif = readExif()
        assertEquals(expected, exif.getAttribute(ExifInterface.TAG_DATETIME))
        assertEquals(expected, exif.getAttribute(ExifInterface.TAG_DATETIME_DIGITIZED))
        assertEquals(expected, exif.getAttribute(ExifInterface.TAG_DATETIME_ORIGINAL))

        // mtime файла после saveAttributes меняется; prod-код восстанавливает его
        // через MediaStoreDateUtil (здесь mock) — проверяем вызов с захваченным mtime
        coVerify(exactly = 1) { MediaStoreDateUtil.restoreModifiedDate(context, targetUri, knownMtime) }
        verify(exactly = 1) { MediaStoreDateUtil.setDateTaken(context, targetUri, dateSourceMs) }
        assertTrue(BackupRegistry.getPendingBackups(context).isEmpty())
    }

    @Test
    fun `дата из маркера тоже пишет три тега, включая DateTimeOriginal`() = runTest {
        val markerTimestamp = 1_700_000_123_456L
        val expected = java.text.SimpleDateFormat("yyyy:MM:dd HH:mm:ss").format(java.util.Date(markerTimestamp))

        assertTrue(ExifUtil.writeMissingDates(context, targetUri, markerTimestamp))

        val exif = readExif()
        assertEquals(expected, exif.getAttribute(ExifInterface.TAG_DATETIME))
        assertEquals(expected, exif.getAttribute(ExifInterface.TAG_DATETIME_DIGITIZED))
        assertEquals(expected, exif.getAttribute(ExifInterface.TAG_DATETIME_ORIGINAL))
    }

    @Test
    fun `при существующей дате запись не выполняется, но результат успешный`() = runTest {
        ExifInterface(target.absolutePath).apply {
            setAttribute(ExifInterface.TAG_DATETIME_ORIGINAL, "2020:01:02 03:04:05")
            saveAttributes()
        }
        val bytesBefore = target.readBytes()

        assertTrue(ExifUtil.writeMissingDates(context, targetUri, 1_700_000_123_456L))

        assertTrue(target.readBytes().contentEquals(bytesBefore))
        coVerify(exactly = 0) { MediaStoreDateUtil.restoreModifiedDate(any(), any(), any()) }
        verify(exactly = 0) { MediaStoreDateUtil.setDateTaken(any(), any(), any()) }
        verify(exactly = 1) { OptimizedCacheUtil.invalidateExifData(targetUri) }
        verify(exactly = 1) { ExifUtil.evictExifDataCache(targetUri) }
    }

    @Test
    fun `провал верификации откатывает файл и возвращает ему прежний mtime`() = runTest {
        val knownMtime = 1_600_000_000_000L
        target.setLastModified(knownMtime)
        coEvery { ImageIntegrityUtil.verifyImageIntegrity(any(), any()) } returns false

        assertFalse(ExifUtil.writeMissingDates(context, targetUri, 1_700_000_123_456L))

        val exif = readExif()
        assertNull(exif.getAttribute(ExifInterface.TAG_DATETIME))
        // После отката файл получает mtime до записи, но не дату источника
        coVerify(exactly = 1) { MediaStoreDateUtil.restoreModifiedDate(context, targetUri, knownMtime) }
        verify(exactly = 0) { MediaStoreDateUtil.setDateTaken(any(), any(), any()) }
        verify(exactly = 0) { ExifUtil.evictExifDataCache(any()) }
    }

    @Test
    fun `нет дат и нет источника - теги не пишутся, mtime не трогается`() = runTest {
        assertTrue(ExifUtil.writeMissingDates(context, targetUri, 0L))

        assertNull(readExif().getAttribute(ExifInterface.TAG_DATETIME_ORIGINAL))
        coVerify(exactly = 0) { MediaStoreDateUtil.restoreModifiedDate(any(), any(), any()) }
        verify(exactly = 0) { MediaStoreDateUtil.setDateTaken(any(), any(), any()) }
    }

    @Test
    fun `rawDateTags видит реальные теги, а не подстановку ExifInterface`() {
        stripDates()
        assertEquals(emptySet<String>(), ExifUtil.rawDateTags(target.readBytes()))

        // Только DateTimeDigitized и DateTime: даты верные, DateTimeOriginal нет
        ExifInterface(target.absolutePath).apply {
            setAttribute(ExifInterface.TAG_DATETIME_DIGITIZED, "2020:01:02 03:04:05")
            setAttribute(ExifInterface.TAG_DATETIME, "2020:01:03 03:04:05")
            saveAttributes()
        }
        assertEquals(
            setOf(ExifInterface.TAG_DATETIME, ExifInterface.TAG_DATETIME_DIGITIZED),
            ExifUtil.rawDateTags(target.readBytes())
        )
        // ExifInterface при этом «видит» DateTimeOriginal — подстановка
        assertNotNull(ExifInterface(target.absolutePath).getAttribute(ExifInterface.TAG_DATETIME_ORIGINAL))

        ExifInterface(target.absolutePath).apply {
            setAttribute(ExifInterface.TAG_DATETIME_ORIGINAL, "2019:12:31 23:59:59")
            saveAttributes()
        }
        assertEquals(ExifUtil.DATE_TAGS.toSet(), ExifUtil.rawDateTags(target.readBytes()))

        assertNull(ExifUtil.rawDateTags(byteArrayOf(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)))
    }

    @Test
    fun `hasAnyDate отражает наличие любой из четырёх дат`() {
        for (tag in listOf(
            ExifInterface.TAG_DATETIME_ORIGINAL,
            ExifInterface.TAG_DATETIME,
            ExifInterface.TAG_GPS_DATESTAMP,
            ExifInterface.TAG_DATETIME_DIGITIZED
        )) {
            stripDates()
            ExifInterface(target.absolutePath).apply {
                setAttribute(tag, "2020:01:02 03:04:05")
                saveAttributes()
            }
            assertTrue(ExifUtil.hasAnyDate(readExif()))
        }
        stripDates()
        assertFalse(ExifUtil.hasAnyDate(readExif()))
    }

    @Test
    fun `hasAnyDateTag по карте - четыре тега, null и пустая карта`() {
        assertFalse(ExifUtil.hasAnyDateTag(null))
        assertFalse(ExifUtil.hasAnyDateTag(emptyMap()))
        for (tag in listOf(
            ExifInterface.TAG_DATETIME_ORIGINAL,
            ExifInterface.TAG_DATETIME,
            ExifInterface.TAG_GPS_DATESTAMP,
            ExifInterface.TAG_DATETIME_DIGITIZED
        )) {
            assertTrue(ExifUtil.hasAnyDateTag(mapOf(tag to "2020:01:02 03:04:05")))
        }
        assertFalse(ExifUtil.hasAnyDateTag(mapOf(ExifInterface.TAG_MAKE to "Cam")))
    }

    @Test
    fun `ensureMinimumDateTags - пустая карта дополняется тремя тегами`() {
        val result = ExifUtil.ensureMinimumDateTags(emptyMap(), 1_700_000_123_456L)
        val expected = java.text.SimpleDateFormat("yyyy:MM:dd HH:mm:ss")
            .format(java.util.Date(1_700_000_123_456L))
        assertEquals(expected, result[ExifInterface.TAG_DATETIME])
        assertEquals(expected, result[ExifInterface.TAG_DATETIME_DIGITIZED])
        assertEquals(expected, result[ExifInterface.TAG_DATETIME_ORIGINAL])
    }

    @Test
    fun `ensureMinimumDateTags - существующая дата no-op, нулевое время no-op`() {
        val withDate = mapOf<String, Any>(ExifInterface.TAG_DATETIME_ORIGINAL to "2020:01:02 03:04:05")
        assertEquals(withDate, ExifUtil.ensureMinimumDateTags(withDate, 1_700_000_123_456L))
        val empty = mapOf<String, Any>(ExifInterface.TAG_MAKE to "Cam")
        assertEquals(empty, ExifUtil.ensureMinimumDateTags(empty, 0L))
        assertEquals(empty, ExifUtil.ensureMinimumDateTags(empty, -1L))
    }
}
