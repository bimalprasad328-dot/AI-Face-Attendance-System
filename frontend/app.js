const API_BASE = (window.location.protocol === 'file:' || (window.location.port && window.location.port !== '5000'))
    ? 'http://127.0.0.1:5000'
    : '';

const PAGE_TITLES = {
    dashboard: { title: 'Dashboard', sub: 'Real-time attendance summary, live logs, and student roster' },
    attendance: { title: 'Take Attendance', sub: 'Live webcam recognition with bounding boxes and auto check-in' },
    enroll: { title: 'Enroll & Recapture', sub: 'Register students, configure OTP login, or recapture face samples' },
    records: { title: 'Attendance Records', sub: 'Browse daily attendance history, filter, and export CSV' },
    users: { title: 'Administrative', sub: 'Manage Administrative, Teacher, and Student IDs, OTP security, and assignments' }
};

const ROLE_LABELS = {
    admin: 'Administrative',
    teacher: 'Teacher',
    student: 'Student'
};

const video = document.getElementById('video');
const overlayCanvas = document.getElementById('overlay-canvas');
const overlayCtx = overlayCanvas.getContext('2d');
const canvas = document.getElementById('canvas');
const context = canvas.getContext('2d');
const statusBanner = document.getElementById('status-banner');
const settingsModal = document.getElementById('settings-modal');
const confirmDialog = document.getElementById('confirm-dialog');

let currentUser = null;
let cameraStream = null;
let scanningPaused = false;
let recognizeTimer = null;
let isRecognizing = false;
let statsTimer = null;
let capturePollTimer = null;
let currentStudents = [];
let currentRecords = [];
let currentUsers = [];
let pendingConfirmAction = null;
let captureRunning = false;
let dismissedCaptureTimestamp = null;
let audioCtx = null;

function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function getLocalTodayDate() {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, '0');
    const d = String(now.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
}

function setFeedback(elementId, message, type) {
    const el = document.getElementById(elementId);
    if (!el) return;
    el.textContent = message || '';
    el.className = `feedback-msg${type ? ' ' + type : ''}`;
}

function playCheckInChime() {
    if (!document.getElementById('chime-toggle').checked) return;
    try {
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        if (!audioCtx) audioCtx = new Ctx();
        if (audioCtx.state === 'suspended') audioCtx.resume();
        const now = audioCtx.currentTime;
        const osc = audioCtx.createOscillator();
        const gain = audioCtx.createGain();
        osc.type = 'sine';
        osc.frequency.setValueAtTime(660, now);
        osc.frequency.exponentialRampToValueAtTime(880, now + 0.12);
        gain.gain.setValueAtTime(0.08, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.25);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start(now);
        osc.stop(now + 0.25);
    } catch (_) {
        // Ignore audio errors
    }
}

// Fallback light-dismiss for browsers without <dialog closedby="any">
if (!('closedBy' in HTMLDialogElement.prototype)) {
    const outside = (e, dialog) => {
        const r = dialog.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
        let pressedOutside = false;
        dialog.addEventListener('pointerdown', (e) => { pressedOutside = outside(e, dialog); });
        dialog.addEventListener('pointerup', (e) => {
            if (pressedOutside && outside(e, dialog)) dialog.close();
        });
    }
}

// ---------- Dialogs ----------

function openConfirmDialog({ title, description, confirmLabel, destructive = false, onConfirm }) {
    document.getElementById('confirm-dialog-title').textContent = title;
    document.getElementById('confirm-dialog-desc').textContent = description;
    const proceedBtn = document.getElementById('confirm-proceed-btn');
    proceedBtn.textContent = confirmLabel;
    proceedBtn.className = destructive ? 'btn-danger-solid' : 'btn-submit';
    pendingConfirmAction = onConfirm;
    confirmDialog.showModal();
}

document.getElementById('confirm-cancel-btn').addEventListener('click', () => {
    pendingConfirmAction = null;
    confirmDialog.close();
});

document.getElementById('confirm-proceed-btn').addEventListener('click', async () => {
    const action = pendingConfirmAction;
    pendingConfirmAction = null;
    confirmDialog.close();
    if (action) await action();
});

function openSettings() {
    document.getElementById('settings-error').style.display = 'none';
    settingsModal.showModal();
}

function closeSettings() {
    settingsModal.close();
}

settingsModal.addEventListener('close', () => {
    document.getElementById('settingsForm').reset();
    document.getElementById('settings-error').style.display = 'none';
});

document.getElementById('open-settings-btn').addEventListener('click', openSettings);
document.getElementById('settings-cancel-btn').addEventListener('click', closeSettings);

document.getElementById('settingsForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = document.getElementById('settings-save-btn');
    const errorEl = document.getElementById('settings-error');
    errorEl.style.display = 'none';
    btn.disabled = true;
    btn.textContent = 'Saving...';

    try {
        const res = await fetch(`${API_BASE}/api/change-credentials`, {
            method: 'POST',
            credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                currentPassword: document.getElementById('settings-current-password').value,
                newUsername: document.getElementById('settings-new-username').value.trim(),
                newPassword: document.getElementById('settings-new-password').value
            })
        });
        const data = await res.json();

        if (!res.ok) {
            errorEl.textContent = data.error || 'Could not update credentials';
            errorEl.style.display = 'block';
            return;
        }

        closeSettings();
        await logout();
    } catch (_) {
        errorEl.textContent = 'Could not reach the server.';
        errorEl.style.display = 'block';
    } finally {
        btn.disabled = false;
        btn.textContent = 'Save';
    }
});

