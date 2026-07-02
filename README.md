<div align="center">

# Spotify Music Downloader

### Локальный Spotify-метадата-матчер и загрузчик MP3 с удобным веб-интерфейсом

[![Version](https://img.shields.io/badge/version-v3.0.0--beta.2-1ed760?style=flat-square)](https://github.com/Dunterbabochka/SpotifyMusicDownloader/releases)
[![CI](https://github.com/Dunterbabochka/SpotifyMusicDownloader/actions/workflows/ci.yml/badge.svg)](https://github.com/Dunterbabochka/SpotifyMusicDownloader/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11–3.14-3776ab?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-GPL--3.0-blue?style=flat-square)](LICENSE)

Spotify используется как источник метаданных. Аудио подбирается на выбранных
пользователем внешних сервисах и сохраняется с обложкой и ID3-тегами.

<img src="docs/screenshots/playlist.png" alt="Загруженный Spotify-плейлист" width="920">

</div>

> [!IMPORTANT]
> Проект находится в стадии **Beta**. Перед загрузкой большого плейлиста
> проверьте несколько треков вручную.

## Зачем этот проект

- один локальный интерфейс вместо нескольких консольных инструментов;
- Spotify-треки, альбомы и плейлисты любого размера;
- автоматический поиск на YouTube Music, YouTube, SoundCloud и MP3Party;
- сопоставление по названию, исполнителю, длительности, альбому и explicit;
- обложки, расширенные ID3-теги, тексты песен, `.lrc` и `.m3u8`;
- ручной «парашют» для сложных, редких и перезалитых треков;
- отчёты, отмена заданий, кэш и обработка уже скачанных файлов;
- отображение фактического источника каждого результата.

## Интерфейс

### Проверка совпадений до загрузки

<div align="center">
  <img src="docs/screenshots/match-preview.png" alt="Предварительная проверка совпадений" width="900">
</div>

Программа показывает источник и уверенность для каждого найденного кандидата,
чтобы сомнительные совпадения можно было заметить заранее.

### Готовые треки и фактические источники

<div align="center">
  <img src="docs/screenshots/completed-downloads.png" alt="Завершённые загрузки и источники" width="900">
</div>

После обработки рядом с каждым треком отображается реальный источник аудио.
Отдельный файл можно скачать повторно прямо из списка.

<details>
<summary><strong>Настройки источников, качества и файлов</strong></summary>
<br>
<div align="center">
  <img src="docs/screenshots/settings.png" alt="Настройки загрузки" width="315">
</div>
</details>

## Быстрый запуск

### Требования

- Windows 10/11;
- Python 3.11–3.14;
- [FFmpeg](https://ffmpeg.org/download.html);
- [Deno](https://deno.com/) — рекомендуется для части YouTube-видео.

### Установка

```powershell
git clone https://github.com/Dunterbabochka/SpotifyMusicDownloader.git
cd SpotifyMusicDownloader
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py
```

Откройте <http://localhost:8000>. Запуск от администратора не требуется:
сервер по умолчанию доступен только на `127.0.0.1`.

FFmpeg и Deno можно добавить в `PATH` либо положить `ffmpeg.exe` и `deno.exe`
рядом с `main.py`.

## YouTube cookies

Для YouTube Premium или при ограничениях YouTube экспортируйте cookies в
Netscape-формате и сохраните как `cookies.txt` рядом с `main.py`.

> [!CAUTION]
> Никому не отправляйте `cookies.txt` и не добавляйте его в Git. Файл уже
> исключён через `.gitignore`.

## Основные настройки

Настройки источников, качества, совпадений, текстов и дубликатов доступны
непосредственно в интерфейсе. Дополнительные параметры запуска:

| Переменная | Назначение | По умолчанию |
|---|---|---|
| `SMD_DOWNLOADS_DIR` | папка загрузок | `Desktop/SpotifyDownloads` или `Music/SpotifyDownloads` |
| `SMD_DATA_DIR` | кэш и отчёты | системная папка данных приложения |
| `SMD_COOKIES_FILE` | путь к cookies | `./cookies.txt` |
| `SMD_CONCURRENCY` | параллельные загрузки | `3` |
| `SMD_MAX_TRACKS` | треков в одном задании | `5000` |
| `SMD_HOST` | адрес сервера | `127.0.0.1` |
| `SMD_PORT` | порт | `8000` |
| `SMD_LOG_LEVEL` | уровень журнала | `INFO` |

Если вы намеренно меняете `SMD_HOST` на `0.0.0.0`, самостоятельно добавьте
аутентификацию и сетевые ограничения.

## Проверка проекта

```powershell
python -m pip install -e ".[dev]"
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
```

GitHub Actions автоматически выполняет эти проверки на Python 3.11 и 3.14.

## Известные ограничения

- MP3Party может возвращать HTTP 451 при использовании VPN или прокси;
- доступность внешних источников может меняться независимо от проекта;
- ремиксы, перезаливы и clean/explicit-версии иногда требуют ручной проверки;
- приложение предназначено для локального запуска одним пользователем.

## Ответственное использование

Проект предназначен для личного использования с материалами, которые
пользователь имеет право загружать. Соблюдайте условия использования источников
и применимое законодательство. Репозиторий не содержит и не распространяет
аудиофайлы.

## Происхождение и лицензия

Подходы к модели трека, скорингу совпадений, дубликатам и метаданным вдохновлены
[spotDL 4.5](https://github.com/spotDL/spotify-downloader). Код этого проекта
остаётся самостоятельным и не импортирует локальную копию spotDL.

Spotify Music Downloader распространяется по лицензии
[GNU General Public License v3.0](LICENSE). Производные версии при
распространении также должны сохранять открытый исходный код на условиях GPLv3.

## Обратная связь

Нашли ошибку или неудачное совпадение? Создайте
[Issue](https://github.com/Dunterbabochka/SpotifyMusicDownloader/issues) и
приложите название трека, выбранный источник и обезличенный фрагмент журнала.

- История изменений: [CHANGELOG.md](CHANGELOG.md)
- Безопасность: [SECURITY.md](SECURITY.md)
