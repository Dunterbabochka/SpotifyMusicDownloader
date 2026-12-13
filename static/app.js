/**
 * Spotify Music Downloader — Frontend Logic
 * ==========================================
 * Fetch API для анализа плейлиста + WebSocket для скачивания с прогрессом.
 */

// ─── Глобальное состояние ──────────────────────────────────────────────────
let allTracks = [];          // Все треки из плейлиста
let downloadedFiles = {};    // { rowIndex: { filename, is_parachute } }
let isDownloading = false;   // Флаг процесса скачивания
let ws = null;               // WebSocket-соединение
let parachuteWs = null;      // WebSocket для парашют-модалки
let currentJobId = null;     // ID изолированного задания на сервере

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
const $btnCancel = document.getElementById('btn-cancel');
const $btnPreview = document.getElementById('btn-preview');
const $downloadReport = document.getElementById('download-report');

// ─── Анализ плейлиста ──────────────────────────────────────────────────────

const $filter = document.getElementById('track-filter');
const $results = document.getElementById('search-results');
const $refresh = document.getElementById('btn-refresh');
let recent = [];
let activeCollection = null;
let trackKeywords = [];
let previewing = null;
let lookupController = null;
let maxTracks = 5000;

const normalize = text => String(text ?? '').normalize('NFKC').toLowerCase()
    .replaceAll('ё', 'е').replace(/[^\p{L}\p{N}]+/gu, ' ').trim();

function errorMessage(body, fallback) {
    const details = body.detail || body.details;
    if (Array.isArray(details)) {
        return details.map(item => item.msg?.replace(/^Value error, /, '')).filter(Boolean).join(' ') || fallback;
    }
    return typeof details === 'string' ? details : fallback;
}

async function requestJson(path, options) {
    const response = await fetch(path, options);
    const body = await response.json().catch(() => null);
    if (!response.ok || !body) throw new Error(errorMessage(body || {}, 'Сервер не ответил. Повторите попытку.'));
    return body;
}

async function loadRecent(show = false) {
    try {
        recent = await requestJson('/api/recent');
        if (show && !$url.value && !activeCollection && !lookupController) renderResults('');
    } catch (_) {
        // Direct URLs still work when the history is unavailable.
    }
}

function renderResults(query, online = [], note = '') {
    const words = normalize(query).split(' ');
    const local = recent.filter(item => {
        const name = normalize(item.playlist_name + ' ' + item.playlist_owner);
        return words.every(word => name.includes(word));
    });
    const list = document.getElementById('search-list');
    list.replaceChildren();
    const seen = new Set();
    for (const item of [...local, ...online]) {
        if (seen.has(item.url)) continue;
        seen.add(item.url);
        const offline = Boolean(item.fetch_mode);
        const button = document.createElement('button');
        button.className = 'search-hit';
        const label = offline ? (item.partial ? 'Часть списка' : 'Из кэша') : 'Spotify';
        const subtitle = [item.playlist_owner, offline ? item.total_tracks + ' тр.' : ''].filter(Boolean).join(' · ');
        button.innerHTML = `<span class="min-w-0 flex-1">
            <span class="block text-sm font-semibold truncate">${escapeHtml(item.playlist_name)}</span>
            <span class="block text-xs text-spotify-light truncate">${escapeHtml(subtitle)}</span>
            </span><span class="hit-label">${label}</span>`;
        button.addEventListener('click', () => openCollection(item.url, {offline, mode: item.fetch_mode}));
        list.appendChild(button);
    }
    document.getElementById('search-title').textContent = query ? 'Результаты поиска' : 'Недавние';
    const link = document.getElementById('open-search');
    link.classList.toggle('hidden', !query);
    if (query) link.href = 'https://open.spotify.com/search/' + encodeURIComponent(query) + '/playlists';
    document.getElementById('close-search').classList.toggle('hidden', !activeCollection && !query);
    document.getElementById('search-note').textContent = note || (query && !seen.size ? 'Плейлисты не найдены.' : '');
    $results.classList.toggle('hidden', !query && !seen.size);
    $welcome.classList.toggle('hidden', Boolean(activeCollection) || Boolean(query));
}

let catalogRequest = null;
function closeResults() {
    catalogRequest?.abort();
    $results.classList.add('hidden');
    $welcome.classList.toggle('hidden', Boolean(activeCollection));
}
function isLink(text) {
    return /^(?:[\w+.-]+:\/\/|spotify:|www\.|open\.spotify\.com\/)/i.test(text);
}

async function analyzePlaylist() {
    if (lookupController) return lookupController.abort('cancelled');
    if (isDownloading || previewing) return;
    const value = $url.value.trim();
    if (isLink(value)) return openCollection(value);
    if (value.length < 2 || value.length > 150) {
        showToast('Введите от 2 до 150 символов или ссылку Spotify.', 'warning');
        $url.focus();
        return;
    }
    hideError();
    catalogRequest?.abort();
    const request = catalogRequest = new AbortController();
    renderResults(value, [], 'Идёт поиск в Spotify…');
    try {
        const hits = await requestJson('/api/search_playlists?q=' + encodeURIComponent(value), {signal: request.signal});
        if (!request.signal.aborted) renderResults(value, hits);
    } catch (error) {
        if (!request.signal.aborted) renderResults(value, [], error.message);
    }
}