// ---------- Auth & Navigation ----------

async function checkSession() {
    try {
        const res = await fetch(`${API_BASE}/api/session`, { credentials: 'include' });
        if (!res.ok) {
            window.location.href = 'login.html';
            return false;
        }
        const data = await res.json();
        if (!data.logged_in) {
            window.location.href = 'login.html';
            return false;
        }
        currentUser = {
            username: data.username,
            role: data.role,
            collegeId: data.college_id || data.username,
            fullName: data.full_name || data.username
        };
        const roleLabel = ROLE_LABELS[data.role] || data.role;
        document.getElementById('user-card-name').textContent = currentUser.fullName;
        document.getElementById('user-card-meta').textContent = `${roleLabel} · ID: ${currentUser.collegeId}`;

        if (data.role === 'student') {
            document.getElementById('nav-attendance-btn').classList.add('hidden');
            document.getElementById('nav-enroll-btn').classList.add('hidden');
            document.getElementById('nav-users-btn').classList.add('hidden');
            document.getElementById('topbar-title').textContent = 'My Attendance Dashboard';
            document.getElementById('topbar-sub').textContent = 'Your OTP-verified student profile and personal attendance';
            document.getElementById('student-index-heading').textContent = 'My Student Profile & OTP';
            document.getElementById('student-search-wrap').classList.add('hidden');
        } else if (data.role === 'admin') {
            document.getElementById('nav-users-btn').classList.remove('hidden');
            document.getElementById('enroll-teacher-group').classList.remove('hidden');
            await loadUsers();
        }
        return true;
    } catch (_) {
        window.location.href = 'login.html';
        return false;
    }
}

async function logout() {
    stopCamera();
    try {
        await fetch(`${API_BASE}/api/logout`, { method: 'POST', credentials: 'include' });
    } finally {
        window.location.href = 'login.html';
    }
}

document.getElementById('logout-btn').addEventListener('click', logout);

function switchPage(pageId, btn) {
    document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
    document.querySelectorAll('.sidebar-nav .nav-btn').forEach(b => b.classList.remove('active'));
    document.getElementById(pageId).classList.add('active');
    if (btn) btn.classList.add('active');

    const meta = PAGE_TITLES[pageId];
    if (meta) {
        if (pageId === 'dashboard' && currentUser?.role === 'student') {
            document.getElementById('topbar-title').textContent = 'My Attendance Dashboard';
            document.getElementById('topbar-sub').textContent = 'Your OTP-verified student profile and personal attendance';
        } else {
            document.getElementById('topbar-title').textContent = meta.title;
            document.getElementById('topbar-sub').textContent = meta.sub;
        }
    }

    fetchDashboardStats();

    if (pageId === 'attendance') {
        scanningPaused = false;
        document.getElementById('toggle-scan-btn').textContent = 'Pause Scanning';
        startCamera();
    } else {
        stopCamera();
    }

    if (pageId === 'records') {
        const dateInput = document.getElementById('download-date');
        if (!dateInput.value) dateInput.value = getLocalTodayDate();
        loadRecordsForDate(dateInput.value);
    }

    if (pageId === 'users' && currentUser?.role === 'admin') {
        loadUsers();
    }
}

document.querySelectorAll('.sidebar-nav .nav-btn[data-page]').forEach(btn => {
    btn.addEventListener('click', () => switchPage(btn.dataset.page, btn));
});

// ---------- Camera, Overlay & Live Recognition ----------

function clearOverlay() {
    overlayCtx.clearRect(0, 0, overlayCanvas.width, overlayCanvas.height);
}

function drawDetectionsOverlay(detections, frameWidth, frameHeight) {
    const rect = video.getBoundingClientRect();
    if (!rect.width || !rect.height || !frameWidth || !frameHeight) return;

    if (overlayCanvas.width !== Math.round(rect.width) || overlayCanvas.height !== Math.round(rect.height)) {
        overlayCanvas.width = Math.round(rect.width);
        overlayCanvas.height = Math.round(rect.height);
    }
    clearOverlay();

    const scale = Math.min(overlayCanvas.width / frameWidth, overlayCanvas.height / frameHeight);
    const renderedW = frameWidth * scale;
    const renderedH = frameHeight * scale;
    const offsetX = (overlayCanvas.width - renderedW) / 2;
    const offsetY = (overlayCanvas.height - renderedH) / 2;

    overlayCtx.font = '600 13px Inter, sans-serif';
    overlayCtx.lineWidth = 2.5;

    for (const det of detections || []) {
        const [top, right, bottom, left] = det.box;
        const x = offsetX + left * scale;
        const y = offsetY + top * scale;
        const w = (right - left) * scale;
        const h = (bottom - top) * scale;

        const recognized = Boolean(det.name);
        const color = recognized ? '#22c55e' : '#f59e0b';
        const label = recognized
            ? `${det.name}${det.confidence !== null ? ` (${det.confidence}%)` : ''}`
            : 'Unknown Face';

        overlayCtx.strokeStyle = color;
        overlayCtx.strokeRect(x, y, w, h);

        const textMetrics = overlayCtx.measureText(label);
        const pillW = textMetrics.width + 14;
        const pillH = 22;
        const labelY = y >= pillH + 4 ? y - pillH - 2 : y + 4;

        overlayCtx.fillStyle = color;
        overlayCtx.fillRect(x, labelY, pillW, pillH);
        overlayCtx.fillStyle = '#090a0f';
        overlayCtx.fillText(label, x + 7, labelY + 15);
    }
}

