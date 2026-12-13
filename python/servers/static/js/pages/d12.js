let devices = [];
let groups = [];
let currentDeviceId = null;
let renameDeviceId = null;
let deleteDeviceId = null;
let deleteDeviceName = null;
let statePollTimer = null;
let lastD12States = {};

// Per-face action config for the device being configured, keyed '1'..'12'.
// Entry shape: { action_type, target_id, target_type, target_name, scene_id, scene_name }
let faceActions = {};
let editingFace = null;

function escapeHtml(text) {
    const map = {
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#039;'
    };
    return String(text || '').replace(/[&<>"']/g, m => map[m]);
}

function formatDate(value) {
    if (!value) return 'Never';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return 'Unknown';
    return date.toLocaleString();
}

function showToast(title, message, type = 'success') {
    const toast = document.getElementById('toast-notification');
    const container = document.getElementById('toast-container');
    const icon = document.getElementById('toast-icon');
    const titleEl = document.getElementById('toast-title');
    const messageEl = document.getElementById('toast-message');

    const types = {
        success: { bg: 'bg-green-50', border: 'border-green-500', icon: 'fa-check-circle', iconColor: 'text-green-600' },
        error: { bg: 'bg-red-50', border: 'border-red-500', icon: 'fa-exclamation-circle', iconColor: 'text-red-600' },
        warning: { bg: 'bg-yellow-50', border: 'border-yellow-500', icon: 'fa-exclamation-triangle', iconColor: 'text-yellow-600' },
        info: { bg: 'bg-blue-50', border: 'border-blue-500', icon: 'fa-info-circle', iconColor: 'text-blue-600' }
    };

    const config = types[type] || types.success;
    container.className = `rounded-lg shadow-2xl border-l-4 ${config.border} p-4 flex items-start space-x-3 transform transition-all duration-300 ease-out ${config.bg}`;
    icon.className = `fas ${config.icon} text-2xl ${config.iconColor}`;
    titleEl.textContent = title;
    messageEl.textContent = message;

    toast.classList.remove('hidden');
    setTimeout(() => {
        container.classList.remove('translate-x-full', 'opacity-0');
    }, 10);

    setTimeout(() => hideToast(), 4500);
}

function hideToast() {
    const toast = document.getElementById('toast-notification');
    const container = document.getElementById('toast-container');
    container.classList.add('translate-x-full', 'opacity-0');
    setTimeout(() => toast.classList.add('hidden'), 300);
}

function getBatteryDisplay(device) {
    if (device.battery_percent === undefined || device.battery_percent === null) {
        return '<span class="text-sm text-gray-400 flex items-center space-x-2"><i class="fas fa-battery-empty text-gray-400"></i><span>N/A</span></span>';
    }

    let iconClass = 'fa-battery-half';
    let colorClass = 'text-yellow-600';

    if (device.battery_percent >= 60) {
        iconClass = 'fa-battery-full';
        colorClass = 'text-green-600';
    } else if (device.battery_percent < 20) {
        iconClass = 'fa-battery-quarter';
        colorClass = 'text-red-600';
    }

    const lastUpdated = device.battery_last_updated ? formatDate(device.battery_last_updated) : 'Never';
    const batteryTypeRaw = String(device.battery_type || '').toLowerCase();
    const batteryTypeLabel = batteryTypeRaw === 'cr123a' ? 'CR123A' : 'Li-Ion';

    return `
        <div class="flex items-center space-x-2 battery-tooltip">
            <i class="fas ${iconClass} ${colorClass}"></i>
            <span class="text-sm font-medium ${colorClass}">${device.battery_percent}%</span>
            <div class="tooltip-content">
                <div><strong>Type:</strong> ${batteryTypeLabel}</div>
                <div><strong>Voltage:</strong> ${device.battery_mv || 'N/A'} mV</div>
                <div><strong>Updated:</strong> ${escapeHtml(lastUpdated)}</div>
            </div>
        </div>
    `;
}

function getLastRollDisplay(device) {
    if (!device.last_face) {
        return '<span class="text-sm text-gray-400">No rolls yet</span>';
    }
    return `
        <div class="flex items-center space-x-2 roll-tooltip">
            <i class="fas fa-dice-d20 text-indigo-500"></i>
            <span class="text-sm font-semibold text-indigo-700">Face ${device.last_face}</span>
            <div class="tooltip-content">${escapeHtml(formatDate(device.last_face_at))}</div>
        </div>
    `;
}

function getConfigStatusBadge(config) {
    const isConfigured = Boolean(config && deviceHasActions(config));
    if (isConfigured) {
        return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-green-100 text-green-800 items-center"><i class="fas fa-check-circle mr-1"></i> Configured</span>';
    }
    return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-gray-100 text-gray-800 items-center"><i class="fas fa-circle mr-1"></i> Not Configured</span>';
}

function deviceHasActions(config) {
    const actions = config.face_actions || {};
    return Object.values(actions).some(entry => entry && entry.action_type && entry.action_type !== 'nothing');
}

function refreshDevices() {
    const icon = document.getElementById('refresh-icon');
    icon.style.transform = 'rotate(360deg)';
    setTimeout(() => {
        icon.style.transform = '';
    }, 500);
    loadDevices();
}

async function loadDevices() {
    try {
        const response = await fetch('/d12/api/devices');
        const data = await response.json();

        if (!data.success) {
            showToast('Error', data.error || 'Failed to load D12 dice', 'error');
            return;
        }

        devices = data.devices || [];
        renderDevicesTable();
    } catch (error) {
        console.error('Error loading D12 dice:', error);
        showToast('Error', 'Failed to load D12 dice', 'error');
    }
}

function renderDevicesTable() {
    const tbody = document.getElementById('devices-table-body');
    tbody.innerHTML = '';

    if (devices.length === 0) {
        tbody.innerHTML = `
            <tr>
                <td colspan="7" class="px-6 py-12 text-center text-gray-500">
                    <p class="text-lg">No D12 dice found</p>
                    <p class="text-sm mt-1">Single-press the reset button on your dice to broadcast a pairing request.</p>
                </td>
            </tr>
        `;
        return;
    }

    devices.forEach(device => {
        const config = device.config || {};
        const enabled = config.enabled !== false;
        lastD12States[device.id] = {
            lastFace: device.last_face || null,
            lastFaceAt: device.last_face_at || null,
            batteryPercent: device.battery_percent,
            batteryMv: device.battery_mv,
            batteryLastUpdated: device.battery_last_updated || null
        };

        const row = document.createElement('tr');
        row.id = `row-${device.id}`;
        row.className = 'hover:bg-gray-50';

        row.innerHTML = `
            <td class="px-4 py-4 whitespace-nowrap">
                <div class="flex items-center">
                    <i class="fas fa-dice-d20 mr-2 text-indigo-600 shrink-0"></i>
                    <div class="text-sm font-medium text-gray-900">${escapeHtml(device.name || 'Unnamed D12 Dice')}</div>
                </div>
            </td>
            <td data-label="MAC Address" class="px-4 py-4 whitespace-nowrap text-sm text-gray-600 font-mono">${escapeHtml(device.mac_address || 'N/A')}</td>
            <td id="battery-${device.id}" data-label="Battery" class="px-4 py-4 whitespace-nowrap">${getBatteryDisplay(device)}</td>
            <td id="roll-${device.id}" data-label="Last Roll" class="px-4 py-4 whitespace-nowrap">${getLastRollDisplay(device)}</td>
            <td data-label="Status" class="px-4 py-4 whitespace-nowrap">${getConfigStatusBadge(config)}</td>
            <td data-label="Enabled" class="px-4 py-4 whitespace-nowrap">
                <label class="relative inline-flex items-center cursor-pointer">
                    <input type="checkbox" id="toggle-${device.id}" ${enabled ? 'checked' : ''} class="sr-only peer" onchange="toggleDeviceEnabled('${device.id}', this.checked)">
                    <div class="w-11 h-6 bg-gray-200 peer-focus:outline-none peer-focus:ring-4 peer-focus:ring-indigo-300 rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-5 after:w-5 after:transition-all peer-checked:bg-indigo-600"></div>
                </label>
            </td>
            <td data-label="Actions" class="px-4 py-4 whitespace-nowrap text-sm font-medium space-x-2">
                <button onclick="openRenameModal('${device.id}')" class="text-teal-600 hover:text-teal-900 inline-flex items-center" title="Rename">
                    <i class="fas fa-edit mr-1"></i> Rename
                </button>
                <button onclick="openConfigModal('${device.id}')" class="text-green-600 hover:text-green-900 inline-flex items-center" title="Configure">
                    <i class="fas fa-cog mr-1"></i> Configure
                </button>
                <button onclick="openDeleteModal('${device.id}')" class="text-red-600 hover:text-red-900 inline-flex items-center" title="Delete">
                    <i class="fas fa-trash mr-1"></i> Delete
                </button>
            </td>
        `;

        tbody.appendChild(row);
    });
}

function flashDeviceRow(deviceId) {
    const row = document.getElementById(`row-${deviceId}`);
    if (!row) return;
    row.classList.add('flash-d12');
    setTimeout(() => row.classList.remove('flash-d12'), 800);
}

async function pollD12States() {
    try {
        const response = await fetch('/d12/api/states');
        const data = await response.json();
        if (!data.success || !data.d12_states) return;

        for (const [deviceId, stateData] of Object.entries(data.d12_states)) {
            const rollCell = document.getElementById(`roll-${deviceId}`);
            const batteryCell = document.getElementById(`battery-${deviceId}`);
            if (!rollCell || !batteryCell) {
                // New device appeared - full reload
                loadDevices();
                return;
            }

            const previous = lastD12States[deviceId] || {};

            if (
                (previous.lastFaceAt && previous.lastFaceAt !== stateData.last_face_at) ||
                (previous.batteryLastUpdated && previous.batteryLastUpdated !== stateData.battery_last_updated)
            ) {
                flashDeviceRow(deviceId);
            }

            rollCell.innerHTML = getLastRollDisplay(stateData);
            batteryCell.innerHTML = getBatteryDisplay(stateData);
            lastD12States[deviceId] = {
                lastFace: stateData.last_face || null,
                lastFaceAt: stateData.last_face_at || null,
                batteryPercent: stateData.battery_percent,
                batteryMv: stateData.battery_mv,
                batteryLastUpdated: stateData.battery_last_updated || null
            };
        }
    } catch (error) {
        console.error('Error polling D12 states:', error);
    }
}

async function loadGroups() {
    try {
        const response = await fetch('/api/groups');
        const data = await response.json();
        groups = data.success ? (data.groups || []) : [];
    } catch (error) {
        console.error('Failed to load groups:', error);
        groups = [];
    }
}

function getGroupById(groupId) {
    return groups.find(g => g.id === groupId) || null;
}

// ===== Rename / Delete =====

function openRenameModal(deviceId) {
    const device = devices.find(d => d.id === deviceId);
    if (!device) return;

    renameDeviceId = deviceId;
    document.getElementById('device-name').value = device.name || '';
    document.getElementById('rename-modal').classList.remove('hidden');

    setTimeout(() => {
        const input = document.getElementById('device-name');
        input.focus();
        input.select();
    }, 100);
}

function closeRenameModal() {
    document.getElementById('rename-modal').classList.add('hidden');
    renameDeviceId = null;
}

async function saveDeviceName() {
    const newName = document.getElementById('device-name').value.trim();
    if (!newName) {
        showToast('Invalid Name', 'Dice name cannot be empty', 'error');
        return;
    }

    if (!renameDeviceId) return;

    try {
        const response = await fetch(`/d12/api/devices/${renameDeviceId}/rename`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: newName })
        });
        const data = await response.json();

        if (data.success) {
            showToast('Saved', 'D12 dice renamed successfully', 'success');
            closeRenameModal();
            loadDevices();
            return;
        }

        showToast('Error', data.error || 'Rename failed', 'error');
    } catch (error) {
        console.error('Error renaming dice:', error);
        showToast('Error', 'Failed to rename dice', 'error');
    }
}

