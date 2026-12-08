# Одна работа WorkManager на ручной батч (вместо 17 тыс.)

## Контекст и диагноз

- Падение `ForegroundServiceDidNotStartInTimeException` устранено (setForeground только у одиночной ручной работы), пакетная постановка `enqueueBatch` добавлена. Новая проблема — темп.
- Лог 08.12: старая сборка (09:05) — ~15 файлов/с при короткой очереди; новая (10:18) — 17351 expedited-работа в очереди, воркер стартует раз в ~105 с при 60 мс на файл; строка «Пакетная постановка: принято N» не появилась за 2,5 мин (`enqueueBatch` не вернулся, `setExpectedCount` не вызван).
- Причина: WorkManager деградирует на тысячах записей в своей БД (вставка/завершение/выбор работы — O(n)). Раньше маскировалось постановкой по одному URI. Гипотеза «квота expedited» неверна.
- Решение (согласовано с владельцем): ручной батч = **одна** работа, которая идёт по списку URI. Очередь WorkManager — 1 запись вместо 17 тыс.

## Решения

- Список URI — не в `Data` (лимит 10 КБ), а в файле `filesDir/batch/<batchId>.uris` (URI в строке, UTF-8). Курсор — `filesDir/batch/<batchId>.pos` (одно число).
- Уникальное имя работы: `batch_<batchId>`; политика `KEEP`; expedited + `OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST`; общий тег `Constants.WORK_TAG_COMPRESSION`.
- Transient-сбой одного URI (retry-ветки: pending, IOException, OOM, timeout и т.п.) — не `Result.retry()` всей работы, а постановка этого URI в прежнюю одиночную работу с тем же `batchId` (существующий `buildFinalWorkRequest` с retry/backoff WorkManager). Отчёт в батч она делает сама. Очередь остаётся короткой (только проблемные).
- Курсор пишется после каждого URI; после kill/останова работа продолжается с места остановки. По завершении оба файла удаляются.
- Batch mode — без `setForeground` (уже так: `shouldShowForeground` = false при `batchId`).
- Итог батча по-прежнему живёт в памяти (`CompressionBatchTracker`) — потеря при смерти процесса вне объёма (как раньше).
- Одиночные работы (auto, одиночная ручная, legacy) не меняются по поведению.

## Задачи

1. **`util/Constants.kt`** — `WORK_BATCH_FILE` (путь к списку URI), `WORK_BATCH_ID` уже есть (`WORK_BATCH_ID`). Флаг очистки legacy-очереди — ключ в `SettingsManager` (напр. `PREF_LEGACY_BATCH_QUEUE_PURGED`).

2. **`domain/CompressionWorkScheduler.kt`**
   - Переписать `enqueueBatch(uris, batchId): Int`:
     - пропустить URI под process-local lock (`uriProcessingTracker.isProcessing`) — как сейчас;
     - дедуп по `digest(uri)`;
     - записать оставшиеся URI в файл (по строке), fsync не обязателен;
     - один `enqueueUniqueWork("batch_<batchId>", KEEP, buildBatchWorkRequest(...))` с input: quality, maxResolution, batchId, путь файла, `WORK_ORIGIN = MANUAL`, `discoveredAt`; `.await()`;
     - вернуть число записанных URI; лог `Пакетная постановка батча $batchId: принято N из M`.
     - Снимок очереди по тегу (`getWorkInfosByTagFlow`) больше не нужен — убрать.
   - Добавить `suspend fun enqueueRetryUris(uris: List<Uri>, batchId: String, quality: Int, maxResolution: Int, discoveredAt: Long)` — одиночные работы через существующий `buildFinalWorkRequest(expedited = true)`, `ExistingWorkPolicy.REPLACE`.
   - Добавить `suspend fun purgeLegacyBatchQueue()` — `cancelAllWorkByTag(WORK_TAG_COMPRESSION)` + `pruneWork()` (одноразово, см. п. 6).