async function startCamera() {
    if (cameraStream) return;
    try {
        cameraStream = await navigator.mediaDevices.getUserMedia({ video: true });
        video.srcObject = cameraStream;
        statusBanner.textContent = 'Camera ready. Scanning actively...';
        scheduleNextRecognition();
    } catch (_) {
        statusBanner.innerHTML = "<span style='color: var(--red);'>Camera Device Offline</span>";
    }
}

function stopCamera() {
    if (recognizeTimer) {
        clearTimeout(recognizeTimer);
        recognizeTimer = null;
    }
    if (cameraStream) {
        cameraStream.getTracks().forEach(track => track.stop());
        cameraStream = null;
        video.srcObject = null;
    }
    clearOverlay();
}

document.getElementById('toggle-scan-btn').addEventListener('click', (e) => {
    scanningPaused = !scanningPaused;
    e.currentTarget.textContent = scanningPaused ? 'Resume Scanning' : 'Pause Scanning';
    if (scanningPaused) {
        if (recognizeTimer) {
            clearTimeout(recognizeTimer);
            recognizeTimer = null;
        }
        clearOverlay();
        statusBanner.textContent = 'Scanning paused';
    } else {
        statusBanner.textContent = 'Scanning actively...';
        scheduleNextRecognition();
    }
});

function scheduleNextRecognition() {
    if (!cameraStream || scanningPaused) return;
    recognizeTimer = setTimeout(captureAndRecognize, 1500);
}

async function captureAndRecognize() {
    if (!cameraStream || scanningPaused || isRecognizing) return;
    if (video.videoWidth === 0 || video.videoHeight === 0) {
        scheduleNextRecognition();
        return;
    }

    isRecognizing = true;
    try {
        canvas.width = video.videoWidth;
        canvas.height = video.videoHeight;
        context.drawImage(video, 0, 0, canvas.width, canvas.height);

        const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.9));
        if (!blob) return;

        const formData = new FormData();
        formData.append('image', blob, 'autoscan.jpg');
        const res = await fetch(`${API_BASE}/api/recognize`, {
            method: 'POST',
            credentials: 'include',
            body: formData
        });
        if (res.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        const data = await res.json();
        if (!res.ok) {
            clearOverlay();
            statusBanner.innerHTML = `<span style="color:var(--red);">${escapeHtml(data.error || 'Recognition error')}</span>`;
        } else {
            drawDetectionsOverlay(data.detections, data.frame_width, data.frame_height);
            const newlyMarked = (data.detections || []).some(d => d.newly_marked);
            if (newlyMarked) playCheckInChime();

            if (data.recognized && data.recognized.length > 0) {
                statusBanner.innerHTML = `<span style="color:var(--green);">Recognized: ${escapeHtml(data.recognized.join(', '))}</span>`;
                fetchDashboardStats();
            } else if (data.faces_detected > 0) {
                statusBanner.textContent = 'Face detected — no match found yet';
            } else {
                statusBanner.textContent = 'Scanning actively — waiting for face...';
            }
        }
    } catch (_) {
        clearOverlay();
        statusBanner.innerHTML = "<span style='color:var(--red)'>Backend Offline</span>";
    } finally {
        isRecognizing = false;
        scheduleNextRecognition();
    }
}

// ---------- Capture Status, Recapture & Student Actions ----------

function updateCaptureBanner(status) {
    const banner = document.getElementById('capture-status-banner');
    const textEl = document.getElementById('capture-status-text');
    const dismissBtn = document.getElementById('dismiss-capture-banner');

    if (!status || status.last_status === 'idle') {
        banner.className = 'capture-status-banner';
        return;
    }

    if (!status.running && dismissedCaptureTimestamp && status.updated_at === dismissedCaptureTimestamp) {
        banner.className = 'capture-status-banner';
        return;
    }

    captureRunning = Boolean(status.running);
    banner.className = `capture-status-banner visible ${status.last_status}`;
    textEl.textContent = status.last_message || '';
    dismissBtn.style.display = status.running ? 'none' : 'inline-block';
    dismissBtn.dataset.updatedAt = status.updated_at || '';

    document.getElementById('enroll-btn').disabled = captureRunning;
    document.getElementById('recapture-form-btn').disabled = captureRunning || currentStudents.length === 0;
    document.querySelectorAll('.btn-recapture-row').forEach(btn => {
        btn.disabled = captureRunning;
    });

    if (captureRunning && !capturePollTimer) {
        capturePollTimer = setInterval(pollCaptureStatus, 2000);
    } else if (!captureRunning && capturePollTimer) {
        clearInterval(capturePollTimer);
        capturePollTimer = null;
        fetchDashboardStats();
    }
}

async function pollCaptureStatus() {
    try {
        const res = await fetch(`${API_BASE}/api/capture/status`, { credentials: 'include' });
        if (!res.ok) return;
        const status = await res.json();
        updateCaptureBanner(status);
    } catch (_) {
        // Ignore transient poll errors
    }
}

document.getElementById('dismiss-capture-banner').addEventListener('click', (e) => {
    dismissedCaptureTimestamp = e.currentTarget.dataset.updatedAt || null;
    document.getElementById('capture-status-banner').className = 'capture-status-banner';
});

