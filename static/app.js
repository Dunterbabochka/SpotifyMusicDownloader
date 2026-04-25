/**
 * Spotify Music Downloader — Frontend Logic
 * ==========================================
 * Fetch API для анализа плейлиста + WebSocket для скачивания с прогрессом.
 */

// ─── Глобальное состояние ──────────────────────────────────────────────────
let allTracks = [];          // Все треки из плейлиста
let downloadedFiles = {};    // { track_id: { filename, is_parachute } }
let isDownloading = false;   // Флаг процесса скачивания
let ws = null;               // WebSocket-соединение
let parachuteWs = null;      // WebSocket для парашют-модалки

// Таймер
let downloadTimer = null;
let downloadStartTime = 0;

// ─── DOM-элементы ──────────────────────────────────────────────────────────
const $url = document.getElementById('playlist-url');
const $btnAnalyze = document.getElementById('btn-analyze');
const $spinner = document.getElementById('input-spinner');
const $welcome = document.getElementById('welcome-screen');
const $playlistInfo = document.getElementById('playlist-info');
const $tracksContainer = document.getElementById('tracks-container');
const $tracksList = document.getElementById('tracks-list');
const $errorContainer = document.getElementById('error-container');
const $errorText = document.getElementById('error-text');
const $bottomBar = document.getElementById('bottom-bar');
const $btnDownload = document.getElementById('btn-download');
const $btnDownloadText = document.getElementById('btn-download-text');
const $progressText = document.getElementById('progress-text');
const $timerText = document.getElementById('timer-text');
const $globalProgressBar = document.getElementById('global-progress-bar');
const $selectedCount = document.getElementById('selected-count');
const $savePathLabel = document.getElementById('save-path-label');

// ─── Анализ плейлиста ──────────────────────────────────────────────────────

async function analyzePlaylist() {
    const url = $url.value.trim();
    if (!url) {
        showToast('Введите ссылку на плейлист Spotify', 'warning');
        $url.focus();
        return;
    }

    // Сброс UI
    hideError();
    setLoading(true);

    const fetchMode = document.getElementById('fetch-mode') ? document.getElementById('fetch-mode').value : 'combo';

    try {
        const response = await fetch('/api/fetch_playlist', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: url, fetch_mode: fetchMode }),
        });

        if (!response.ok) {
            const err = await response.json();
            throw new Error(err.detail || 'Не удалось получить плейлист');
        }

        const data = await response.json();
        allTracks = data.tracks;
        downloadedFiles = {};

        // Отображаем информацию о плейлисте
        renderPlaylistInfo(data);
        renderTracks(data.tracks);

        $welcome.classList.add('hidden');
        $playlistInfo.classList.remove('hidden');
        $tracksContainer.classList.remove('hidden');
        $bottomBar.classList.remove('hidden');

        updateSelectedCount();
        showToast(`Найдено ${data.total_tracks} треков`, 'success');

    } catch (error) {
        showError(error.message);
        showToast('Ошибка при анализе плейлиста', 'error');
    } finally {
        setLoading(false);
    }
}

// ─── Рендер информации о плейлисте ─────────────────────────────────────────

function renderPlaylistInfo(data) {
    document.getElementById('playlist-name').textContent = data.playlist_name;
    document.getElementById('playlist-owner').textContent = data.playlist_owner;
    document.getElementById('playlist-count').textContent = `${data.total_tracks} треков`;

    const cover = document.getElementById('playlist-cover');
    if (data.playlist_image) {
        cover.src = data.playlist_image;
        cover.classList.remove('hidden');
    } else {
        cover.classList.add('hidden');
    }
}

// ─── Рендер списка треков ──────────────────────────────────────────────────

