package com.compressphotofast.data

import android.content.Context
import android.net.Uri
import androidx.exifinterface.media.ExifInterface
import androidx.test.core.app.ApplicationProvider
import com.compressphotofast.BaseUnitTest
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date

/**
 * Карта EXIF исходника без дат содержит все три тега дат, включая
 * DateTimeOriginal (дата съёмки для MediaStore и галерей).
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [29])
class SourceExifDatesTest : BaseUnitTest() {

    private lateinit var context: Context
    private lateinit var source: File

    @Before
    override fun setUp() {
        super.setUp()
        context = ApplicationProvider.getApplicationContext()
        source = File(context.filesDir, "no_dates.jpg")
        javaClass.classLoader!!.getResourceAsStream("test_images/test_image_medium.jpg")!!.use { input ->
            source.outputStream().use { input.copyTo(it) }
        }
        val exif = ExifInterface(source.absolutePath)
        for (tag in listOf(
            ExifInterface.TAG_DATETIME,
            ExifInterface.TAG_DATETIME_ORIGINAL,
            ExifInterface.TAG_DATETIME_DIGITIZED,
            ExifInterface.TAG_GPS_DATESTAMP
        )) {
            exif.setAttribute(tag, null)
        }
        exif.saveAttributes()
        ExifUtil.evictExifDataCache(Uri.fromFile(source))
    }

    @Test
    fun `исходник без дат даёт три тега, включая DateTimeOriginal`() = runTest {
        val uri = Uri.fromFile(source)
        val mtime = source.lastModified()

        val data = ExifUtil.readExifDataToMemory(context, uri)

        val expected = SimpleDateFormat("yyyy:MM:dd HH:mm:ss").format(Date(mtime))
        assertEquals(expected, data[ExifInterface.TAG_DATETIME])
        assertEquals(expected, data[ExifInterface.TAG_DATETIME_DIGITIZED])
        assertEquals(expected, data[ExifInterface.TAG_DATETIME_ORIGINAL])
        assertTrue(ExifUtil.hasAnyDateTag(data))
    }

    @Test
    fun `ensureMinimumDateTags не нужна после чтения - даты уже в карте`() = runTest {
        val uri = Uri.fromFile(source)

        val data = ExifUtil.readExifDataToMemory(context, uri)

        assertEquals(data, ExifUtil.ensureMinimumDateTags(data, 0L))
    }
}