function promptRecapture(student) {
    const samples = Number(student.SampleCount || 0);
    openConfirmDialog({
        title: 'Recapture Face Samples?',
        description: `This will replace the ${samples} existing face sample(s) for ${student.Name} (${student.RegNo}) and launch the camera capture window.`,
        confirmLabel: 'Start Recapture',
        onConfirm: () => triggerRecapture(student.RegNo, 'recapture-feedback')
    });
}

function promptDeleteStudent(student) {
    openConfirmDialog({
        title: 'Delete Student?',
        description: `Remove ${student.Name} (${student.RegNo}), their attendance logs, portal login, and saved face samples? This cannot be undone.`,
        confirmLabel: 'Delete Student',
        destructive: true,
        onConfirm: () => deleteStudent(student.RegNo)
    });
}

async function deleteStudent(regNo) {
    try {
        const res = await fetch(`${API_BASE}/api/students/${encodeURIComponent(regNo)}`, {
            method: 'DELETE',
            credentials: 'include'
        });
        if (res.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        if (res.ok) {
            if (currentUser?.role === 'admin') await loadUsers();
            await fetchDashboardStats();
        } else {
            const data = await res.json().catch(() => ({}));
            alert(data.error || 'Could not delete student.');
        }
    } catch (_) {
        alert('Failed to reach server.');
    }
}

async function toggleManualAttendance(regNo, nextStatus) {
    try {
        const res = await fetch(`${API_BASE}/api/attendance/mark`, {
            method: 'POST',
            credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ regNo, status: nextStatus })
        });
        if (res.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        if (res.ok) {
            await fetchDashboardStats();
        }
    } catch (_) {
        // Ignore transient errors
    }
}

async function triggerRecapture(regNo, feedbackId) {
    stopCamera();
    setFeedback(feedbackId, '', '');
    try {
        const res = await fetch(`${API_BASE}/api/students/${encodeURIComponent(regNo)}/recapture`, {
            method: 'POST',
            credentials: 'include'
        });
        if (res.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        const data = await res.json();
        if (!res.ok) {
            setFeedback(feedbackId, data.error || 'Could not start face recapture.', 'error');
            return;
        }
        setFeedback(feedbackId, data.message, 'success');
        await pollCaptureStatus();
        await fetchDashboardStats();
    } catch (_) {
        setFeedback(feedbackId, 'Failed to contact server for recapture.', 'error');
    }
}

document.getElementById('recaptureForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const regNo = document.getElementById('recapture-student-select').value;
    if (!regNo) return;
    const student = currentStudents.find(s => s.RegNo === regNo);
    if (student) promptRecapture(student);
});

document.getElementById('recapture-student-select').addEventListener('change', (e) => {
    const student = currentStudents.find(s => s.RegNo === e.target.value);
    const hint = document.getElementById('recapture-current-info');
    if (hint) {
        hint.textContent = student
            ? `Currently stored: ${Number(student.SampleCount || 0)} usable face sample(s).`
            : '';
    }
});

// ---------- Dashboard & Records ----------

function renderStudentsList(students) {
    const container = document.getElementById('student-list-container');
    const select = document.getElementById('recapture-student-select');
    const query = document.getElementById('student-search').value.trim().toLowerCase();

    const filtered = query
        ? students.filter(s =>
            (s.Name || '').toLowerCase().includes(query) ||
            (s.RegNo || '').toLowerCase().includes(query) ||
            (s.ClassSection || '').toLowerCase().includes(query) ||
            (s.TeacherUsername || '').toLowerCase().includes(query)
        )
        : students;

    if (!filtered.length) {
        container.innerHTML = `<div class="empty-state">${students.length ? 'No matching students.' : 'No students enrolled yet.'}</div>`;
    } else {
        const canManage = currentUser && (currentUser.role === 'admin' || currentUser.role === 'teacher');
        container.innerHTML = filtered.map(s => {
            const name = escapeHtml(s.Name);
            const regNo = escapeHtml(s.RegNo);
            const classSection = s.ClassSection ? `<span class="badge class-tag">${escapeHtml(s.ClassSection)}</span>` : '';
            const genderRaw = (s.Gender || 'Unknown').trim();
            const genderClass = ['male', 'female'].includes(genderRaw.toLowerCase()) ? genderRaw.toLowerCase() : 'unknown';
            const sampleCount = Number(s.SampleCount || 0);
            const sampleBadgeClass = sampleCount > 0 ? 'samples' : 'samples-empty';
            const otpBadge = s.HasLogin
                ? `<span class="badge ${s.OtpEnabled ? 'otp-on' : 'otp-off'}">${s.OtpEnabled ? 'OTP On' : 'OTP Off'}</span>`
                : `<span class="badge unknown">No Login</span>`;

            const isPresent = s.TodayStatus === 'Present';
            const toggleLabel = isPresent ? 'Mark Absent' : 'Mark Present';
            const nextStatus = isPresent ? 'Absent' : 'Present';

            const actionsHtml = canManage ? `
                <div class="student-actions">
                    <button type="button" class="btn-secondary btn-mark-row" data-reg-no="${regNo}" data-next-status="${nextStatus}">${toggleLabel}</button>
                    <button type="button" class="btn-secondary btn-recapture-row" data-reg-no="${regNo}" ${captureRunning ? 'disabled' : ''}>Recapture</button>
                    <button type="button" class="btn-danger btn-delete-row" data-reg-no="${regNo}">Delete</button>
                </div>
            ` : `
                <div class="student-actions">
                    <span class="badge ${isPresent ? 'present' : 'absent'}">${escapeHtml(s.TodayStatus || 'Absent')}</span>
                </div>
            `;

            return `
                <div class="list-item">
                    <div class="student-identity">
                        <div class="student-title-row">
                            <strong>${name}</strong>
                            <span style="color:var(--muted); font-size:13px;">${regNo}</span>
                            ${classSection}
                        </div>
                        <div class="student-tags-row">
                            <span class="badge ${sampleBadgeClass}">${sampleCount} samples</span>
                            <span class="badge ${genderClass}">${escapeHtml(genderRaw)}</span>
                            ${otpBadge}
                        </div>
                    </div>
                    ${actionsHtml}
                </div>
            `;
        }).join('');

        container.querySelectorAll('.btn-mark-row').forEach(btn => {
            btn.addEventListener('click', () => toggleManualAttendance(btn.dataset.regNo, btn.dataset.nextStatus));
        });
        container.querySelectorAll('.btn-recapture-row').forEach(btn => {
            btn.addEventListener('click', () => {
                const student = currentStudents.find(s => s.RegNo === btn.dataset.regNo);
                if (student) promptRecapture(student);
            });
        });
        container.querySelectorAll('.btn-delete-row').forEach(btn => {
            btn.addEventListener('click', () => {
                const student = currentStudents.find(s => s.RegNo === btn.dataset.regNo);
                if (student) promptDeleteStudent(student);
            });
        });
    }

    if (!students.length) {
        select.innerHTML = `<option value="">No enrolled students available</option>`;
        document.getElementById('recapture-form-btn').disabled = true;
        document.getElementById('recapture-current-info').textContent = '';
        return;
    }
    const previousSelection = select.value;
    select.innerHTML = students.map(s => {
        const label = `${s.Name} (${s.RegNo}) - ${Number(s.SampleCount || 0)} samples`;
        return `<option value="${escapeHtml(s.RegNo)}">${escapeHtml(label)}</option>`;
    }).join('');
    if (previousSelection && students.some(s => s.RegNo === previousSelection)) {
        select.value = previousSelection;
    }
    const chosen = students.find(s => s.RegNo === select.value);
    document.getElementById('recapture-current-info').textContent = chosen
        ? `Currently stored: ${Number(chosen.SampleCount || 0)} usable face sample(s).`
        : '';
    document.getElementById('recapture-form-btn').disabled = captureRunning;
}

