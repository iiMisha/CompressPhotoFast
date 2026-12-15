package com.compressphotofast.data

import android.content.Context
import android.net.Uri
import android.os.Build
import android.provider.MediaStore
import androidx.exifinterface.media.ExifInterface
import android.util.LruCache
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.withContext
import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.util.Date
import java.text.SimpleDateFormat
import java.util.Locale
import com.compressphotofast.util.LogUtil
import android.content.ContentValues
import java.util.concurrent.ConcurrentHashMap
import com.compressphotofast.util.Constants
import com.compressphotofast.util.FileIoUtil

/**
 * Утилитарный класс для работы с EXIF метаданными изображений
 */
object ExifUtil {

    // Запасная фаза 2 маркера на локальном artifact (если патч заглушки не удался):
    // запись фиксированной ширины обычно стабилизирует длину с первой попытки
    private const val MAX_ARTIFACT_MARKER_WRITES = 3

    // APP1 (EXIF) не длиннее 64 КБ и идёт в начале JPEG — заглушка маркера ищется в этом окне
    private const val ARTIFACT_MARKER_SCAN_BYTES = 128L * 1024

    // GPS-теги для копирования/проверки/применения
    private val GPS_TAGS = arrayOf(
        ExifInterface.TAG_GPS_LATITUDE,
        ExifInterface.TAG_GPS_LATITUDE_REF,
        ExifInterface.TAG_GPS_LONGITUDE,
        ExifInterface.TAG_GPS_LONGITUDE_REF,
        ExifInterface.TAG_GPS_ALTITUDE,
        ExifInterface.TAG_GPS_ALTITUDE_REF,
        ExifInterface.TAG_GPS_PROCESSING_METHOD,
        ExifInterface.TAG_GPS_TIMESTAMP,
        ExifInterface.TAG_GPS_DATESTAMP
    )

    /**
     * TTL-aware LruCache implementation
     * Кэш с поддержкой времени жизни (TTL) для записей
     */
    private class TtlLruCache<K, V>(
        maxSize: Int,
        private val ttlMs: Long
    ) : LruCache<K, V>(maxSize) {
        private val timestamps = ConcurrentHashMap<K, Long>()

        override fun entryRemoved(evicted: Boolean, key: K, oldValue: V, newValue: V?) {
            if (evicted || newValue == null) timestamps.remove(key)
        }

        fun isExpired(key: K): Boolean {
            val timestamp = timestamps[key] ?: return true
            return System.currentTimeMillis() - timestamp > ttlMs
        }

        fun putWithTimestamp(key: K, value: V?): V? {
            synchronized(this) {
                if (value != null) {
                    timestamps[key] = System.currentTimeMillis()
                }
                return put(key, value)
            }
        }

        fun getWithTtl(key: K): V? {
            synchronized(this) {
                return if (isExpired(key)) {
                    remove(key)
                    null
                } else {
                    get(key)
                }
            }
        }
    }

    // Кэш для хранения считанных EXIF-данных. Ключ - String URI, значение - карта с данными.
    // Размер кэша вычисляется на основе доступной памяти (1/8 от maxMemory)
    private val exifDataCache = TtlLruCache<String, Map<String, Any>>(
        maxSize = calculateCacheSize(),
        ttlMs = 10 * 60 * 1000L // 10 минут
    )

    /**
     * Вычисляет оптимальный размер кэша на основе доступной памяти
     * Использует 1/8 от maxMemory, минимум 20 элементов
     */
    private fun calculateCacheSize(): Int {
        val maxMemory = Runtime.getRuntime().maxMemory()
        val cacheSize = (maxMemory / 8 / 1024).toInt() // Примерная оценка размера одной записи ~1KB
        return maxOf(cacheSize, 20) // Минимум 20 элементов
    }

    /**
     * Список важных EXIF тегов для копирования
     * Обязательно включает теги для метаданных камеры, даты/времени, GPS, экспозиции, и др.
     */
    private val TAG_LIST = arrayOf(
        // Теги даты и времени
        ExifInterface.TAG_DATETIME,
        ExifInterface.TAG_DATETIME_ORIGINAL,
        ExifInterface.TAG_DATETIME_DIGITIZED,

        // Теги камеры и устройства
        ExifInterface.TAG_MAKE,
        ExifInterface.TAG_MODEL,
        ExifInterface.TAG_SOFTWARE,
        ExifInterface.TAG_ORIENTATION,

        // Теги вспышки и режимов съемки
        ExifInterface.TAG_FLASH,
        ExifInterface.TAG_SCENE_TYPE,
        ExifInterface.TAG_SCENE_CAPTURE_TYPE,

        // GPS теги
        ExifInterface.TAG_GPS_LATITUDE,
        ExifInterface.TAG_GPS_LATITUDE_REF,
        ExifInterface.TAG_GPS_LONGITUDE,
        ExifInterface.TAG_GPS_LONGITUDE_REF,
        ExifInterface.TAG_GPS_ALTITUDE,
        ExifInterface.TAG_GPS_ALTITUDE_REF,
        ExifInterface.TAG_GPS_PROCESSING_METHOD,
        ExifInterface.TAG_GPS_DATESTAMP,
        ExifInterface.TAG_GPS_TIMESTAMP,

        // Теги экспозиции и параметров съемки
        ExifInterface.TAG_EXPOSURE_TIME,
        ExifInterface.TAG_EXPOSURE_BIAS_VALUE,
        ExifInterface.TAG_EXPOSURE_PROGRAM,
        ExifInterface.TAG_EXPOSURE_MODE,
        ExifInterface.TAG_EXPOSURE_INDEX,

        // Теги диафрагмы и фокусировки
        ExifInterface.TAG_APERTURE_VALUE,
        ExifInterface.TAG_F_NUMBER,        // Добавлен тег F
        ExifInterface.TAG_FOCAL_LENGTH,
        ExifInterface.TAG_FOCAL_LENGTH_IN_35MM_FILM,
        ExifInterface.TAG_DIGITAL_ZOOM_RATIO,

        // Теги ISO и баланса белого
        ExifInterface.TAG_PHOTOGRAPHIC_SENSITIVITY,
        ExifInterface.TAG_WHITE_BALANCE,
        ExifInterface.TAG_LIGHT_SOURCE,

        // Прочие теги
        ExifInterface.TAG_SUBJECT_DISTANCE,
        ExifInterface.TAG_METERING_MODE,
        ExifInterface.TAG_CONTRAST,
        ExifInterface.TAG_SATURATION,
        ExifInterface.TAG_SHARPNESS,
        ExifInterface.TAG_SUBJECT_DISTANCE_RANGE
    )

    // Суффикс для HEIC файлов, которым не удалось добавить EXIF-маркер

    /**
     * Проверяет, является ли файл HEIC/HEIF форматом
     * @param context Контекст приложения
     * @param uri URI изображения
     * @return true если файл HEIC/HEIF
     */
    private fun isHeicFile(context: Context, uri: Uri): Boolean {
        return UriUtil.isHeicMimeType(UriUtil.getMimeType(context, uri))
    }

    /**
     * Получает displayName и dateModified из MediaStore для HEIC файла
     * @param context Контекст приложения
     * @param uri URI изображения
     * @return Pair<String?, Long?> где первый элемент - displayName, второй - dateModified в миллисекундах
     */
    private suspend fun getHeicDisplayNameAndDate(
        context: Context,
        uri: Uri
    ): Pair<String?, Long?> = withContext(Dispatchers.IO) {
        val projection = arrayOf(
            MediaStore.Images.Media.DISPLAY_NAME,
            MediaStore.Images.Media.DATE_MODIFIED
        )
        var displayName: String? = null
        var dateModified: Long? = null

        context.contentResolver.query(uri, projection, null, null, null)?.use { cursor ->
            if (cursor.moveToFirst()) {
                val nameIndex = cursor.getColumnIndexOrThrow(MediaStore.Images.Media.DISPLAY_NAME)
                val dateIndex = cursor.getColumnIndex(MediaStore.Images.Media.DATE_MODIFIED)
                displayName = cursor.getString(nameIndex)
                if (dateIndex >= 0 && !cursor.isNull(dateIndex)) {
                    dateModified = cursor.getLong(dateIndex).secondsToMillis() // Конвертируем секунды в миллисекунды
                }
            }
        }

        return@withContext Pair(displayName, dateModified)
    }