function openDeleteModal(deviceId) {
    const device = devices.find(d => d.id === deviceId);
    if (!device) return;

    deleteDeviceId = deviceId;
    deleteDeviceName = device.name || 'D12 Dice';
    document.getElementById('delete-device-name').textContent = deleteDeviceName;
    document.getElementById('delete-modal').classList.remove('hidden');
}

function closeDeleteModal() {
    document.getElementById('delete-modal').classList.add('hidden');
    deleteDeviceId = null;
    deleteDeviceName = null;
}

async function confirmDelete() {
    if (!deleteDeviceId) return;

    try {
        const response = await fetch(`/d12/api/devices/${deleteDeviceId}`, {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' }
        });
        const data = await response.json();

        if (data.success) {
            showToast('Deleted', `${deleteDeviceName} deleted`, 'success');
            closeDeleteModal();
            loadDevices();
            return;
        }

        showToast('Error', data.error || 'Failed to delete dice', 'error');
    } catch (error) {
        console.error('Error deleting dice:', error);
        showToast('Error', 'Failed to delete dice', 'error');
    }
}

async function toggleDeviceEnabled(deviceId, enabled) {
    try {
        const response = await fetch(`/d12/api/${deviceId}/toggle`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled })
        });
        const data = await response.json();

        if (!data.success) {
            const checkbox = document.getElementById(`toggle-${deviceId}`);
            if (checkbox) checkbox.checked = !enabled;
            showToast('Error', data.error || 'Failed to update dice state', 'error');
            return;
        }

        showToast('Updated', `Dice ${enabled ? 'enabled' : 'disabled'}`, 'success');

        // Keep UI state in sync without re-rendering the table, so toggle animation remains smooth.
        const device = devices.find(d => d.id === deviceId);
        if (device) {
            if (!device.config) {
                device.config = {};
            }
            device.config.enabled = enabled;
        }
    } catch (error) {
        const checkbox = document.getElementById(`toggle-${deviceId}`);
        if (checkbox) checkbox.checked = !enabled;
        console.error('Error toggling dice:', error);
        showToast('Error', 'Failed to update dice state', 'error');
    }
}