function renderTracks(tracks) {
    $tracksList.innerHTML = '';

    tracks.forEach((track, index) => {
        const row = document.createElement('div');
        row.id = `track-${track.id}`;
        row.className = 'track-row flex items-center gap-4 px-5 py-3';
        row.style.animationDelay = `${index * 30}ms`;
        row.classList.add('animate-fade-in');

        // Форматирование длительности
        const mins = Math.floor(track.duration_ms / 60000);
        const secs = Math.floor((track.duration_ms % 60000) / 1000);
        const duration = `${mins}:${secs.toString().padStart(2, '0')}`;

        row.innerHTML = `
            <!-- Чекбокс -->
            <input type="checkbox" class="custom-checkbox track-checkbox" data-track-id="${track.id}" checked onchange="updateSelectedCount()">

            <!-- Номер -->
            <span class="text-xs text-white/30 w-6 text-right flex-shrink-0">${index + 1}</span>

            <!-- Обложка -->
            <img src="${track.cover_url || ''}" alt=""
                 class="w-10 h-10 rounded-lg object-cover flex-shrink-0 bg-white/5"
                 onerror="this.style.display='none'">

            <!-- Инфо о треке -->
            <div class="flex-1 min-w-0 pr-4">
                <p class="text-sm font-medium text-white truncate">${escapeHtml(track.title)}</p>
                <p class="text-xs text-spotify-light truncate">${escapeHtml(track.artist)} · ${escapeHtml(track.album)}</p>
            </div>

            <!-- Новый тонкий прогресс-бар по центру -->
            <div class="progress-bar-container hidden" id="progress-container-${track.id}" style="flex: 1; margin: 0 20px;">
                <div class="progress-bar-bg" style="height: 6px;">
                    <div id="progress-bar-${track.id}" class="progress-bar-fill" style="width: 0%"></div>
                </div>
            </div>

            <!-- Длительность -->
            <span class="text-xs text-white/30 flex-shrink-0 w-10 text-right">${duration}</span>

            <!-- Статус -->
            <div id="status-${track.id}" class="flex-shrink-0 w-28 flex items-center justify-end">
                <!-- Здесь будет статус скачивания -->
            </div>

            <!-- Кнопка скачивания (после завершения) -->
            <div id="download-btn-${track.id}" class="flex-shrink-0 w-8"></div>
        `;

        $tracksList.appendChild(row);
    });
}

// ─── Скачивание выбранных треков ───────────────────────────────────────────

function startDownload() {
    if (isDownloading) return;

    const selectedTracks = getSelectedTracks();
    if (selectedTracks.length === 0) {
        showToast('Выберите хотя бы один трек', 'warning');
        return;
    }

    isDownloading = true;
    $btnDownload.disabled = true;
    $btnDownloadText.textContent = 'Скачивание...';
    $globalProgressBar.style.width = '0%';
    $progressText.textContent = `0 / ${selectedTracks.length}`;

    if ($timerText) {
        $timerText.classList.remove('hidden');
        $timerText.textContent = '00:00';
        downloadStartTime = Date.now();
        if (downloadTimer) clearInterval(downloadTimer);
        downloadTimer = setInterval(() => {
            const elapsed = Math.floor((Date.now() - downloadStartTime) / 1000);
            const m = String(Math.floor(elapsed / 60)).padStart(2, '0');
            const s = String(elapsed % 60).padStart(2, '0');
            $timerText.textContent = `${m}:${s}`;
        }, 1000);
    }

    let completed = 0;
    const totalTracks = selectedTracks.length;

    const selectedServices = Array.from(document.querySelectorAll('.service-cb:checked')).map(cb => cb.value);
    const cbParachute = document.getElementById('cb-parachute');
    const parachuteChecked = cbParachute ? cbParachute.checked : false;

    // WebSocket подключение
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(`${protocol}//${window.location.host}/ws/download`);

    ws.onopen = () => {
        // Отправляем список треков
        ws.send(JSON.stringify({ tracks: selectedTracks, services: selectedServices, use_parachute: parachuteChecked }));
    };

    ws.onmessage = (event) => {
        const msg = JSON.parse(event.data);

        // Финальное сообщение — все скачано
        if (msg.status === 'all_done') {
            onAllDone(totalTracks);
            return;
        }

        // Глобальная ошибка
        if (msg.error && !msg.track_id) {
            showToast(`Ошибка: ${msg.error}`, 'error');
            onAllDone(totalTracks);
            return;
        }

        // Обновление статуса конкретного трека
        const trackId = msg.track_id;
        if (!trackId) return;

        updateTrackStatus(trackId, msg.status, msg.progress, msg.error, msg.filename, msg.is_parachute);

        // Обновляем глобальный прогресс
        if (msg.status === 'done' || msg.status === 'error') {
            completed++;
            const pct = Math.round((completed / totalTracks) * 100);
            $globalProgressBar.style.width = `${pct}%`;
            $progressText.textContent = `${completed} / ${totalTracks}`;

            if (msg.status === 'done' && msg.filename) {
                downloadedFiles[trackId] = { filename: msg.filename, is_parachute: msg.is_parachute };
            }
        }
    };

    ws.onerror = () => {
        showToast('Ошибка WebSocket-соединения', 'error');
        onAllDone(totalTracks);
    };

    ws.onclose = () => {
        if (isDownloading) {
            onAllDone(totalTracks);
        }
    };
}