async function openCollection(url, {offline = false, refresh = false, mode} = {}) {
    if (isDownloading || previewing || lookupController) return;
    closeResults();
    hideError();
    const request = lookupController = new AbortController();
    const timer = setTimeout(() => request.abort(), 105000);
    setLoading(true);
    try {
        const data = await requestJson('/api/fetch_playlist', {
            method: 'POST',
            signal: request.signal,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({url, refresh, offline, fetch_mode: mode || document.getElementById('fetch-mode').value || 'combo'}),
        });
        if (!data.tracks?.length) throw new Error('В списке нет доступных треков.');
        if (refresh && data.stale && activeCollection?.url === data.url) {
            showError('Обновить список не удалось. Текущий выбор сохранён.');
            return;
        }
        displayCollection(data);
    } catch (error) {
        if (request.signal.reason !== 'cancelled') {
            showError(request.signal.aborted ? 'Время ожидания истекло. Попробуйте открыть недавний список.' : error.message);
        }
        if (!activeCollection && recent.length) renderResults('');
    } finally {
        clearTimeout(timer);
        lookupController = null;
        setLoading(false);
    }
}

function displayCollection(data) {
    activeCollection = data;
    $url.value = data.url;
    allTracks = data.tracks;
    downloadedFiles = {};
    currentJobId = null;
    $downloadReport.classList.add('hidden');
    $timerText.classList.add('hidden');
    $progressText.textContent = '';
    $globalProgressBar.style.width = '0%';
    $filter.value = '';
    trackKeywords = allTracks.map(t => normalize([t.title, t.artist, t.album].join(' ')));
    renderPlaylistInfo(data);
    renderTracks(allTracks);
    $welcome.classList.add('hidden');
    $playlistInfo.classList.remove('hidden');
    $tracksContainer.classList.remove('hidden');
    $bottomBar.classList.remove('hidden');
    filterTracks();
    window.scrollTo(0, 0);
    loadRecent();
}

const $fileInput = document.getElementById('snapshot-file');
document.getElementById('open-snapshot').addEventListener('click', () => $fileInput.click());
$fileInput.addEventListener('change', async () => {
    const file = $fileInput.files[0];
    $fileInput.value = '';
    if (!file || previewing || isDownloading || lookupController) return;
    if (file.size > 16 * 1024 * 1024) return showError('Размер списка превышает 16 МБ.');
    hideError();
    closeResults();
    lookupController = new AbortController();
    setLoading(true);
    try {
        const data = await requestJson('/api/open_snapshot', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: await file.text(),
        });
        displayCollection(data);
    } catch (_) {
        showError('Не удалось открыть список. Выберите JSON, созданный кнопкой «Сохранить JSON».');
    } finally {
        lookupController = null;
        setLoading(false);
    }
});
document.getElementById('save-snapshot').addEventListener('click', () => {
    const {url, playlist_name, playlist_owner, partial, expected_tracks, fetched_at} = activeCollection;
    const tracks = allTracks.map(({cover_url, ...track}) => track);
    const snapshot = {format: 'smd-playlist-v1', url, playlist_name, playlist_owner, partial, expected_tracks, fetched_at, tracks};
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([JSON.stringify(snapshot)], {type: 'application/json'}));
    link.download = 'playlist-' + url.split('/').pop() + '.json';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 5000);
});

$url.addEventListener('input', () => {
    closeResults();
    hideError();
    const query = $url.value.trim();
    if (!query && !activeCollection) renderResults('');
    if (query && query.length <= 150 && !isLink(query)) {
        renderResults(query, [], 'Нажмите Enter для поиска в Spotify.');
    }
});
document.getElementById('close-search').addEventListener('click', closeResults);
document.getElementById('recent-button').addEventListener('click', async () => {
    closeResults();
    await loadRecent();
    if (!recent.length) return showToast('Нет сохранённых списков.');
    renderResults('');
    window.scrollTo(0, 0);
});
$refresh.addEventListener('click', () => openCollection(activeCollection.url, {refresh: true}));

function renderPlaylistInfo(data) {
    document.getElementById('playlist-name').textContent = data.playlist_name;
    document.getElementById('playlist-owner').textContent = data.playlist_owner;
    const minutes = Math.round(allTracks.reduce((sum, t) => sum + t.duration_ms, 0) / 60000);
    const details = [data.total_tracks + ' тр.', minutes ? minutes + ' мин' : '',
        data.source === 'file' ? 'Из файла' : data.source === 'chosic' ? 'Chosic' : 'Spotify'];
    if (data.cached) details.push('Из кэша');
    if (data.fetched_at) details.push(new Date(data.fetched_at * 1000).toLocaleString('ru-RU', {dateStyle:'short', timeStyle:'short'}));
    document.getElementById('playlist-count').textContent = details.filter(Boolean).join(' · ');
    const notes = [];
    if (data.source === 'file') notes.push('Список открыт без обложек. Нажмите «Обновить», чтобы загрузить актуальные данные Spotify.');
    if (data.stale) notes.push('Обновление не удалось. Открыта сохранённая копия.');
    if (data.partial) notes.push(`Получена только часть списка${data.expected_tracks ? ' (' + data.total_tracks + ' из ' + data.expected_tracks + ')' : ''}. Попробуйте обновить позже.`);
    else if (data.expected_tracks > data.total_tracks) notes.push('Пропущено недоступных записей: ' + (data.expected_tracks - data.total_tracks));
    if (data.total_tracks > maxTracks) notes.push('Выберите до ' + maxTracks + ' треков для одного задания.');
    const notice = document.getElementById('playlist-notice');
    notice.classList.toggle('hidden', !notes.length);
    notice.textContent = notes.join(' ');
    const cover = document.getElementById('playlist-cover');
    const src = safeImageUrl(data.playlist_image);
    cover.classList.toggle('hidden', !src);
    cover.onerror = () => cover.classList.add('hidden');
    if (src) cover.src = src;
    else cover.removeAttribute('src');
}