// ===== Configuration modal =====

function emptyFaceActions() {
    const actions = {};
    for (let face = 1; face <= 12; face++) {
        actions[String(face)] = { action_type: 'nothing' };
    }
    return actions;
}

function openConfigModal(deviceId) {
    const device = devices.find(d => d.id === deviceId);
    if (!device) return;

    currentDeviceId = deviceId;
    document.getElementById('config-device-name').textContent = device.name || 'D12 Dice';

    const config = device.config || {};

    document.getElementById('retrigger-input').value = config.retrigger_ms !== undefined ? config.retrigger_ms : 2000;
    document.getElementById('mirror-mode').checked = Boolean(config.mirror_mode);

    // Build faceActions working copy
    faceActions = emptyFaceActions();
    const stored = config.face_actions || {};
    for (let face = 1; face <= 12; face++) {
        const entry = stored[String(face)];
        if (!entry || !entry.action_type || entry.action_type === 'nothing') continue;

        const copy = { action_type: entry.action_type };
        if (entry.action_type === 'scene') {
            copy.target_id = entry.target_id || '';
            copy.target_type = entry.target_type || 'room';
            copy.target_name = entry.target_name || '';
            copy.scene_id = entry.scene_id || '';
            copy.scene_name = entry.scene_name || '';
        } else {
            copy.target_id = entry.target_id || '';
            copy.target_type = entry.target_type || 'room';
            copy.target_name = entry.target_name || '';
        }
        faceActions[String(face)] = copy;
    }

    renderFaceGrid();
    document.getElementById('config-modal').classList.remove('hidden');
}

