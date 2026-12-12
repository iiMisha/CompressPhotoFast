package com.compressphotofast.data

import androidx.exifinterface.media.ExifInterface
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.util.Calendar
import java.util.TimeZone

class MediaTimestampUtilTest {

    private val timeZone = TimeZone.getTimeZone("Europe/Berlin")
    private val nowMs = utc(2026, Calendar.DECEMBER, 12, 12)
    private val takenMs = local(2014, Calendar.JULY, 20, 14, 30, 45)
    private val dayMs = 24L * 60 * 60 * 1000

    private fun utc(year: Int, month: Int, day: Int, hour: Int): Long =
        Calendar.getInstance(TimeZone.getTimeZone("UTC")).apply {
            clear()
            set(year, month, day, hour, 0, 0)
        }.timeInMillis

    private fun local(year: Int, month: Int, day: Int, hour: Int, minute: Int, second: Int): Long =
        Calendar.getInstance(timeZone).apply {
            clear()
            set(year, month, day, hour, minute, second)
        }.timeInMillis

    private fun exif(vararg tags: Pair<String, String>) = mapOf(*tags)

    private fun target(exifData: Map<String, Any>?, sourceMtimeMs: Long?) =
        MediaTimestampUtil.targetLastModifiedMs(exifData, sourceMtimeMs, timeZone, nowMs)

    private val dto = exif(ExifInterface.TAG_DATETIME_ORIGINAL to "2014:07:20 14:30:45")

    @Test
    fun `близкий mtime исходника отдаётся как есть`() {
        assertEquals(takenMs + 3 * 60 * 60 * 1000, target(dto, takenMs + 3 * 60 * 60 * 1000))
    }

    @Test
    fun `далёкий mtime исходника заменяется датой съёмки`() {
        assertEquals(takenMs, target(dto, takenMs + dayMs))
        assertEquals(takenMs, target(dto, takenMs - dayMs))
        assertEquals(takenMs, target(dto, null))
        assertEquals(takenMs, target(dto, 0L))
        assertEquals(takenMs, target(dto, -5L))
    }

    @Test
    fun `без даты съёмки берётся mtime исходника`() {
        assertEquals(123_456L, target(emptyMap(), 123_456L))
        assertEquals(123_456L, target(null, 123_456L))
    }

    @Test
    fun `без даты съёмки и mtime результат отсутствует`() {
        assertNull(target(emptyMap(), null))
        assertNull(target(emptyMap(), 0L))
        assertNull(target(null, null))
    }

    @Test
    fun `нечитаемая дата съёмки игнорируется`() {
        for (broken in listOf("20.07.2014 14:30:45", "2014:07:20", "0000:00:00 00:00:00", "abcd")) {
            assertEquals(broken, 777L, target(exif(ExifInterface.TAG_DATETIME_ORIGINAL to broken), 777L))
            assertNull(broken, target(exif(ExifInterface.TAG_DATETIME_ORIGINAL to broken), null))
        }
    }

    @Test
    fun `будущая дата съёмки игнорируется`() {
        assertEquals(777L, target(exif(ExifInterface.TAG_DATETIME_ORIGINAL to "2027:01:01 00:00:00"), 777L))
        assertEquals(nowMs + dayMs, target(exif(ExifInterface.TAG_DATETIME_ORIGINAL to "2026:12:13 13:00:00"), null))
    }

    @Test
    fun `дата до 1970 года игнорируется`() {
        val pre1970 = local(1969, Calendar.DECEMBER, 31, 23, 0, 0)
        assertEquals(pre1970 + dayMs, target(exif(ExifInterface.TAG_DATETIME_ORIGINAL to "1969:12:31 23:00:00"), pre1970 + dayMs))
        assertEquals(local(1970, Calendar.JANUARY, 2, 0, 0, 0), target(exif(ExifInterface.TAG_DATETIME_ORIGINAL to "1970:01:02 00:00:00"), null))
    }

    @Test
    fun `дробная часть секунды учитывается`() {
        assertEquals(takenMs + 250L, target(exif(
            ExifInterface.TAG_DATETIME_ORIGINAL to "2014:07:20 14:30:45",
            ExifInterface.TAG_SUBSEC_TIME_ORIGINAL to "25"
        ), null))
        assertEquals(takenMs + 678L, target(exif(
            ExifInterface.TAG_DATETIME_ORIGINAL to "2014:07:20 14:30:45",
            ExifInterface.TAG_SUBSEC_TIME_ORIGINAL to "678901"
        ), null))
        assertEquals(takenMs, target(exif(
            ExifInterface.TAG_DATETIME_ORIGINAL to "2014:07:20 14:30:45",
            ExifInterface.TAG_SUBSEC_TIME_ORIGINAL to "abc"
        ), null))
    }

    @Test
    fun `дата съёмки разбирается в поясе устройства`() {
        val summer = local(2024, Calendar.JUNE, 15, 12, 0, 0)
        val winter = local(2024, Calendar.DECEMBER, 15, 12, 0, 0)
        assertEquals(-2 * 60 * 60 * 1000, summer - utc(2024, Calendar.JUNE, 15, 12))
        assertEquals(-60 * 60 * 1000, winter - utc(2024, Calendar.DECEMBER, 15, 12))
        assertEquals(summer, target(exif(ExifInterface.TAG_DATETIME_ORIGINAL to "2024:06:15 12:00:00"), null))
        assertEquals(winter, target(exif(ExifInterface.TAG_DATETIME_ORIGINAL to "2024:12:15 12:00:00"), null))
    }
}