    /**
     * Добавляет суффикс _compressed к имени HEIC файла через MediaStore
     * Используется как fallback, когда не удается сохранить EXIF-маркер в HEIC
     * @param context Контекст приложения
     * @param uri URI HEIC файла
     * @return true если переименование успешно
     */
    private suspend fun markHeicFileAsCompressed(context: Context, uri: Uri): Boolean = withContext(Dispatchers.IO) {
        try {
            LogUtil.processInfo("Попытка сохранить EXIF для HEIC не удалась, переименовываем файл")

            // Получаем текущий displayName из MediaStore
            val (currentDisplayName, _) = getHeicDisplayNameAndDate(context, uri)

            if (currentDisplayName == null) {
                LogUtil.error(uri, "Переименование HEIC", "Не удалось получить текущее имя файла")
                return@withContext false
            }

            // Проверяем, нет ли уже суффикса
            if (CompressionMarker.hasHeicCompressedSuffix(currentDisplayName)) {
                LogUtil.processInfo("У файла уже есть суффикс _compressed: $currentDisplayName")
                OptimizedCacheUtil.invalidateExifData(uri)
                return@withContext true
            }

            // Формируем новое имя: добавляем _compressed перед расширением
            val (nameWithoutExt, extension) = FileOperationsUtil.splitNameAndExtension(currentDisplayName!!)
            val newDisplayName = if (extension.isNotEmpty()) {
                "$nameWithoutExt${CompressionMarker.HEIC_COMPRESSED_SUFFIX}$extension"
            } else {
                "$currentDisplayName${CompressionMarker.HEIC_COMPRESSED_SUFFIX}"
            }

            LogUtil.processInfo("Переименование: $currentDisplayName -> $newDisplayName")

            // Обновляем MediaStore
            val values = ContentValues().apply {
                put(MediaStore.Images.Media.DISPLAY_NAME, newDisplayName)
            }

            val updated = context.contentResolver.update(uri, values, null, null)
            if (updated > 0) {
                LogUtil.processInfo("✅ HEIC файл успешно переименован: $newDisplayName")
                // Размер не меняется, поэтому кэш по размеру не сбросится сам: маркер в кэше устарел
                OptimizedCacheUtil.invalidateExifData(uri)
                return@withContext true
            } else {
                LogUtil.error(uri, "Переименование HEIC", "Не удалось обновить MediaStore")
                return@withContext false
            }
        } catch (e: Exception) {
            LogUtil.error(uri, "Переименование HEIC", e)
            return@withContext false
        }
    }

    /**
     * Получает объект ExifInterface для заданного URI
     * @param context Контекст приложения
     * @param uri URI изображения
     * @return ExifInterface или null при ошибке
     */
    fun getExifInterface(context: Context, uri: Uri): ExifInterface? {
        try {
            // ANDROID 10+ FIX: используем MediaStore.setRequireOriginal() для получения оригинальных EXIF данных
            val finalUri = try {
                if (uri.toString().startsWith("content://media/")) {
                    MediaStore.setRequireOriginal(uri)
                } else {
                    uri
                }
            } catch (e: IllegalStateException) {
                LogUtil.processDebug("EXIF: setRequireOriginal failed для pending-файла, используем обычный URI: $uri")
                uri
            } catch (e: Exception) {
                LogUtil.processWarning("Ошибка при получении оригинального URI для EXIF, используем исходный: ${e.message}")
                uri
            }

            try {
                // FileDescriptor seekable: ExifInterface читает только нужные сегменты,
                // HEIC/PNG/WebP не буферизуются целиком. Объект только для чтения:
                // дескриптор закрывается сразу после разбора (saveAttributes недопустим).
                val fromFd = try {
                    context.contentResolver.openFileDescriptor(finalUri, "r")?.use { pfd ->
                        ExifInterface(pfd.fileDescriptor)
                    }
                } catch (e: FileNotFoundException) {
                    throw e
                } catch (e: IllegalStateException) {
                    throw e
                } catch (e: Exception) {
                    LogUtil.processDebug("EXIF: чтение через FileDescriptor не удалось, используем поток: ${e.message}")
                    null
                }
                if (fromFd != null) return fromFd
                context.contentResolver.openInputStream(finalUri)?.use { inputStream ->
                    return ExifInterface(inputStream)
                }
            } catch (e: FileNotFoundException) {
                LogUtil.error(uri, "Получение EXIF", "Файл не найден: ${e.message}")
                return null
            } catch (e: IllegalStateException) {
                LogUtil.processDebug("EXIF: файл в состоянии pending, пропускаем: $uri")
                return null
            }
        } catch (e: Exception) {
            LogUtil.error(uri, "Получение EXIF", e)
        }
        return null
    }
    
    /**
     * Считывает EXIF-данные в память для последующего применения
     * @param context Контекст приложения
     * @param uri URI изображения
     * @return Карта с EXIF-тегами и их значениями
     */
    suspend fun readExifDataToMemory(context: Context, uri: Uri): Map<String, Any> = withContext(Dispatchers.IO) {
        val uriString = uri.toString()
        // Сначала проверяем кэш
        exifDataCache.getWithTtl(uriString)?.let {
            LogUtil.processInfo("Чтение EXIF данных из кэша для $uri")
            return@withContext it
        }

        try {
            LogUtil.processInfo("Чтение EXIF данных из $uri в память (кэш не найден)")
            val exif = getExifInterface(context, uri) ?: return@withContext mutableMapOf<String, Any>()
            val exifData = extractExifData(context, uri, exif, knownLastModifiedMs = null)
            if (exifData.isNotEmpty()) {
                exifDataCache.putWithTimestamp(uriString, exifData)
            }
            return@withContext exifData
        } catch (e: Exception) {
            LogUtil.error(uri, "Чтение EXIF в память", e)
            // В случае ошибки (например, FileNotFoundException), выбрасываем исключение дальше,
            // чтобы вызывающий код мог его обработать.
            throw e
        }
    }

    /**
     * Теги исходника и маркер сжатия, прочитанные одним разбором EXIF.
     * [marker] null без снимка MediaStore: HEIC-маркер по имени проверить нечем.
     */
    data class SourceExif(val data: Map<String, Any>, val marker: CompressionMarkerInfo?)

    /**
     * Одно чтение EXIF исходника для сжатия: теги для переноса (как [readExifDataToMemory])
     * и маркер (как [getCompressionMarker]). Имя/дата HEIC-маркера и дата оцифровки
     * берутся из [snapshot] без запросов к MediaStore. Кэш [readExifDataToMemory]
     * обходится и обновляется свежими данными.
     * @return null, если EXIF прочитать не удалось (вызывающая сторона читает сама)
     */
    suspend fun readSourceExif(context: Context, uri: Uri, snapshot: MediaItemSnapshot?): SourceExif? = withContext(Dispatchers.IO) {
        try {
            val exif = getExifInterface(context, uri) ?: return@withContext null
            val data = extractExifData(context, uri, exif, knownLastModifiedMs = snapshot?.dateModifiedMs)
            if (data.isNotEmpty()) {
                exifDataCache.putWithTimestamp(uri.toString(), data)
            }
            val marker = snapshot?.let {
                val heicMarker = if (UriUtil.isHeicMimeType(it.mimeType)) {
                    heicSuffixMarker(uri, it.displayName, it.dateModifiedMs)
                } else null
                heicMarker ?: markerFromExif(uri, exif)
            }
            SourceExif(data, marker)
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            LogUtil.processDebug("readSourceExif: не удалось прочитать EXIF $uri: ${e.message}")
            null
        }
    }

