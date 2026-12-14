// ==========================================
// 7. SAVED CHANNELS MANAGER & SETTINGS
// ==========================================
let cachedSavedChannels = [];
let activeModalChannel = null;
let savedChannelsCurrentPage = 1;
let savedChannelsPageSize = 20;

function changeSavedChannelsPageSize(val) {
    savedChannelsPageSize = parseInt(val, 10) || 20;
    savedChannelsCurrentPage = 1;
    renderSavedChannelsTable();
}

function goToSavedChannelsPage(p) {
    savedChannelsCurrentPage = parseInt(p, 10) || 1;
    renderSavedChannelsTable();
}

async function loadSavedChannels(btn) {
    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Đang tải...';
    }

    const tbody = document.getElementById('savedChannelsBody');
    if (tbody && (!cachedSavedChannels || cachedSavedChannels.length === 0)) {
        tbody.innerHTML = `
            <tr>
                <td colspan="12" class="text-center py-5 text-muted" style="vertical-align: middle;">
                    <div style="display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; padding: 30px 0;">
                        <i class="fa-solid fa-spinner fa-spin text-cyan" style="font-size: 26px;"></i>
                        <span style="font-size: 14px; font-weight: 600; color: #fff;">Đang nạp danh sách kênh YouTube đã lưu...</span>
                        <span style="font-size: 12px; color: var(--text-muted);">Đang tải dữ liệu số video và trạng thái giám sát...</span>
                    </div>
                </td>
            </tr>
        `;
    }

    try {
        const res = await fetch('/api/youtube/channels');
        if (!res.ok) {
            throw new Error(`Máy chủ phản hồi HTTP ${res.status}`);
        }
        const channels = await res.json();
        if (!Array.isArray(channels)) {
            throw new Error(channels && channels.detail ? channels.detail : 'Dữ liệu kênh không đúng định dạng');
        }
        cachedSavedChannels = channels.map(c => ({ ...c, is_saved: true }));
        window.cachedSavedChannels = cachedSavedChannels;

        const total = cachedSavedChannels.length;
        const activeCount = cachedSavedChannels.filter(c => c.is_active === 1 || c.is_active === true).length;
        const totalDownloaded = cachedSavedChannels.reduce((sum, c) => sum + (c.downloaded_count || 0), 0);
        const totalRendered = cachedSavedChannels.reduce((sum, c) => sum + (c.rendered_count || 0), 0);

        const elTotal = document.getElementById('savedCountTotal');
        if (elTotal) elTotal.textContent = total;
        const elActive = document.getElementById('savedCountActive');
        if (elActive) elActive.textContent = activeCount;
        const elDl = document.getElementById('savedCountDownloaded');
        if (elDl) elDl.textContent = totalDownloaded;
        const elRd = document.getElementById('savedCountRendered');
        if (elRd) elRd.textContent = totalRendered;
        const badgeCount = document.getElementById('badgeSavedCount');
        if (badgeCount) badgeCount.textContent = `${total} Kênh Đang Theo Dõi`;

        populateSavedCountryFilterOptions(cachedSavedChannels);
        renderSavedChannelsTable();
        if (btn && typeof showToast === 'function') {
            showToast(`✅ Đã làm mới ${total} kênh theo dõi!`);
        }
    } catch (err) {
        console.error('Lỗi khi tải kênh đã lưu:', err);
        showToast('Lỗi khi tải danh sách kênh đã lưu: ' + err.message, true);
        const tbody = document.getElementById('savedChannelsBody');
        if (tbody) {
            tbody.innerHTML = `<tr><td colspan="12" class="text-center py-4 text-danger"><i class="fa-solid fa-triangle-exclamation"></i> Lỗi khi nạp danh sách kênh: ${escapeHtml(err.message)} <br><button class="btn btn-sm btn-primary mt-2" onclick="loadSavedChannels()"><i class="fa-solid fa-arrows-rotate"></i> Thử Lại</button></td></tr>`;
        }
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

// Saved Channels Sorting & Filtering State
let savedSortField = 'default';
let savedSortDirection = 'asc';
let savedFilterGroup = 'all';
let savedFilterCountry = 'all';
let savedFilterMinViews = 0;
let savedFilterMinSubs = 0;
let savedFilterCadence = 'all';

function handleSavedFilterGroupChange(val) {
    savedFilterGroup = val;
    renderSavedChannelsTable();
}

function handleSavedSortSelectChange(val) {
    savedSortField = val;
    renderSavedChannelsTable();
}

function toggleSavedSortDirection() {
    savedSortDirection = savedSortDirection === 'asc' ? 'desc' : 'asc';
    updateSavedSortDirectionBtn();
    renderSavedChannelsTable();
}

function updateSavedSortDirectionBtn() {
    const icon = document.getElementById('savedSortDirIcon');
    const text = document.getElementById('savedSortDirText');
    if (icon) icon.className = savedSortDirection === 'asc' ? 'fa-solid fa-arrow-down-short-wide' : 'fa-solid fa-arrow-down-wide-short';
    if (text) text.textContent = savedSortDirection === 'asc' ? 'Tăng dần' : 'Giảm dần';
}

function handleSavedHeaderSort(field) {
    if (savedSortField === field) {
        toggleSavedSortDirection();
    } else {
        savedSortField = field;
        savedSortDirection = (field === 'title' || field === 'country') ? 'asc' : 'desc';
        const sel = document.getElementById('savedSortSelect');
        if (sel) sel.value = field;
        updateSavedSortDirectionBtn();
        populateSavedCountryFilterOptions(cachedSavedChannels);
        renderSavedChannelsTable();
    }
}

function populateSavedCountryFilterOptions(channels) {
    const listEl = document.getElementById('savedCountryPickerList');
    const sel = document.getElementById('savedFilterCountrySelect');
    if (!listEl && !sel) return;

    const currentVal = (savedFilterCountry || 'all').toUpperCase();

    // Tally channels by country
    const counts = {};
    if (Array.isArray(channels) && channels.length > 0) {
        channels.forEach(c => {
            const country = (c.country || 'N/A').toUpperCase();
            if (country && country !== 'N/A') {
                counts[country] = (counts[country] || 0) + 1;
            }
        });
    }

    const foundCodes = Object.keys(counts).filter(c => counts[c] > 0);
    foundCodes.sort((a, b) => counts[b] - counts[a]);

    // Populate native select for fallback
    if (sel) {
        let options = '<option value="all">🌐 Tất cả quốc gia</option>';
        if (foundCodes.length > 0) {
            options += `<optgroup label="📊 Kênh Đang Giám Sát (${foundCodes.length} quốc gia)">`;
            foundCodes.forEach(code => {
                const preset = (typeof COUNTRY_MAP !== 'undefined') ? COUNTRY_MAP[code] : null;
                const flag = preset ? preset.flag : '🌐';
                const name = preset ? preset.name : code;
                options += `<option value="${code}">${flag} ${name} (${counts[code]} kênh)</option>`;
            });
            options += '</optgroup>';
        }
        if (typeof POPULAR_COUNTRIES !== 'undefined') {
            options += `<optgroup label="🌍 Danh sách quốc gia (${POPULAR_COUNTRIES.length} nước)">`;
            POPULAR_COUNTRIES.forEach(item => {
                const countSuffix = counts[item.code] ? ` [${counts[item.code]} kênh]` : '';
                options += `<option value="${item.code}">${item.flag} ${item.name}${countSuffix}</option>`;
            });
            options += '</optgroup>';
        }
        sel.innerHTML = options;
        if (currentVal && currentVal !== 'ALL') {
            sel.value = currentVal;
        } else {
            sel.value = 'all';
        }
    }

    // Populate Custom Dropdown List
    if (listEl) {
        let listHtml = '';
        const isAllActive = savedFilterCountry === 'all' || !savedFilterCountry;
        listHtml += `<div class="country-picker-item ${isAllActive ? 'active' : ''}" data-code="all" data-search="tat ca all quoc gia" onclick="selectSavedCountryPickerItem('all', '🌐 Tất cả quốc gia')">
            <span>🌐 Tất cả quốc gia</span>
        </div>`;

        if (foundCodes.length > 0) {
            listHtml += `<div class="country-picker-group-title">📊 Kênh Trong Danh Sách (${foundCodes.length} quốc gia)</div>`;
            foundCodes.forEach(code => {
                const preset = (typeof COUNTRY_MAP !== 'undefined') ? COUNTRY_MAP[code] : null;
                const flag = preset ? preset.flag : '🌐';
                const name = preset ? preset.name : code;
                const isActive = savedFilterCountry && savedFilterCountry.toUpperCase() === code;
                listHtml += `<div class="country-picker-item ${isActive ? 'active' : ''}" data-code="${code}" data-search="${code} ${name}" onclick="selectSavedCountryPickerItem('${code}', '${flag} ${name}')">
                    <span>${flag} ${name}</span>
                    <span class="item-badge">${counts[code]} kênh</span>
                </div>`;
            });
        }

        if (typeof POPULAR_COUNTRIES !== 'undefined') {
            listHtml += `<div class="country-picker-group-title">🌍 Danh sách quốc gia (${POPULAR_COUNTRIES.length} nước)</div>`;
            POPULAR_COUNTRIES.forEach(item => {
                const isActive = savedFilterCountry && savedFilterCountry.toUpperCase() === item.code;
                const badge = counts[item.code] ? `<span class="item-badge">${counts[item.code]} kênh</span>` : '';
                listHtml += `<div class="country-picker-item ${isActive ? 'active' : ''}" data-code="${item.code}" data-search="${item.code} ${item.name}" onclick="selectSavedCountryPickerItem('${item.code}', '${item.flag} ${item.name}')">
                    <span>${item.flag} ${item.name}</span>
                    ${badge}
                </div>`;
            });
        }
        listEl.innerHTML = listHtml;
    }

    // Update label text
    const labelSpan = document.getElementById('savedCountryDropdownSelectedText');
    if (labelSpan) {
        if (!savedFilterCountry || savedFilterCountry === 'all') {
            labelSpan.textContent = '🌐 Tất cả quốc gia';
        } else {
            const preset = (typeof COUNTRY_MAP !== 'undefined') ? COUNTRY_MAP[savedFilterCountry.toUpperCase()] : null;
            labelSpan.textContent = preset ? `${preset.flag} ${preset.name}` : `🌐 ${savedFilterCountry}`;
        }
    }
}

function toggleSavedCountryDropdown(e) {
    if (e) e.stopPropagation();
    const menu = document.getElementById('savedCountryPickerMenu');
    if (!menu) return;
    const isShowing = menu.style.display !== 'none';
    if (typeof closeCountryDropdown === 'function') closeCountryDropdown();
    menu.style.display = isShowing ? 'none' : 'block';
    if (!isShowing) {
        const searchInp = document.getElementById('savedCountryPickerSearchInput');
        if (searchInp) {
            searchInp.value = '';
            filterSavedCountryDropdownList('');
            setTimeout(() => searchInp.focus(), 50);
        }
    }
}

function filterSavedCountryDropdownList(query) {
    const listEl = document.getElementById('savedCountryPickerList');
    if (!listEl) return;
    const q = (query || '').toLowerCase().trim();
    const items = listEl.querySelectorAll('.country-picker-item');
    items.forEach(el => {
        const text = (el.dataset.search || el.textContent || '').toLowerCase();
        if (!q || text.includes(q)) {
            el.style.display = 'flex';
        } else {
            el.style.display = 'none';
        }
    });

    const titles = listEl.querySelectorAll('.country-picker-group-title');
    titles.forEach(title => {
        let next = title.nextElementSibling;
        let hasVisible = false;
        while (next && !next.classList.contains('country-picker-group-title')) {
            if (next.classList.contains('country-picker-item') && next.style.display !== 'none') {
                hasVisible = true;
                break;
            }
            next = next.nextElementSibling;
        }
        title.style.display = hasVisible ? 'block' : 'none';
    });
}

function closeSavedCountryDropdown() {
    const menu = document.getElementById('savedCountryPickerMenu');
    if (menu) menu.style.display = 'none';
}

function selectSavedCountryPickerItem(code, label) {
    const sel = document.getElementById('savedFilterCountrySelect');
    if (sel) sel.value = code;
    handleSavedFilterCountryChange(code, label);
    closeSavedCountryDropdown();
}

function handleSavedFilterCountryChange(val, label) {
    savedFilterCountry = val;
    const sel = document.getElementById('savedFilterCountrySelect');
    if (sel && sel.value !== val) sel.value = val;

    const labelSpan = document.getElementById('savedCountryDropdownSelectedText');
    if (labelSpan) {
        if (label) {
            labelSpan.textContent = label;
        } else if (val === 'all' || !val) {
            labelSpan.textContent = '🌐 Tất cả quốc gia';
        } else {
            const preset = (typeof COUNTRY_MAP !== 'undefined') ? COUNTRY_MAP[val.toUpperCase()] : null;
            labelSpan.textContent = preset ? `${preset.flag} ${preset.name}` : `🌐 ${val}`;
        }
    }

    const listEl = document.getElementById('savedCountryPickerList');
    if (listEl) {
        listEl.querySelectorAll('.country-picker-item').forEach(el => {
            el.classList.toggle('active', el.dataset.code === val);
        });
    }

    renderSavedChannelsTable();
}

function handleSavedFilterViewsChange(val) {
    savedFilterMinViews = parseInt(val, 10) || 0;
    renderSavedChannelsTable();
}

function handleSavedFilterSubsChange(val) {
    savedFilterMinSubs = parseInt(val, 10) || 0;
    renderSavedChannelsTable();
}

function handleSavedFilterCadenceChange(val) {
    savedFilterCadence = val;
    renderSavedChannelsTable();
}

function resetSavedFilters() {
    savedSortField = 'default';
    savedSortDirection = 'asc';
    savedFilterGroup = 'all';
    savedFilterCountry = 'all';
    savedFilterMinViews = 0;
    savedFilterMinSubs = 0;
    savedFilterCadence = 'all';

    const selSort = document.getElementById('savedSortSelect');
    if (selSort) selSort.value = 'default';
    const selGroup = document.getElementById('savedFilterGroupSelect');
    if (selGroup) selGroup.value = 'all';
    const selCountry = document.getElementById('savedFilterCountrySelect');
    if (selCountry) selCountry.value = 'all';
    const labelSpan = document.getElementById('savedCountryDropdownSelectedText');
    if (labelSpan) labelSpan.textContent = '🌐 Tất cả quốc gia';
    const listEl = document.getElementById('savedCountryPickerList');
    if (listEl) {
        listEl.querySelectorAll('.country-picker-item').forEach(el => {
            el.classList.toggle('active', el.dataset.code === 'all');
        });
    }
    const selViews = document.getElementById('savedFilterViewsSelect');
    if (selViews) selViews.value = '0';
    const selSubs = document.getElementById('savedFilterSubsSelect');
    if (selSubs) selSubs.value = '0';
    const selCadence = document.getElementById('savedFilterCadenceSelect');
    if (selCadence) selCadence.value = 'all';
    const selStatus = document.getElementById('filterSavedStatus');
    if (selStatus) selStatus.value = 'all';
    const inpKw = document.getElementById('searchSavedKeyword');
    if (inpKw) inpKw.value = '';

    updateSavedSortDirectionBtn();
    renderSavedChannelsTable();
}

let _savedSearchDebounceTimer = null;
function debouncedRenderSavedChannelsTable() {
    if (_savedSearchDebounceTimer) clearTimeout(_savedSearchDebounceTimer);
    _savedSearchDebounceTimer = setTimeout(() => {
        populateSavedCountryFilterOptions(cachedSavedChannels);
        renderSavedChannelsTable();
    }, 150);
}

function getFilteredSavedChannels() {
    const statusFilter = document.getElementById('filterSavedStatus') ? document.getElementById('filterSavedStatus').value : 'all';
    const keyword = (document.getElementById('searchSavedKeyword') ? document.getElementById('searchSavedKeyword').value : '').trim().toLowerCase();

    let list = Array.isArray(cachedSavedChannels) ? cachedSavedChannels.slice() : [];

    // 1. Status Filter
    if (statusFilter === 'active') {
        list = list.filter(c => c && (c.is_active === 1 || c.is_active === true));
    } else if (statusFilter === 'inactive') {
        list = list.filter(c => c && (c.is_active === 0 || c.is_active === false));
    }

    // Group Filter
    if (savedFilterGroup !== 'all') {
        if (savedFilterGroup === 'ungrouped') {
            list = list.filter(c => c && (!c.group_id || c.group_id === 0));
        } else {
            const gid = parseInt(savedFilterGroup, 10);
            list = list.filter(c => c && c.group_id === gid);
        }
    }

    // 2. Country Filter
    if (savedFilterCountry !== 'all') {
        list = list.filter(c => c && (c.country || 'N/A').toUpperCase() === savedFilterCountry.toUpperCase());
    }

    // 3. Min Views Filter
    if (savedFilterMinViews > 0) {
        list = list.filter(c => c && (c.avg_views || 0) >= savedFilterMinViews);
    }

    // 4. Min Subs Filter
    if (savedFilterMinSubs > 0) {
        list = list.filter(c => c && (c.subscriber_count || 0) >= savedFilterMinSubs);
    }

    // 5. Cadence Filter
    if (savedFilterCadence === 'daily') {
        list = list.filter(c => c && c.upload_cadence_days > 0 && c.upload_cadence_days <= 1.0);
    } else if (savedFilterCadence === 'frequent') {
        list = list.filter(c => c && c.upload_cadence_days > 0 && c.upload_cadence_days <= 3.0);
    } else if (savedFilterCadence === 'weekly') {
        list = list.filter(c => c && c.upload_cadence_days > 0 && c.upload_cadence_days <= 7.0);
    }

    // 6. Keyword Filter
    if (keyword) {
        list = list.filter(c => {
            if (!c) return false;
            const title = (c.title || '').toLowerCase();
            const displayName = (c.display_name || '').toLowerCase();
            const cid = (c.channel_id || '').toLowerCase();
            const handle = (c.handle || '').toLowerCase();
            const country = (c.country || '').toLowerCase();
            return title.includes(keyword) || displayName.includes(keyword) || cid.includes(keyword) || handle.includes(keyword) || country.includes(keyword);
        });
    }

    // 7. Sort
    if (savedSortField !== 'default') {
        list.sort((a, b) => {
            if (!a || !b) return 0;
            let res = 0;
            if (savedSortField === 'title') {
                const ta = a.display_name || a.title || '';
                const tb = b.display_name || b.title || '';
                res = ta.localeCompare(tb, 'vi', { numeric: true, sensitivity: 'base' });
            } else if (savedSortField === 'country') {
                res = (a.country || '').localeCompare(b.country || '', 'vi', { numeric: true, sensitivity: 'base' });
            } else if (savedSortField === 'group_name' || savedSortField === 'group') {
                res = (a.group_name || '').localeCompare(b.group_name || '', 'vi', { numeric: true, sensitivity: 'base' });
            } else if (savedSortField === 'campaign_name' || savedSortField === 'campaign') {
                res = (a.campaign_name || '').localeCompare(b.campaign_name || '', 'vi', { numeric: true, sensitivity: 'base' });
            } else if (savedSortField === 'subscriber_count') {
                res = (a.subscriber_count || 0) - (b.subscriber_count || 0);
            } else if (savedSortField === 'video_count') {
                res = (a.video_count || 0) - (b.video_count || 0);
            } else if (savedSortField === 'avg_views') {
                res = (a.avg_views || 0) - (b.avg_views || 0);
            } else if (savedSortField === 'total_view_count') {
                res = (a.total_view_count || 0) - (b.total_view_count || 0);
            } else if (savedSortField === 'views_per_sub_ratio') {
                res = (a.views_per_sub_ratio || 0) - (b.views_per_sub_ratio || 0);
            } else if (savedSortField === 'days_since_last_upload') {
                const da = a.days_since_last_upload !== undefined && a.days_since_last_upload !== null ? a.days_since_last_upload : 9999;
                const db = b.days_since_last_upload !== undefined && b.days_since_last_upload !== null ? b.days_since_last_upload : 9999;
                res = da - db;
            } else if (savedSortField === 'upload_cadence_days') {
                const ca = a.upload_cadence_days > 0 ? a.upload_cadence_days : 9999;
                const cb = b.upload_cadence_days > 0 ? b.upload_cadence_days : 9999;
                res = ca - cb;
            } else if (savedSortField === 'is_active') {
                res = (a.is_active || 0) - (b.is_active || 0);
            }
            return savedSortDirection === 'asc' ? res : -res;
        });
    }

    return list;
}

async function exportSavedChannelsCsv() {
    if (!cachedSavedChannels || !cachedSavedChannels.length) {
        try {
            const res = await fetch('/api/youtube/channels');
            const data = await res.json();
            if (Array.isArray(data)) cachedSavedChannels = data;
        } catch (e) {
            console.warn('Lỗi tải kênh trước khi xuất CSV:', e);
        }
    }
    let list = getFilteredSavedChannels();
    if (!list || !list.length) {
        list = cachedSavedChannels || [];
    }
    if (!list.length) {
        showToast('Không có kênh nào đang giám sát để xuất CSV!', true);
        return;
    }

    const headers = [
        'Channel ID',
        'Tên Hiển Thị (Display Name)',
        'Nhóm Kênh (Group)',
        'Tên Gốc Kênh',
        'Handle',
        'URL Kênh YouTube',
        'Quốc Gia',
        'Subscribers',
        'Tổng Số Video',
        'Lượt Xem TB',
        'Tổng Lượt Xem Kênh',
        'Viral Ratio',
        'Video Mới Nhất',
        'Số Ngày Kể Từ Video Cuối',
        'Tần Suất Đăng (Ngày/Vid)',
        'Video Đã Tải',
        'Video Đã Render 9:16',
        'Trạng Thái',
        'Tự Động Tải MP4',
        'Tự Động Render AI',
        'Proxy Riêng',
        'Thư Mục Tải',
        'Thư Mục Render'
    ];

    const rows = [headers];
    list.forEach(c => {
        rows.push([
            c.channel_id || '',
            c.display_name || c.title || '',
            c.group_name || 'Chưa phân nhóm',
            c.title || '',
            c.handle || '',
            c.url || (c.channel_id ? `https://www.youtube.com/channel/${c.channel_id}` : ''),
            c.country || 'N/A',
            c.subscriber_count !== undefined && c.subscriber_count !== null ? c.subscriber_count : '',
            c.video_count !== undefined && c.video_count !== null ? c.video_count : '',
            c.avg_views !== undefined && c.avg_views !== null ? c.avg_views : '',
            c.total_view_count !== undefined && c.total_view_count !== null ? c.total_view_count : '',
            c.views_per_sub_ratio !== undefined && c.views_per_sub_ratio !== null ? Number(c.views_per_sub_ratio).toFixed(2) : '',
            c.last_upload_date || '',
            c.days_since_last_upload !== undefined && c.days_since_last_upload !== null ? c.days_since_last_upload : '',
            c.upload_cadence_days || '',
            c.downloaded_count || 0,
            c.rendered_count || 0,
            c.is_active === 1 ? 'Hoạt động' : 'Tạm ngưng',
            c.auto_download === 1 ? 'Bật' : 'Tắt',
            c.auto_render === 1 ? 'Bật' : 'Tắt',
            c.custom_proxy || '',
            c.download_dir || '',
            c.render_dir || ''
        ]);
    });

    const dateStr = new Date().toISOString().split('T')[0];
    downloadCsv(`kenh_youtube_giam_sat_${dateStr}.csv`, rows);
}

function renderSavedChannelsTable() {
    const tbody = document.getElementById('savedChannelsBody');
    if (!tbody) return;

    const list = getFilteredSavedChannels();

    const badgeCount = document.getElementById('badgeSavedCount');
    if (badgeCount) badgeCount.textContent = `${list.length}/${cachedSavedChannels.length} Kênh`;

    // Update Header Sort Icons
    ['title', 'country', 'subscriber_count', 'video_count', 'avg_views', 'views_per_sub_ratio', 'days_since_last_upload', 'upload_cadence_days', 'is_active'].forEach(f => {
        const thMap = {
            'title': 'th-saved-title',
            'country': 'th-saved-country',
            'subscriber_count': 'th-saved-subs',
            'video_count': 'th-saved-videos',
            'avg_views': 'th-saved-avg-views',
            'views_per_sub_ratio': 'th-saved-ratio',
            'days_since_last_upload': 'th-saved-last-upload',
            'upload_cadence_days': 'th-saved-cadence',
            'is_active': 'th-saved-active'
        };
        const th = document.getElementById(thMap[f]);
        if (!th) return;
        const icon = th.querySelector('.sort-icon');
        if (!icon) return;
        if (savedSortField === f) {
            th.classList.add('sorted');
            icon.className = savedSortDirection === 'asc' ? 'fa-solid fa-sort-up sort-icon active' : 'fa-solid fa-sort-down sort-icon active';
        } else {
            th.classList.remove('sorted');
            icon.className = 'fa-solid fa-sort sort-icon';
        }
    });

    // Pagination calculations
    const totalItems = list.length;
    const totalPages = Math.max(1, Math.ceil(totalItems / savedChannelsPageSize));
    if (savedChannelsCurrentPage > totalPages) savedChannelsCurrentPage = totalPages;
    if (savedChannelsCurrentPage < 1) savedChannelsCurrentPage = 1;

    const startIdx = (savedChannelsCurrentPage - 1) * savedChannelsPageSize;
    const endIdx = Math.min(startIdx + savedChannelsPageSize, totalItems);
    const pagedList = list.slice(startIdx, endIdx);

    const infoEl = document.getElementById('savedChannelsPaginationInfo');
    if (infoEl) {
        infoEl.textContent = totalItems > 0
            ? `Hiển thị ${startIdx + 1} - ${endIdx} / ${totalItems} kênh`
            : `0 kênh`;
    }
    const navEl = document.getElementById('savedChannelsPaginationNav');
    if (navEl) {
        navEl.innerHTML = `
            <button type="button" class="btn btn-secondary btn-sm" style="height: 28px; padding: 0 8px; font-size: 11px;" 
                onclick="goToSavedChannelsPage(1)" ${savedChannelsCurrentPage === 1 ? 'disabled style="opacity:0.4; cursor:not-allowed;"' : ''} title="Trang đầu">
                <i class="fa-solid fa-angles-left"></i>
            </button>
            <button type="button" class="btn btn-secondary btn-sm" style="height: 28px; padding: 0 8px; font-size: 11px;" 
                onclick="goToSavedChannelsPage(${savedChannelsCurrentPage - 1})" ${savedChannelsCurrentPage === 1 ? 'disabled style="opacity:0.4; cursor:not-allowed;"' : ''} title="Trang trước">
                <i class="fa-solid fa-angle-left"></i>
            </button>
            <span style="font-size: 12px; font-weight: 600; padding: 0 8px; color: var(--text-primary); white-space: nowrap;">
                Trang ${savedChannelsCurrentPage} / ${totalPages}
            </span>
            <button type="button" class="btn btn-secondary btn-sm" style="height: 28px; padding: 0 8px; font-size: 11px;" 
                onclick="goToSavedChannelsPage(${savedChannelsCurrentPage + 1})" ${savedChannelsCurrentPage === totalPages ? 'disabled style="opacity:0.4; cursor:not-allowed;"' : ''} title="Trang sau">
                <i class="fa-solid fa-angle-right"></i>
            </button>
            <button type="button" class="btn btn-secondary btn-sm" style="height: 28px; padding: 0 8px; font-size: 11px;" 
                onclick="goToSavedChannelsPage(${totalPages})" ${savedChannelsCurrentPage === totalPages ? 'disabled style="opacity:0.4; cursor:not-allowed;"' : ''} title="Trang cuối">
                <i class="fa-solid fa-angles-right"></i>
            </button>
        `;
    }

    if (!pagedList.length) {
        tbody.innerHTML = `<tr><td colspan="12" class="text-center py-4 text-muted"><i class="fa-solid fa-folder-open" style="font-size: 24px; opacity: 0.3; display: block; margin-bottom: 8px;"></i>Không tìm thấy kênh nào phù hợp.</td></tr>`;
        return;
    }

    tbody.innerHTML = pagedList.map(c => {
        const cid = c.channel_id || '';
        const hasDisplayName = c.display_name && c.display_name.trim();
        const displayTitle = hasDisplayName ? escapeHtml(c.display_name) : escapeHtml(c.title || cid);
        const origTitle = hasDisplayName ? `<span class="channel-title-main table-text-truncate" style="opacity:0.75; font-size:11px; max-width:200px;" title="Gốc: ${escapeHtml(c.title)}">Gốc: ${escapeHtml(c.title)}</span>` : '';
        const aliasTag = hasDisplayName ? `<span class="channel-alias-tag"><i class="fa-solid fa-tag"></i> Tên riêng</span>` : '';

        const handleText = c.handle ? `<span class="table-text-truncate" style="max-width:180px; font-size:11px; color:var(--accent-cyan); font-weight:500;" title="@${escapeHtml(c.handle.replace('@', ''))}">@${escapeHtml(c.handle.replace('@', ''))}</span>` : '';
        const chUrl = c.url || (cid ? `https://www.youtube.com/channel/${cid}` : '#');

        const thumbImg = c.thumbnail_url
            ? `<img src="${c.thumbnail_url}" alt="" referrerpolicy="no-referrer" class="channel-avatar-clickable" onclick="openChannelDetailModal('${escapeHtml(cid)}')" onerror="this.style.display='none'; this.nextElementSibling.style.display='flex';" style="width:38px; height:38px; border-radius:50%; object-fit:cover; border:1px solid rgba(255,255,255,0.1); flex-shrink:0;" title="Bấm xem chi tiết kênh"><div class="channel-avatar-clickable" onclick="openChannelDetailModal('${escapeHtml(cid)}')" style="display:none; width:38px; height:38px; border-radius:50%; background:rgba(255,255,255,0.06); align-items:center; justify-content:center; color:var(--text-muted); flex-shrink:0;" title="Bấm xem chi tiết kênh"><i class="fa-brands fa-youtube"></i></div>`
            : `<div class="channel-avatar-clickable" onclick="openChannelDetailModal('${escapeHtml(cid)}')" style="width:38px; height:38px; border-radius:50%; background:rgba(255,255,255,0.06); display:flex; align-items:center; justify-content:center; color:var(--text-muted); flex-shrink:0;" title="Bấm xem chi tiết kênh"><i class="fa-brands fa-youtube"></i></div>`;

        const subsFormatted = c.subscriber_count ? formatNumber(c.subscriber_count) : '<span class="text-muted">Ẩn</span>';
        const lastUploadText = c.last_upload_date ? `${c.last_upload_date} (${c.days_since_last_upload || 0} ngày trước)` : 'Chưa có';
        const cadenceDesc = c.upload_cadence_days > 0 ? `${c.upload_cadence_days} ngày/vid` : 'Chưa xác định';

        const dlCount = c.downloaded_count || 0;
        const rdCount = c.rendered_count || 0;

        const isActive = c.is_active === 1;
        const statusBadge = isActive
            ? `<span class="badge badge-success"><i class="fa-solid fa-circle-dot"></i> Hoạt động</span>`
            : `<span class="badge badge-secondary"><i class="fa-solid fa-pause"></i> Tạm ngưng</span>`;

        const ratio = c.views_per_sub_ratio || 0;
        let ratioBadge = '';
        if (ratio > 0) {
            const ratioClass = ratio >= 2.0 ? 'high' : (ratio >= 0.5 ? 'good' : '');
            const fire = ratio >= 1.0 ? '🔥 ' : '';
            ratioBadge = `<div class="badge-ratio ${ratioClass}" title="Tỷ lệ lượt xem trên số người theo dõi">${fire}Ratio: ${ratio.toFixed(2)}x</div>`;
        }

        return `
            <tr data-channel-id="${escapeHtml(cid)}">
                <!-- Col 1: Kênh YouTube (Avatar + Title + Handle + Link) matching Scanner Tab -->
                <td>
                    <div style="display:flex; align-items:flex-start; gap:10px;">
                        ${thumbImg}
                        <div style="display:flex; flex-direction:column; gap:2px; min-width:0;">
                            ${aliasTag}
                            <strong class="channel-title-link" onclick="openChannelDetailModal('${escapeHtml(cid)}')" title="Bấm xem chi tiết kênh: ${displayTitle}">${displayTitle}</strong>
                            ${origTitle}
                            ${handleText}
                            <div style="margin-top:3px;">
                                <a href="${escapeHtml(chUrl)}" target="_blank" rel="noopener" class="channel-link-tag" title="Mở trang YouTube của kênh này">
                                    <i class="fa-solid fa-arrow-up-right-from-square"></i> Mở kênh
                                </a>
                            </div>
                        </div>
                    </div>
                </td>

                <!-- Col 2: Mã Channel ID matching Scanner Tab -->
                <td>
                    <div style="display:flex; align-items:center; gap:4px;">
                        <span class="channel-id-tag" title="${escapeHtml(cid)}">${escapeHtml(cid)}</span>
                        <button type="button" class="btn-copy-id" onclick="copyTextToClipboard('${escapeHtml(cid)}', 'Đã sao chép Channel ID!')" title="Sao chép Channel ID">
                            <i class="fa-solid fa-copy"></i>
                        </button>
                    </div>
                </td>

                <!-- Col: Nhóm / Group -->
                <td>
                    ${c.group_name
                ? `<span class="badge has-tooltip" style="background:${c.group_color || '#6366f1'}20; color:${c.group_color || '#6366f1'}; border:1px solid ${c.group_color || '#6366f1'}40; cursor:pointer; font-weight:700; font-size:11px;" onclick="openAssignChannelGroupModal('${escapeHtml(cid)}')" data-tooltip="Bấm để đổi nhóm">
                            <i class="fa-solid ${escapeHtml(c.group_icon || 'fa-layer-group')}"></i> ${escapeHtml(c.group_name)}
                           </span>`
                : `<span class="badge badge-secondary has-tooltip" style="cursor:pointer; opacity:0.6; font-size:10.5px;" onclick="openAssignChannelGroupModal('${escapeHtml(cid)}')" data-tooltip="Bấm để gán nhóm cho kênh">
                            <i class="fa-solid fa-plus"></i> Gán nhóm
                           </span>`
            }
                </td>

                <!-- Col 3: Quốc Gia -->
                <td>${getCountryBadge(c.country)}</td>

                <!-- Col 4: Subscribers -->
                <td>
                    <div style="font-weight:700; color:var(--text-primary); font-size:13px;">${subsFormatted}</div>
                </td>

                <!-- Col 5: Tổng Video -->
                <td>
                    <div style="font-size:12.5px; color:var(--text-secondary);">${c.video_count ? c.video_count.toLocaleString() : 'N/A'}</div>
                </td>

                <!-- Col 6: Lượt Xem TB -->
                <td>
                    <div style="font-weight:700; color:var(--text-primary); font-size:13px;">${c.avg_views ? formatNumber(c.avg_views) : '<span class="text-muted">N/A</span>'}</div>
                </td>

                <!-- Col 7: Tỷ Lệ View/Sub (Separate Column) -->
                <td>
                    ${ratioBadge || '<span class="text-muted" style="font-size:11px;">—</span>'}
                </td>

                <!-- Col 8: Video Mới Nhất -->
                <td><span style="font-size:12px; color:var(--text-secondary);">${lastUploadText}</span></td>

                <!-- Col 9: Tần Suất Đăng -->
                <td><span class="badge badge-purple">${cadenceDesc}</span></td>

                <!-- Col 10: Video (Tải / Render) -->
                <td>
                    <div style="display:flex; gap:4px; flex-wrap:wrap;">
                        <span class="badge badge-blue" title="Video đã tải"><i class="fa-solid fa-download"></i> ${dlCount}</span>
                        <span class="badge badge-gold" title="Video đã render AI"><i class="fa-solid fa-wand-magic-sparkles"></i> ${rdCount}</span>
                    </div>
                </td>

                <!-- Col 11: Trạng Thái Toggle -->
                <td>
                    <div style="display:flex; align-items:center; gap:8px;">
                        <label class="switch has-tooltip tooltip-top" data-tooltip="${isActive ? 'Bấm để Tạm ngưng (Dừng tải và render)' : 'Bấm để Bật Hoạt động (Tự động tải và render)'}">
                            <input type="checkbox" ${isActive ? 'checked' : ''} onchange="toggleChannelStatusInline('${escapeHtml(cid)}', this)">
                            <span class="slider round"></span>
                        </label>
                        ${statusBadge}
                    </div>
                </td>

                <!-- Col 12: Thao Tác -->
                <td style="text-align: center;">
                    <div class="action-dropdown-wrap">
                        <button type="button" class="btn-more-actions" id="btn-more-saved-${escapeHtml(cid)}" 
                            onclick="toggleActionMenu(event, 'saved-${escapeHtml(cid)}')" 
                            title="Tùy chọn thao tác">
                            <i class="fa-solid fa-ellipsis"></i>
                        </button>
                        <div class="action-dropdown-menu" id="action-menu-saved-${escapeHtml(cid)}">
                            <button type="button" class="action-dropdown-item" onclick="openChannelDetailModal('${escapeHtml(cid)}')">
                                <i class="fa-solid fa-circle-info" style="color:var(--accent-cyan);"></i> Xem chi tiết
                            </button>
                            <button type="button" class="action-dropdown-item" onclick="openChannelVideosModal('${escapeHtml(cid)}', '${escapeHtml(displayTitle || c.title || '')}')">
                                <i class="fa-solid fa-film" style="color:#00f2fe;"></i> Chi Tiết Video
                            </button>
                            <button type="button" class="action-dropdown-item" onclick="refreshChannelStatsFromMenu('${escapeHtml(cid)}', this)">
                                <i class="fa-solid fa-arrows-rotate" style="color:#10b981;"></i> Cập nhật chỉ số kênh
                            </button>
                            <button type="button" class="action-dropdown-item" onclick="scanSingleChannel('${escapeHtml(cid)}', this)">
                                <i class="fa-solid fa-bolt" style="color:#fe2c55;"></i> Quét video mới ngay
                            </button>
                            <button type="button" class="action-dropdown-item" onclick="openChannelSettingsModal('${escapeHtml(cid)}')">
                                <i class="fa-solid fa-gear" style="color:#a855f7;"></i> Cài đặt kênh
                            </button>
                            <button type="button" class="action-dropdown-item" onclick="openAssignChannelGroupModal('${escapeHtml(cid)}')">
                                <i class="fa-solid fa-layer-group" style="color:#818cf8;"></i> Gán Nhóm Kênh
                            </button>
                            <div class="dropdown-divider"></div>
                            <a href="${escapeHtml(chUrl)}" target="_blank" rel="noopener" class="action-dropdown-item" onclick="closeAllActionMenus()">
                                <i class="fa-brands fa-youtube" style="color:#ef4444;"></i> Mở YouTube
                            </a>
                            <button type="button" class="action-dropdown-item" onclick="copyChannelUrl('${escapeHtml(chUrl)}')">
                                <i class="fa-solid fa-link" style="color:#38bdf8;"></i> Sao chép URL
                            </button>
                            <button type="button" class="action-dropdown-item" onclick="copyTextToClipboard('${escapeHtml(cid)}', 'Đã sao chép Channel ID!')">
                                <i class="fa-solid fa-copy" style="color:#94a3b8;"></i> Sao chép ID
                            </button>
                            <div class="dropdown-divider"></div>
                            <button type="button" class="action-dropdown-item" onclick="clearChannelVideoHistory('${escapeHtml(cid)}', 'downloaded')">
                                <i class="fa-solid fa-file-arrow-down" style="color:#38bdf8;"></i> Xóa lịch sử video đã tải
                            </button>
                            <button type="button" class="action-dropdown-item" onclick="clearChannelVideoHistory('${escapeHtml(cid)}', 'rendered')">
                                <i class="fa-solid fa-film" style="color:#ec4899;"></i> Xóa lịch sử video đã render
                            </button>
                            <div class="dropdown-divider"></div>
                            <button type="button" class="action-dropdown-item text-danger" onclick="unsaveChannelFromList('${escapeHtml(cid)}', this)">
                                <i class="fa-solid fa-trash text-danger"></i> Bỏ lưu / Xóa kênh
                            </button>
                        </div>
                    </div>
                </td>
            </tr>
        `;
    }).join('');
}

async function toggleChannelStatusInline(channelId, checkbox) {
    const newStatus = checkbox.checked ? 1 : 0;
    try {
        const res = await fetch('/api/youtube/channels/toggle-status', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ channel_id: channelId, is_active: newStatus })
        });
        const data = await res.json();
        if (data.status === 'success') {
            showToast(data.state_label);
            const ch = cachedSavedChannels.find(c => c.channel_id === channelId);
            if (ch) {
                ch.is_active = data.is_active;
                ch.auto_download = data.is_active;
            }
            populateSavedCountryFilterOptions(cachedSavedChannels);
            renderSavedChannelsTable();
            const activeCount = cachedSavedChannels.filter(c => c.is_active === 1).length;
            const elActive = document.getElementById('savedCountActive');
            if (elActive) elActive.textContent = activeCount;
        } else {
            checkbox.checked = !checkbox.checked;
            showToast('Lỗi: ' + (data.message || 'Không thể đổi trạng thái'), true);
        }
    } catch (err) {
        checkbox.checked = !checkbox.checked;
        showToast('Lỗi kết nối: ' + err.message, true);
    }
}

