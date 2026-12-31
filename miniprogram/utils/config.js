const STORAGE_KEY = 'shizhen_server_config';
const DEFAULT_BASE_URL = 'http://127.0.0.1:17321';

function getConfig() {
    try {
        const saved = wx.getStorageSync(STORAGE_KEY);
        if (saved && typeof saved === 'object' && saved.baseUrl) {
            return { baseUrl: saved.baseUrl, apiKey: saved.apiKey || '' };
        }
    } catch (e) {}
    return { baseUrl: DEFAULT_BASE_URL, apiKey: '' };
}

function setConfig(cfg) {
    const baseUrl = String((cfg && cfg.baseUrl) || '').trim().replace(/\/+$/, '') || DEFAULT_BASE_URL;
    const apiKey = String((cfg && cfg.apiKey) || '').trim();
    wx.setStorageSync(STORAGE_KEY, { baseUrl, apiKey });
    return { baseUrl, apiKey };
}

module.exports = { getConfig, setConfig, DEFAULT_BASE_URL, STORAGE_KEY };