function closeConfigModal() {
    document.getElementById('config-modal').classList.add('hidden');
    currentDeviceId = null;
    faceActions = {};
    editingFace = null;
}

function isMirrorMode() {
    return document.getElementById('mirror-mode').checked;
}

function renderFaceGrid() {
    const grid = document.getElementById('face-grid');
    grid.innerHTML = '';

    const mirrorMode = isMirrorMode();

    // Stylized dodecahedron layout: top (1), ring (2-6), ring (7-11), bottom (12).
    // With mirror mode ON, faces 7-12 replicate 6-1 and are hidden entirely.
    const rows = mirrorMode
        ? [
            { faces: [1] },
            { faces: [2, 3, 4, 5, 6] }
          ]
        : [
            { faces: [1] },
            { faces: [2, 3, 4, 5, 6] },
            { faces: [7, 8, 9, 10, 11] },
            { faces: [12] }
          ];

    rows.forEach(row => {
        const rowEl = document.createElement('div');
        rowEl.className = 'face-row';

        row.faces.forEach(face => {
            const key = String(face);
            const entry = faceActions[key] || { action_type: 'nothing' };
            const actionType = entry.action_type || 'nothing';

            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'face-button';
            if (actionType !== 'nothing') {
                button.classList.add('face-configured');
            }
            if (mirrorMode && face >= 1 && face <= 6) {
                button.classList.add('face-mirrored');
            }
            button.onclick = () => openFaceModal(face);
            button.title = getFaceTitle(face, entry);

            button.innerHTML = `
                <span class="face-number">${face}</span>
                <span class="face-label">${escapeHtml(getFaceActionLabel(actionType, entry))}</span>
            `;

            rowEl.appendChild(button);
        });

        grid.appendChild(rowEl);
    });
}

