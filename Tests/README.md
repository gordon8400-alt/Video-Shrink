# Тесты VideoShrink Suite

Запускать из корня репозитория (нужны установленные flet/flet-video; для
`core_test.py` — ffmpeg/ffprobe в PATH):

```
python Tests/smoke_test.py    # UI: построение всех вкладок с данными, 18 проверок
python Tests/core_test.py     # ядро: скан -> кодирование -> замена -> дубликаты
```

`smoke_test.py` не трогает файлы на диске (мок-страница + фиктивные данные в
`/tmp/vshrink_fake`). `core_test.py` создаёт тестовые клипы в `/tmp/vshrink_test`
и полноценно прогоняет кодирование на CPU (libx265).