function onAllDone(totalTracks) {
    isDownloading = false;
    $btnDownload.disabled = false;
    $btnDownloadText.textContent = 'Скачать выбранные';

    // Собираем парашют-треки
    const parachuteTracks = [];
    for (const [trackId, info] of Object.entries(downloadedFiles)) {
        if (info.is_parachute) {
            const track = allTracks.find(t => t.id === trackId);
            if (track) parachuteTracks.push(track);
        }
    }

    if (parachuteTracks.length > 0) {
        showToast(`Скачивание завершено. ${parachuteTracks.length} трек(ов) попали в «парашют» 🪂`, 'warning');
        setTimeout(() => openParachuteModal(parachuteTracks), 600);
    } else {
        showToast(`✅ Все треки успешно сохранены в папку!`, 'success');
        stopTimer();
    }
}

function stopTimer() {
    if (downloadTimer) {
        clearInterval(downloadTimer);
        downloadTimer = null;
    }
}

// ─── Обновление UI статуса трека ───────────────────────────────────────────

function updateTrackStatus(trackId, status, progress, error, filename, is_parachute) {
    const $status = document.getElementById(`status-${trackId}`);
    const $progressContainer = document.getElementById(`progress-container-${trackId}`);
    const $progressBar = document.getElementById(`progress-bar-${trackId}`);
    const $downloadBtn = document.getElementById(`download-btn-${trackId}`);

    if (!$status) return;

    switch (status) {
        case 'searching':
            $status.innerHTML = `<span class="status-badge bg-blue-500/20 text-blue-300">🔍 Поиск...</span>`;
            if ($progressContainer) $progressContainer.classList.remove('hidden');
            $progressBar.style.width = '0%';
            $progressBar.classList.remove('error');
            break;

        case 'downloading':
            const pct = Math.round(progress || 0);
            $status.innerHTML = `<span class="status-badge bg-yellow-500/15 text-yellow-300">⬇ ${pct}%</span>`;
            $progressBar.style.width = `${pct}%`;
            break;

        case 'tagging':
            $status.innerHTML = `<span class="status-badge bg-purple-500/20 text-purple-300">🏷 Теги...</span>`;
            $progressBar.style.width = '100%';
            break;

        case 'done':
            const parachuteIcon = is_parachute ? ' <span title="Скачан \'парашут\'">🪂</span>' : '';
            $status.innerHTML = `<span class="status-badge bg-green-500/20 text-green-300">✓ Готово${parachuteIcon}</span>`;
            $progressBar.style.width = '100%';
            if (filename) {
                const encodedFilename = filename.split('/').map(encodeURIComponent).join('/');
                $downloadBtn.innerHTML = `
                    <a href="/api/download_file/${encodedFilename}" download
                       class="text-spotify-light hover:text-white transition" title="Скачать файл">
                        <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
                            <path stroke-linecap="round" stroke-linejoin="round"
                                  d="M3 16.5v2.25A2.25 2.25 0 005.25 21h13.5A2.25 2.25 0 0021 18.75V16.5M16.5 12L12 16.5m0 0L7.5 12m4.5 4.5V3"/>
                        </svg>
                    </a>
                `;
            }
            break;

        case 'error':
            $status.innerHTML = `<span class="status-badge bg-red-500/20 text-red-300" title="${escapeHtml(error || '')}">✗ Ошибка</span>`;
            $progressBar.style.width = '100%';
            $progressBar.classList.add('error');
            break;
    }
}

// ─── Управление чекбоксами ─────────────────────────────────────────────────

function toggleAll(checked) {
    document.querySelectorAll('.track-checkbox').forEach(cb => {
        cb.checked = checked;
    });
    updateSelectedCount();
}

function updateSelectedCount() {
    const total = document.querySelectorAll('.track-checkbox').length;
    const selected = document.querySelectorAll('.track-checkbox:checked').length;
    $selectedCount.textContent = `${selected} из ${total} выбрано`;
}