function filterTracks() {
    const terms = normalize($filter.value).split(' ').filter(Boolean);
    let count = 0;
    const rows = $tracksList.children;
    for (let i = 0; i < rows.length; i++) {
        const match = terms.every(term => trackKeywords[i].includes(term));
        rows[i].hidden = !match;
        if (match) count++;
    }
    document.getElementById('filter-info').textContent = terms.length ? `Найдено: ${count} из ${rows.length}` : '';
    document.getElementById('select-all').textContent = terms.length ? 'Выбрать найденные' : 'Выбрать все';
    document.getElementById('select-none').textContent = terms.length ? 'Снять с найденных' : 'Снять все';
    updateSelectedCount();
}

$filter.addEventListener('input', filterTracks);
loadRecent(true);

// ─── Рендер списка треков ──────────────────────────────────────────────────

function renderTracks(tracks) {
    const fragment = document.createDocumentFragment();

    tracks.forEach((track, index) => {
        const row = document.createElement('div');
        row.id = `track-${index}`;
        row.className = 'track-row flex items-center gap-4 px-5 py-3';
        if (index < 10) row.classList.add('animate-fade-in');

        // Форматирование длительности
        const mins = Math.floor(track.duration_ms / 60000);
        const secs = Math.floor((track.duration_ms % 60000) / 1000);
        const duration = `${mins}:${secs.toString().padStart(2, '0')}`;

        row.innerHTML = `
            <!-- Чекбокс -->
            <input type="checkbox" class="custom-checkbox track-checkbox" data-row="${index}" aria-label="Выбрать трек ${index + 1}" checked onchange="updateSelectedCount()">

            <!-- Номер -->
            <span class="text-xs text-white/30 w-6 text-right flex-shrink-0">${index + 1}</span>

            <!-- Обложка -->
            <img loading="lazy" decoding="async" ${safeImageUrl(track.cover_url) ? 'src="' + escapeAttribute(safeImageUrl(track.cover_url)) + '"' : ''} alt=""
                 class="w-10 h-10 rounded-lg object-cover flex-shrink-0 bg-white/5"
                 onerror="this.style.display='none'">

            <!-- Инфо о треке -->
            <div class="flex-1 min-w-0 pr-4">
                <p class="text-sm font-medium text-white truncate">${escapeHtml(track.title)}</p>
                <p class="text-xs text-spotify-light truncate">${escapeHtml(track.artist)} · ${escapeHtml(track.album)}</p>
            </div>

            <!-- Новый тонкий прогресс-бар по центру -->
            <div class="progress-bar-container hidden" id="progress-container-${index}" style="flex: 1; margin: 0 20px;">
                <div class="progress-bar-bg" style="height: 6px;">
                    <div id="progress-bar-${index}" class="progress-bar-fill" style="width: 0%"></div>
                </div>
            </div>

            <!-- Длительность -->
            <span class="text-xs text-white/30 flex-shrink-0 w-10 text-right">${duration}</span>

            <!-- Статус -->
            <div id="status-${index}" class="flex-shrink-0 w-36 flex items-center justify-end">
                <!-- Здесь будет статус скачивания -->
            </div>

            <!-- Кнопка скачивания (после завершения) -->
            <div id="download-btn-${index}" class="flex-shrink-0 w-8"></div>
        `;

        fragment.appendChild(row);
    });
    $tracksList.replaceChildren(fragment);
}

// ─── Скачивание выбранных треков ───────────────────────────────────────────