    private suspend fun extractExifData(
        context: Context,
        uri: Uri,
        exif: ExifInterface,
        knownLastModifiedMs: Long?
    ): MutableMap<String, Any> {
        val exifData = mutableMapOf<String, Any>()
        // Сохраняем все теги
        for (tag in TAG_LIST) {
            val value = exif.getAttribute(tag)
            if (value != null) {
                exifData[tag] = value
            }
        }
        
        // === ДИАГНОСТИКА РАЗРЕШЕНИЙ (только debug: в release checkSelfPermission не нужен) ===
        if (LogUtil.isDebugLoggingEnabled) {
            try {
                val hasMediaLocationPermission =
                    context.checkSelfPermission(android.Manifest.permission.ACCESS_MEDIA_LOCATION) ==
                        android.content.pm.PackageManager.PERMISSION_GRANTED

                LogUtil.permissionsInfo("📋 ДИАГНОСТИКА РАЗРЕШЕНИЙ для $uri:")
                LogUtil.permissionsInfo("  - Android версия: ${Build.VERSION.SDK_INT} (${Build.VERSION.RELEASE})")
                LogUtil.permissionsInfo("  - ACCESS_MEDIA_LOCATION: ${if (hasMediaLocationPermission) "✅ ПРЕДОСТАВЛЕНО" else "❌ ОТСУТСТВУЕТ"}")
                LogUtil.permissionsInfo("  - URI тип: ${if (uri.toString().startsWith("content://media/")) "MediaStore" else "Другой"}")

                if (!hasMediaLocationPermission) {
                    LogUtil.permissionsWarning("⚠️ КРИТИЧНО: Разрешение ACCESS_MEDIA_LOCATION отсутствует - GPS данные будут скрыты системой!")
                }
            } catch (e: Exception) {
                LogUtil.permissionsError("Ошибка проверки разрешений", e)
            }
        }

        // === GPS ИЗВЛЕЧЕНИЕ ЧЕРЕЗ EXIFINTERFACE ===
        LogUtil.processInfo("🔍 GPS ИЗВЛЕЧЕНИЕ: Используем ExifInterface с поддержкой MediaStore.setRequireOriginal()")
        
        val latLong = exif.latLong
        LogUtil.processInfo("🔍 GPS результат: ${if (latLong != null) "lat=${latLong[0]}, lng=${latLong[1]}" else "null"}")
        
        if (latLong != null) {
            exifData["HAS_GPS"] = true
            exifData["GPS_LAT"] = latLong[0]
            exifData["GPS_LONG"] = latLong[1]
            
            val altitude = exif.getAltitude(0.0)
            if (!altitude.isNaN()) {
                exifData["GPS_ALT"] = altitude
            }
            
            LogUtil.processInfo("✅ GPS данные получены через ExifInterface: lat=${latLong[0]}, lng=${latLong[1]}")
        } else {
            LogUtil.processInfo("⚠️ GPS данные не найдены в EXIF")
        }
        
        // === ДОБАВЛЕНИЕ ДАТЫ ОЦИФРОВКИ ИЗ МЕТАДАННЫХ ФАЙЛА ===
        LogUtil.processInfo("🕒 ПРОВЕРКА ДАТ: Проверяем наличие дат в EXIF и добавляем дату оцифровки при необходимости")
        addDigitizedDateFromFileMetadata(context, uri, exif, exifData, knownLastModifiedMs)
        
        LogUtil.processInfo("Прочитано ${exifData.size} EXIF-тегов")
        return exifData
    }

    /**
     * Применяет сохраненные EXIF-данные к изображению
     * @param context Контекст приложения
     * @param uri URI изображения
     * @param exifData Карта с EXIF-тегами и их значениями
     * @param quality Качество сжатия для добавления маркера (null, если не нужно)
     * @param originalFileSize исходный размер файла до сжатия для поля origSize маркера
     * @return true если применение успешно
     */
    suspend fun applyExifFromMemory(
        context: Context, 
        uri: Uri, 
        exifData: Map<String, Any>, 
        quality: Int? = null,
        originalFileSize: Long? = null,
        pixelsTransformed: Boolean = false
    ): Boolean = withContext(Dispatchers.IO) {
        try {
            if (!UriUtil.isUriExistsSuspend(context, uri)) {
                LogUtil.processWarning("applyExifFromMemory: URI не существует, применение EXIF отменено: $uri")
                return@withContext false
            }
            // LogUtil.processInfo("Применение ${exifData.size} EXIF-тегов к $uri")
 
             // 1. Сохраняем исходную дату модификации только для режима отдельной папки.
             // В режиме замены восстановление старой date_modified запрещено:
             // кэши миниатюр галерей ключуются на (id, date_modified), и совпадение
             // даты с оригиналом оставляет навсегда закэшированной миниатюру,
             // случайно снятую галереей из частично перезаписанного файла.
             val isReplaceMode = FileOperationsUtil.isSaveModeReplace(context)
             val originalLastModified = if (!isReplaceMode) {
                 val lastModified = UriUtil.getFileLastModified(context, uri)
                 LogUtil.processInfo("Сохранена исходная дата модификации: $lastModified")
                 lastModified
             } else {
                 0L
             }
            
            context.contentResolver.openFileDescriptor(uri, "rw")?.use { pfd ->
                val exif = ExifInterface(pfd.fileDescriptor)
                
                val appliedTags = applyTags(exif, exifData, pixelsTransformed)

                // Добавляем маркер сжатия, если нужно.
                // Фаза 1: маркер с нулевой заглушкой размера фиксированной ширины;
                // фактический размер дописывается второй фазой после saveAttributes().
                var markerTimestamp = 0L
                if (quality != null) {
                    markerTimestamp = System.currentTimeMillis()
                    val compressionInfo = CompressionMarker.build(quality, markerTimestamp, null, originalFileSize)
                    exif.setAttribute(ExifInterface.TAG_USER_COMMENT, compressionInfo)
                    LogUtil.processInfo("Добавлен маркер сжатия: $compressionInfo")
                }
                
                // 2. Сохраняем изменения в EXIF под защитой durable backup.
                // ИНВАРИАНТ БЕЗОПАСНОСТИ: saveAttributes() перезаписывает файл на месте;
                // без backup запись пропускается, файл остаётся целым (без маркера/тегов).
                if (!guardedExifWrite(context, uri) { exif.saveAttributes() }) {
                    return@withContext false
                }
                LogUtil.processInfo("Применено $appliedTags EXIF-тегов к $uri")

                // Фаза 2: заменяем нулевую заглушку размера в маркере на фактический
                // размер файла. Размер записывается одной записью: возможный дрейф
                // saveAttributes() (до ~1 КБ) покрывается допуском
                // [Constants.MARKER_SIZE_TOLERANCE_BYTES] в проверке повторной обработки.
                if (quality != null && markerTimestamp > 0L) {
                    writeActualSizeMarker(context, uri, quality, markerTimestamp, originalFileSize)
                }
                
                // 3. Восстанавливаем исходную дату модификации только вне режима замены.
                // В replace-режиме оставляем актуальную дату, чтобы MediaStore и
                // галереи перегенерировали миниатюры после перезаписи файла.
                if (!isReplaceMode && originalLastModified > 0) {
                    MediaStoreDateUtil.restoreModifiedDate(context, uri, originalLastModified)
                }

                // НОВАЯ ПРОВЕРКА: Верифицируем что маркер сжатия сохранен
                if (quality != null) {
                    val marker = getCompressionMarker(context, uri)
                    if (!marker.isCompressed) {
                        LogUtil.error(uri, "Запись EXIF", "EXIF маркер не был сохранен")
                        return@withContext false
                    }
                    // Диагностика внешних изменений: расхождение фактического размера
                    // с записанным сверх допуска означает модификацию файла после
                    // фазы 2 (внешним процессом или ресканом) — фиксируем для отладки.
                    val actualSize = getActualFileSizeOnDisk(context, uri)
                    if (marker.fileSize != null && actualSize != null &&
                        kotlin.math.abs(actualSize - marker.fileSize) > Constants.MARKER_SIZE_TOLERANCE_BYTES
                    ) {
                        LogUtil.error(
                            uri, "Запись EXIF",
                            "Размер в маркере (${marker.fileSize}) расходится с фактическим ($actualSize) сверх допуска — файл изменён после записи маркера"
                        )
                    }
                    LogUtil.processInfo("✅ EXIF маркер успешно сохранен и верифицирован")
                }

                return@withContext true
            }
            
            LogUtil.error(uri, "Запись EXIF", "Не удалось открыть файл для записи EXIF")
            return@withContext false
        } catch (e: Exception) {
            LogUtil.error(uri, "Применение EXIF из памяти", e)

            // Если это HEIC файл и ошибка связана с невозможностью сохранить EXIF,
            // используем fallback - переименование файла
            if (isHeicFile(context, uri) &&
                (e.message?.contains("only supports saving attributes for JPEG, PNG, and WebP") == true ||
                 e is java.io.IOException)) {

                LogUtil.processInfo("HEIC файл: попытка добавить маркер через переименование")
                val renameSuccess = markHeicFileAsCompressed(context, uri)

                if (renameSuccess) {
                    // Для HEIC считаем операцию успешной, даже если EXIF не применился
                    // Маркер будет добавлен через суффикс в имени файла
                    LogUtil.processInfo("✅ HEIC файл помечен как сжатый через переименование")
                    return@withContext true
                }
            }

            return@withContext false
        }
    }

    /**
     * Записывает в исходный файл маркер пропуска (недостаточная экономия или
     * неудалённый оригинал) одной записью: размер файла известен до записи, а
     * дрейф `saveAttributes()` (до ~1 КБ) покрывается допуском
     * [Constants.MARKER_SIZE_TOLERANCE_BYTES]. Теги не переписываются — файл
     * не трансформирован, GPS и ориентация остаются нетронутыми. Исключение:
     * при полном отсутствии дат в EXIF добавляются `DateTime`/`DateTimeDigitized`
     * из даты модификации файла (как при успешном сжатии,
     * см. [addDigitizedDateFromFileMetadata]).
     *
     * Если после записи размер ушёл сверх допуска — одна корректирующая запись
     * с фактическим размером. Провал записи откатывает файл к состоянию без
     * маркера ([guardedExifWrite]) — файл будет повторно проверен позже.
     *
     * Для HEIC запись EXIF не поддерживается: маркер ставится переименованием
     * (суффикс `_compressed`), см. [markHeicFileAsCompressed].
     *
     * @return true, если маркер записан
     */
    suspend fun writeSkipMarker(
        context: Context,
        uri: Uri,
        quality: Int,
        originalFileSize: Long?
    ): Boolean = withContext(Dispatchers.IO) {
        // HEIC: ExifInterface не сохраняет атрибуты — маркер только через переименование,
        // запись заведомо падает, поэтому без backup и без записи EXIF
        if (isHeicFile(context, uri)) {
            LogUtil.processInfo("HEIC файл: маркер пропуска через переименование")
            return@withContext markHeicFileAsCompressed(context, uri)
        }

        try {
            // Дата модификации файла: источник дат для EXIF при их отсутствии
            // и запасной mtime после записи
            val fileLastModified = UriUtil.getFileLastModified(context, uri)

            val sizeBefore = getActualFileSizeOnDisk(context, uri)
            if (sizeBefore == null || sizeBefore <= 0L) {
                LogUtil.warning(uri, "Маркер пропуска", "Не удалось получить размер файла, маркер не записан")
                return@withContext false
            }

            val markerTimestamp = System.currentTimeMillis()
            val marker = CompressionMarker.build(quality, markerTimestamp, sizeBefore, originalFileSize)
            val written = guardedExifWrite(context, uri) {
                writeMarkerAndMissingDatesInPlace(context, uri, marker, fileLastModified)
            }
            if (!written) {
                LogUtil.warning(uri, "Маркер пропуска", "Запись маркера не удалась, файл оставлен без маркера")
                return@withContext false
            }

            val sizeAfter = getActualFileSizeOnDisk(context, uri)
            if (sizeAfter != null &&
                kotlin.math.abs(sizeAfter - sizeBefore) > Constants.MARKER_SIZE_TOLERANCE_BYTES
            ) {
                LogUtil.processInfo(
                    "Маркер пропуска: дрейф saveAttributes() $sizeBefore → $sizeAfter сверх допуска, корректирующая запись"
                )
                writeMarkerWithSize(context, uri, quality, markerTimestamp, sizeAfter, originalFileSize)
            }

            // saveAttributes() ставит mtime = «сейчас»: без возврата даты съёмки файл
            // уходит в «сегодня» в галереях, а MediaStore теряет datetaken
            restoreCaptureTime(context, uri, fileLastModified)
            LogUtil.processInfo("✅ Маркер пропуска записан: $marker")
            return@withContext true
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            LogUtil.error(uri, "Маркер пропуска", e)
            return@withContext false
        }
    }

    /**
     * Переносит теги из [exifData] (результат [readExifDataToMemory]) в [exif]:
     * строковые теги, GPS и, при [pixelsTransformed], Orientation=NORMAL.
     * @return число применённых строковых тегов
     */
    private fun applyTags(exif: ExifInterface, exifData: Map<String, Any>, pixelsTransformed: Boolean): Int {
        // Применяем все текстовые теги
        var appliedTags = 0
        for ((tag, value) in exifData) {
            if (value is String) {
                exif.setAttribute(tag, value)
                appliedTags++
            }
        }
        
        // Ориентация уже применена к пикселям (HEIC через ImageDecoder) — orientation = NORMAL.
        // ИНВАРИАНТ: для нетронутого оригинала (маркер пропуска/неудалённый оригинал)
        // ориентацию менять нельзя — иначе фото будет отображаться повёрнутым.
        if (pixelsTransformed) {
            exif.setAttribute(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL.toString())
            LogUtil.debug("EXIF", "Ориентация установлена в NORMAL (изображение трансформировано)")
        }
        
        // Применяем GPS-данные, если они есть
        var gpsTagsApplied = 0
        // LogUtil.processInfo("Начинаем применение GPS данных из памяти")
        
        if (exifData.containsKey("HAS_GPS") && exifData.containsKey("GPS_LAT") && exifData.containsKey("GPS_LONG")) {
            // Метод 1: Используем setLatLong API (если latLong работал при чтении)
            val lat = exifData["GPS_LAT"] as Double
            val lng = exifData["GPS_LONG"] as Double
            exif.setLatLong(lat, lng)
            
            if (exifData.containsKey("GPS_ALT")) {
                val alt = exifData["GPS_ALT"] as Double
                exif.setAltitude(alt)
            }
            
            // УЛУЧШЕНИЕ: применяем также reference теги, если они были получены через metadata-extractor
            if (exifData.containsKey("GPS_LAT_REF")) {
                val latRef = exifData["GPS_LAT_REF"] as String
                exif.setAttribute(ExifInterface.TAG_GPS_LATITUDE_REF, latRef)
                LogUtil.processInfo("Применен GPS latitude reference: $latRef")
            }
            if (exifData.containsKey("GPS_LONG_REF")) {
                val lngRef = exifData["GPS_LONG_REF"] as String
                exif.setAttribute(ExifInterface.TAG_GPS_LONGITUDE_REF, lngRef)
                LogUtil.processInfo("Применен GPS longitude reference: $lngRef")
            }
            if (exifData.containsKey("GPS_ALT_REF")) {
                val altRef = exifData["GPS_ALT_REF"] as String
                exif.setAttribute(ExifInterface.TAG_GPS_ALTITUDE_REF, altRef)
                LogUtil.processInfo("Применен GPS altitude reference: $altRef")
            }
            if (exifData.containsKey("GPS_TIMESTAMP")) {
                val timestamp = exifData["GPS_TIMESTAMP"] as String
                exif.setAttribute(ExifInterface.TAG_GPS_TIMESTAMP, timestamp)
                LogUtil.processInfo("Применен GPS timestamp: $timestamp")
            }
            if (exifData.containsKey("GPS_DATESTAMP")) {
                val datestamp = exifData["GPS_DATESTAMP"] as String
                exif.setAttribute(ExifInterface.TAG_GPS_DATESTAMP, datestamp)
                LogUtil.processInfo("Применен GPS datestamp: $datestamp")
            }
            if (exifData.containsKey("GPS_PROCESSING_METHOD")) {
                val processingMethod = exifData["GPS_PROCESSING_METHOD"] as String
                exif.setAttribute(ExifInterface.TAG_GPS_PROCESSING_METHOD, processingMethod)
                LogUtil.processInfo("Применен GPS processing method: $processingMethod")
            }
            
            LogUtil.processInfo("Применены GPS-данные через setLatLong API + reference теги: lat=$lat, lng=$lng")
            gpsTagsApplied++
        } else {
            // Метод 2: Применяем отдельные GPS теги
            for (tag in GPS_TAGS) {
                if (exifData.containsKey(tag)) {
                    val value = exifData[tag] as String
                    exif.setAttribute(tag, value)
                    gpsTagsApplied++
                    LogUtil.processInfo("GPS тег применен: $tag = $value")
                }
            }
            
            if (gpsTagsApplied > 0) {
                LogUtil.processInfo("Применено $gpsTagsApplied GPS-тегов через setAttribute")
            } else {
                // LogUtil.processInfo("GPS данные отсутствуют в памяти")
            }
        }
        return appliedTags
    }

    /**
     * Записывает EXIF и маркер сжатия в локальный JPEG-artifact до его публикации
     * в MediaStore. Двухфазная запись маркера выполняется на локальном файле:
     * фаза 1 — теги и заглушка размера, фаза 2 — фактический [File.length]
     * патчем байтов заглушки на месте (строка маркера фиксированной ширины, длина
     * не меняется); если патч не удался — повторными `saveAttributes()`. Artifact затем копируется в MediaStore байт-в-байт, поэтому size в
     * маркере совпадает с размером опубликованного файла без backup и fsync на
     * каждую запись EXIF.
     *
     * При сбое ExifInterface восстанавливает исходный файл, artifact остаётся
     * валидным JPEG без EXIF.
     *
     * @param pixelsTransformed ориентация уже применена к пикселям (HEIC через ImageDecoder):
     *        Orientation=NORMAL; иначе исходный тег Orientation переносится как есть
     * @return true, если маркер записан и его size в пределах допуска от длины файла
     */
    suspend fun writeExifToArtifact(
        file: File,
        exifData: Map<String, Any>,
        quality: Int,
        originalFileSize: Long?,
        pixelsTransformed: Boolean = false
    ): Boolean = withContext(Dispatchers.IO) {
        try {
            val markerTimestamp = System.currentTimeMillis()
            val exif = ExifInterface(file)
            val appliedTags = applyTags(exif, exifData, pixelsTransformed)
            exif.setAttribute(
                ExifInterface.TAG_USER_COMMENT,
                CompressionMarker.build(quality, markerTimestamp, null, originalFileSize)
            )
            exif.saveAttributes()

            var size = file.length()
            // Поле размера фиксированной ширины: длина файла после фазы 1 окончательная,
            // размер дописывается патчем байтов заглушки без второго saveAttributes()
            if (patchArtifactMarker(
                    file,
                    CompressionMarker.build(quality, markerTimestamp, null, originalFileSize),
                    CompressionMarker.build(quality, markerTimestamp, size, originalFileSize)
                )
            ) {
                val patched = CompressionMarker.parse(ExifInterface(file).getAttribute(ExifInterface.TAG_USER_COMMENT))
                if (patched?.fileSize == file.length()) {
                    LogUtil.processInfo("EXIF artifact: $appliedTags тегов, маркер с размером $size")
                    return@withContext true
                }
                LogUtil.processWarning("EXIF artifact: патч маркера не сошёлся с длиной файла, повторная запись")
            }
            repeat(MAX_ARTIFACT_MARKER_WRITES) {
                val sized = ExifInterface(file)
                sized.setAttribute(
                    ExifInterface.TAG_USER_COMMENT,
                    CompressionMarker.build(quality, markerTimestamp, size, originalFileSize)
                )
                sized.saveAttributes()
                val actual = file.length()
                if (actual == size) {
                    LogUtil.processInfo("EXIF artifact: $appliedTags тегов, маркер с размером $size")
                    return@withContext true
                }
                size = actual
            }
            val marker = CompressionMarker.parse(ExifInterface(file).getAttribute(ExifInterface.TAG_USER_COMMENT))
            val markerSize = marker?.fileSize
            val ok = markerSize != null &&
                kotlin.math.abs(file.length() - markerSize) <= Constants.MARKER_SIZE_TOLERANCE_BYTES
            if (!ok) {
                LogUtil.processWarning("EXIF artifact: размер в маркере ($markerSize) не сошёлся с ${file.length()}")
            }
            ok
        } catch (e: Exception) {
            if (e is kotlinx.coroutines.CancellationException) throw e
            LogUtil.errorWithException("EXIF artifact", e)
            false
        }
    }

    /**
     * Заменяет в начале локального artifact единственное вхождение [placeholder]
     * строкой [replacement] той же длины (EXIF лежит в APP1 в начале JPEG).
     * @return false, если вхождение не найдено или не единственно — нужна запись через ExifInterface
     */
    internal fun patchArtifactMarker(file: File, placeholder: String, replacement: String): Boolean {
        val needle = placeholder.toByteArray(Charsets.US_ASCII)
        val bytes = replacement.toByteArray(Charsets.US_ASCII)
        if (needle.size != bytes.size) return false
        return try {
            java.io.RandomAccessFile(file, "rw").use { raf ->
                val head = ByteArray(minOf(raf.length(), ARTIFACT_MARKER_SCAN_BYTES).toInt())
                raf.readFully(head)
                val offset = indexOfSingle(head, needle)
                if (offset < 0) return false
                raf.seek(offset.toLong())
                raf.write(bytes)
                true
            }
        } catch (e: IOException) {
            LogUtil.processWarning("EXIF artifact: патч маркера не удался: ${e.message}")
            false
        }
    }

    /** Позиция единственного вхождения [needle] в [haystack]; -1, если вхождений нет или больше одного. */
    internal fun indexOfSingle(haystack: ByteArray, needle: ByteArray): Int {
        var found = -1
        outer@ for (i in 0..haystack.size - needle.size) {
            for (j in needle.indices) {
                if (haystack[i + j] != needle[j]) continue@outer
            }
            if (found >= 0) return -1
            found = i
        }
        return found
    }

    /**
     * Фактический размер файла на диске, полученный напрямую через дескриптор
     * файла (fstat), в обход кэша MediaStore: OpenableColumns.SIZE может быть
     * устаревшим до завершения рескана после перезаписи файла.
     *
     * Каскад: fstat → ParcelFileDescriptor.statSize → подсчёт чтением потока.
     * Перехват Throwable вокруг fstat нужен, т.к. в JVM-среде (Robolectric)
     * нативный вызов может быть недоступен.
     *
     * @return размер в байтах или null, если размер определить не удалось
     */
    private fun getActualFileSizeOnDisk(context: Context, uri: Uri): Long? {
        val fromDescriptor = FileIoUtil.getDescriptorSize(context, uri)
        if (fromDescriptor != null) {
            return fromDescriptor
        }

        // Финальный fallback: подсчёт чтением потока (медленный, но универсальный)
        return try {
            UriUtil.countStreamBytes(context, uri)?.takeIf { it > 0L }
        } catch (e: Exception) {
            LogUtil.warning(uri, "Маркер сжатия", "Не удалось определить фактический размер файла: ${e.message}")
            null
        }
    }

    /**
     * Фаза 2 записи маркера: заменяет нулевую заглушку размера в уже записанном
     * маркере на фактический размер файла — одной записью.
     *
     * ExifInterface.saveAttributes() пересобирает EXIF-сегменты и может изменить
     * размер файла даже при записи строки маркера той же длины (эмпирически
     * наблюдается дрейф в пределах ~1 КБ). Точное совпадение не требуется:
     * расхождение в пределах [Constants.MARKER_SIZE_TOLERANCE_BYTES] при проверке
     * повторной обработки игнорируется, поэтому итеративная запись не нужна.
     *
     * После записи выполняется контрольная сверка: если расхождение всё же
     * превышает допуск (экзотический EXIF), выполняется одна корректирующая
     * перезапись с фактическим размером — строка маркера фиксированной ширины,
     * поэтому вторая запись стабилизирована. Дальнейших попыток нет: остаточное
     * расхождение фиксируется в логе, а разрешение ситуации берёт на себя
     * допуск чекера (файл с превышающим допуск маркером будет однократно
     * пересжат, после чего маркер запишется заново).
     *
     * I/O: каждая запись (их максимум две) выполняется под защитой собственного
     * durable backup с верификацией целостности ([guardedExifWrite]).
     */
    private suspend fun writeActualSizeMarker(
        context: Context,
        uri: Uri,
        quality: Int,
        markerTimestamp: Long,
        originalFileSize: Long?
    ): Boolean = withContext(Dispatchers.IO) {
        val sizeBeforeWrite = getActualFileSizeOnDisk(context, uri)
        if (sizeBeforeWrite == null || sizeBeforeWrite <= 0L) {
            LogUtil.warning(uri, "Маркер сжатия", "Не удалось получить размер файла, маркер остаётся без размера")
            return@withContext false
        }

        val writeOk = writeMarkerWithSize(context, uri, quality, markerTimestamp, sizeBeforeWrite, originalFileSize)
        if (!writeOk) {
            return@withContext false
        }

        val actualAfterWrite = getActualFileSizeOnDisk(context, uri)
        if (actualAfterWrite != null &&
            kotlin.math.abs(actualAfterWrite - sizeBeforeWrite) > Constants.MARKER_SIZE_TOLERANCE_BYTES
        ) {
            // Дрейф saveAttributes() оказался больше допуска: одна корректирующая
            // запись с фактическим размером. Фиксированная ширина строки маркера
            // гарантирует, что длина записи не изменится и файл стабилизируется
            LogUtil.processInfo(
                "Маркер сжатия: дрейф saveAttributes() ${sizeBeforeWrite} → $actualAfterWrite сверх допуска, корректирующая запись"
            )
            writeMarkerWithSize(context, uri, quality, markerTimestamp, actualAfterWrite, originalFileSize)
        } else {
            LogUtil.processInfo("✅ Размер файла $sizeBeforeWrite записан в маркер сжатия")
        }
        return@withContext true
    }

    /**
     * Одна запись маркера с заданным значением поля размера под защитой
     * [guardedExifWrite] (backup, верификация, откат при сбое).
     *
     * @return true если маркер записан и файл цел
     */
    private suspend fun writeMarkerWithSize(
        context: Context,
        uri: Uri,
        quality: Int,
        markerTimestamp: Long,
        size: Long,
        originalFileSize: Long?
    ): Boolean = withContext(Dispatchers.IO) {
        try {
            val markerWithSize = CompressionMarker.build(quality, markerTimestamp, size, originalFileSize)
            guardedExifWrite(context, uri) { writeUserCommentInPlace(context, uri, markerWithSize) }
        } catch (e: Exception) {
            if (e is kotlinx.coroutines.CancellationException) throw e
            LogUtil.error(uri, "Маркер сжатия", "Не удалось записать размер файла в маркер", e)
            return@withContext false
        }
    }

    /**
     * Перезаписывает TAG_USER_COMMENT файла на месте через дескриптор (`saveAttributes()`).
     * Вызывать только внутри [guardedExifWrite]. Дескриптор не открыт — исключение,
     * иначе вызывающий код счёл бы запись успешной.
     */
    internal fun writeUserCommentInPlace(context: Context, uri: Uri, comment: String) {
        val pfd = context.contentResolver.openFileDescriptor(uri, "rw")
            ?: throw IOException("Не удалось открыть дескриптор для записи маркера")
        pfd.use {
            val exif = ExifInterface(it.fileDescriptor)
            exif.setAttribute(ExifInterface.TAG_USER_COMMENT, comment)
            exif.saveAttributes()
        }
    }

    /**
     * Записывает маркер пропуска на месте; при полном отсутствии дат в EXIF
     * попутно добавляет три тега дат из даты модификации файла
     * (та же подстановка, что и в сжатую копию при успешном сжатии).
     * Все изменения — одна запись `saveAttributes()`. Вызывать только внутри
     * [guardedExifWrite]. [dateSourceMs] должен быть захвачен до записи —
     * `saveAttributes()` меняет mtime файла.
     */
    internal fun writeMarkerAndMissingDatesInPlace(
        context: Context,
        uri: Uri,
        comment: String,
        dateSourceMs: Long
    ) {
        val pfd = context.contentResolver.openFileDescriptor(uri, "rw")
            ?: throw IOException("Не удалось открыть дескриптор для записи маркера")
        pfd.use {
            val exif = ExifInterface(it.fileDescriptor)
            val dateTags = missingDateTags(exif, dateSourceMs)
            if (dateTags != null) {
                dateTags.forEach { (tag, value) -> exif.setAttribute(tag, value) }
                LogUtil.processInfo(
                    "Даты в EXIF отсутствуют, добавлены из метаданных файла: ${dateTags.values.first()}"
                )
            }
            exif.setAttribute(ExifInterface.TAG_USER_COMMENT, comment)
            exif.saveAttributes()
        }
    }

    /**
     * Теги дат для подстановки в файл без дат: `DateTime`/`DateTimeDigitized`/
     * `DateTimeOriginal` из [dateSourceMs] (дата модификации файла), формат EXIF
     * `yyyy:MM:dd HH:mm:ss`.
     *
     * `DateTimeOriginal` ставится и для даты из mtime: галереи и MediaStore
     * (`datetaken`) читают дату съёмки из него, двух остальных тегов им мало.
     * @return map тегов или null, если в EXIF есть любая дата (ничего не подставлять)
     */
    internal fun missingDateTags(exif: ExifInterface, dateSourceMs: Long): Map<String, String>? {
        if (dateSourceMs <= 0L || checkDateAvailability(exif)) return null
        return fullDateTags(dateSourceMs)
    }

    /** Все три тега дат с одним значением [dateSourceMs]. */
    private fun fullDateTags(dateSourceMs: Long): Map<String, String> {
        val formattedDate = formatDateForExif(dateSourceMs)
        return mapOf(
            ExifInterface.TAG_DATETIME_DIGITIZED to formattedDate,
            ExifInterface.TAG_DATETIME to formattedDate,
            ExifInterface.TAG_DATETIME_ORIGINAL to formattedDate
        )
    }

    /** Внутренний доступ для use case: есть ли в EXIF любая из дат. */
    internal fun hasAnyDate(exif: ExifInterface): Boolean = checkDateAvailability(exif)

    /**
     * Есть ли в карте EXIF-данных любая из четырёх дат (критерий
     * [checkDateAvailability]). Для проверки исходника в воркере без чтения файла.
     */
    fun hasAnyDateTag(exifData: Map<String, Any>?): Boolean {
        if (exifData.isNullOrEmpty()) return false
        return ExifInterface.TAG_DATETIME_ORIGINAL in exifData ||
            ExifInterface.TAG_DATETIME in exifData ||
            ExifInterface.TAG_GPS_DATESTAMP in exifData ||
            ExifInterface.TAG_DATETIME_DIGITIZED in exifData
    }

    /**
     * Гарантия дат в карте EXIF-данных для сжатой копии: если ни одной даты нет
     * и [dateSourceMs] > 0, дополняет карту всеми тремя тегами дат
     * из [dateSourceMs] (тот же критерий, что [checkDateAvailability];
     * `DateTimeOriginal` нужен галереям и MediaStore для даты съёмки).
     * Чистая функция — возвращает новую карту.
     */
    fun ensureMinimumDateTags(exifData: Map<String, Any>, dateSourceMs: Long): Map<String, Any> {
        if (dateSourceMs <= 0L || hasAnyDateTag(exifData)) return exifData
        return buildMap(exifData.size + 3) {
            putAll(exifData)
            putAll(fullDateTags(dateSourceMs))
        }
    }

    /** Сбрасывает приватный EXIF-кэш URI после прямой записи в файл. */
    internal fun evictExifDataCache(uri: Uri) {
        exifDataCache.remove(uri.toString())
    }

    /**
     * Дописывает отсутствующие даты на месте через дескриптор (`saveAttributes()`).
     * Наличие дат перепроверяется на уже открытом `rw`-дескрипторе (свежие данные
     * под gate сжатия), не по снимку фазы скана. Вызывать только внутри
     * [guardedExifWrite]; mtime захвачен до записи — `saveAttributes()` его меняет.
     * @return захваченный mtime файла или null, если даты уже присутствуют
     */
    internal suspend fun writeDatesInPlace(
        context: Context,
        uri: Uri,
        dateSourceMs: Long
    ): Long? {
        val pfd = context.contentResolver.openFileDescriptor(uri, "rw")
            ?: throw IOException("Не удалось открыть дескриптор для записи дат")
        pfd.use {
            // Наличие тегов — только по сырым байтам: ExifInterface подставляет
            // отсутствующий тег значением другого и «не замечает» неполноты
            val present = try {
                java.io.FileInputStream(it.fileDescriptor).use { input ->
                    input.channel.position(0)
                    val head = readHead(input, RAW_DATE_SCAN_BYTES)
                    input.channel.position(0)
                    head?.let(::rawDateTags)
                }
            } catch (e: Exception) {
                null
            } ?: throw IOException("Теги дат EXIF не разобраны")
            val missing = DATE_TAGS.filter { it !in present }
            if (missing.isEmpty()) {
                LogUtil.processInfo("Все три даты уже в EXIF, запись не требуется: $uri")
                return null
            }
            val fileLastModified = UriUtil.getFileLastModified(context, uri)
            // Неполный набор: недостающие теги — из имеющихся (дата съёмки в приоритке),
            // иначе из dateSourceMs. Имеющиеся даты не переписываются.
            val exif = ExifInterface(it.fileDescriptor)
            val source = DATE_TAGS.firstNotNullOfOrNull { tag ->
                exif.getAttribute(tag)?.takeIf { it.isNotBlank() }
            }
            val formattedDate = source ?: if (dateSourceMs > 0L) formatDateForExif(dateSourceMs) else return null
            missing.forEach { exif.setAttribute(it, formattedDate) }
            exif.saveAttributes()
            LogUtil.processInfo("Дописаны отсутствующие EXIF-даты ($missing): $formattedDate для $uri")
            return fileLastModified
        }
    }

    /**
     * Дописывает в файл недостающие из трёх тегов дат (`DateTime`, `DateTimeDigitized`,
     * `DateTimeOriginal`) под защитой durable backup ([guardedExifWrite]).
     *
     * - дат нет ни одной — все три тега из [dateSourceMs] (имя файла, маркер, mtime):
     *   файл получает лучшую известную дату сразу как дату съёмки;
     * - есть хотя бы одна из трёх — недостающие теги получают значение имеющейся
     *   (`DateTimeOriginal` → `DateTime` → `DateTimeDigitized`), [dateSourceMs] не нужен.
     *   Неполный набор — реальная причина «сегодня» в галереях: MediaStore и галереи
     *   читают дату съёмки только из `DateTimeOriginal`.
     *
     * Наличие тегов определяется по сырым байтам файла (см. [rawDateTags]).
     * После успеха mtime файла всегда восстанавливается (пиксели не менялись,
     * миниатюры обновлять не нужно), в MediaStore пишется `datetaken` = записанной
     * дате и инвалидируются оба EXIF-кэша URI.
     *
     * @return true, если теги дописаны или полный набор уже был
     */
    suspend fun writeMissingDates(
        context: Context,
        uri: Uri,
        dateSourceMs: Long
    ): Boolean = withContext(Dispatchers.IO) {
        try {
            var fileLastModified = 0L
            val written = guardedExifWrite(context, uri) {
                writeDatesInPlace(context, uri, dateSourceMs)?.let {
                    fileLastModified = it
                }
            }
            if (!written) return@withContext false

            if (fileLastModified > 0) {
                MediaStoreDateUtil.restoreModifiedDate(context, uri, fileLastModified)
                val takenMs = dateSourceMs.takeIf { it > 0L }
                    ?: MediaTimestampUtil.parseDateTimeOriginal(readCaptureDateTags(context, uri))
                if (takenMs != null) {
                    MediaStoreDateUtil.setDateTaken(context, uri, takenMs)
                }
            }
            OptimizedCacheUtil.invalidateExifData(uri)
            evictExifDataCache(uri)
            return@withContext true
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            LogUtil.error(uri, "Восстановление дат EXIF", e)
            return@withContext false
        }
    }

    /**
     * Перезаписывает файл на месте ([write], обычно `saveAttributes()`) под защитой
     * durable backup ([BackupRegistry.createBackup]).
     *
     * - backup не создан → запись не выполняется, возвращается false;
     * - после записи файл не проходит верификацию → откат, false;
     * - [write] бросил исключение → откат (только если файл действительно изменён),
     *   исключение пробрасывается.
     *
     * После успешного отката файлу возвращается прежний mtime — `saveAttributes()`
     * и restore ставят «сейчас», и файл уходил в «сегодня» в галереях.
     *
     * ИНВАРИАНТ БЕЗОПАСНОСТИ: backup освобождается только при успехе или успешном
     * откате; иначе остаётся в реестре для [BackupRecoveryHelper].
     */
    private suspend fun guardedExifWrite(context: Context, uri: Uri, write: suspend () -> Unit): Boolean {
        val backupFile = BackupRegistry.createBackup(context, uri, "exif_backup_")
        if (backupFile == null) {
            LogUtil.warning(uri, "EXIF backup", "Backup не создан — запись EXIF отменена для защиты файла от повреждения")
            return false
        }
        val mtimeBefore = try {
            UriUtil.getFileLastModified(context, uri)
        } catch (e: Exception) {
            0L
        }
        var keepBackup = false
        try {
            write()
            if (ImageIntegrityUtil.verifyImageIntegrity(context, uri)) {
                return true
            }
            LogUtil.error(uri, "EXIF верификация", "Файл повреждён после записи EXIF, откатываем из backup")
            keepBackup = !rollbackExifWrite(context, uri, backupFile)
            if (!keepBackup) restoreMtimeQuietly(context, uri, mtimeBefore)
            return false
        } catch (e: Throwable) {
            LogUtil.error(uri, "EXIF save", "Запись EXIF упала, откатываем файл из backup: ${e.message}")
            keepBackup = !rollbackExifWrite(context, uri, backupFile)
            if (!keepBackup) restoreMtimeQuietly(context, uri, mtimeBefore)
            throw e
        } finally {
            if (!keepBackup) {
                BackupRegistry.releaseBackup(context, backupFile)
            }
        }
    }

    private suspend fun restoreMtimeQuietly(context: Context, uri: Uri, mtimeMs: Long) {
        if (mtimeMs <= 0L) return
        try {
            MediaStoreDateUtil.restoreModifiedDate(context, uri, mtimeMs)
        } catch (e: Exception) {
            LogUtil.warning(uri, "EXIF restore", "Не восстановлен mtime после отката: ${e.message}")
        }
    }

    /**
     * Возвращает файлу время [fallbackMtimeMs], если в EXIF нет даты съёмки, иначе
     * дату съёмки (`DateTimeOriginal`; при расхождении с mtime меньше суток — mtime,
     * см. [MediaTimestampUtil]) — и пишет ту же дату в `datetaken` MediaStore.
     * Вызывается после записи в файл: `saveAttributes()` и restore ставят mtime «сейчас».
     */
    internal suspend fun restoreCaptureTime(context: Context, uri: Uri, fallbackMtimeMs: Long) {
        val targetMs = MediaTimestampUtil.targetLastModifiedMs(readCaptureDateTags(context, uri), fallbackMtimeMs)
            ?: fallbackMtimeMs
        if (targetMs <= 0L) return
        try {
            MediaStoreDateUtil.restoreModifiedDate(context, uri, targetMs)
            MediaStoreDateUtil.setDateTaken(context, uri, targetMs)
        } catch (e: Exception) {
            LogUtil.warning(uri, "EXIF restore", "Не восстановлено время файла: ${e.message}")
        }
    }

    /**
     * Теги даты съёмки файла по свежему дескриптору (мимо EXIF-кэшей URI) —
     * аргумент [MediaTimestampUtil.targetLastModifiedMs].
     * @return карта (пустая, если `DateTimeOriginal` нет) или null, если файл не читается
     */
    internal fun readCaptureDateTags(context: Context, uri: Uri): Map<String, Any>? = try {
        context.contentResolver.openFileDescriptor(uri, "r")?.use { captureDateTags(ExifInterface(it.fileDescriptor)) }
    } catch (e: Exception) {
        LogUtil.warning(uri, "EXIF", "Дата съёмки не прочитана: ${e.message}")
        null
    }

    /** То же для локального файла (backup, artifact). */
    internal fun fileCaptureDateTags(file: File): Map<String, Any>? = try {
        captureDateTags(ExifInterface(file))
    } catch (e: Exception) {
        null
    }

    private fun captureDateTags(exif: ExifInterface): Map<String, Any> {
        val taken = exif.getAttribute(ExifInterface.TAG_DATETIME_ORIGINAL) ?: return emptyMap()
        return buildMap {
            put(ExifInterface.TAG_DATETIME_ORIGINAL, taken)
            exif.getAttribute(ExifInterface.TAG_SUBSEC_TIME_ORIGINAL)?.let { put(ExifInterface.TAG_SUBSEC_TIME_ORIGINAL, it) }
        }
    }

    private suspend fun rollbackExifWrite(context: Context, uri: Uri, backupFile: File): Boolean =
        withContext(NonCancellable) {
            val restored = BackupRegistry.rollback(context, uri, backupFile)
            if (restored) {
                LogUtil.processInfo("✅ Файл совпадает с backup после отката записи EXIF")
            } else {
                LogUtil.error(uri, "EXIF restore", "Откат не удался — backup сохранён для восстановления при следующем запуске")
            }
            restored
        }

    /**
     * Получает информацию о сжатии из тега UserComment
     * @param context Контекст приложения
     * @param uri URI изображения
     * @param snapshot снимок MediaStore (если есть): из него берутся MIME, имя и дата HEIC-маркера
     * @return [CompressionMarkerInfo] с флагом сжатия, качеством, временной меткой
     *         и размером файла из маркера (null, если размер неизвестен:
     *         старый формат, HEIC-маркер или заглушка двухфазной записи)
     */
    suspend fun getCompressionMarker(
        context: Context,
        uri: Uri,
        snapshot: MediaItemSnapshot? = null
    ): CompressionMarkerInfo {
        try {
            // Сначала проверяем HEIC файлы с суффиксом _compressed в имени.
            // MIME, имя и дату берём из снимка без запросов к провайдеру (скан галереи).
            val isHeic = snapshot?.mimeType
                ?.let { UriUtil.isHeicMimeType(it) }
                ?: isHeicFile(context, uri)
            if (isHeic) {
                val (displayName, dateModified) = if (snapshot?.displayName != null) {
                    snapshot.displayName to snapshot.dateModifiedMs
                } else {
                    withContext(Dispatchers.IO) { getHeicDisplayNameAndDate(context, uri) }
                }
                heicSuffixMarker(uri, displayName, dateModified)?.let { return it }
            }

            // Стандартная проверка EXIF маркера для всех форматов
            val exifInterface = getExifInterface(context, uri) ?: return CompressionMarkerInfo.NOT_COMPRESSED
            return markerFromExif(uri, exifInterface)
        } catch (e: Exception) {
            LogUtil.error(uri, "EXIF", "Ошибка при получении маркера сжатия", e)
        }

        return CompressionMarkerInfo.NOT_COMPRESSED
    }

    /** HEIC-маркер по суффиксу _compressed в имени файла. */
    private fun heicSuffixMarker(uri: Uri, displayName: String?, dateModifiedMs: Long?): CompressionMarkerInfo? {
        if (!CompressionMarker.hasHeicCompressedSuffix(displayName)) return null
        LogUtil.processDebug("Найден HEIC маркер сжатия в имени файла: $displayName для URI: $uri")
        // Для HEIC с суффиксом возвращаем качество по умолчанию (85) и дату модификации
        return CompressionMarkerInfo(true, 85, dateModifiedMs ?: System.currentTimeMillis(), null)
    }

    private fun markerFromExif(uri: Uri, exifInterface: ExifInterface): CompressionMarkerInfo {
        val userComment = exifInterface.getAttribute(ExifInterface.TAG_USER_COMMENT)
        try {
            CompressionMarker.parse(userComment)?.let { marker ->
                LogUtil.processDebug(
                    "Найден EXIF маркер с timestamp: ${marker.timestamp}, размер: ${marker.fileSize}, " +
                        "исходный размер: ${marker.originalFileSize} для URI: $uri"
                )
                return marker
            }
        } catch (e: NumberFormatException) {
            LogUtil.error(uri, "Парсинг маркера", "Ошибка при парсинге маркера сжатия: $userComment", e)
        }
        return CompressionMarkerInfo.NOT_COMPRESSED
    }

    /**
     * Проверяет наличие любых дат в EXIF данных
     * @param exif Объект ExifInterface для проверки
     * @return true если найдена хотя бы одна дата (съемки, редактирования, GPS или оцифровки)
     */
    private fun checkDateAvailability(exif: ExifInterface): Boolean {
        val dateTags = arrayOf(
            ExifInterface.TAG_DATETIME_ORIGINAL,  // Дата съемки
            ExifInterface.TAG_DATETIME,           // Дата редактирования  
            ExifInterface.TAG_GPS_DATESTAMP,      // Дата GPS
            ExifInterface.TAG_DATETIME_DIGITIZED  // Дата оцифровки
        )
        
        for (tag in dateTags) {
            val value = exif.getAttribute(tag)
            if (!value.isNullOrEmpty()) {
                LogUtil.processInfo("Найдена дата в теге $tag: $value")
                return true
            }
        }
        
        LogUtil.processInfo("Даты съемки, редактирования, GPS и оцифровки отсутствуют в EXIF")
        return false
    }

    /** Три тега дат, которые дополняются до полного набора, в порядке приоритета как источника. */
    internal val DATE_TAGS = listOf(
        ExifInterface.TAG_DATETIME_ORIGINAL,
        ExifInterface.TAG_DATETIME,
        ExifInterface.TAG_DATETIME_DIGITIZED
    )
    private val DATE_TAG_IDS = mapOf(
        0x132 to ExifInterface.TAG_DATETIME,
        0x9003 to ExifInterface.TAG_DATETIME_ORIGINAL,
        0x9004 to ExifInterface.TAG_DATETIME_DIGITIZED
    )

    /** Сколько байт с начала файла читается для сырого разбора тегов дат. */
    private const val RAW_DATE_SCAN_BYTES = 256 * 1024
    private const val TIFF_EXIF_IFD_POINTER = 0x8769

    /**
     * Какие из трёх тегов дат (`DateTimeOriginal`, `DateTime`, `DateTimeDigitized`)
     * реально записаны в EXIF файла — сырой разбор IFD0 и Exif IFD.
     *
     * `ExifInterface.getAttribute` подставляет вместо отсутствующего тега другой
     * (`DateTime` ← `DateTimeOriginal` ← `DateTimeDigitized`), поэтому по нему
     * наличие не определить. MediaStore и галереи читают дату съёмки только из
     * `DateTimeOriginal`: файл с двумя «правильными» датами без него показывается
     * по времени изменения.
     *
     * @return множество имён тегов (пустое — дат нет) или null, если контейнер
     *         или структура EXIF не разобрались
     */
    internal fun rawDateTags(bytes: ByteArray): Set<String>? {
        val tiff = findTiff(bytes) ?: return null
        return try {
            parseTiffDateTags(tiff, 0, 0)
        } catch (e: Exception) {
            null
        }
    }

    /** Какие из трёх тегов дат записаны в файле [uri] (см. [rawDateTags]); null — не прочитано. */
    suspend fun dateTagsPresent(context: Context, uri: Uri): Set<String>? = withContext(Dispatchers.IO) {
        try {
            context.contentResolver.openFileDescriptor(uri, "r")?.use { pfd ->
                java.io.FileInputStream(pfd.fileDescriptor).use { input ->
                    input.channel.position(0)
                    val head = readHead(input, RAW_DATE_SCAN_BYTES)
                    input.channel.position(0)
                    head?.let(::rawDateTags)
                }
            }
        } catch (e: Exception) {
            LogUtil.warning(uri, "EXIF", "Теги дат не прочитаны: ${e.message}")
            null
        }
    }

    private fun readHead(input: java.io.InputStream, size: Int): ByteArray? {
        val buffer = ByteArray(size)
        var offset = 0
        while (offset < size) {
            val read = input.read(buffer, offset, size - offset)
            if (read < 0) break
            offset += read
        }
        return if (offset >= 12) buffer.copyOf(offset) else null
    }

    /** TIFF-блок EXIF из JPEG (APP1), PNG (eXIf) или WebP (EXIF); null — не найден. */
    private fun findTiff(bytes: ByteArray): ByteArray? {
        return when {
            bytes.size > 4 && bytes[0] == 0xFF.toByte() && bytes[1] == 0xD8.toByte() -> {
                var pos = 2
                var result: ByteArray? = null
                while (pos + 4 < bytes.size) {
                    if (bytes[pos] != 0xFF.toByte()) break
                    val marker = bytes[pos + 1].toInt() and 0xFF
                    if (marker == 0xDA || marker == 0xD9) break
                    if (marker == 0x00 || marker == 0x01 || marker == 0xD8 || marker in 0xD0..0xD7) {
                        pos += 2
                        continue
                    }
                    val length = ((bytes[pos + 2].toInt() and 0xFF) shl 8) or (bytes[pos + 3].toInt() and 0xFF)
                    val start = pos + 4
                    val end = start + length - 2
                    if (length < 2 || end > bytes.size) break
                    if (marker == 0xE1 && bytes.size > start + 6 && bytes[start] == 'E'.code.toByte() &&
                        bytes[start + 1] == 'x'.code.toByte() && bytes[start + 2] == 'i'.code.toByte() &&
                        bytes[start + 3] == 'f'.code.toByte() && bytes[start + 4] == 0.toByte()
                    ) {
                        result = bytes.copyOfRange(start + 6, end)
                        break
                    }
                    pos += 2 + length
                }
                result
            }
            bytes.size > 12 && bytes[0] == 0x89.toByte() && bytes[1] == 'P'.code.toByte() -> {
                var pos = 8
                var result: ByteArray? = null
                while (pos + 8 < bytes.size) {
                    val length = u32(bytes, pos, bigEndian = true).toInt()
                    val type = bytes[pos + 4]
                    val isExif = type == 'e'.code.toByte() && bytes[pos + 5] == 'X'.code.toByte() &&
                        bytes[pos + 6] == 'I'.code.toByte() && bytes[pos + 7] == 'f'.code.toByte()
                    val start = pos + 8
                    if (start + length > bytes.size) break
                    if (isExif) {
                        result = bytes.copyOfRange(start, start + length)
                        break
                    }
                    if (type == 'I'.code.toByte()) break // IDAT/IEND — eXIf дальше не встречается
                    pos = start + length + (length and 1)
                }
                result
            }
            bytes.size > 12 && bytes[0] == 'R'.code.toByte() && bytes[1] == 'I'.code.toByte() &&
                bytes[8] == 'E'.code.toByte() && bytes[9] == 'X'.code.toByte() &&
                bytes[10] == 'I'.code.toByte() && bytes[11] == 'F'.code.toByte() -> {
                val start = 12
                val length = u32(bytes, 4, bigEndian = false).coerceAtMost((bytes.size - start).toLong()).toInt()
                val hasPrefix = length > 6 && bytes[start] == 'E'.code.toByte() &&
                    bytes[start + 1] == 'x'.code.toByte() && bytes[start + 2] == 'i'.code.toByte() &&
                    bytes[start + 3] == 'f'.code.toByte() && bytes[start + 4] == 0.toByte() && bytes[start + 5] == 0.toByte()
                bytes.copyOfRange(start + if (hasPrefix) 6 else 0, start + length)
            }
            else -> null
        }
    }

    /** Имена тегов дат из IFD и вложенного Exif IFD; смещения — от начала TIFF-блока. */
    private fun parseTiffDateTags(tiff: ByteArray, ifdOffset: Int, depth: Int): Set<String> {
        if (ifdOffset + 6 > tiff.size) throw IOException("IFD за границами EXIF")
        val little = tiff[0] == 'I'.code.toByte() && tiff[1] == 'I'.code.toByte()
        if (!(little || (tiff[0] == 'M'.code.toByte() && tiff[1] == 'M'.code.toByte()))) {
            throw IOException("не TIFF")
        }
        val count = u16(tiff, ifdOffset, little)
        var subIfd = -1
        val found = mutableSetOf<String>()
        for (i in 0 until count) {
            val entry = ifdOffset + 2 + i * 12
            if (entry + 12 > tiff.size) break
            val tag = u16(tiff, entry, little)
            DATE_TAG_IDS[tag]?.let(found::add)
            if (tag == TIFF_EXIF_IFD_POINTER && depth == 0) subIfd = u32(tiff, entry + 8, little).toInt()
        }
        if (subIfd in 0 until tiff.size) found += parseTiffDateTags(tiff, subIfd, depth + 1)
        return found
    }

    private fun u16(bytes: ByteArray, offset: Int, little: Boolean): Int {
        val a = bytes[offset].toInt() and 0xFF
        val b = bytes[offset + 1].toInt() and 0xFF
        return if (little) a or (b shl 8) else (a shl 8) or b
    }

    private fun u32(bytes: ByteArray, offset: Int, bigEndian: Boolean): Long {
        fun part(i: Int) = (bytes[offset + i].toLong() and 0xFF)
        return if (bigEndian) {
            (part(0) shl 24) or (part(1) shl 16) or (part(2) shl 8) or part(3)
        } else {
            (part(3) shl 24) or (part(2) shl 16) or (part(1) shl 8) or part(0)
        }
    }
    
    /**
     * Форматирует дату в формат EXIF (yyyy:MM:dd HH:mm:ss)
     * @param timestamp Временная метка в миллисекундах
     * @return Строка даты в формате EXIF
     */
    private fun formatDateForExif(timestamp: Long): String {
        val formatter = SimpleDateFormat("yyyy:MM:dd HH:mm:ss", Locale.getDefault())
        return formatter.format(Date(timestamp))
    }
    
    /**
     * Добавляет все три тега дат (оцифровки, редактирования, съёмки) из метаданных файла,
     * если все даты в EXIF отсутствуют
     * @param context Контекст приложения
     * @param uri URI изображения
     * @param exif Объект ExifInterface
     * @param exifData Карта EXIF данных для добавления дат
     */
    private suspend fun addDigitizedDateFromFileMetadata(
        context: Context,
        uri: Uri,
        exif: ExifInterface,
        exifData: MutableMap<String, Any>,
        knownLastModifiedMs: Long? = null
    ) {
        try {
            // Проверяем, есть ли уже какие-то даты в EXIF
            if (checkDateAvailability(exif)) {
                LogUtil.processInfo("Даты уже присутствуют в EXIF, пропускаем добавление даты оцифровки")
                return
            }
            
            LogUtil.processInfo("Получаем дату модификации файла для установки как дату оцифровки")
            
            // Получаем дату модификации файла
            val fileModificationDate = knownLastModifiedMs ?: UriUtil.getFileLastModified(context, uri)
            
            if (fileModificationDate > 0) {
                val formattedDate = formatDateForExif(fileModificationDate)
                
                // Все три тега дат: MediaStore и галереи читают дату съёмки только из DateTimeOriginal
                exifData[ExifInterface.TAG_DATETIME_DIGITIZED] = formattedDate
                exifData[ExifInterface.TAG_DATETIME] = formattedDate
                exifData[ExifInterface.TAG_DATETIME_ORIGINAL] = formattedDate
                
                LogUtil.processInfo("Добавлены даты из метаданных файла: оцифровки, редактирования и съёмки = $formattedDate (исходная метка: ${Date(fileModificationDate)})")
            } else {
                LogUtil.processWarning("Не удалось получить дату модификации файла для URI: $uri")
            }
        } catch (e: Exception) {
            LogUtil.error(uri, "Добавление даты оцифровки из метаданных файла", e)
        }
    }
} 