async function refreshChannelStatsFromMenu(channelId, btn) {
    closeAllActionMenus();
    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin text-emerald"></i> Đang cập nhật...';
    }
    showToast(`Đang cập nhật chỉ số kênh ${channelId} từ YouTube...`);

    try {
        const res = await fetch('/api/youtube/channels/refresh-stats', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ channel_id: channelId })
        });
        const data = await res.json();
        if (res.ok && data.status === 'success') {
            showToast(data.message || 'Đã cập nhật chỉ số kênh thành công!');
            if (data.channel) {
                const idx = (cachedSavedChannels || []).findIndex(c => c.channel_id === channelId);
                if (idx !== -1) {
                    cachedSavedChannels[idx] = { ...cachedSavedChannels[idx], ...data.channel };
                }
                if (activeDetailChannel && activeDetailChannel.channel_id === channelId) {
                    activeDetailChannel = { ...activeDetailChannel, ...data.channel };
                    openChannelDetailModal(activeDetailChannel);
                }
            }
            populateSavedCountryFilterOptions(cachedSavedChannels);
            renderSavedChannelsTable();
        } else {
            showToast('Lỗi cập nhật: ' + (data.detail || data.message || 'Không thể làm mới chỉ số'), true);
        }
    } catch (err) {
        showToast('Lỗi khi cập nhật kênh: ' + err.message, true);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

async function refreshActiveChannelStats(btn) {
    if (!activeDetailChannel || !activeDetailChannel.channel_id) {
        showToast('Không tìm thấy thông tin kênh đang xem!', true);
        return;
    }
    const channelId = activeDetailChannel.channel_id;
    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin text-cyan"></i> Đang cập nhật...';
    }
    showToast(`Đang cập nhật chỉ số mới nhất từ YouTube...`);

    try {
        const res = await fetch('/api/youtube/channels/refresh-stats', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ channel_id: channelId })
        });
        const data = await res.json();
        if (res.ok && data.status === 'success') {
            showToast(data.message || 'Đã cập nhật chỉ số kênh thành công!');
            if (data.channel) {
                activeDetailChannel = { ...activeDetailChannel, ...data.channel };
                const idx = (cachedSavedChannels || []).findIndex(c => c.channel_id === channelId);
                if (idx !== -1) {
                    cachedSavedChannels[idx] = { ...cachedSavedChannels[idx], ...data.channel };
                }
                openChannelDetailModal(activeDetailChannel);
                populateSavedCountryFilterOptions(cachedSavedChannels);
                renderSavedChannelsTable();
            }
        } else {
            showToast('Lỗi cập nhật: ' + (data.detail || data.message || 'Không thể làm mới chỉ số'), true);
        }
    } catch (err) {
        showToast('Lỗi kết nối khi cập nhật kênh: ' + err.message, true);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

let _singleChannelAbortController = null;

async function stopSingleChannelScan(btn) {
    if (_singleChannelAbortController) {
        _singleChannelAbortController.abort();
        _singleChannelAbortController = null;
    }
    try {
        await fetch('/api/youtube/channels/scan-stop', { method: 'POST' });
        showToast('🛑 Đã dừng quét kênh!', 'warning');
    } catch (_) { }
    if (btn) {
        btn.removeAttribute('data-running');
        btn.className = 'btn btn-sm btn-primary';
        btn.innerHTML = '<i class="fa-solid fa-bolt"></i> Quét Kênh Này Ngay';
    }
}

async function scanSingleChannel(channelId, btn, maxVideos = null) {
    if (window.LicenseManager && !window.LicenseManager.requireLicense('Quét Kênh YouTube')) {
        return;
    }
    closeAllActionMenus();

    // Nếu đang chạy mà người dùng bấm lại nút -> Dừng ngay lập tức!
    if (btn && btn.getAttribute('data-running') === 'true') {
        await stopSingleChannelScan(btn);
        return;
    }

    const origHtml = btn ? btn.innerHTML : '';
    const origClass = btn ? btn.className : '';

    if (btn) {
        btn.setAttribute('data-running', 'true');
        btn.className = 'btn btn-sm btn-danger';
        btn.innerHTML = '<i class="fa-solid fa-stop"></i> Dừng Quét';
    }

    _singleChannelAbortController = new AbortController();
    showToast(`Đang quét RSS kênh ${channelId}... (Bấm 'Dừng Quét' để dừng bất kỳ lúc nào)`);

    try {
        const payload = { channel_id: channelId };
        if (maxVideos && maxVideos > 0) {
            payload.max_videos = maxVideos;
        }
        const res = await fetch('/api/youtube/channels/scan-now', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
            signal: _singleChannelAbortController.signal
        });
        const data = await res.json();
        if (data.status === 'success') {
            const limitNote = data.max_limit ? ` (giới hạn ${data.max_limit} video)` : '';
            if (data.new_videos > 0) {
                showToast(`Đã tìm thấy & tải về ${data.new_videos} video mới từ kênh ${data.title}!${limitNote}`);
            } else {
                showToast(`Kênh ${data.title}: Chưa có video mới nào (đã kiểm tra ${data.total_rss || 0} mục RSS).`);
            }
            loadSavedChannels();
            loadVideos();
        } else {
            showToast('Lỗi: ' + (data.message || 'Không thể quét kênh'), true);
        }
    } catch (err) {
        if (err.name === 'AbortError') {
            showToast('🛑 Đã dừng quét kênh YouTube!', 'warning');
        } else {
            showToast('Lỗi quét kênh: ' + err.message, true);
        }
    } finally {
        _singleChannelAbortController = null;
        if (btn) {
            btn.removeAttribute('data-running');
            btn.className = origClass || 'btn btn-sm btn-primary';
            btn.innerHTML = origHtml || '<i class="fa-solid fa-bolt"></i> Quét Kênh Này Ngay';
        }
    }
}