function getSelectedTracks() {
    const selectedIds = new Set();
    document.querySelectorAll('.track-checkbox:checked').forEach(cb => {
        selectedIds.add(cb.dataset.trackId);
    });
    return allTracks.filter(t => selectedIds.has(t.id));
}

// ─── Выбор папки для сохранения ──────────────────────────────────────────────

async function selectFolder() {
    try {
        const response = await fetch('/api/select_folder', { method: 'POST' });
        const data = await response.json();
        if (data.status === 'success') {
            $savePathLabel.textContent = data.folder;
            showToast('Папка для сохранения изменена!', 'success');
        }
    } catch (error) {
        showToast('Не удалось открыть диалог выбора папки.', 'error');
    }
}

// ─── Утилиты UI ────────────────────────────────────────────────────────────

function setLoading(loading) {
    $btnAnalyze.disabled = loading;
    $spinner.classList.toggle('hidden', !loading);
    if (loading) {
        $btnAnalyze.querySelector('svg').classList.add('animate-spin');
    } else {
        $btnAnalyze.querySelector('svg').classList.remove('animate-spin');
    }
}

function showError(message) {
    $errorText.textContent = message;
    $errorContainer.classList.remove('hidden');
    $playlistInfo.classList.add('hidden');
    $tracksContainer.classList.add('hidden');
    $bottomBar.classList.add('hidden');
}

function hideError() {
    $errorContainer.classList.add('hidden');
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

// ─── Тост-уведомления ──────────────────────────────────────────────────────

function showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');

    const colors = {
        success: 'bg-green-500/20 border-green-500/30 text-green-300',
        error: 'bg-red-500/20 border-red-500/30 text-red-300',
        warning: 'bg-yellow-500/20 border-yellow-500/30 text-yellow-300',
        info: 'bg-blue-500/20 border-blue-500/30 text-blue-300',
    };

    const icons = {
        success: '✓',
        error: '✗',
        warning: '⚠',
        info: 'ℹ',
    };

    const toast = document.createElement('div');
    toast.className = `toast glass px-4 py-3 rounded-xl text-sm flex items-center gap-2 ${colors[type] || colors.info} border`;
    toast.innerHTML = `<span>${icons[type] || 'ℹ'}</span> ${escapeHtml(message)}`;

    container.appendChild(toast);

    // Удаляем через 3 секунды
    setTimeout(() => {
        if (toast.parentNode) {
            toast.parentNode.removeChild(toast);
        }
    }, 3000);
}

// ─── Обработка Enter в поле ввода ──────────────────────────────────────────

$url.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
        analyzePlaylist();
    }
});

// ─── Управление dropdown сервисов ───────────────────────────────────────────

function toggleServicesMenu() {
    const menu = document.getElementById('services-menu');
    if (menu) {
        menu.classList.toggle('hidden');
    }
}

// Закрывать при клике вне меню
document.addEventListener('click', (e) => {
    const btn = document.getElementById('btn-services');
    const menu = document.getElementById('services-menu');
    if (btn && menu && !btn.contains(e.target) && !menu.contains(e.target)) {
        menu.classList.add('hidden');
    }
});

// ─── Модальное окно «Парашюты» ─────────────────────────────────────────────