document.getElementById('student-search').addEventListener('input', () => {
    renderStudentsList(currentStudents);
});

function renderRecordsTable(records) {
    const tbody = document.getElementById('records-table-body');
    const query = document.getElementById('records-search').value.trim().toLowerCase();
    const filtered = query
        ? (records || []).filter(r =>
            (r.Name || '').toLowerCase().includes(query) ||
            (r.RegNo || '').toLowerCase().includes(query) ||
            (r.ClassSection || '').toLowerCase().includes(query) ||
            (r.Status || '').toLowerCase().includes(query)
        )
        : (records || []);

    if (!filtered.length) {
        tbody.innerHTML = `<tr><td colspan="5" class="empty-state">${records && records.length ? 'No matching records.' : 'No records found for this date.'}</td></tr>`;
        return;
    }
    tbody.innerHTML = filtered.map(log => {
        const statusRaw = (log.Status || 'Unknown').trim();
        const statusClass = ['present', 'absent'].includes(statusRaw.toLowerCase()) ? statusRaw.toLowerCase() : 'unknown';
        return `
            <tr>
                <td>${escapeHtml(log.Timestamp)}</td>
                <td><strong>${escapeHtml(log.Name)}</strong></td>
                <td>${escapeHtml(log.RegNo || '—')}</td>
                <td>${escapeHtml(log.ClassSection || '—')}</td>
                <td><span class="badge ${statusClass}">${escapeHtml(statusRaw)}</span></td>
            </tr>
        `;
    }).join('');
}

document.getElementById('records-search').addEventListener('input', () => {
    renderRecordsTable(currentRecords);
});