3. **`worker/ImageCompressionWorker.kt`** — пакетный режим в том же классе (без нового DI-компонента):
   - Тело `doWork()` для одного URI вынести в `private suspend fun processUri(imageUri: Uri): UriVerdict`, где `sealed class UriVerdict { Completed; Retry(reason, maxAttempts, error) }`. Пер-URI состояние (`batchOutcomeReported`, `markRecentlyProcessed`, `snapshotDisplayName`, lock/gate ownership) — локально в `processUri`; `finally` (снятие gate/lock, `addRecentlyProcessedUri`) выполняется на каждый URI.
   - `retryOrFinish` → возвращает `UriVerdict`; `runAttemptCount` передавать параметром (0 в пакетном режиме).
   - `doWork()`: если во input есть `WORK_BATCH_FILE` → `processBatch()`; иначе — прежний путь (`processUri` + маппинг verdict → `Result`).
   - `processBatch()`: прочитать строки; стартовый индекс — из `.pos` (нет файла — 0); цикл с `ensureActive()` перед каждым URI; verdict `Retry` — копить в `retryUris`; после каждого URI писать `.pos`; в `finally` при полном проходе удалить оба файла. `CancellationException` пробрасывать (курсор уже сохранён), при этом отчёт в батч за текущий URI — как сейчас (`FAILED`).
   - В конце: если `retryUris` непуст — `compressionWorkScheduler.enqueueRetryUris(...)`, они отчитаются сами.
   - Внедрить `CompressionWorkScheduler` (цикла в графе нет: scheduler зависит только от WorkManager/SettingsManager/UriProcessingTracker).
   - Уведомления/foreground в пакетном режиме не менять (`updateForegroundForMode` уже no-op при `batchId`).

4. **`ui/MainViewModel.kt`** — без изменений по контракту (`createIntentBatch` → `enqueueBatch` → `setExpectedCount`). Проверить, что после `enqueueBatch` счётчик совпадает с числом строк файла.

5. **Тесты**
   - Переписать `util/CompressionWorkSchedulerBatchTest.kt`: батч ставит одну unique-работу `batch_<id>` (тег `WORK_TAG_COMPRESSION`), список URI записывается в файл, дедуп + пропуск URI под lock, возвращаемое число = числу строк.
   - `ImageCompressionWorkerTest.kt`: пакетный режим — 3 URI (2 завершённых + 1 retry) → оба отчёта в батч, курсор двигается, после полного прохода файлы удалены, retry-URI поставлены одиночными работами (мок scheduler), отмена в середине сохраняет курсор и файлы остаются; одиночный путь — существующие тесты зелёные.
   - `MainViewModelTest.kt`, `CompressionWorkSchedulerDedupTest.kt`, `ImageProcessingUtilWorkRequestTest.kt` — поправить сигнатуры, если изменились.

6. **Одноразовая очистка старой очереди на телефоне** — `CompressPhotoApp.onCreate` после init WorkManager: если флаг не стоит — `purgeLegacyBatchQueue()` (отмена по тегу + prune) и сброс отметки HISTORY-catch-up, чтобы отмененные отложенные auto-работы были заново найдены сканом; затем `GalleryReconciliationWorker.schedule(ctx, catchUp = true)`. Отметки хранить в `SettingsManager`; сброс — в @ApplicationScope, чтобы не грузить onCreate.
7. **AGENTS.md** — обновить записи про ручной батч (навык `agents-updater`): одна работа на батч, файл списка/курсора, retry через одиночные работы, одноразовая очистка очереди.

8. **Сборка/проверка** — `./gradlew :app:compileDebugKotlin`, `./gradlew testDebugUnitTest` (~5 мин), `./gradlew assembleDebug`; опубликовать APK навыком `apk` (изменён runtime-код). Собрать APK и опубликовать ссылку.

## Риски / открытые вопросы

- Длинная работа без foreground при выключенном мониторинге: процесс может быть убит в фоне — работа перезапустится с курсора (приемлемо, согласовано).
- Очистка по тегу отменит и отложенные auto-работы; догонит HISTORY-скан (не чаще раза в 12 ч) — поэтому в `purge` включён сброс отметки catch-up.
- Кэш EXIF (OptimizedCacheUtil) и `UriProcessingTracker.addRecentlyProcessedUri` — поведение прежнее.
- Длительность expedited: WorkManager сам переведёт работу в non-expedited при исчерпании квоты (политика `RUN_AS_NON_EXPEDITED_WORK_REQUEST`).

## Критерий приемки

- В логе телефона: «Пакетная постановка батча … принято 17351 из 17351» в пределах нескольких секунд после выбора папки; далее `ImageCompressionWorker.doWork() НАЧАЛО` по каждому файлу с интервалом ~50–100 мс; нет `FATAL`, нет таймаута батча.
- Все unit-тесты зелёные; APK опубликован.