let _isScanningAllChannels = false;
let _abortScanAllChannels = false;
let _scanAllAbortController = null;

async function scanAllSavedChannels(btn) {
    if (window.LicenseManager && !window.LicenseManager.requireLicense('Quét Toàn Bộ Kênh')) {
        return;
    }

    if (_isScanningAllChannels) {
        _abortScanAllChannels = true;
        if (_scanAllAbortController) {
            try { _scanAllAbortController.abort(); } catch (e) { }
        }
        // Send emergency stop signal to kill any active yt-dlp processes and abort in-flight Python download hooks
        fetch('/api/youtube/channels/scan-stop', { method: 'POST' }).catch(() => { });
        showToast('🛑 Đang gửi lệnh dừng khẩn cấp tiến trình quét...', 'warning');
        if (btn) {
            btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Đang dừng...';
            btn.disabled = true;
        }
        return;
    }

    // Tự động tải lại danh sách kênh nếu cache đang rỗng
    if (!Array.isArray(cachedSavedChannels) || cachedSavedChannels.length === 0) {
        if (btn) {
            btn.disabled = true;
            btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Đang nạp danh sách kênh...';
        }
        try {
            const res = await fetch('/api/youtube/channels');
            if (res.ok) {
                const channels = await res.json();
                if (Array.isArray(channels)) {
                    cachedSavedChannels = channels.map(c => ({ ...c, is_saved: true }));
                    window.cachedSavedChannels = cachedSavedChannels;
                }
            }
        } catch (err) {
            console.error('Lỗi khi nạp kênh chuẩn bị quét:', err);
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.innerHTML = '<i class="fa-solid fa-bolt"></i> Quét Toàn Bộ Ngay';
            }
        }
    }

    if (!Array.isArray(cachedSavedChannels) || cachedSavedChannels.length === 0) {
        showToast('Chưa có kênh YouTube nào được lưu trong danh sách theo dõi!', 'warning');
        return;
    }

    const activeList = cachedSavedChannels.filter(c => c.is_active == 1 || c.is_active === true || c.is_active === '1');
    if (!activeList.length) {
        showToast('Tất cả kênh đang ở trạng thái Tạm Dừng. Vui lòng bật Hoạt Động cho ít nhất 1 kênh để quét!', 'warning');
        return;
    }

    // Khởi tạo trạng thái quét mới và reset cờ dừng backend
    _isScanningAllChannels = true;
    _abortScanAllChannels = false;
    _scanAllAbortController = new AbortController();
    fetch('/api/youtube/channels/scan-reset', { method: 'POST' }).catch(() => { });

    const origHtml = '<i class="fa-solid fa-bolt"></i> Quét Toàn Bộ Ngay';
    if (btn) {
        btn.disabled = false;
        btn.classList.remove('btn-primary');
        btn.classList.add('btn-danger');
        btn.innerHTML = `<i class="fa-solid fa-hand"></i> Dừng Quét (0/${activeList.length})`;
    }
    showToast(`⚡ Bắt đầu quét RSS ${activeList.length} kênh đang hoạt động... (Bấm nút đỏ để Dừng bất kỳ lúc nào)`);

    let totalNew = 0;
    let scannedCount = 0;
    let stoppedByUser = false;

    try {
        for (let i = 0; i < activeList.length; i++) {
            if (_abortScanAllChannels) {
                stoppedByUser = true;
                break;
            }
            const c = activeList[i];
            const chName = c.display_name || c.title || c.channel_id;

            if (btn) {
                btn.innerHTML = `<i class="fa-solid fa-hand"></i> Dừng Quét [${i + 1}/${activeList.length}]`;
            }
            showToast(`[${i + 1}/${activeList.length}] Đang kiểm tra video mới: ${chName}...`, 'info');

            try {
                const res = await fetch('/api/youtube/channels/scan-now', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ channel_id: c.channel_id }),
                    signal: _scanAllAbortController.signal
                });

                if (_abortScanAllChannels) {
                    stoppedByUser = true;
                    break;
                }

                if (res.ok) {
                    const data = await res.json();
                    scannedCount++;
                    if (data.status === 'success' && data.new_videos > 0) {
                        totalNew += data.new_videos;
                        showToast(`🎉 Kênh "${chName}": Đã tìm thấy & tải ${data.new_videos} video mới!`, 'success');
                    }
                } else {
                    const errData = await res.json().catch(() => ({}));
                    console.warn(`Lỗi khi quét kênh ${chName}:`, errData);
                }
            } catch (e) {
                if (e.name === 'AbortError' || _abortScanAllChannels) {
                    stoppedByUser = true;
                    console.log('Quét toàn bộ kênh đã được người dùng dừng khẩn cấp');
                    break;
                }
                console.warn('Lỗi quét kênh:', c.channel_id, e);
            }
        }
    } finally {
        _isScanningAllChannels = false;
        _abortScanAllChannels = false;
        _scanAllAbortController = null;
        if (btn) {
            btn.disabled = false;
            btn.classList.remove('btn-danger');
            btn.classList.add('btn-primary');
            btn.innerHTML = origHtml;
        }

        if (stoppedByUser) {
            showToast(`🛑 Đã dừng tiến trình quét: Đã kiểm tra ${scannedCount}/${activeList.length} kênh, tải về ${totalNew} video mới.`, 'warning');
        } else {
            showToast(`✅ Quét hoàn tất: Đã kiểm tra ${scannedCount}/${activeList.length} kênh, phát hiện & tải về ${totalNew} video mới!`, totalNew > 0 ? 'success' : 'info');
        }

        loadSavedChannels();
        if (typeof loadVideos === 'function') loadVideos();
        if (typeof loadOverviewStats === 'function') loadOverviewStats();
    }
}