async function loadRecordsForDate(dateStr) {
    setFeedback('records-feedback', '', '');
    try {
        const res = await fetch(`${API_BASE}/api/attendance/records?date=${encodeURIComponent(dateStr)}`, {
            credentials: 'include'
        });
        if (res.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        const data = await res.json();
        if (!res.ok) {
            setFeedback('records-feedback', data.error || 'Could not load records.', 'error');
            return;
        }
        currentRecords = data.records || [];
        renderRecordsTable(currentRecords);
    } catch (_) {
        setFeedback('records-feedback', 'Could not reach server while loading records.', 'error');
    }
}

document.getElementById('download-date').addEventListener('change', (e) => {
    if (e.target.value) loadRecordsForDate(e.target.value);
});

async function fetchDashboardStats() {
    try {
        const res = await fetch(`${API_BASE}/api/stats`, { credentials: 'include' });

        if (res.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        if (!res.ok) return;

        const data = await res.json();

        document.getElementById('stat-enrolled').textContent = data.total_enrolled;
        document.getElementById('stat-present').textContent = data.present_today;
        document.getElementById('stat-absent').textContent = data.absent_today;
        document.getElementById('stat-rate').textContent = `${data.attendance_rate ?? 0}%`;
        document.getElementById('ai-insight-text').textContent = data.ai_insight;

        const sortedLogs = [...(data.today_logs || [])].sort((a, b) => (a.Status === 'Present' ? -1 : 1));

        document.getElementById('recent-log-container').innerHTML = sortedLogs.length
            ? sortedLogs.map(log => {
                const statusRaw = (log.Status || 'Unknown').trim();
                const statusClass = ['present', 'absent'].includes(statusRaw.toLowerCase()) ? statusRaw.toLowerCase() : 'unknown';
                return `<div class="list-item"><div><strong>${escapeHtml(log.Name)}</strong><div style="font-size:11.5px; color:var(--muted);">${escapeHtml(log.Timestamp)}</div></div><span class="badge ${statusClass}">${escapeHtml(statusRaw)}</span></div>`;
            }).join('')
            : `<div class="empty-state">No activity recorded yet today.</div>`;

        currentStudents = data.students_list || [];
        if (data.capture_status) {
            captureRunning = Boolean(data.capture_status.running);
            updateCaptureBanner(data.capture_status);
        }
        renderStudentsList(currentStudents);
        if (currentUser?.role === 'admin') {
            renderAssignmentsList();
            renderStudentPickOptions();
        }

        const recordsPageActive = document.getElementById('records').classList.contains('active');
        const selectedDate = document.getElementById('download-date').value;
        if (!recordsPageActive || !selectedDate || selectedDate === getLocalTodayDate()) {
            currentRecords = (data.today_logs || []).map(log => {
                const st = currentStudents.find(s => s.RegNo === log.RegNo || s.Name === log.Name);
                return { ...log, ClassSection: st ? st.ClassSection : null };
            });
            renderRecordsTable(currentRecords);
        }

        document.getElementById('live-ledger-target').innerHTML = sortedLogs.length
            ? sortedLogs.map(log => {
                const statusRaw = (log.Status || 'Unknown').trim();
                const statusClass = ['present', 'absent'].includes(statusRaw.toLowerCase()) ? statusRaw.toLowerCase() : 'unknown';
                return `
                    <div class="list-item">
                        <div><strong>${escapeHtml(log.Name)}</strong><br><span style="font-size:11px; color:var(--muted);">${escapeHtml(log.Timestamp)}</span></div>
                        <span class="badge ${statusClass}">${escapeHtml(statusRaw)}</span>
                    </div>
                `;
            }).join('')
            : `<div class="empty-state">No attendance logged yet today.</div>`;
    } catch (err) {
        console.error('Data tracking framework linkage down.', err);
    }
}

// ---------- Administrative: Users, Student OTP & Teacher Assignments ----------

async function loadUsers() {
    try {
        const res = await fetch(`${API_BASE}/api/users`, { credentials: 'include' });
        if (!res.ok) return;
        const data = await res.json();
        currentUsers = data.users || [];
        renderUsersList();
        renderTeacherOptions();
        renderAssignmentsList();
    } catch (_) {
        // Ignore
    }
}

function renderTeacherOptions() {
    const select = document.getElementById('form-teacher');
    if (!select) return;
    const prev = select.value;
    const staff = currentUsers.filter(u => u.role === 'teacher' || u.role === 'admin');
    const options = [`<option value="">Unassigned (Administrative only)</option>`].concat(
        staff.map(u => `<option value="${u.id}">${escapeHtml(u.full_name || u.username)} (${escapeHtml(u.college_id || u.username)} - ${escapeHtml(ROLE_LABELS[u.role] || u.role)})</option>`)
    );
    select.innerHTML = options.join('');
    if (prev) select.value = prev;
}

function renderStudentPickOptions() {
    const select = document.getElementById('user-student-pick');
    if (!select) return;
    const prev = select.value;
    const options = [`<option value="">-- Select enrolled student or enter ID manually --</option>`].concat(
        currentStudents.map(s => `<option value="${escapeHtml(s.RegNo)}" data-name="${escapeHtml(s.Name)}">${escapeHtml(s.Name)} (${escapeHtml(s.RegNo)})</option>`)
    );
    select.innerHTML = options.join('');
    if (prev) select.value = prev;
}

document.getElementById('user-role').addEventListener('change', (e) => {
    const isStudent = e.target.value === 'student';
    document.getElementById('student-pick-group').classList.toggle('hidden', !isStudent);
    if (isStudent) renderStudentPickOptions();
});

document.getElementById('user-student-pick').addEventListener('change', (e) => {
    const opt = e.target.selectedOptions[0];
    if (!opt || !opt.value) return;
    document.getElementById('user-college-id').value = opt.value;
    document.getElementById('user-username').value = opt.value;
    const name = opt.dataset.name || '';
    if (name) document.getElementById('user-fullname').value = name;
});

async function toggleUserOtp(userId, nextOtp) {
    const res = await fetch(`${API_BASE}/api/users/${userId}`, {
        method: 'PATCH',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ otpEnabled: nextOtp })
    });
    if (res.ok) {
        await loadUsers();
        await fetchDashboardStats();
    }
}

function prefillStudentAccountSetup(student) {
    document.getElementById('user-role').value = 'student';
    document.getElementById('student-pick-group').classList.remove('hidden');
    renderStudentPickOptions();
    document.getElementById('user-student-pick').value = student.RegNo;
    document.getElementById('user-college-id').value = student.RegNo;
    document.getElementById('user-username').value = student.RegNo;
    document.getElementById('user-fullname').value = student.Name;
    document.getElementById('user-otp-enabled').checked = true;
    document.getElementById('user-email').focus();
}