function getFaceActionLabel(actionType, entry) {
    switch (actionType) {
        case 'scene': return entry.scene_name || 'Scene';
        case 'on': return 'On';
        case 'off': return 'Off';
        default: return '—';
    }
}

function getFaceTitle(face, entry) {
    const actionType = entry.action_type || 'nothing';
    if (actionType === 'nothing') return `Face ${face}: no action`;
    const target = entry.target_name ? ` (${entry.target_name})` : '';
    if (actionType === 'scene') return `Face ${face}: scene "${entry.scene_name || entry.scene_id}"${target}`;
    if (actionType === 'on') return `Face ${face}: turn on${target}`;
    if (actionType === 'off') return `Face ${face}: turn off${target}`;
    return `Face ${face}: ${actionType}`;
}

// ===== Face action modal =====

function openFaceModal(face) {
    editingFace = face;
    document.getElementById('face-modal-number').textContent = face;

    const entry = faceActions[String(face)] || { action_type: 'nothing' };

    populateFaceRoomSelect();
    const roomSelect = document.getElementById('face-room-select');
    roomSelect.value = entry.target_id || '';
    if (roomSelect.selectedIndex === -1) {
        roomSelect.value = '';
    }

    document.getElementById('face-action-select').value = entry.action_type || 'nothing';
    populateFaceSceneSelect(roomSelect.value || null);
    document.getElementById('face-scene-select').value = entry.scene_id || '';
    if (document.getElementById('face-scene-select').selectedIndex === -1) {
        document.getElementById('face-scene-select').value = '';
    }

    updateFaceModalVisibility();
    document.getElementById('face-modal').classList.remove('hidden');
}

function closeFaceModal() {
    document.getElementById('face-modal').classList.add('hidden');
    editingFace = null;
}

function populateFaceRoomSelect() {
    const roomSelect = document.getElementById('face-room-select');
    roomSelect.innerHTML = '<option value="">-- Select a room or zone --</option>';

    const roomOptgroup = document.createElement('optgroup');
    roomOptgroup.label = 'Rooms';
    const zoneOptgroup = document.createElement('optgroup');
    zoneOptgroup.label = 'Zones';

    groups.forEach(group => {
        const option = document.createElement('option');
        option.value = group.id;
        option.dataset.type = group.type;
        option.textContent = group.name;
        if (group.type === 'zone') {
            zoneOptgroup.appendChild(option);
        } else {
            roomOptgroup.appendChild(option);
        }
    });

    roomSelect.appendChild(roomOptgroup);
    roomSelect.appendChild(zoneOptgroup);
}

