<div align="center">

  <!-- Логотипы (Используем надежный источник SimpleIcons) -->
  <img src="https://cdn.simpleicons.org/spotify/1ED760" width="60" alt="Spotify Logo">
  &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://cdn.simpleicons.org/github/white">
    <source media="(prefers-color-scheme: light)" srcset="https://cdn.simpleicons.org/github/black">
    <img src="https://cdn.simpleicons.org/github/white" width="60" alt="GitHub Logo">
  </picture>

  <!-- Заголовок -->
  <h1>🎶 Spotify Web Downloader</h1>

  <!-- Описание -->
  <p><b>Лёгкий способ бесплатно скачать музыку со Spotify!</b> 🎧✨</p>

  <!-- Плашка с версией (Чтобы изменить, поменяй v2.0.0 в ссылке ниже) -->
  <img src="https://img.shields.io/badge/Версия-v2.2.0-5716a1?style=flat-square" alt="Version">
  <img src="https://img.shields.io/badge/Состояние-Неизвестно-c96500?style=flat-square" alt="Status">
    
</div>

<br>

### 💻 Стек технологий
<p>
  <img src="https://img.shields.io/badge/Python-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/Java-ED8B00?style=for-the-badge&logo=openjdk&logoColor=white" alt="Java">
  <img src="https://img.shields.io/badge/HTML5-E34F26?style=for-the-badge&logo=html5&logoColor=white" alt="HTML">
</p>

### 🤖 Разработка и ИИ
<p>
  Код написан в среде <b>Antigravity</b> с использованием ИИ-ассистентов:<br><br>
  <img src="https://img.shields.io/badge/Gemini%203.1-8E75B2?style=flat-square&logo=googlegemini&logoColor=white" alt="Gemini">
  &nbsp;
  <img src="https://img.shields.io/badge/Claude%20Opus%204.6-D97757?style=flat-square&logo=anthropic&logoColor=white" alt="Claude Opus">
</p>

---
## Нюансы

1. С недавнего времени для корректной работы программы требуется deno.exe.
  - Ссылка на офф. [Github репозиторий](https://github.com/denoland/deno/)
  - Ссылка на файл с [Google Drive](https://drive.google.com/file/d/1yFp8PP0etJw7YO6XVsTKasyD3BNbjm4l/view?usp=sharing)

2. Так-же для корректной установки песен с Youtube Music можно поместить в папку с программой ваш cookie файл.
(программа может работать и без него, но если сыпит ошибками - следует добавить)
  - Ссылка на [расширения для Chrome](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc)
    1. Заходите на Youtube
    2. В расширении нажимаете "Export"
    3. Переминуйте файл в "cookies.txt"
    4. Поместите в папку с программой

3. Для работы программы требуется запуск от имени администратора

4. Для корректной работы программы требуется PROXY или VPN
  - VPN или Proxy требуются только на моменте парсинга треков. После получения списка можно отключить VPN/PROXY для ускорения загрузки.
  - Рекомендуется использовать Happ или подобные программы
  - При некоторых PROXY или VPN сайт mp3party может работать некорректно или вообще не работать
    - в таком случае поменяйте регион

  (актуально для России на апрель 2026 года)
## Функции

- Установка плейлиста 100+ песен
- Установка отдельной песни или альбома

- Выбор сервиса для установки

## Сервисы для поиска песен
- MP3Party
- SoundCloud
- Youtube Music

## Запуск

1. Установите и распакуйте архив в любую папку

2. Передийте в папку с проектом

```bash
  cd my-project
```


3. Установите зависимости

```bash
  pip install -r requirements.txt
```

4. Запустите прогу от имени администратора

```bash
  python main.py
```

## Feedback

Если у вас возникли проблемы - напишите мне в Discord @dunter04ek