function renderUsersList() {
    const container = document.getElementById('users-list-container');
    if (!container) return;
    if (!currentUsers.length) {
        container.innerHTML = `<div class="empty-state">No users found.</div>`;
        return;
    }
    container.innerHTML = currentUsers.map(u => {
        const isSelf = currentUser && u.username === currentUser.username;
        const roleClass = u.role === 'admin' ? 'role-admin' : (u.role === 'teacher' ? 'role-teacher' : 'role-student');
        const roleLabel = ROLE_LABELS[u.role] || u.role;
        const otpLabel = u.otp_enabled ? 'OTP On' : 'OTP Off';
        return `
            <div class="list-item">
                <div class="student-identity">
                    <div class="student-title-row">
                        <strong>${escapeHtml(u.full_name || u.username)}</strong>
                        <span style="color:var(--muted); font-size:12.5px;">ID: ${escapeHtml(u.college_id || u.username)}</span>
                    </div>
                    <div class="student-tags-row">
                        <span class="badge ${roleClass}">${roleLabel}</span>
                        <span class="badge ${u.otp_enabled ? 'otp-on' : 'otp-off'}">${otpLabel}</span>
                        ${u.email ? `<span class="badge class-tag">${escapeHtml(u.email)}</span>` : ''}
                        ${u.role === 'teacher' ? `<span class="badge class-tag">${u.student_count} students</span>` : ''}
                    </div>
                </div>
                <div class="student-actions">
                    <button type="button" class="btn-secondary btn-toggle-otp" data-user-id="${u.id}" data-otp="${u.otp_enabled ? '1' : '0'}">${u.otp_enabled ? 'Disable OTP' : 'Enable OTP'}</button>
                    ${isSelf ? '<span style="color:var(--muted); font-size:12px;">You</span>' : `<button type="button" class="btn-danger btn-delete-user" data-user-id="${u.id}" data-username="${escapeHtml(u.username)}">Delete</button>`}
                </div>
            </div>
        `;
    }).join('');

    container.querySelectorAll('.btn-toggle-otp').forEach(btn => {
        btn.addEventListener('click', () => toggleUserOtp(Number(btn.dataset.userId), btn.dataset.otp !== '1'));
    });

    container.querySelectorAll('.btn-delete-user').forEach(btn => {
        btn.addEventListener('click', () => {
            const userId = Number(btn.dataset.userId);
            const username = btn.dataset.username;
            openConfirmDialog({
                title: 'Delete User Account?',
                description: `Delete account '${username}'? Any students assigned to them will become unassigned.`,
                confirmLabel: 'Delete User',
                destructive: true,
                onConfirm: async () => {
                    const res = await fetch(`${API_BASE}/api/users/${userId}`, {
                        method: 'DELETE',
                        credentials: 'include'
                    });
                    if (res.ok) {
                        await loadUsers();
                        await fetchDashboardStats();
                    }
                }
            });
        });
    });
}

function renderAssignmentsList() {
    const container = document.getElementById('assignments-list-container');
    if (!container) return;
    if (!currentStudents.length) {
        container.innerHTML = `<div class="empty-state">No students enrolled yet.</div>`;
        return;
    }
    const staff = currentUsers.filter(u => u.role === 'teacher' || u.role === 'admin');
    container.innerHTML = currentStudents.map(s => {
        const options = [`<option value="">Unassigned</option>`].concat(
            staff.map(u => `<option value="${u.id}" ${s.TeacherId === u.id ? 'selected' : ''}>${escapeHtml(u.full_name || u.username)} (${escapeHtml(ROLE_LABELS[u.role] || u.role)})</option>`)
        ).join('');

        const otpControl = s.HasLogin
            ? `<button type="button" class="btn-secondary btn-student-otp" data-user-id="${s.StudentUserId}" data-otp="${s.OtpEnabled ? '1' : '0'}">${s.OtpEnabled ? 'OTP On (Disable)' : 'OTP Off (Enable)'}</button>`
            : `<button type="button" class="btn-secondary btn-setup-student-otp" data-reg-no="${escapeHtml(s.RegNo)}">Setup OTP Login</button>`;

        return `
            <div class="list-item">
                <div class="student-identity">
                    <div class="student-title-row">
                        <strong>${escapeHtml(s.Name)}</strong>
                        <span style="color:var(--muted); font-size:13px;">${escapeHtml(s.RegNo)}</span>
                        ${s.ClassSection ? `<span class="badge class-tag">${escapeHtml(s.ClassSection)}</span>` : ''}
                    </div>
                    <div class="student-tags-row">
                        ${s.HasLogin ? `<span class="badge ${s.OtpEnabled ? 'otp-on' : 'otp-off'}">${s.OtpEnabled ? 'Portal OTP Active' : 'Portal OTP Off'}</span>` : `<span class="badge unknown">No Portal Account</span>`}
                        ${s.StudentEmail ? `<span class="badge class-tag">${escapeHtml(s.StudentEmail)}</span>` : ''}
                    </div>
                </div>
                <div class="student-actions">
                    ${otpControl}
                    <select class="inline-select assign-teacher-select" data-reg-no="${escapeHtml(s.RegNo)}" aria-label="Assigned teacher for ${escapeHtml(s.Name)}">
                        ${options}
                    </select>
                </div>
            </div>
        `;
    }).join('');

    container.querySelectorAll('.btn-student-otp').forEach(btn => {
        btn.addEventListener('click', () => toggleUserOtp(Number(btn.dataset.userId), btn.dataset.otp !== '1'));
    });

    container.querySelectorAll('.btn-setup-student-otp').forEach(btn => {
        btn.addEventListener('click', () => {
            const student = currentStudents.find(s => s.RegNo === btn.dataset.regNo);
            if (student) prefillStudentAccountSetup(student);
        });
    });

    container.querySelectorAll('.assign-teacher-select').forEach(sel => {
        sel.addEventListener('change', async () => {
            const regNo = sel.dataset.regNo;
            const teacherId = sel.value ? Number(sel.value) : null;
            await fetch(`${API_BASE}/api/students/${encodeURIComponent(regNo)}`, {
                method: 'PATCH',
                credentials: 'include',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ teacherId })
            });
            await loadUsers();
            await fetchDashboardStats();
        });
    });
}