function updateFaceModalVisibility() {
    const actionType = document.getElementById('face-action-select').value;
    document.getElementById('face-scene-container').classList.toggle('hidden', actionType !== 'scene');
}

function populateFaceSceneSelect(groupId) {
    const group = getGroupById(groupId);
    const scenes = (group && group.scenes) || [];

    const sceneSelect = document.getElementById('face-scene-select');
    sceneSelect.innerHTML = '<option value="">-- Select a scene --</option>';
    scenes.forEach(scene => {
        const option = document.createElement('option');
        option.value = scene.id;
        option.textContent = scene.name;
        sceneSelect.appendChild(option);
    });
}

function getSelectedFaceRoom() {
    const roomSelect = document.getElementById('face-room-select');
    const selectedOption = roomSelect.options[roomSelect.selectedIndex];
    if (!selectedOption || !selectedOption.value) {
        return null;
    }
    return {
        id: selectedOption.value,
        type: selectedOption.dataset.type || 'room',
        name: selectedOption.textContent
    };
}

function saveFaceAction() {
    if (editingFace === null) return;

    const actionType = document.getElementById('face-action-select').value;
    const entry = { action_type: actionType };

    if (actionType !== 'nothing') {
        const room = getSelectedFaceRoom();
        if (!room) {
            showToast('Missing Room', 'Select a room or zone for this face', 'warning');
            return;
        }
        entry.target_id = room.id;
        entry.target_type = room.type;
        entry.target_name = room.name;

        if (actionType === 'scene') {
            const sceneSelect = document.getElementById('face-scene-select');
            if (!sceneSelect.value) {
                showToast('Missing Scene', 'Select a scene for this face', 'warning');
                return;
            }
            entry.scene_id = sceneSelect.value;
            entry.scene_name = sceneSelect.options[sceneSelect.selectedIndex].textContent;
        }
    }

    faceActions[String(editingFace)] = entry;
    closeFaceModal();
    renderFaceGrid();
}

// ===== Save configuration =====

async function saveConfiguration() {
    if (!currentDeviceId) return;

    const device = devices.find(d => d.id === currentDeviceId);
    if (!device) return;

    const retriggerInput = document.getElementById('retrigger-input');
    const retriggerMs = parseInt(retriggerInput.value, 10);

    if (Number.isNaN(retriggerMs) || retriggerMs < 0 || retriggerMs > 60000) {
        showToast('Invalid Value', 'Re-trigger must be between 0 and 60000 ms', 'warning');
        return;
    }

    const payloadFaceActions = {};
    for (let face = 1; face <= 12; face++) {
        const entry = faceActions[String(face)] || { action_type: 'nothing' };
        payloadFaceActions[String(face)] = entry;
    }

    try {
        const response = await fetch('/d12/api/configure', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                device_id: currentDeviceId,
                enabled: (device.config || {}).enabled !== false,
                mirror_mode: isMirrorMode(),
                retrigger_ms: retriggerMs,
                face_actions: payloadFaceActions
            })
        });
        const data = await response.json();

        if (data.success) {
            showToast('Saved', 'D12 configuration saved', 'success');
            closeConfigModal();
            loadDevices();
            return;
        }

        showToast('Error', data.error || 'Failed to save configuration', 'error');
    } catch (error) {
        console.error('Error saving configuration:', error);
        showToast('Error', 'Failed to save configuration', 'error');
    }
}

// ===== Init =====

document.addEventListener('DOMContentLoaded', async () => {
    document.getElementById('face-action-select').onchange = updateFaceModalVisibility;
    document.getElementById('face-room-select').onchange = (e) => {
        populateFaceSceneSelect(e.target.value || null);
        document.getElementById('face-scene-select').value = '';
    };
    document.getElementById('mirror-mode').onchange = renderFaceGrid;

    await Promise.all([loadGroups(), loadDevices()]);

    statePollTimer = setInterval(pollD12States, 2000);
});

window.addEventListener('beforeunload', () => {
    if (statePollTimer) {
        clearInterval(statePollTimer);
    }
});