async function unsaveChannelFromList(channelId, btn) {
    closeAllActionMenus();
    const ok = await showConfirmDialog({
        title: 'Bỏ Lưu Kênh YouTube',
        message: 'Bạn có chắc muốn BỎ LƯU và ngừng theo dõi kênh này?',
        details: 'Kênh sẽ không còn trong danh sách quét video tự động.',
        confirmText: 'Bỏ Theo Dõi',
        confirmClass: 'btn-danger'
    });
    if (!ok) return;

    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i>';
    }

    try {
        const res = await fetch('/api/youtube/unsave-channel', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ channel_id: channelId })
        });
        const data = await res.json();
        if (data.status === 'success') {
            showToast('Đã bỏ lưu kênh thành công!');
            loadSavedChannels();
            loadDashboardStats();
        } else {
            showToast('Lỗi khi bỏ lưu: ' + (data.message || 'Thất bại'), true);
        }
    } catch (err) {
        showToast('Lỗi kết nối: ' + err.message, true);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

function openChannelUrl(url) {
    closeAllActionMenus();
    if (url) window.open(url, '_blank');
}

function copyChannelUrl(url) {
    closeAllActionMenus();
    if (!url) return;
    navigator.clipboard.writeText(url).then(() => {
        showToast('Đã sao chép link kênh vào clipboard!');
    }).catch(err => {
        showToast('Không thể sao chép: ' + err.message, true);
    });
}

function syncChannelVariantModeUI(mode) {
    const hookAngleWrap = document.getElementById('settingChannelHookAngleWrap');
    const noticeWrap = document.getElementById('settingChannelVariantsNoticeWrap');
    if (mode === 'variants') {
        if (hookAngleWrap) hookAngleWrap.style.display = 'none';
        if (noticeWrap) noticeWrap.style.display = 'block';
    } else {
        if (hookAngleWrap) hookAngleWrap.style.display = 'block';
        if (noticeWrap) noticeWrap.style.display = 'none';
    }
}
window.syncChannelVariantModeUI = syncChannelVariantModeUI;

async function openChannelSettingsModal(channelId) {
    try {
        closeAllActionMenus();
        const channel = cachedSavedChannels.find(c => c.channel_id === channelId);
        if (!channel) {
            showToast('Không tìm thấy thông tin kênh!', true);
            return;
        }
        activeModalChannel = channel;

        const setVal = (id, val) => {
            const el = document.getElementById(id);
            if (el) el.value = (val !== null && val !== undefined) ? val : '';
        };
        const setText = (id, txt) => {
            const el = document.getElementById(id);
            if (el) el.textContent = txt || '';
        };
        const setChecked = (id, chk) => {
            const el = document.getElementById(id);
            if (el) el.checked = Boolean(chk);
        };

        setVal('settingChannelId', channel.channel_id);
        setText('modalChannelTitleHeader', channel.display_name || channel.title);
        setText('modalChannelIdSub', `ID: ${channel.channel_id} • URL: ${channel.url || 'N/A'}`);
        setVal('settingDisplayName', channel.display_name || channel.title || '');
        setVal('settingCustomProxy', channel.custom_proxy || '');

        let defaultDl = 'data/downloads';
        let defaultRd = 'data/rendered';
        try {
            const defRes = await fetch('/api/settings/defaults');
            const defData = await defRes.json();
            if (defData.download_dir) defaultDl = defData.download_dir;
            if (defData.render_dir) defaultRd = defData.render_dir;
        } catch (_) { }

        const chDlInput = document.getElementById('settingDownloadDir');
        const chRdInput = document.getElementById('settingRenderDir');
        const isDefaultOrEmptyDl = (d) => {
            if (!d) return true;
            const s = String(d).trim().toLowerCase();
            return s === 'data/downloads' || s === 'data\\downloads' || s.endsWith('\\data\\downloads') || s.endsWith('/data/downloads');
        };
        const isDefaultOrEmptyRd = (d) => {
            if (!d) return true;
            const s = String(d).trim().toLowerCase();
            return s === 'data/rendered' || s === 'data\\rendered' || s.endsWith('\\data\\rendered') || s.endsWith('/data/rendered');
        };

        if (chDlInput) {
            chDlInput.value = isDefaultOrEmptyDl(channel.download_dir) ? '' : channel.download_dir;
        }
        if (chRdInput) {
            chRdInput.value = isDefaultOrEmptyRd(channel.render_dir) ? '' : channel.render_dir;
        }
        setChecked('settingIsActive', channel.is_active === 1);
        setChecked('settingAutoDownload', channel.auto_download === 1);
        setChecked('settingAutoRender', channel.auto_render === 1);

        // Load cài đặt tải định dạng & thời lượng riêng cho kênh
        const chIncShorts = document.getElementById('settingChannelIncludeShorts');
        if (chIncShorts) chIncShorts.checked = (channel.include_shorts !== 0);
        const chIncLong = document.getElementById('settingChannelIncludeLongform');
        if (chIncLong) chIncLong.checked = (channel.include_longform === 1);
        const chMinDur = document.getElementById('settingChannelMinDuration');
        if (typeof applyMinDurationState === 'function') {
            applyMinDurationState(chIncShorts, chIncLong, chMinDur, channel.min_video_duration ?? null);
        } else if (chMinDur) {
            const onlyLongform = (chIncLong ? chIncLong.checked : true) && !(chIncShorts ? chIncShorts.checked : true);
            chMinDur.disabled = !onlyLongform;
            chMinDur.value = onlyLongform ? ((channel.min_video_duration != null && channel.min_video_duration >= 180) ? channel.min_video_duration : 180) : 0;
        }
        setVal('settingChannelMaxDuration', (channel.max_video_duration != null) ? channel.max_video_duration : '');

        // Load cài đặt Phụ đề AI riêng cho kênh
        const isSubEnabled = (channel.subtitle_enabled !== 0);
        const chSubSwitch = document.getElementById('settingChannelSubtitleSwitch');
        if (chSubSwitch) chSubSwitch.checked = isSubEnabled;
        const chSubWrap = document.getElementById('settingChannelSubtitleSettingsWrap');
        if (chSubWrap) chSubWrap.style.display = isSubEnabled ? '' : 'none';
        setVal('settingChannelSubtitleStyle', channel.subtitle_style || 'inherit');
        setVal('settingChannelSubtitlePosition', channel.subtitle_position || 'inherit');
        setChecked('settingChannelDisableSubtitleForShorts', channel.disable_subtitle_for_shorts !== 0);

        // Load cài đặt Lồng tiếng AI (Zero-Unoriginal Audio) riêng cho kênh
        const chNarrSwitch = document.getElementById('settingChannelNarrationSwitch');
        const chNarrWrap = document.getElementById('settingChannelNarrationWrap');
        if (chNarrSwitch) {
            chNarrSwitch.checked = (channel.narration_enabled !== 0);
            if (chNarrWrap) chNarrWrap.style.display = chNarrSwitch.checked ? 'block' : 'none';
        }
        setVal('settingChannelNarrationLanguage', channel.narration_language || 'inherit');
        if (typeof updateVoiceDropdownOptions === 'function') {
            updateVoiceDropdownOptions('settingChannelVoiceGender', channel.narration_language || 'inherit', channel.voice_gender || 'inherit', true);
        }
        setVal('settingChannelNarrationStyle', channel.narration_style || 'inherit');
        setChecked('settingChannelDisableNarrationForShorts', channel.disable_narration_for_shorts !== 0);
        setChecked('settingChannelKeepOriginalScriptForShorts', channel.keep_original_script_for_shorts !== 0);

        const chMpImgSwitch = document.getElementById('settingChannelUseAiImages');
        if (chMpImgSwitch) {
            chMpImgSwitch.checked = (channel.use_ai_images === 1);
        }
        setVal('settingChannelImageStyle', channel.image_style || 'inherit');
        setVal('settingChannelVisualSource', channel.visual_source || 'inherit');
        setVal('settingChannelAiImageModel', channel.ai_image_model || 'inherit');
        setVal('settingChannelAiVideoModel', channel.ai_video_model || 'inherit');
        setVal('settingChannelStockProvider', channel.stock_provider || 'inherit');

        setChecked('settingChannelKenBurnsSwitch', channel.ken_burns_enabled !== 0);
        setChecked('settingChannelEndcardSwitch', channel.endcard_enabled !== 0);

        // Load Chế độ Xuất Biến Thể & Hook Tâm Lý riêng cho kênh
        let currentVarMode = 'inherit';
        if (channel.generate_variants === 1) {
            currentVarMode = 'variants';
        } else if (channel.generate_variants === 0) {
            currentVarMode = 'single';
        } else {
            currentVarMode = 'inherit';
        }
        setVal('settingChannelVariantMode', currentVarMode);
        setVal('settingChannelHookAngle', channel.hook_angle || 'inherit');
        syncChannelVariantModeUI(currentVarMode);

        // Load cài đặt giới hạn tải khi quét thủ công (Manual Scan Limit)
        let defaultMaxManual = 5;
        try {
            const schedRes = await fetch('/api/scheduler/settings');
            const schedData = await schedRes.json();
            if (schedData && schedData.max_videos_per_scan) {
                defaultMaxManual = schedData.max_videos_per_scan;
            }
        } catch (_) { }

        const chMaxManualInput = document.getElementById('settingMaxManualVideos');
        const chMaxManualBadge = document.getElementById('settingMaxManualVideosBadge');
        const effectiveManualVal = (channel.max_manual_videos !== null && channel.max_manual_videos !== undefined && channel.max_manual_videos !== '')
            ? channel.max_manual_videos
            : defaultMaxManual;
        if (chMaxManualInput) {
            chMaxManualInput.value = effectiveManualVal;
            chMaxManualInput.placeholder = defaultMaxManual;
        }
        if (chMaxManualBadge) {
            chMaxManualBadge.textContent = `${effectiveManualVal} video/lần`;
        }

        const modal = document.getElementById('channelSettingsModal');
        if (modal) {
            modal.classList.add('active');
        } else {
            console.error('Modal element #channelSettingsModal not found in DOM!');
            showToast('Không tìm thấy giao diện cài đặt kênh trong DOM!', true);
        }
    } catch (err) {
        console.error('Error opening channel settings modal:', err);
        showToast('Không thể mở cài đặt kênh: ' + (err.message || err), true);
    }
}

function closeChannelSettingsModal() {
    if (typeof _singleChannelAbortController !== 'undefined' && _singleChannelAbortController) {
        if (typeof stopSingleChannelScan === 'function') {
            stopSingleChannelScan(document.getElementById('btnModalScanNow'));
        }
    }
    const modal = document.getElementById('channelSettingsModal');
    if (modal) modal.classList.remove('active');
    activeModalChannel = null;
    const btn = document.getElementById('btnModalScanNow');
    if (btn) {
        btn.removeAttribute('data-running');
        btn.className = 'btn btn-sm btn-primary';
        btn.innerHTML = '<i class="fa-solid fa-bolt"></i> Quét Kênh Này Ngay';
    }
}

function openCurrentChannelYouTube() {
    if (activeModalChannel && activeModalChannel.url) {
        window.open(activeModalChannel.url, '_blank');
    } else if (activeModalChannel) {
        window.open('https://www.youtube.com/channel/' + activeModalChannel.channel_id, '_blank');
    }
}

function copyCurrentChannelUrl() {
    if (activeModalChannel) {
        const url = activeModalChannel.url || ('https://www.youtube.com/channel/' + activeModalChannel.channel_id);
        copyChannelUrl(url);
    }
}

function scanCurrentChannelNow(btn) {
    if (activeModalChannel) {
        const inputLimit = document.getElementById('settingMaxManualVideos');
        const limitVal = inputLimit && inputLimit.value ? parseInt(inputLimit.value, 10) : null;
        scanSingleChannel(activeModalChannel.channel_id, btn, limitVal);
    }
}

async function saveChannelSettings(btn) {
    const channelId = document.getElementById('settingChannelId')?.value;
    if (!channelId) return;

    const rawDisplayName = (document.getElementById('settingDisplayName')?.value || '').trim();
    const displayName = rawDisplayName || (activeModalChannel ? (activeModalChannel.title || '') : '').trim();
    const customProxy = (document.getElementById('settingCustomProxy')?.value || '').trim();
    const downloadDir = (document.getElementById('settingDownloadDir')?.value || '').trim();
    const renderDir = (document.getElementById('settingRenderDir')?.value || '').trim();
    if (customProxy && !isValidProxyFormat(customProxy)) {
        markInputError('settingCustomProxy', 'Định dạng Proxy không hợp lệ! Ví dụ: ip:port hoặc ip:port:user:pass');
        return;
    }

    const incShorts = document.getElementById('settingChannelIncludeShorts')?.checked ? 1 : 0;
    const incLong = document.getElementById('settingChannelIncludeLongform')?.checked ? 1 : 0;
    if (!incShorts && !incLong) {
        showToast('⚠️ Vui lòng chọn ít nhất một định dạng video: Shorts hoặc Video Dài!', true);
        return;
    }

    const minDurRaw = (document.getElementById('settingChannelMinDuration')?.value || '').trim();
    const maxDurRaw = (document.getElementById('settingChannelMaxDuration')?.value || '').trim();
    const minDur = minDurRaw !== '' && !isNaN(parseInt(minDurRaw, 10)) ? parseInt(minDurRaw, 10) : null;
    const maxDur = maxDurRaw !== '' && !isNaN(parseInt(maxDurRaw, 10)) ? parseInt(maxDurRaw, 10) : null;

    if (minDur !== null && maxDur !== null && minDur >= maxDur) {
        markInputError('settingChannelMinDuration', 'Thời lượng tối thiểu phải nhỏ hơn thời lượng tối đa!');
        return;
    }

    const maxManualRaw = (document.getElementById('settingMaxManualVideos')?.value || '').trim();
    const maxManual = maxManualRaw !== '' && !isNaN(parseInt(maxManualRaw, 10)) ? Math.max(1, parseInt(maxManualRaw, 10)) : null;

    const payload = {
        channel_id: channelId,
        display_name: displayName,
        custom_proxy: customProxy,
        download_dir: downloadDir,
        render_dir: renderDir,
        is_active: document.getElementById('settingIsActive')?.checked ? 1 : 0,
        auto_download: document.getElementById('settingAutoDownload')?.checked ? 1 : 0,
        auto_render: document.getElementById('settingAutoRender')?.checked ? 1 : 0,
        min_video_duration: minDur,
        max_video_duration: maxDur,
        include_shorts: incShorts,
        include_longform: incLong,
        disable_subtitle_for_shorts: document.getElementById('settingChannelDisableSubtitleForShorts')?.checked ? 1 : 0,
        subtitle_enabled: document.getElementById('settingChannelSubtitleSwitch')?.checked ? 1 : 0,
        subtitle_style: document.getElementById('settingChannelSubtitleStyle')?.value || 'inherit',
        subtitle_position: document.getElementById('settingChannelSubtitlePosition')?.value || 'inherit',
        max_manual_videos: maxManual,
        narration_enabled: document.getElementById('settingChannelNarrationSwitch')?.checked ? 1 : 0,
        narration_language: document.getElementById('settingChannelNarrationLanguage')?.value || 'inherit',
        voice_gender: document.getElementById('settingChannelVoiceGender')?.value || 'inherit',
        narration_style: document.getElementById('settingChannelNarrationStyle')?.value || 'inherit',
        disable_narration_for_shorts: document.getElementById('settingChannelDisableNarrationForShorts')?.checked ? 1 : 0,
        keep_original_script_for_shorts: document.getElementById('settingChannelKeepOriginalScriptForShorts')?.checked ? 1 : 0,
        tts_engine: document.querySelector('input[name="channelTtsEngineRadio"]:checked')?.value || 'edge-tts',

        ken_burns_enabled: document.getElementById('settingChannelKenBurnsSwitch')?.checked ? 1 : 0,
        endcard_enabled: document.getElementById('settingChannelEndcardSwitch')?.checked ? 1 : 0,
        use_ai_images: document.getElementById('settingChannelUseAiImages')?.checked ? 1 : 0,
        image_style: document.getElementById('settingChannelImageStyle')?.value || 'inherit',
        visual_source: document.getElementById('settingChannelVisualSource')?.value || 'inherit',
        ai_image_model: document.getElementById('settingChannelAiImageModel')?.value || 'inherit',
        ai_video_model: document.getElementById('settingChannelAiVideoModel')?.value || 'inherit',
        stock_provider: document.getElementById('settingChannelStockProvider')?.value || 'inherit',
        hook_angle: document.getElementById('settingChannelHookAngle')?.value || 'inherit',
        generate_variants: (() => {
            const vm = document.getElementById('settingChannelVariantMode')?.value || 'inherit';
            if (vm === 'variants') return 1;
            if (vm === 'single') return 0;
            return -1;
        })()
    };

    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Đang lưu...';
    }

    try {
        const res = await fetch('/api/youtube/channels/update', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        let data = {};
        try {
            data = await res.json();
        } catch (_) {
            data = { detail: 'Lỗi máy chủ (' + res.status + '): Phản hồi không hợp lệ' };
        }
        if (res.ok && data.status === 'success') {
            showToast('✅ Đã lưu cấu hình kênh thành công!', 'success');
            // Optimistically update cachedSavedChannels in memory so immediate re-opens show the new data
            const ch = (cachedSavedChannels || []).find(c => c.channel_id === channelId);
            if (ch) {
                ch.display_name = displayName;
                ch.custom_proxy = customProxy;
                ch.download_dir = downloadDir;
                ch.render_dir = renderDir;
                ch.is_active = payload.is_active;
                ch.auto_download = payload.auto_download;
                ch.auto_render = payload.auto_render;
                ch.min_video_duration = minDur;
                ch.max_video_duration = maxDur;
                ch.include_shorts = incShorts;
                ch.include_longform = incLong;
                ch.disable_subtitle_for_shorts = payload.disable_subtitle_for_shorts;
                ch.subtitle_enabled = payload.subtitle_enabled;
                ch.subtitle_style = payload.subtitle_style;
                ch.subtitle_position = payload.subtitle_position;
                ch.max_manual_videos = maxManual;
            }
            closeChannelSettingsModal();
            await loadSavedChannels();
        } else {
            showToast('Lỗi khi lưu: ' + (data.detail || data.message || 'Thất bại'), 'error');
        }
    } catch (err) {
        showToast('Lỗi kết nối: ' + err.message, 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

async function clearChannelVideoHistory(channelId, target = 'downloaded') {
    closeAllActionMenus();
    const ch = (cachedSavedChannels || []).find(c => c.channel_id === channelId);
    const channelName = ch ? (ch.display_name || ch.title || channelId) : channelId;
    const isDownloaded = target === 'downloaded';
    const actionLabel = isDownloaded ? 'video đã tải' : 'video đã render';

    const ok = await showConfirmDialog({
        title: `Xóa Lịch Sử ${actionLabel.toUpperCase()}`,
        message: `Bạn có chắc muốn XÓA LỊCH SỬ ${actionLabel} của kênh "${channelName}"?`,
        details: 'Thao tác này cũng sẽ xóa các file trên máy tính để giải phóng dung lượng!',
        confirmText: 'Xác Nhận Xóa',
        confirmClass: 'btn-danger'
    });
    if (!ok) return;

    try {
        const res = await fetch('/api/youtube/channels/clear-history', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ channel_id: channelId, delete_files: true, target: target })
        });
        const data = await res.json();
        if (data.status === 'success') {
            showToast(`Đã xóa ${data.deleted_videos} ${actionLabel} (${data.files_deleted} files) của kênh "${channelName}"!`);
            if (typeof loadSavedChannels === 'function') loadSavedChannels();
            if (typeof loadVideos === 'function') loadVideos();
            if (typeof loadPipelineStatus === 'function') loadPipelineStatus();
            if (typeof loadDashboardStats === 'function') loadDashboardStats();
        } else {
            showToast('Lỗi khi xóa lịch sử: ' + (data.message || 'Thất bại'), true);
        }
    } catch (err) {
        showToast('Lỗi kết nối: ' + err.message, true);
    }
}

async function clearChannelHistoryFromModal(btn) {
    if (!activeModalChannel) return;
    const cid = activeModalChannel.channel_id;
    const name = activeModalChannel.display_name || activeModalChannel.title;

    const ok = await showConfirmDialog({
        title: 'Đặt Lại Lịch Sử Kênh (Reset)',
        message: `Bạn có chắc muốn ĐẶT LẠI LỊCH SỬ video của kênh "${name}"?`,
        details: 'Hệ thống sẽ xóa bộ nhớ chống trùng lặp và các file video cũ của kênh này, cho phép bạn quét và tải lại các video từ đầu.',
        confirmText: 'Xác Nhận Đặt Lại',
        confirmClass: 'btn-danger'
    });
    if (!ok) return;

    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Đang xóa...';
    }

    try {
        const res = await fetch('/api/youtube/channels/clear-history', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ channel_id: cid, delete_files: true })
        });
        const data = await res.json();
        if (data.status === 'success') {
            showToast(`Đã xóa ${data.deleted_videos} video (${data.files_deleted} files) của kênh này!`);
            loadSavedChannels();
            loadVideos();
            loadPipelineStatus();
        } else {
            showToast('Lỗi khi xóa lịch sử: ' + (data.message || 'Thất bại'), true);
        }
    } catch (err) {
        showToast('Lỗi kết nối: ' + err.message, true);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

async function deleteChannelFromModal(btn) {
    if (!activeModalChannel) return;
    const cid = activeModalChannel.channel_id;
    const name = activeModalChannel.display_name || activeModalChannel.title;

    const ok = await showConfirmDialog({
        title: 'Bỏ Lưu Kênh',
        message: `Bạn có chắc chắn muốn bỏ theo dõi kênh "${name}"?`,
        details: 'Kênh sẽ bị xóa khỏi danh sách giám sát và dừng tự động tải/render video mới.',
        confirmText: 'Bỏ Lưu',
        confirmClass: 'btn-danger'
    });
    if (!ok) return;

    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Đang Bỏ Lưu...';
    }

    try {
        const res = await fetch(`/api/youtube/channels/${encodeURIComponent(cid)}`, { method: 'DELETE' });
        const data = await res.json();
        if (data.status === 'success') {
            showToast(`Đã bỏ lưu kênh "${name}" thành công!`);
            closeChannelSettingsModal();
            cachedSavedChannels = (cachedSavedChannels || []).filter(c => c.channel_id !== cid);
            const raw = (rawYtChannels || []).find(c => c.channel_id === cid);
            if (raw) raw.is_saved = false;
            if (activeDetailChannel && activeDetailChannel.channel_id === cid) {
                activeDetailChannel.is_saved = false;
                updateDetailModalSaveBtn();
            }
            loadSavedChannels();
            renderYtChannelsTable();
            loadDashboardStats();
        } else {
            showToast('Lỗi khi bỏ lưu kênh: ' + (data.message || 'Thất bại'), true);
        }
    } catch (err) {
        showToast('Lỗi kết nối: ' + err.message, true);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

// Module Window Exposures
window.toggleSavedCountryDropdown = toggleSavedCountryDropdown;
window.closeSavedCountryDropdown = closeSavedCountryDropdown;
window.selectSavedCountryPickerItem = selectSavedCountryPickerItem;
window.filterSavedCountryDropdownList = filterSavedCountryDropdownList;
window.populateSavedCountryFilterOptions = populateSavedCountryFilterOptions;
window.clearChannelHistoryFromModal = clearChannelHistoryFromModal;
window.clearChannelVideoHistory = clearChannelVideoHistory;
window.closeChannelSettingsModal = closeChannelSettingsModal;
window.copyChannelUrl = copyChannelUrl;
window.copyCurrentChannelUrl = copyCurrentChannelUrl;
window.deleteChannelFromModal = deleteChannelFromModal;
window.exportSavedChannelsCsv = exportSavedChannelsCsv;
window.getFilteredSavedChannels = getFilteredSavedChannels;
window.handleSavedFilterGroupChange = handleSavedFilterGroupChange;
window.handleSavedFilterCadenceChange = handleSavedFilterCadenceChange;
window.handleSavedFilterCountryChange = handleSavedFilterCountryChange;
window.handleSavedFilterSubsChange = handleSavedFilterSubsChange;
window.handleSavedFilterViewsChange = handleSavedFilterViewsChange;
window.handleSavedHeaderSort = handleSavedHeaderSort;
window.handleSavedSortSelectChange = handleSavedSortSelectChange;
window.changeSavedChannelsPageSize = changeSavedChannelsPageSize;
window.goToSavedChannelsPage = goToSavedChannelsPage;
window.loadSavedChannels = loadSavedChannels;
window.openChannelUrl = openChannelUrl;
window.openCurrentChannelYouTube = openCurrentChannelYouTube;
window.refreshActiveChannelStats = refreshActiveChannelStats;
window.refreshChannelStatsFromMenu = refreshChannelStatsFromMenu;
window.debouncedRenderSavedChannelsTable = debouncedRenderSavedChannelsTable;
window.renderSavedChannelsTable = renderSavedChannelsTable;
window.resetSavedFilters = resetSavedFilters;
window.saveChannelSettings = saveChannelSettings;
window.scanAllSavedChannels = scanAllSavedChannels;
window.scanCurrentChannelNow = scanCurrentChannelNow;
window.toggleChannelStatusInline = toggleChannelStatusInline;
window.toggleSavedSortDirection = toggleSavedSortDirection;
window.unsaveChannelFromList = unsaveChannelFromList;
window.openChannelSettingsModal = openChannelSettingsModal;
window.scanSingleChannel = scanSingleChannel;
window.stopSingleChannelScan = stopSingleChannelScan;
