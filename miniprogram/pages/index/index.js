const { getConfig, setConfig, DEFAULT_BASE_URL } = require('../../utils/config');

const HISTORY_KEY = 'shizhen_history';
const HISTORY_MAX = 8;

function fmtDuration(sec) {
    const n = Number(sec);
    if (!n || n <= 0) return '';
    const s = Math.round(n);
    const m = Math.floor(s / 60);
    const r = s % 60;
    return m + ':' + (r < 10 ? '0' + r : String(r));
}

function fmtSize(size) {
    const n = Number(size);
    if (!n || n <= 0) return '';
    if (n >= 1024 * 1024 * 1024) return (n / 1073741824).toFixed(2) + ' GB';
    if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
    return Math.max(1, Math.round(n / 1024)) + ' KB';
}

function fmtQuality(w, h) {
    if (!w && !h) return '';
    if (w && h) return w + '×' + h;
    return (w || h) + 'p';
}

Page({
    data: {
        baseUrl: DEFAULT_BASE_URL,
        statusBarHeight: 24,
        apiKey: '',
        inputText: '',
        viewState: 'idle',
        errorMsg: '',
        result: null,
        saving: false,
        saveText: '保存视频到相册',
        showHelp: false,
        showSettings: false,
        settingsDraft: '',
        keyDraft: '',
        history: [],
        platforms: [
            { name: '抖音', state: 'ok', tag: '已验证可用 · 无水印' },
            { name: 'TikTok', state: 'ok', tag: '已验证可用' },
            { name: '微博', state: 'ok', tag: '可解析（免登录）' },
            { name: '小红书', state: 'warn', tag: '视服务端 cookies' },
            { name: '西瓜视频', state: 'warn', tag: '需配访客 cookies' },
            { name: 'YouTube', state: 'warn', tag: '视出口 IP / cookies' },
            { name: 'Instagram', state: 'warn', tag: '可能需 cookies' },
            { name: 'B站', state: 'off', tag: '音视频分离 · 暂不支持' },
            { name: '快手', state: 'off', tag: '暂不支持' },
            { name: '微信视频号', state: 'off', tag: '暂不支持' },
        ],
    },

    onLoad() {
        const cfg = getConfig();
        let statusBarHeight = 24;
        try {
            const info = wx.getWindowInfo ? wx.getWindowInfo() : wx.getSystemInfoSync();
            statusBarHeight = info.statusBarHeight || 24;
        } catch (e) {}
        this.setData({
            statusBarHeight,
            baseUrl: cfg.baseUrl,
            apiKey: cfg.apiKey,
            settingsDraft: cfg.baseUrl,
            keyDraft: cfg.apiKey,
        });
        this.loadHistory();
    },

    noop() {},

    onInput(e) {
        this.setData({ inputText: e.detail.value });
    },

    pasteClipboard() {
        wx.getClipboardData({
            success: (res) => {
                const text = String(res.data || '').trim();
                if (!text) {
                    wx.showToast({ title: '剪贴板是空的', icon: 'none' });
                    return;
                }
                this.setData({ inputText: text });
            },
            fail: () => wx.showToast({ title: '读取剪贴板失败', icon: 'none' }),
        });
    },

    clearInput() {
        this.setData({ inputText: '', viewState: 'idle', result: null, errorMsg: '' });
    },

    parse() {
        const text = String(this.data.inputText || '').trim();
        if (!text) {
            wx.showToast({ title: '请先粘贴视频链接', icon: 'none' });
            return;
        }
        if (this.data.viewState === 'loading') return;
        this.setData({ viewState: 'loading', errorMsg: '', result: null, saving: false, saveText: '保存视频到相册' });

        wx.request({
            url: this.buildUrl('/api/mp/parse'),
            method: 'POST',
            timeout: 90000,
            header: this.buildHeaders(),
            data: { text },
            success: (res) => {
                const d = res.data || {};
                if (res.statusCode === 200 && d.ok) {
                    const result = this.decorateResult(d);
                    this.setData({ viewState: 'result', result });
                    this.recordHistory(d);
                } else {
                    this.setData({
                        viewState: 'error',
                        errorMsg: d.error || ('解析失败（HTTP ' + res.statusCode + '）'),
                    });
                }
            },
            fail: (err) => {
                const raw = (err && err.errMsg) || '';
                const tip = /url not in domain list|domain list|合法域名/i.test(raw)
                    ? '这个地址不在小程序合法域名里。开发调试请在开发者工具勾选「不校验合法域名」，或改用已备案的 HTTPS 服务器地址。'
                    : '无法连接解析服务。请检查网络，或在「服务器设置」里确认服务地址是否正确。';
                this.setData({ viewState: 'error', errorMsg: tip });
            },
        });
    },

    decorateResult(d) {
        return {
            title: d.title || '视频',
            author: d.author || '',
            platform: d.platform || '',
            coverUrl: d.cover ? this.buildUrl(d.cover) : '',
            streamUrl: d.stream_url ? this.buildUrl(d.stream_url) : '',
            qualityText: fmtQuality(d.width, d.height),
            durationText: fmtDuration(d.duration),
            sizeText: fmtSize(d.size),
            watermark: !!d.watermark,
            sourceUrl: d.source_url || '',
            coverFailed: false,
        };
    },

    onCoverError() {
        if (this.data.result) this.setData({ 'result.coverFailed': true });
    },

    buildUrl(path) {
        const p = String(path || '');
        if (/^https?:\/\//i.test(p)) return p;
        const base = String(this.data.baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, '');
        return base + (p.charAt(0) === '/' ? p : '/' + p);
    },

    buildHeaders() {
        const headers = { 'content-type': 'application/json' };
        if (this.data.apiKey) headers['X-Api-Key'] = this.data.apiKey;
        return headers;
    },

    /* ---------- 保存到相册 ---------- */
    saveVideo() {
        const r = this.data.result;
        if (!r || this.data.saving) return;
        if (!r.streamUrl) {
            wx.showToast({ title: '没有可下载的视频地址', icon: 'none' });
            return;
        }
        this.ensureAlbumPermission()
            .then(() => this.downloadAndSave(r))
            .catch((err) => {
                const msg = (err && err.message) || '未能获得相册权限';
                if (msg !== 'cancelled') wx.showToast({ title: msg, icon: 'none' });
                this.setData({ saving: false, saveText: '保存视频到相册' });
            });
    },

    ensureAlbumPermission() {
        return new Promise((resolve, reject) => {
            wx.getSetting({
                success: (res) => {
                    const auth = res.authSetting['scope.writePhotosAlbum'];
                    if (auth === true) {
                        resolve();
                        return;
                    }
                    if (auth === false) {
                        wx.showModal({
                            title: '需要相册权限',
                            content: '保存视频需要开启「添加到相册」权限，请到设置里打开。',
                            confirmText: '去设置',
                            success: (r) => {
                                if (!r.confirm) {
                                    reject(new Error('cancelled'));
                                    return;
                                }
                                wx.openSetting({
                                    success: (s) => {
                                        if (s.authSetting['scope.writePhotosAlbum']) resolve();
                                        else reject(new Error('没有开启相册权限'));
                                    },
                                    fail: () => reject(new Error('无法打开设置页')),
                                });
                            },
                        });
                        return;
                    }
                    wx.authorize({
                        scope: 'scope.writePhotosAlbum',
                        success: () => resolve(),
                        fail: () => reject(new Error('需要相册权限才能保存')),
                    });
                },
                fail: () => reject(new Error('无法读取权限状态')),
            });
        });
    },

    downloadAndSave(r) {
        this.setData({ saving: true, saveText: '准备下载…' });
        let lastPct = -1;
        const task = wx.downloadFile({
            url: r.streamUrl,
            header: this.buildHeaders(),
            timeout: 120000,
            success: (res) => {
                if (res.statusCode !== 200) {
                    this.setData({ saving: false, saveText: '保存视频到相册' });
                    wx.showToast({ title: '下载失败（HTTP ' + res.statusCode + '）', icon: 'none' });
                    return;
                }
                this.setData({ saveText: '正在写入相册…' });
                wx.saveVideoToPhotosAlbum({
                    filePath: res.tempFilePath,
                    success: () => {
                        this.setData({ saving: false, saveText: '保存视频到相册' });
                        wx.showToast({ title: '已保存到相册', icon: 'success' });
                    },
                    fail: (err) => {
                        this.setData({ saving: false, saveText: '保存视频到相册' });
                        const raw = (err && err.errMsg) || '';
                        const msg = /auth|deny|denied|permission/i.test(raw)
                            ? '相册权限未开启，请在设置里打开'
                            : '保存失败，请重试';
                        wx.showToast({ title: msg, icon: 'none' });
                    },
                });
            },
            fail: (err) => {
                this.setData({ saving: false, saveText: '保存视频到相册' });
                const raw = (err && err.errMsg) || '';
                const msg = /abort/i.test(raw) ? '已取消下载' : '下载失败，请检查网络后重试';
                wx.showToast({ title: msg, icon: 'none' });
            },
        });
        task.onProgressUpdate((p) => {
            const pct = Math.round(p.progress || 0);
            if (pct !== lastPct) {
                lastPct = pct;
                this.setData({ saveText: pct >= 100 ? '正在写入相册…' : '下载中 ' + pct + '%' });
            }
        });
    },

    /* ---------- 最近解析 ---------- */
    loadHistory() {
        let list = [];
        try {
            const old = wx.getStorageSync(HISTORY_KEY);
            if (Array.isArray(old)) list = old;
        } catch (e) {}
        list = list.slice(0, HISTORY_MAX).map((it) => ({
            title: it.title || '视频',
            platform: it.platform || '',
            sourceUrl: it.sourceUrl || '',
            ts: it.ts || 0,
            coverUrl: it.cover ? this.buildUrl(it.cover) : '',
        }));
        this.setData({ history: list });
    },

    recordHistory(d) {
        const item = {
            title: d.title || '视频',
            platform: d.platform || '',
            sourceUrl: d.source_url || '',
            cover: d.cover || '',
            ts: Date.now(),
        };
        if (!item.sourceUrl) return;
        let list = [];
        try {
            const old = wx.getStorageSync(HISTORY_KEY);
            if (Array.isArray(old)) list = old;
        } catch (e) {}
        list = list.filter((x) => x && x.sourceUrl !== item.sourceUrl);
        list.unshift(item);
        list = list.slice(0, HISTORY_MAX);
        try {
            wx.setStorageSync(HISTORY_KEY, list);
        } catch (e) {}
        this.loadHistory();
    },

    reuseHistory(e) {
        const idx = Number(e.currentTarget.dataset.index);
        const item = this.data.history[idx];
        if (!item || !item.sourceUrl) return;
        this.setData({ inputText: item.sourceUrl });
        this.parse();
    },

    clearHistory() {
        try {
            wx.removeStorageSync(HISTORY_KEY);
        } catch (e) {}
        this.setData({ history: [] });
    },

    /* ---------- 说明 / 设置 ---------- */
    toggleHelp() {
        this.setData({ showHelp: !this.data.showHelp, showSettings: false });
    },

    closeHelp() {
        this.setData({ showHelp: false });
    },

    toggleSettings() {
        this.setData({
            showSettings: !this.data.showSettings,
            showHelp: false,
            settingsDraft: this.data.baseUrl,
            keyDraft: this.data.apiKey,
        });
    },

    closeSettings() {
        this.setData({ showSettings: false });
    },

    onSettingsInput(e) {
        this.setData({ settingsDraft: e.detail.value });
    },

    onKeyInput(e) {
        this.setData({ keyDraft: e.detail.value });
    },

    saveSettings() {
        const raw = String(this.data.settingsDraft || '').trim();
        if (raw && !/^https?:\/\//i.test(raw)) {
            wx.showToast({ title: '地址需以 http:// 或 https:// 开头', icon: 'none' });
            return;
        }
        const cfg = setConfig({ baseUrl: raw, apiKey: this.data.keyDraft });
        this.setData({ baseUrl: cfg.baseUrl, apiKey: cfg.apiKey, showSettings: false });
        wx.request({
            url: cfg.baseUrl.replace(/\/+$/, '') + '/api/ping',
            method: 'GET',
            timeout: 8000,
            success: (res) => {
                const d = res.data || {};
                if (res.statusCode === 200 && d.app === 'shizhen') {
                    wx.showToast({ title: '连接成功', icon: 'success' });
                } else {
                    wx.showToast({ title: '已保存，但该地址不是解析服务', icon: 'none' });
                }
            },
            fail: () => wx.showToast({ title: '已保存，但连接失败，请检查地址', icon: 'none' }),
        });
    },
});
