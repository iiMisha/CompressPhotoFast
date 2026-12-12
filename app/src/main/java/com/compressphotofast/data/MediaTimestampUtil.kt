package com.compressphotofast.data

import androidx.exifinterface.media.ExifInterface
import java.text.ParsePosition
import java.text.SimpleDateFormat
import java.util.Locale
import java.util.TimeZone
import kotlin.math.abs

/**
 * Целевой mtime сжатого файла, при котором MediaStore восстанавливает `datetaken`.
 *
 * Сканер MediaProvider при закрытии дескриптора и публикации `IS_PENDING → 0`
 * сбрасывает `datetaken` и восстанавливает его только по `DateTimeOriginal`,
 * причём без `OffsetTimeOriginal` — если время съёмки и mtime файла разнятся
 * меньше чем на 24 часа. Поэтому mtime сжатого файла ставится равным дате съёмки.
 */
object MediaTimestampUtil {

    private const val DAY_MS = 24L * 60L * 60L * 1000L
    private const val MAX_FUTURE_MS = DAY_MS
    private const val EXIF_DATETIME_FORMAT = "yyyy:MM:dd HH:mm:ss"

    /**
     * @param exifData EXIF-теги, записываемые в сжатый файл
     * @param sourceMtimeMs mtime исходного файла (null/0 — неизвестен)
     * @param timeZone пояс, в котором записаны wall-clock значения EXIF (сканер
     *        разбирает их в поясе устройства)
     */
    fun targetLastModifiedMs(
        exifData: Map<String, Any>?,
        sourceMtimeMs: Long?,
        timeZone: TimeZone = TimeZone.getDefault(),
        nowMs: Long = System.currentTimeMillis()
    ): Long? {
        val takenMs = parseDateTimeOriginal(exifData, timeZone, nowMs)
        val sourceMs = sourceMtimeMs?.takeIf { it > 0L }
        if (takenMs != null && sourceMs != null && abs(sourceMs - takenMs) < DAY_MS) {
            return sourceMs
        }
        return takenMs ?: sourceMs
    }

    /**
     * `DateTimeOriginal` (+ `SubSecTimeOriginal`) так же, как `ExifUtils.parseDateTime`
     * MediaProvider: формат `yyyy:MM:dd HH:mm:ss`, строго, в [timeZone].
     * Значения до полуночи 1970-01-02 (в [timeZone]) и позже `now + 24 ч` не учитываются.
     *
     * @return время в мс или null, если тега нет, строка не разбирается или вне диапазона
     */
    fun parseDateTimeOriginal(
        exifData: Map<String, Any>?,
        timeZone: TimeZone = TimeZone.getDefault(),
        nowMs: Long = System.currentTimeMillis()
    ): Long? {
        val value = exifData?.get(ExifInterface.TAG_DATETIME_ORIGINAL)?.toString() ?: return null
        val formatter = SimpleDateFormat(EXIF_DATETIME_FORMAT, Locale.US).apply {
            isLenient = false
            this.timeZone = timeZone
        }
        val position = ParsePosition(0)
        val parsed = try {
            formatter.parse(value, position)
        } catch (e: Exception) {
            null
        } ?: return null
        if (position.index != value.length) return null

        val takenMs = parsed.time + parseSubSeconds(exifData)
        if (takenMs < minValidMs(timeZone) || takenMs > nowMs + MAX_FUTURE_MS) return null
        return takenMs
    }

    /** Полночь 1970-01-02 в [timeZone]. */
    private fun minValidMs(timeZone: TimeZone): Long = DAY_MS - timeZone.getOffset(0L)

    /** Дробная часть секунды из `SubSecTimeOriginal` (до трёх цифр — миллисекунды). */
    private fun parseSubSeconds(exifData: Map<String, Any>?): Long {
        val subSec = exifData?.get(ExifInterface.TAG_SUBSEC_TIME_ORIGINAL)?.toString() ?: return 0L
        val digits = subSec.take(3)
        if (digits.isEmpty() || digits.any { !it.isDigit() }) return 0L
        return (digits + "00").substring(0, 3).toLong()
    }
}
