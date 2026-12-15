# Дата съёмки (`DateTimeOriginal`) в сжатой копии — Android

## Диагноз

Утверждение пользователя подтверждается кодом, но только для Android и только для одного случая.

| Случай | Что происходит сейчас |
|---|---|
| Android, у исходника **нет ни одной даты** в EXIF | `ExifUtil.addDigitizedDateFromFileMetadata` (`data/ExifUtil.kt:1553`) кладёт в карту только `DateTimeDigitized` и `DateTime` (из mtime). Из-за этого `ExifUtil.ensureMinimumDateTags` (`ExifUtil.kt:1060`) в `CompressImageUseCase.invoke` (`domain/CompressImageUseCase.kt:103`) видит «дата есть» и ничего не добавляет. В копию попадают даты оцифровки и редактирования **без** `DateTimeOriginal` — ровно симптом из запроса. |
| Android, у исходника есть неполный набор дат | Не затронуто: `ExifInterface.getAttribute` подставляет отсутствующий тег значением другого, в карте `DateTimeOriginal` оказывается. |
| Android, маркер пропуска / мелкие файлы / `fix-dates` | Не затронуто: пишут все три тега (`missingDateTags` → `fullDateTags`, `writeDatesInPlace`). |
| CLI | Не затронуто: `ExifHandler._date_changes` (`exif_handler.py:445`) в `_output_tiff`, `add_compression_marker` достраивает все три тега. |

То есть AGENTS.md («при полном отсутствии дат дописываются все три тега») уже описывает нужное поведение — код ему не соответствует.

Побочных эффектов на сортировку в галерее нет: mtime копии и так берётся из того же `dateSourceMs` (`MediaTimestampUtil.targetLastModifiedMs`).

## Изменения

1. `app/src/main/java/com/compressphotofast/data/ExifUtil.kt`, `addDigitizedDateFromFileMetadata` (~строка 1576): добавить
   `exifData[ExifInterface.TAG_DATETIME_ORIGINAL] = formattedDate` тем же значением, что и два других тега. Обновить KDoc и строку лога («оцифровки, редактирования и съёмки»).
   Действует на все ветки сжатия (`saveCompressed`, HEIC → JPEG), т.к. они применяют карту через `writeExifToArtifact` → `applyTags`.
2. `app/src/test/java/com/compressphotofast/data/WriteMissingDatesTest.kt` (Robolectric): регрессионный тест — JPEG без дат → `ExifUtil.readExifDataToMemory(context, uri)` возвращает все три тега с одинаковым значением `yyyy:MM:dd HH:mm:ss` текущей зоны. Существующий тест `ensureMinimumDateTags - пустая карта…` остаётся.

Достаточно одной правки в шаге 1: функция вызывается только из `extractExifData` (`ExifUtil.kt:445`), иные читатели (`readSourceExif`) идут через ту же карту.

## Вне рамок

- Источник дат в Android остаётся mtime; цепочка CLI «имя файла → маркер → папка → mtime» — отдельное решение владельца (CLI-расширение), здесь не портируется.
- Файл только с `GPSDateStamp` (дата без времени) без трёх тегов дат остаётся без `DateTimeOriginal`, как исходник.
- HEIC-оригиналы (EXIF не пишется, маркер переименованием) и CLI не меняются.

## Проверка

- `./gradlew assembleDebug`
- `./gradlew testDebugUnitTest` (юнит-тесты; instrumentation не нужна — Android API в изменении не затронуто).
- После успешной сборки — навык `apk` (изменён `app/src/main/**`), затем обновить AGENTS.md навыком `agents-updater`, если формулировка инварианта требует уточнения.