function openParachuteModal(tracks) {
    const $modal = document.getElementById('parachute-modal');
    const $list = document.getElementById('parachute-list');
    const $counter = document.getElementById('parachute-counter');

    $list.innerHTML = '';
    $counter.textContent = `${tracks.length} трек(ов)`;

    tracks.forEach((track) => {
        const item = document.createElement('div');
        item.className = 'parachute-item';
        item.id = `parachute-item-${track.id}`;

        item.innerHTML = `
            <div class="flex items-center gap-3">
                <img src="${track.cover_url || ''}" alt=""
                     class="w-10 h-10 rounded-lg object-cover flex-shrink-0 bg-white/5"
                     onerror="this.style.display='none'">
                <div class="flex-1 min-w-0">
                    <p class="text-sm font-medium text-white truncate">${escapeHtml(track.title)}</p>
                    <p class="text-xs text-white/50 truncate">${escapeHtml(track.artist)} · ${escapeHtml(track.album)}</p>
                </div>
                <div id="parachute-badge-${track.id}" class="flex-shrink-0">
                    <span class="status-badge bg-yellow-500/15 text-yellow-300">🪂 Парашют</span>
                </div>
            </div>

            <div class="parachute-actions" id="parachute-actions-${track.id}">
                <button class="parachute-btn btn-green" onclick="parachuteRetry('${track.id}')">
                    🔄 Повторный поиск
                </button>
                <button class="parachute-btn btn-blue" onclick="parachuteToggleCustom('${track.id}')">
                    ✏️ Ввести название
                </button>
                <button class="parachute-btn btn-purple" onclick="parachuteToggleUrl('${track.id}')">
                    🔗 Указать ссылку
                </button>
            </div>

            <!-- Раскрывающийся блок: кастомное название -->
            <div id="parachute-custom-${track.id}" style="display:none;">
                <div class="parachute-expand">
                    <div class="flex gap-2 mb-2">
                        <input type="text" id="parachute-artist-${track.id}" placeholder="Исполнитель" value="${escapeHtml(track.artist)}">
                        <input type="text" id="parachute-title-${track.id}" placeholder="Название" value="${escapeHtml(track.title)}">
                    </div>
                    <button class="parachute-btn btn-green" onclick="parachuteRetryCustom('${track.id}')">
                        🔍 Искать по этим данным
                    </button>
                </div>
            </div>

            <!-- Раскрывающийся блок: URL -->
            <div id="parachute-url-${track.id}" style="display:none;">
                <div class="parachute-expand">
                    <div class="flex gap-2">
                        <input type="text" id="parachute-url-input-${track.id}" placeholder="Вставьте ссылку (YouTube, SoundCloud, прямая ссылка на mp3)" style="flex:1;">
                        <button class="parachute-btn btn-purple" onclick="parachuteDownloadUrl('${track.id}')">
                            ⬇ Скачать
                        </button>
                    </div>
                </div>
            </div>

            <!-- Статус -->
            <div class="parachute-status" id="parachute-status-${track.id}"></div>
        `;

        $list.appendChild(item);
    });

    $modal.style.display = 'flex';
    $modal.classList.remove('closing');

    // Открываем WebSocket для парашют-операций
    connectParachuteWs();
}

function closeParachuteModal() {
    const $modal = document.getElementById('parachute-modal');
    $modal.classList.add('closing');
    setTimeout(() => {
        $modal.style.display = 'none';
        $modal.classList.remove('closing');
    }, 280);

    // Закрываем WebSocket
    if (parachuteWs && parachuteWs.readyState === WebSocket.OPEN) {
        parachuteWs.close();
        parachuteWs = null;
    }
    
    stopTimer();
}

function connectParachuteWs() {
    if (parachuteWs && parachuteWs.readyState === WebSocket.OPEN) return;

    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    parachuteWs = new WebSocket(`${protocol}//${window.location.host}/ws/parachute`);

    parachuteWs.onmessage = (event) => {
        const msg = JSON.parse(event.data);
        if (msg.error && !msg.track_id) {
            showToast(`Ошибка: ${msg.error}`, 'error');
            return;
        }

        const trackId = msg.track_id;
        if (!trackId) return;

        const $status = document.getElementById(`parachute-status-${trackId}`);
        const $badge = document.getElementById(`parachute-badge-${trackId}`);
        const $actions = document.getElementById(`parachute-actions-${trackId}`);

        if (!$status) return;

        switch (msg.status) {
            case 'searching':
                $status.innerHTML = '<span class="text-blue-300">🔍 Поиск...</span>';
                setParachuteActionsDisabled(trackId, true);
                break;
            case 'downloading':
                const pct = Math.round(msg.progress || 0);
                $status.innerHTML = `<span class="text-yellow-300">⬇ Скачивание... ${pct}%</span>`;
                break;
            case 'tagging':
                $status.innerHTML = '<span class="text-purple-300">🏷 Запись тегов...</span>';
                break;
            case 'done':
                $status.innerHTML = '<span class="text-green-300">✅ Успешно скачан!</span>';
                if ($badge) $badge.innerHTML = '<span class="status-badge bg-green-500/20 text-green-300">✓ Готово</span>';
                if ($actions) $actions.style.display = 'none';
                // Скрыть раскрывающиеся панели
                const $customPanel = document.getElementById(`parachute-custom-${trackId}`);
                const $urlPanel = document.getElementById(`parachute-url-${trackId}`);
                if ($customPanel) $customPanel.style.display = 'none';
                if ($urlPanel) $urlPanel.style.display = 'none';
                // Обновляем статус в основном списке
                updateTrackStatus(trackId, 'done', 100, '', msg.filename, false);
                // Убираем из downloadedFiles как парашют
                if (downloadedFiles[trackId]) {
                    downloadedFiles[trackId].is_parachute = false;
                    if (msg.filename) downloadedFiles[trackId].filename = msg.filename;
                }
                checkAllParachutesDone();
                break;
            case 'error':
                $status.innerHTML = `<span class="text-red-300">❌ ${escapeHtml(msg.error || 'Ошибка')}</span>`;
                setParachuteActionsDisabled(trackId, false);
                break;
        }
    };

    parachuteWs.onerror = () => {
        showToast('Ошибка подключения к серверу парашютов', 'error');
    };
}