function startDownload() {
    if (isDownloading || previewing || lookupController) return;
    if (!document.querySelector('.service-cb:checked')) return showToast('Выберите источник аудио в настройках.', 'warning');
    if (!document.getElementById('min-confidence').reportValidity()) return;
    const selectedRows = getSelectedRows();
    if (selectedRows.length > maxTracks) return showToast('За один раз можно выбрать до ' + maxTracks + ' треков.', 'warning');
    const selectedTracks = selectedRows.map(index => allTracks[index]);
    if (selectedTracks.length === 0) {
        showToast('Выберите хотя бы один трек', 'warning');
        return;
    }

    closeResults();
    isDownloading = true;
    syncControls();
    downloadedFiles = {};
    currentJobId = null;
    $btnDownload.disabled = true;
    $btnDownloadText.textContent = 'Скачивание...';
    if ($btnCancel) {
        $btnCancel.disabled = false;
        $btnCancel.classList.remove('hidden');
    }
    if ($btnPreview) $btnPreview.disabled = true;
    if ($downloadReport) $downloadReport.classList.add('hidden');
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
    const overwrite = document.getElementById('overwrite-mode')?.value || 'skip';
    const outputTemplate = document.getElementById('output-template')?.value.trim() || '{artists} - {title}';
    const minConfidence = Number(document.getElementById('min-confidence')?.value || 62);
    const bitrate = document.getElementById('audio-bitrate')?.value || '192';
    const embedLyrics = document.getElementById('cb-lyrics')?.checked || false;
    const generateLrc = document.getElementById('cb-lrc')?.checked || false;
    const createM3u = document.getElementById('cb-m3u')?.checked || false;
    saveSettings();

    // WebSocket подключение
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const connection = ws = new WebSocket(`${protocol}//${window.location.host}/ws/download`);
    const finished = new Set();

    ws.onopen = () => {
        if (connection !== ws || !isDownloading) return;
        // Отправляем список треков
        ws.send(JSON.stringify({
            tracks: selectedTracks,
            services: selectedServices,
            use_parachute: parachuteChecked,
            overwrite: overwrite,
            output_template: outputTemplate,
            min_confidence: minConfidence,
            bitrate: bitrate,
            embed_lyrics: embedLyrics || generateLrc,
            generate_lrc: generateLrc,
            require_audio_match: document.getElementById('cb-require-audio').checked,
            create_m3u: createM3u,
        }));
    };

    ws.onmessage = (event) => {
        if (connection !== ws || !isDownloading) return;
        const msg = JSON.parse(event.data);

        if (msg.status === 'job_started') {
            currentJobId = msg.job_id;
            if ($downloadReport) {
                $downloadReport.href = '/api/jobs/' + encodeURIComponent(currentJobId) + '/report';
                $downloadReport.title = 'Отчёт с кандидатами, оценками и причинами выбора';
                $downloadReport.classList.remove('hidden');
            }
            return;
        }

        if (msg.status === 'finalizing') {
            $btnDownloadText.textContent = 'Завершаем...';
            $progressText.textContent = `Завершаем (${msg.processed || totalTracks} / ${msg.total || totalTracks})`;
            $globalProgressBar.style.width = '100%';
            return;
        }

        // Финальное сообщение — все скачано
        if (msg.status === 'all_done') {
            if (msg.job_status === 'cancelled') {
                selectedRows.filter(row => !finished.has(row)).forEach(row => updateTrackStatus(row, 'cancelled', 0));
            }
            onAllDone(msg);
            return;
        }

        // Глобальная ошибка
        if (msg.error && !msg.track_id) {
            showError(errorMessage(msg, msg.error));
            onAllDone({ total: totalTracks, failed: totalTracks, success: 0 });
            return;
        }

        // Обновление статуса конкретного трека
        const trackId = selectedRows[msg.index];
        if (trackId === undefined || finished.has(trackId)) return;

        updateTrackStatus(
            trackId,
            msg.status,
            msg.progress,
            msg.error,
            msg.filename,
            msg.is_parachute,
            msg.candidate,
            msg.source,
            msg.skipped,
            msg.audio_match
        );

        // Обновляем глобальный прогресс
        if (msg.status === 'done' || msg.status === 'error' || msg.status === 'cancelled') {
            finished.add(trackId);
            completed++;
            const pct = Math.round((completed / totalTracks) * 100);
            $globalProgressBar.style.width = `${pct}%`;
            $progressText.textContent = `${completed} / ${totalTracks}`;

            if (msg.status === 'done' && msg.filename) {
                downloadedFiles[trackId] = {
                    filename: msg.filename,
                    is_parachute: msg.is_parachute,
                    source: msg.source || msg.candidate?.source || '',
                };
            }
        }
    };

    ws.onclose = () => {
        if (ws === connection && isDownloading) {
            showError('Соединение прервано. Проверьте уже сохранённые треки и повторите задание.');
            onAllDone({ interrupted: true });
        }
    };
}

function onAllDone(summary = {}) {
    isDownloading = false;
    ws?.close();
    ws = null;
    syncControls();
    $btnDownload.disabled = false;
    $btnDownloadText.textContent = 'Скачать выбранные';
    if ($btnCancel) $btnCancel.classList.add('hidden');
    if ($btnPreview) $btnPreview.disabled = false;
    stopTimer();

    if (summary.job_id) currentJobId = summary.job_id;
    if (currentJobId && $downloadReport) {
        $downloadReport.href = `/api/jobs/${encodeURIComponent(currentJobId)}/report`;
        $downloadReport.classList.remove('hidden');
    }

    const cancelled = summary.job_status === 'cancelled';
    const progress = cancelled ? 'Отменено' : summary.failed ? `Ошибок: ${summary.failed}` : 'Готово';
    $progressText.textContent = summary.interrupted ? 'Прервано' : progress;
    if (summary.interrupted) return;

    // Собираем парашют-треки
    const parachuteTracks = [];
    for (const [trackId, info] of Object.entries(downloadedFiles)) {
        if (info.is_parachute) {
            const track = allTracks[trackId];
            if (track) parachuteTracks.push(track);
        }
    }

    if (parachuteTracks.length > 0) {
        showToast(`Скачивание завершено. ${parachuteTracks.length} трек(ов) попали в «парашют» 🪂`, 'warning');
        openParachuteModal(parachuteTracks);
    }
    if ((summary.failed || 0) > 0) {
        showToast(
            `Завершено: успешно ${summary.success || 0}, ошибок ${summary.failed || 0}.`,
            'error'
        );
    } else if ((summary.cancelled || 0) > 0 || summary.job_status === 'cancelled') {
        showToast('Задание отменено.', 'warning');
    } else if (parachuteTracks.length === 0) {
        const skipped = summary.skipped || 0;
        const saved = Math.max(0, summary.success - skipped);
        showToast(`Сохранено новых файлов: ${saved}` + (skipped ? `. Уже на диске: ${skipped}` : ''), 'success');
    }
    if (summary.m3u_filename) {
        showToast(`Плейлист создан: ${summary.m3u_filename}`, 'info');
    }
    for (const warning of summary.warnings || []) showToast(warning, 'warning');
}

