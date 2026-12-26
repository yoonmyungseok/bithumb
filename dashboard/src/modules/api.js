// 대시보드 SPA 공통 API URL·인증 토큰·Fetch 헬퍼

const ACTION_TOKEN_STORAGE_KEY = 'dashboardActionToken';

/**
 * 현재 대시보드 API 기본 URL을 반환한다.
 * @returns {string}
 */
export function getApiBaseUrl() {
  if (window.location.port) {
    return '';
  }
  return 'http://127.0.0.1:7979';
}

/**
 * 세션 스토리지에 저장된 대시보드 제어 토큰을 조회한다.
 * @returns {string}
 */
export function getStoredActionToken() {
  try {
    return window.sessionStorage.getItem(ACTION_TOKEN_STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

/**
 * 세션 스토리지에 대시보드 제어 토큰을 저장한다.
 * @param {string} token
 */
export function setStoredActionToken(token) {
  const normalized = String(token || '').trim();
  if (!normalized) return;
  try {
    window.sessionStorage.setItem(ACTION_TOKEN_STORAGE_KEY, normalized);
  } catch {
    // 스토리지 접근 불가 환경에서는 무시
  }
}

/**
 * 저장된 제어 토큰을 포함한 요청 헤더를 생성한다.
 * @param {Record<string, string>} [extraHeaders]
 * @returns {Record<string, string>}
 */
export function buildActionAuthHeaders(extraHeaders = {}) {
  const headers = { ...extraHeaders };
  const token = getStoredActionToken();
  if (token) {
    headers['X-Dashboard-Action-Token'] = token;
  }
  return headers;
}

/**
 * 공통 API 기본 URL을 기준으로 fetch 요청을 수행한다.
 * @param {string} path
 * @param {RequestInit} [options]
 * @returns {Promise<Response>}
 */
export async function apiFetch(path, options = {}) {
  const baseUrl = getApiBaseUrl();
  const targetUrl = path.startsWith('http://') || path.startsWith('https://')
    ? path
    : `${baseUrl}${path}`;
  return fetch(targetUrl, options);
}

/**
 * JSON 응답을 파싱하여 반환한다. HTTP 오류 시 Error를 던진다.
 * @param {string} path
 * @param {RequestInit} [options]
 * @returns {Promise<any>}
 */
export async function apiFetchJson(path, options = {}) {
  const headers = {
    Accept: 'application/json',
    ...(options.headers || {}),
  };
  const res = await apiFetch(path, { ...options, headers });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}`);
  }
  return res.json();
}