document.getElementById('createUserForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    setFeedback('users-feedback', '', '');
    const btn = document.getElementById('create-user-btn');
    btn.disabled = true;
    try {
        const res = await fetch(`${API_BASE}/api/users`, {
            method: 'POST',
            credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                collegeId: document.getElementById('user-college-id').value.trim(),
                fullName: document.getElementById('user-fullname').value.trim(),
                username: document.getElementById('user-username').value.trim(),
                email: document.getElementById('user-email').value.trim(),
                password: document.getElementById('user-password').value,
                role: document.getElementById('user-role').value,
                otpEnabled: document.getElementById('user-otp-enabled').checked
            })
        });
        const data = await res.json();
        if (!res.ok) {
            setFeedback('users-feedback', data.error || 'Could not create user.', 'error');
            return;
        }
        setFeedback('users-feedback', `Created ${ROLE_LABELS[data.user.role] || data.user.role} account '${data.user.college_id}'.`, 'success');
        document.getElementById('createUserForm').reset();
        document.getElementById('user-otp-enabled').checked = true;
        document.getElementById('student-pick-group').classList.add('hidden');
        await loadUsers();
        await fetchDashboardStats();
    } catch (_) {
        setFeedback('users-feedback', 'Failed to reach server.', 'error');
    } finally {
        btn.disabled = false;
    }
});

// ---------- Enrollment & CSV Download ----------

document.getElementById('enroll-create-login').addEventListener('change', (e) => {
    const show = e.target.checked;
    document.getElementById('enroll-login-fields').classList.toggle('hidden', !show);
    document.getElementById('enroll-student-password').required = show;
});

document.getElementById('enrollForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    stopCamera();
    const btn = document.getElementById('enroll-btn');
    setFeedback('enroll-feedback', '', '');
    btn.disabled = true;
    btn.textContent = 'Starting camera capture...';

    const createLogin = document.getElementById('enroll-create-login').checked;
    const payload = {
        name: document.getElementById('form-name').value.trim(),
        regNo: document.getElementById('form-reg').value.trim(),
        gender: document.getElementById('form-gender').value,
        age: document.getElementById('form-age').value,
        classSection: document.getElementById('form-class').value.trim(),
        createStudentLogin: createLogin
    };
    if (createLogin) {
        payload.studentEmail = document.getElementById('enroll-student-email').value.trim();
        payload.studentPassword = document.getElementById('enroll-student-password').value;
        payload.otpEnabled = document.getElementById('enroll-otp-enabled').checked;
    }
    if (currentUser?.role === 'admin') {
        const tVal = document.getElementById('form-teacher').value;
        if (tVal) payload.teacherId = Number(tVal);
    }

    try {
        const res = await fetch(`${API_BASE}/api/enroll`, {
            method: 'POST',
            credentials: 'include',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if (res.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        const data = await res.json();
        if (!res.ok) {
            setFeedback('enroll-feedback', data.error || data.message || 'Enrollment failed.', 'error');
            return;
        }
        setFeedback('enroll-feedback', data.message, 'success');
        document.getElementById('enrollForm').reset();
        document.getElementById('enroll-login-fields').classList.add('hidden');
        document.getElementById('enroll-student-password').required = false;
        document.getElementById('enroll-otp-enabled').checked = true;
        if (currentUser?.role === 'admin') await loadUsers();
        await pollCaptureStatus();
        await fetchDashboardStats();
    } catch (_) {
        setFeedback('enroll-feedback', 'Failed to trigger capture runtime.', 'error');
    } finally {
        btn.disabled = captureRunning;
        btn.textContent = 'Start Capture Process';
    }
});

document.getElementById('download-csv-btn').addEventListener('click', async () => {
    const dateInput = document.getElementById('download-date');
    const selectedDate = dateInput.value || getLocalTodayDate();
    setFeedback('records-feedback', '', '');

    try {
        const res = await fetch(`${API_BASE}/api/attendance/download?date=${encodeURIComponent(selectedDate)}`, {
            credentials: 'include'
        });
        if (res.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            setFeedback('records-feedback', data.error || `No records found for ${selectedDate}.`, 'error');
            return;
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `attendance_records_${selectedDate}.csv`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
    } catch (_) {
        setFeedback('records-feedback', 'Failed to download CSV.', 'error');
    }
});

window.addEventListener('beforeunload', stopCamera);

(async function init() {
    document.getElementById('topbar-date').textContent = new Date().toLocaleDateString(undefined, {
        weekday: 'short', year: 'numeric', month: 'short', day: 'numeric'
    });
    const ok = await checkSession();
    if (!ok) return;
    await fetchDashboardStats();
    statsTimer = setInterval(fetchDashboardStats, 7000);
})();