async function cancelDownload() {
    if (!isDownloading) return;
    if (ws?.readyState === WebSocket.CONNECTING) {
        onAllDone({job_status: 'cancelled'});
        return;
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ action: 'cancel' }));
    }
    if ($btnCancel) $btnCancel.disabled = true;
    if (currentJobId) {
        try {
            await fetch(`/api/jobs/${encodeURIComponent(currentJobId)}/cancel`, { method: 'POST' });
        } catch (_) {
            // WebSocket cancellation above is the primary path.
        }
    }
    showToast('Отмена запрошена — текущий сетевой фрагмент может завершиться.', 'warning');
}

function stopTimer() {
    if (downloadTimer) {
        clearInterval(downloadTimer);
        downloadTimer = null;
    }
}

// ─── Обновление UI статуса трека ───────────────────────────────────────────

function updateTrackStatus(
    trackId,
    status,
    progress,
    error,
    filename,
    is_parachute,
    candidate = null,
    source = '',
    skipped = false,
    audioMatch = null
) {
    const $status = document.getElementById(`status-${trackId}`);
    const $progressContainer = document.getElementById(`progress-container-${trackId}`);
    const $progressBar = document.getElementById(`progress-bar-${trackId}`);
    const $downloadBtn = document.getElementById(`download-btn-${trackId}`);

    if (!$status) return;

    switch (status) {
        case 'searching':
            $downloadBtn.replaceChildren();
            $status.innerHTML = `<span class="status-badge bg-blue-500/20 text-blue-300">🔍 Поиск...</span>`;
            if ($progressContainer) $progressContainer.classList.remove('hidden');
            if ($progressBar) {
                $progressBar.style.width = '0%';
                $progressBar.classList.remove('error');
            }
            break;

        case 'downloading':
            const pct = Math.round(progress || 0);
            $status.innerHTML = `<span class="status-badge bg-yellow-500/15 text-yellow-300">⬇ ${pct}%</span>`;
            if ($progressBar) $progressBar.style.width = `${pct}%`;
            break;

        case 'matched':
            $progressContainer?.classList.add('hidden');
            const score = candidate?.score != null ? ` ${Math.round(candidate.score)}%` : '';
            const matchedSource = candidate?.source ? candidate.source.toUpperCase() : 'источник';
            $status.innerHTML = `<span class="status-badge bg-cyan-500/15 text-cyan-300" title="${escapeAttribute(candidate?.title || '')}">🎯 ${escapeHtml(matchedSource)}${score}</span>`;
            if (candidate?.eligible === false) {
                $status.innerHTML = `<span class="status-badge bg-yellow-500/15 text-yellow-300" title="${escapeAttribute(candidate.title)}">Сомнительно${score}</span>`;
            }
            break;

        case 'cancelling':
            $status.innerHTML = `<span class="status-badge bg-orange-500/15 text-orange-300">Отмена…</span>`;
            break;

        case 'cancelled':
            $status.innerHTML = `<span class="status-badge bg-white/10 text-white/50">Отменено</span>`;
            if ($progressBar) {
                $progressBar.style.width = '100%';
                $progressBar.classList.add('error');
            }
            break;

        case 'tagging':
            $status.innerHTML = `<span class="status-badge bg-purple-500/20 text-purple-300">🏷 Теги...</span>`;
            if ($progressBar) $progressBar.style.width = '100%';
            break;

        case 'verifying':
            $status.innerHTML = '<span class="status-badge bg-sky-500/20 text-sky-300">Сверка звука…</span>';
            break;

        case 'validating':
            $status.innerHTML = `<span class="status-badge bg-sky-500/20 text-sky-300">✓ Проверка...</span>`;
            if ($progressBar) $progressBar.style.width = '100%';
            break;

        case 'cover':
            $status.innerHTML = `<span class="status-badge bg-violet-500/20 text-violet-300">▣ Обложка...</span>`;
            if ($progressBar) $progressBar.style.width = '100%';
            break;

        case 'lyrics':
            $status.innerHTML = `<span class="status-badge bg-fuchsia-500/20 text-fuchsia-300">♫ Текст...</span>`;
            if ($progressBar) $progressBar.style.width = '100%';
            break;

        case 'done':
            const parachuteIcon = is_parachute ? ' <span title="Скачан \'парашут\'">🪂</span>' : '';
            const finalSource = sourceLabel(source || candidate?.source || '');
            const sourceBadge = finalSource
                ? `<span class="text-[10px] text-white/40 ml-1" title="${escapeAttribute(candidate?.title || '')}">${escapeHtml(finalSource)}</span>`
                : '';
            const confirmed = audioMatch === 'matched';
            const badge = confirmed ? '✓ Звук совпал' : 'Без сверки';
            const detail = (skipped ? 'Файл уже на диске. ' : '') + (confirmed
                ? 'Запись совпала с фрагментом Spotify.'
                : 'Сверка с фрагментом Spotify недоступна. Проверьте запись на слух.');
            const colors = confirmed ? 'bg-green-500/20 text-green-300' : 'bg-yellow-500/15 text-yellow-300';
            $status.innerHTML = `<span class="status-badge ${colors}" title="${detail}">${badge}${parachuteIcon}</span>${sourceBadge}`;
            if ($progressBar) $progressBar.style.width = '100%';
            if (filename) {
                const encodedFilename = filename.split('/').map(encodeURIComponent).join('/');
                const jobQuery = currentJobId ? `?job_id=${encodeURIComponent(currentJobId)}` : '';
                $downloadBtn.innerHTML = `
                    <a href="/api/download_file/${encodedFilename}${jobQuery}" download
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
            if ($progressBar) {
                $progressBar.style.width = '100%';
                $progressBar.classList.add('error');
            }
            break;
    }
}

// ─── Управление чекбоксами ─────────────────────────────────────────────────

function toggleAll(checked) {
    if (isDownloading) return;
    $tracksList.querySelectorAll('.track-row:not([hidden]) .track-checkbox').forEach(cb => { cb.checked = checked; });
    updateSelectedCount();
}

function updateSelectedCount() {
    const selected = $tracksList.querySelectorAll('.track-checkbox:checked').length;
    const hidden = $tracksList.querySelectorAll('[hidden] .track-checkbox:checked').length;
    $selectedCount.textContent = `${selected} из ${allTracks.length} выбрано` + (hidden ? ` · скрыто ${hidden}` : '');
}

function getSelectedRows() {
    return Array.from($tracksList.querySelectorAll('.track-checkbox:checked'), cb => Number(cb.dataset.row));
}

async function previewMatches() {
    if (previewing) return previewing.abort();
    if (isDownloading || lookupController) return;
    if (!document.getElementById('min-confidence').reportValidity()) return;
    const rows = getSelectedRows();
    const tracks = rows.map(index => allTracks[index]);
    if (!tracks.length) {
        showToast('Выберите хотя бы один трек', 'warning');
        return;
    }
    if (tracks.length > 50) {
        showToast('Предпросмотр ограничен 50 треками за один запрос.', 'warning');
        return;
    }
    const services = Array.from(document.querySelectorAll('.service-cb:checked'))
        .map(cb => cb.value)
        .filter(value => value === 'yt' || value === 'sc');
    if (!services.length) {
        showToast('Для предпросмотра выберите YouTube или SoundCloud.', 'warning');
        return;
    }

    const minConfidence = Number(document.getElementById('min-confidence').value || 62);
    previewing = new AbortController();
    closeResults();
    syncControls();
    $btnPreview.disabled = false;
    $btnPreview.textContent = 'Остановить проверку';
    let processed = 0;
    let uncertain = 0;
    $progressText.textContent = `Проверено 0 / ${tracks.length}`;
    try {
        // Limit pending work. A cancelled preview never schedules the remaining batches.
        while (processed < tracks.length) {
            const batch = tracks.slice(processed, processed + 3);
            rows.slice(processed, processed + batch.length).forEach(index => updateTrackStatus(index, 'searching', 0));
            const data = await requestJson('/api/preview_matches', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({tracks: batch, services, min_confidence: minConfidence}),
                signal: previewing.signal,
            });
            if (data.matches?.length !== batch.length) throw new Error('Неполный ответ сервера');
            for (const result of data.matches) {
                const best = result.candidates.find(item => item.eligible) || result.candidates[0];
                if (!best?.eligible || best.score < 68) uncertain++;
                if (best) {
                    updateTrackStatus(rows[processed], 'matched', 0, '', '', false, best);
                } else {
                    updateTrackStatus(rows[processed], 'error', 0, result.error || 'Совпадений не найдено');
                }
                processed++;
            }
            $progressText.textContent = `Проверено ${processed} / ${tracks.length}`;
        }
        showToast(
            uncertain ? `Сомнительных совпадений: ${uncertain}. Их можно снять с загрузки.` : 'Метаданные совпадают. Звук проверяется при скачивании.',
            uncertain ? 'warning' : 'success'
        );
    } catch (error) {
        const aborted = previewing.signal.aborted;
        for (const row of rows.slice(processed, processed + 3)) {
            updateTrackStatus(row, aborted ? 'cancelled' : 'error', 0, error.message);
        }
        showToast(aborted ? 'Проверка остановлена.' : `Ошибка предпросмотра: ${error.message}`, aborted ? 'info' : 'error');
    } finally {
        previewing = null;
        $btnPreview.textContent = 'Сравнить метаданные';
        syncControls();
    }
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

function syncControls() {
    const busy = Boolean(lookupController || previewing || isDownloading);
    for (const control of [$btnAnalyze, $url, $refresh, $btnPreview, $btnDownload, document.getElementById('recent-button'), document.getElementById('open-snapshot')]) {
        control.disabled = busy;
    }
    document.getElementById('btn-folder').disabled = isDownloading;
    document.querySelectorAll('.track-checkbox, #select-all, #select-none').forEach(el => { el.disabled = isDownloading; });
}

function setLoading(loading) {
    syncControls();
    $btnAnalyze.disabled = isDownloading || Boolean(previewing);
    document.getElementById('search-action').textContent = loading ? 'Отмена' : 'Поиск';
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
    window.scrollTo(0, 0);
}

function hideError() {
    $errorContainer.classList.add('hidden');
}

function escapeHtml(text) {
    return String(text ?? '')
        .replaceAll('&', '&amp;')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;')
        .replaceAll('"', '&quot;')
        .replaceAll("'", '&#039;');
}

function escapeAttribute(text) {
    return escapeHtml(text);
}

function safeImageUrl(url) {
    if (!url) return '';
    try {
        const parsed = new URL(String(url || ''), window.location.origin);
        return parsed.protocol === 'https:' || parsed.origin === window.location.origin
            ? parsed.href
            : '';
    } catch (_) {
        return '';
    }
}

function sourceLabel(source) {
    const labels = {
        yt: 'YT Music',
        sc: 'SoundCloud',
        mp3party: 'MP3Party',
        manual: 'Ссылка',
    };
    return labels[String(source || '').toLowerCase()] || String(source || '');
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
        const index = allTracks.indexOf(track);
        const item = document.createElement('div');
        item.className = 'parachute-item';
        item.id = `parachute-item-${index}`;

        item.innerHTML = `
            <div class="flex items-center gap-3">
                <img loading="lazy" decoding="async" ${safeImageUrl(track.cover_url) ? 'src="' + escapeAttribute(safeImageUrl(track.cover_url)) + '"' : ''} alt=""
                     class="w-10 h-10 rounded-lg object-cover flex-shrink-0 bg-white/5"
                     onerror="this.style.display='none'">
                <div class="flex-1 min-w-0">
                    <p class="text-sm font-medium text-white truncate">${escapeHtml(track.title)}</p>
                    <p class="text-xs text-white/50 truncate">${escapeHtml(track.artist)} · ${escapeHtml(track.album)}</p>
                </div>
                <div id="parachute-badge-${index}" class="flex-shrink-0">
                    <span class="status-badge bg-yellow-500/15 text-yellow-300">🪂 Парашют</span>
                </div>
            </div>

            <div class="parachute-actions" id="parachute-actions-${index}">
                <button class="parachute-btn btn-green" onclick="parachuteRetry('${index}')">
                    🔄 Повторный поиск
                </button>
                <button class="parachute-btn btn-blue" onclick="parachuteToggleCustom('${index}')">
                    ✏️ Ввести название
                </button>
                <button class="parachute-btn btn-purple" onclick="parachuteToggleUrl('${index}')">
                    🔗 Указать ссылку
                </button>
            </div>

            <!-- Раскрывающийся блок: кастомное название -->
            <div id="parachute-custom-${index}" style="display:none;">
                <div class="parachute-expand">
                    <div class="flex gap-2 mb-2">
                        <input type="text" id="parachute-artist-${index}" placeholder="Исполнитель" value="${escapeHtml(track.artist)}">
                        <input type="text" id="parachute-title-${index}" placeholder="Название" value="${escapeHtml(track.title)}">
                    </div>
                    <button class="parachute-btn btn-green" onclick="parachuteRetryCustom('${index}')">
                        🔍 Искать по этим данным
                    </button>
                </div>
            </div>

            <!-- Раскрывающийся блок: URL -->
            <div id="parachute-url-${index}" style="display:none;">
                <div class="parachute-expand">
                    <div class="flex gap-2">
                        <input type="text" id="parachute-url-input-${index}" placeholder="Вставьте ссылку (YouTube, SoundCloud, прямая ссылка на mp3)" style="flex:1;">
                        <button class="parachute-btn btn-purple" onclick="parachuteDownloadUrl('${index}')">
                            ⬇ Скачать
                        </button>
                    </div>
                </div>
            </div>

            <!-- Статус -->
            <div class="parachute-status" id="parachute-status-${index}"></div>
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

        const trackId = msg.row_index;
        if (trackId == null) return;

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
            case 'verifying':
                $status.innerHTML = '<span class="text-sky-300">Сверка звука с фрагментом Spotify…</span>';
                break;
            case 'validating':
                $status.innerHTML = '<span class="text-sky-300">✓ Проверка файла...</span>';
                break;
            case 'cover':
                $status.innerHTML = '<span class="text-violet-300">▣ Загрузка обложки...</span>';
                break;
            case 'lyrics':
                $status.innerHTML = '<span class="text-fuchsia-300">♫ Поиск текста...</span>';
                break;
            case 'done':
                $status.innerHTML = msg.audio_match === 'matched'
                    ? '<span class="text-green-300">✓ Звук совпал с фрагментом Spotify</span>'
                    : '<span class="text-yellow-300">Сохранено без сверки звука</span>';
                if ($badge) $badge.innerHTML = '<span class="status-badge bg-green-500/20 text-green-300">✓ Готово</span>';
                if ($actions) $actions.style.display = 'none';
                // Скрыть раскрывающиеся панели
                const $customPanel = document.getElementById(`parachute-custom-${trackId}`);
                const $urlPanel = document.getElementById(`parachute-url-${trackId}`);
                if ($customPanel) $customPanel.style.display = 'none';
                if ($urlPanel) $urlPanel.style.display = 'none';
                // Обновляем статус в основном списке
                updateTrackStatus(
                    trackId,
                    'done',
                    100,
                    '',
                    msg.filename,
                    false,
                    msg.candidate,
                    msg.source,
                    msg.skipped,
                    msg.audio_match
                );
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
    return allTracks[trackId] || null;
}

function parachuteRetry(trackId) {
    const track = getTrackDataById(trackId);
    if (!track || !parachuteWs || parachuteWs.readyState !== WebSocket.OPEN) return;

    const selectedServices = Array.from(document.querySelectorAll('.service-cb:checked')).map(cb => cb.value);

    parachuteWs.send(JSON.stringify({
        action: 'retry',
        track: track,
        row_index: Number(trackId),
        services: selectedServices,
        job_id: currentJobId || '',
        bitrate: document.getElementById('audio-bitrate')?.value || '192',
        embed_lyrics: document.getElementById('cb-lyrics')?.checked || false,
        generate_lrc: document.getElementById('cb-lrc')?.checked || false,
        require_audio_match: document.getElementById('cb-require-audio').checked,
        output_template: document.getElementById('output-template')?.value.trim() || '{artists} - {title}',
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
        row_index: Number(trackId),
        services: selectedServices,
        custom_artist: customArtist,
        custom_title: customTitle,
        job_id: currentJobId || '',
        bitrate: document.getElementById('audio-bitrate')?.value || '192',
        embed_lyrics: document.getElementById('cb-lyrics')?.checked || false,
        generate_lrc: document.getElementById('cb-lrc')?.checked || false,
        require_audio_match: document.getElementById('cb-require-audio').checked,
        output_template: document.getElementById('output-template')?.value.trim() || '{artists} - {title}',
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
        row_index: Number(trackId),
        url: url,
        job_id: currentJobId || '',
        bitrate: document.getElementById('audio-bitrate')?.value || '192',
        embed_lyrics: document.getElementById('cb-lyrics')?.checked || false,
        generate_lrc: document.getElementById('cb-lrc')?.checked || false,
        require_audio_match: document.getElementById('cb-require-audio').checked,
        output_template: document.getElementById('output-template')?.value.trim() || '{artists} - {title}',
    }));
}

function saveSettings() {
    const settings = {
        overwrite: document.getElementById('overwrite-mode')?.value,
        outputTemplate: document.getElementById('output-template')?.value,
        minConfidence: document.getElementById('min-confidence')?.value,
        bitrate: document.getElementById('audio-bitrate')?.value,
        lyrics: document.getElementById('cb-lyrics')?.checked,
        requireAudioMatch: document.getElementById('cb-require-audio').checked,
        lrc: document.getElementById('cb-lrc')?.checked,
        m3u: document.getElementById('cb-m3u')?.checked,
        fetchMode: document.getElementById('fetch-mode')?.value,
        services: Array.from(document.querySelectorAll('.service-cb:checked')).map(cb => cb.value),
    };
    try { localStorage.setItem('smd-settings-v3', JSON.stringify(settings)); } catch (_) { /* Private window */ }
}

function loadSettings() {
    try {
        const settings = JSON.parse(localStorage.getItem('smd-settings-v3') || '{}');
        if (settings.overwrite) document.getElementById('overwrite-mode').value = settings.overwrite;
        if (settings.outputTemplate) document.getElementById('output-template').value = settings.outputTemplate;
        if (settings.minConfidence) document.getElementById('min-confidence').value = settings.minConfidence;
        if (settings.bitrate) document.getElementById('audio-bitrate').value = settings.bitrate;
        if (typeof settings.lyrics === 'boolean') document.getElementById('cb-lyrics').checked = settings.lyrics;
        if (typeof settings.requireAudioMatch === 'boolean') document.getElementById('cb-require-audio').checked = settings.requireAudioMatch;
        if (typeof settings.lrc === 'boolean') document.getElementById('cb-lrc').checked = settings.lrc;
        if (typeof settings.m3u === 'boolean') document.getElementById('cb-m3u').checked = settings.m3u;
        if (settings.fetchMode) document.getElementById('fetch-mode').value = settings.fetchMode;
        if (Array.isArray(settings.services)) {
            document.querySelectorAll('.service-cb').forEach(cb => {
                cb.checked = settings.services.includes(cb.value);
            });
        }
    } catch (_) {
        // A corrupt or inaccessible local store should not block startup.
    }
}

async function loadSystemStatus() {
    const element = document.getElementById('system-status');
    if (!element) return;
    try {
        const response = await fetch('/api/system');
        const data = await response.json();
        if (data.downloads_dir) $savePathLabel.textContent = data.downloads_dir;
        if (data.max_tracks) maxTracks = data.max_tracks;
        const ffmpeg = data.ffmpeg ? 'FFmpeg ✓' : 'FFmpeg ✗';
        const deno = data.deno ? 'Deno ✓' : 'Deno —';
        element.textContent = `${ffmpeg} · ${deno} · Python ${data.python}`;
        element.className = `text-[10px] px-1.5 leading-relaxed ${data.ffmpeg ? 'text-emerald-400/70' : 'text-red-300/80'}`;
    } catch (_) {
        element.textContent = 'Диагностика недоступна';
    }
}

loadSettings();
loadSystemStatus();