function checkAllParachutesDone() {
    const remaining = Object.values(downloadedFiles).filter(f => f.is_parachute).length;
    if (remaining === 0) {
        stopTimer();
        showToast(`✅ Все парашюты успешно скачаны!`, 'success');
        
        // Автоматически закрываем модалку через небольшую паузу
        setTimeout(() => {
            closeParachuteModal();
        }, 1500);
    }
}

function setParachuteActionsDisabled(trackId, disabled) {
    const $actions = document.getElementById(`parachute-actions-${trackId}`);
    if ($actions) {
        $actions.querySelectorAll('button').forEach(btn => btn.disabled = disabled);
    }
    // Также блокируем кнопки в раскрывающихся панелях
    const $customPanel = document.getElementById(`parachute-custom-${trackId}`);
    const $urlPanel = document.getElementById(`parachute-url-${trackId}`);
    if ($customPanel) $customPanel.querySelectorAll('button').forEach(btn => btn.disabled = disabled);
    if ($urlPanel) $urlPanel.querySelectorAll('button').forEach(btn => btn.disabled = disabled);
}

function parachuteToggleCustom(trackId) {
    const $panel = document.getElementById(`parachute-custom-${trackId}`);
    const $urlPanel = document.getElementById(`parachute-url-${trackId}`);
    if ($urlPanel) $urlPanel.style.display = 'none';
    if ($panel) $panel.style.display = $panel.style.display === 'none' ? 'block' : 'none';
}

function parachuteToggleUrl(trackId) {
    const $panel = document.getElementById(`parachute-url-${trackId}`);
    const $customPanel = document.getElementById(`parachute-custom-${trackId}`);
    if ($customPanel) $customPanel.style.display = 'none';
    if ($panel) $panel.style.display = $panel.style.display === 'none' ? 'block' : 'none';
}

function getTrackDataById(trackId) {
    return allTracks.find(t => t.id === trackId) || null;
}

function parachuteRetry(trackId) {
    const track = getTrackDataById(trackId);
    if (!track || !parachuteWs || parachuteWs.readyState !== WebSocket.OPEN) return;

    const selectedServices = Array.from(document.querySelectorAll('.service-cb:checked')).map(cb => cb.value);

    parachuteWs.send(JSON.stringify({
        action: 'retry',
        track: track,
        services: selectedServices,
    }));
}

function parachuteRetryCustom(trackId) {
    const track = getTrackDataById(trackId);
    if (!track || !parachuteWs || parachuteWs.readyState !== WebSocket.OPEN) return;

    const customArtist = document.getElementById(`parachute-artist-${trackId}`)?.value.trim() || '';
    const customTitle = document.getElementById(`parachute-title-${trackId}`)?.value.trim() || '';

    if (!customArtist && !customTitle) {
        showToast('Введите хотя бы исполнителя или название', 'warning');
        return;
    }

    const selectedServices = Array.from(document.querySelectorAll('.service-cb:checked')).map(cb => cb.value);

    parachuteWs.send(JSON.stringify({
        action: 'retry',
        track: track,
        services: selectedServices,
        custom_artist: customArtist,
        custom_title: customTitle,
    }));
}

function parachuteDownloadUrl(trackId) {
    const track = getTrackDataById(trackId);
    if (!track || !parachuteWs || parachuteWs.readyState !== WebSocket.OPEN) return;

    const url = document.getElementById(`parachute-url-input-${trackId}`)?.value.trim() || '';
    if (!url) {
        showToast('Вставьте ссылку на трек', 'warning');
        return;
    }

    parachuteWs.send(JSON.stringify({
        action: 'download_url',
        track: track,
        url: url,
    }));
}
