# Сохранение даты съёмки в сжатом файле (сортировка в галереях)

## Проблема

После сжатия фото попадает вверху галереи. MediaProvider при скане (закрытие дескриптора записи и публикация `IS_PENDING → 0`) сбрасывает `datetaken` и восстанавливает его только эвристикой `ModernMediaScanner.parseOptionalDateTaken`: нужен `DateTimeOriginal`, и разница с mtime файла должна быть меньше 24 часов (либо в EXIF есть `OffsetTimeOriginal`/GPS). Приложение пишет файл с mtime = «сейчас», поэтому у фото старше суток `datetaken` остаётся NULL, и галерея уходит на запасную дату (`date_added`/`date_modified`). Правка `date_taken` через `update()` невозможна — колонка не изменяемая, `date_added` тоже.

## Решение (решено)

В обоих режимах ставить mtime сжатого файла равным дате съёмки до закрытия дескриптора и снятия `IS_PENDING`. В replace-режиме возвращается исходный mtime (обновление `DATE_MODIFIED` ради миниатюр больше не нужно — размер файла меняется).

Вне области: перенос `OffsetTime*`/`SubSecTime*` в `TAG_LIST`; файлы без `DateTimeOriginal` (инвариант «DateTimeOriginal не выдумывается»); `date_added` копий в режиме отдельной папки (система перезаписывает его); CLI.

## Правило расчёта целевого mtime

Чистая функция (unit-тестируемая), вход: `Map<String, Any>` EXIF и `sourceMtimeMs: Long?`:

1. `dtoMs` = `DateTimeOriginal` (+ `SubSecTimeOriginal`, если есть) в формате `yyyy:MM:dd HH:mm:ss`, разобранный в `TimeZone.getDefault()` (так же парсит сканер). Не берётся, если тега нет, строка не разбирается или значение вне `[1970-01-02 ; now + 24 ч]`.
2. `dtoMs` есть и `sourceMtimeMs > 0` и `|sourceMtimeMs − dtoMs| < 24 ч` → **`sourceMtimeMs`** (истинный момент: сканер сам вычислит смещение пояса — верно для снимков из путешествий).
3. Иначе при наличии `dtoMs` → **`dtoMs`** (сканер даст смещение 0).
4. Без `dtoMs` → **`sourceMtimeMs`**, если > 0; иначе ничего не менять.

## Изменения

1. `data/MediaStoreUtil.kt`
   - `SaveRequest`: поле `targetLastModifiedMs: Long?`.
   - `writeDurably(...)`: после `fileDescriptor.sync()` — `android.system.Os.utimes(fd, [timespec, timespec])` (atime = mtime = target), если target задан. `ErrnoException` — не фатально: warning в лог, файл публикуется как раньше. Вызов до выхода из `pfd.use` (до close-скана).
   - `saveCompressedImageFromFile(...)`: новый параметр `targetLastModifiedMs: Long? = null` (default — существующие вызовы/моки тестов не ломаются), прокинуть в `SaveRequest` во всех ветках (`saveToNewEntry`, fallback при отсутствии backup, `replaceInPlace`).
   - `replaceInPlace`: в ветке успешного rollback после неудачной записи восстановить mtime оригинала по пути файла (`UriUtil.getFilePathFromUri` + `File.setLastModified`, best-effort).
   - `refreshMediaStoreEntry`: оставить вызов, обновить комментарий (скан обновляет `_size`; `DATE_MODIFIED` теперь равен восстановленному mtime).
2. `domain/CompressImageUseCase.kt`: посчитать target по правилу из `exifDataWithDates` и `dateSourceMs` (уже есть, строки 95–102) и передать в `MediaStoreUtil.saveCompressedImageFromFile`.
3. Функция расчёта — в `data/` (например `data/MediaTimestampUtil.kt`, `object`, без зависимостей), используется только use case.
4. `data/MediaStoreDateUtil.kt`: исправить вводящий в заблуждение комментарий (с 15) — `DATE_ADDED` перезаписывается MediaProvider.
5. Проверить `grep`-ом всех вызывов `saveCompressedImageFromFile` в `app/src/main`, `test`, `androidTest` и обновить при необходимости.

## Риски и проверки на них

- **Миниатюры в replace-режиме** могут кэшироваться по `date_modified` → проверка на телефоне Samsung: пережать несколько фото, убедиться, что миниатюра и порядок обновились.
- **`Os.utimes` на дескрипторе MediaStore** может быть запрещён на отдельных прошивках → при `ErrnoException` поведение как сегодня (лог в debug-сборке покажет).
- TOCTOU-проверки (`isFileUnchanged`) сравнивают только размер — mtime не влияет. Маркер эффективности от mtime не зависит. HEIC rename-маркер использует mtime *исходного* HEIC до перезаписи — не затрагивается.
- `ImageCompressionWorker.kt:518` и `ExifDateFixUseCase` читают mtime *исходника* до сжатия — не затрагиваются.

## Тесты

- Unit (`testDebugUnitTest`), новая тестовая группа для функции расчёта: DTO + близкий mtime → mtime; DTO + далёкий/нулевой mtime → dtoMs; без DTO → mtime; без DTO и mtime → null; битый/будущий/дорический DTO → игнорируется; `SubSecTimeOriginal` учитывается; переход DST.
- `MediaStoreUtil`: mock `Os`/дескриптор недоступен в Robolectric для utimes → проверить минимум, что параметр доходит до `SaveRequest` и что при target = null поведение не изменилось (существующие тесты проходят).

## Валидация

1. `./gradlew assembleDebug`, `./gradlew testDebugUnitTest`.
2. Собрать и опубликовать APK навыком `apk`.
3. На телефоне Samsung: пережать старое фото в обоих режимах, затем
   `adb shell content query --uri content://media/external/images/media --projection _display_name:datetaken:date_added:date_modified --where "_display_name LIKE '%…%'"`
   — ожидается `datetaken` = дата съёмки, `date_modified` = дата съёмки; визуально проверить порядок в Галерее и миниатюры. Дополнительно открыть Photo Picker / Google Photos.
4. Обновить `AGENTS.md` навыком `agents-updater` (инвариант дат: mtime сжатого файла = дата съёмки, почему — эвристика `parseOptionalDateTaken`).
