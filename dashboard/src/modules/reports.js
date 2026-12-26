// 대시보드 일일 퀀트/외부 시장 보고서 및 24h 종목 분석 보고서 뷰 모듈

import { formatFileSize, renderMarkdown } from '/src/utils/markdown.js';
import { state } from '/src/modules/state.js';
import { getApiBaseUrl } from '/src/modules/api.js';

export function getReportEndpoints(reportType) {
  if (reportType === 'market_context') {
    return {
      listPath: '/api/market-context-reports',
      itemPath: '/api/market-context-report',
      defaultTitle: '통합형 외부 시장 환경 + 봇 대응 복기 리포트',
      emptyMsg: '현재 확인 가능한 외부 시장 + 봇 대응 복기 보고서 파일이 없습니다.',
    };
  }
  return {
    listPath: '/api/reports',
    itemPath: '/api/report',
    defaultTitle: '암호화폐 퀀트 매매 성과 분석 보고서',
    emptyMsg: '현재 확인 가능한 일일 퀀트 보고서 파일이 없습니다.',
  };
}

export function updateReportTypeButtons() {
  const quantBtn = document.getElementById('report-type-quant-btn');
  const marketBtn = document.getElementById('report-type-market-btn');
  const activeCls = 'px-2.5 py-1 rounded-lg text-xs font-bold bg-indigo-600 text-white transition';
  const inactiveCls = 'px-2.5 py-1 rounded-lg text-xs font-bold text-slate-300 hover:text-white transition';
  if (quantBtn) quantBtn.className = state.currentReportType === 'quant' ? activeCls : inactiveCls;
  if (marketBtn) marketBtn.className = state.currentReportType === 'market_context' ? activeCls : inactiveCls;
}

export function setReportType(reportType, selectDate) {
  const normalized = reportType === 'market_context' ? 'market_context' : 'quant';
  state.currentReportType = normalized;
  state.currentReportDate = '';
  state.currentReportData = null;
  updateReportTypeButtons();
  fetchReportList(selectDate || '');
}

export async function fetchReportList(selectDate) {
  updateReportTypeButtons();
  const cfg = getReportEndpoints(state.currentReportType);
  try {
    const res = await fetch(getApiBaseUrl() + cfg.listPath);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    state.reportList = data.reports || [];

    const selectEl = document.getElementById('report-date-select');
    if (selectEl) {
      selectEl.innerHTML = '';
      if (state.reportList.length === 0) {
        selectEl.innerHTML = '<option value="">등록된 보고서가 없습니다</option>';
      } else {
        state.reportList.forEach((rep, idx) => {
          const opt = document.createElement('option');
          opt.value = rep.raw_date;
          opt.textContent = `${rep.date}${idx === 0 ? ' (최신)' : ''} [${formatFileSize(rep.size)}]`;
          selectEl.appendChild(opt);
        });
      }
    }

    let target = selectDate;
    if (!target && state.reportList.length > 0) {
      target = state.reportList[0].raw_date;
    }
    if (target) {
      loadReport(target);
    } else {
      const loadingEl = document.getElementById('report-loading');
      const errorEl = document.getElementById('report-error');
      const errorMsg = document.getElementById('report-error-msg');
      if (loadingEl) loadingEl.classList.add('hidden');
      if (errorEl) errorEl.classList.remove('hidden');
      if (errorMsg) errorMsg.textContent = cfg.emptyMsg;
    }
  } catch (err) {
    console.error('보고서 목록 로드 오류:', err);
    const loadingEl = document.getElementById('report-loading');
    const errorEl = document.getElementById('report-error');
    const errorMsg = document.getElementById('report-error-msg');
    if (loadingEl) loadingEl.classList.add('hidden');
    if (errorEl) errorEl.classList.remove('hidden');
    if (errorMsg) errorMsg.textContent = `보고서 목록을 가져오는 데 실패했습니다: ${err.message}`;
  }
}

export async function loadReport(target) {
  state.isReportLoading = true;
  const loadingEl = document.getElementById('report-loading');
  const errorEl = document.getElementById('report-error');
  const errorMsg = document.getElementById('report-error-msg');
  const bodyEl = document.getElementById('report-content-body');
  const selectEl = document.getElementById('report-date-select');
  const prevBtn = document.getElementById('report-prev-btn');
  const nextBtn = document.getElementById('report-next-btn');

  if (loadingEl) loadingEl.classList.remove('hidden');
  if (errorEl) errorEl.classList.add('hidden');
  if (bodyEl) bodyEl.classList.add('hidden');

  const cfg = getReportEndpoints(state.currentReportType);
  try {
    const param = target ? `?date=${encodeURIComponent(target)}` : '';
    const res = await fetch(getApiBaseUrl() + cfg.itemPath + param);
    const data = await res.json();

    if (!res.ok || !data.success) {
      throw new Error(data.message || `HTTP ${res.status}`);
    }

    state.currentReportData = data;
    state.currentReportDate = data.raw_date || target;

    if (selectEl && state.currentReportDate) {
      selectEl.value = state.currentReportDate;
    }

    // 메타 정보 표시
    const titleEl = document.getElementById('report-header-title');
    const dateEl = document.getElementById('report-meta-date');
    const filenameEl = document.getElementById('report-meta-filename');
    const sizeEl = document.getElementById('report-meta-size');
    const mtimeEl = document.getElementById('report-meta-mtime');

    if (titleEl) titleEl.textContent = data.title || cfg.defaultTitle;
    if (dateEl) dateEl.textContent = data.date || '-';
    if (filenameEl) {
      filenameEl.textContent = data.filename || '-';
      filenameEl.title = data.filename || '-';
    }
    if (sizeEl) sizeEl.textContent = formatFileSize(data.size);
    if (mtimeEl) {
      const d = data.mtime ? new Date(data.mtime * 1000) : new Date();
      mtimeEl.textContent = d.toLocaleString('ko-KR');
    }

    // 마크다운 파싱 및 본문 주입
    if (bodyEl) {
      const rawHtml = renderMarkdown(data.content);
      bodyEl.innerHTML = rawHtml;

      // 테이블 요소들을 가로 스크롤 컨테이너로 감싸기
      const tables = bodyEl.querySelectorAll('table');
      tables.forEach(tbl => {
        if (!tbl.parentElement.classList.contains('table-container')) {
          const wrapper = document.createElement('div');
          wrapper.className = 'table-container';
          tbl.parentNode.insertBefore(wrapper, tbl);
          wrapper.appendChild(tbl);
        }
      });

      bodyEl.classList.remove('hidden');
    }

    // 이전/다음 날짜 버튼 상태 업데이트
    const currIdx = state.reportList.findIndex(r => r.raw_date === state.currentReportDate);
    if (currIdx !== -1) {
      if (prevBtn) prevBtn.disabled = (currIdx >= state.reportList.length - 1);
      if (nextBtn) nextBtn.disabled = (currIdx <= 0);
    }

    // URL 해시 갱신
    if (state.currentView === 'report') {
      const typeSuffix = state.currentReportType === 'market_context' ? '&type=market_context' : '';
      history.replaceState(null, '', `#report?date=${state.currentReportDate}${typeSuffix}`);
    }
  } catch (err) {
    console.error('보고서 로드 오류:', err);
    if (errorEl) errorEl.classList.remove('hidden');
    if (errorMsg) errorMsg.textContent = err.message || '보고서를 불러올 수 없습니다.';
  } finally {
    state.isReportLoading = false;
    if (loadingEl) loadingEl.classList.add('hidden');
  }
}

export function navigateReport(delta) {
  if (!state.reportList || state.reportList.length === 0) return;
  const currIdx = state.reportList.findIndex(r => r.raw_date === state.currentReportDate);
  if (currIdx === -1) return;
  // delta = -1: 과거 보고서(리스트상 index + 1)
  // delta = 1: 최신 보고서(리스트상 index - 1)
  const targetIdx = delta === -1 ? currIdx + 1 : currIdx - 1;
  if (targetIdx >= 0 && targetIdx < state.reportList.length) {
    loadReport(state.reportList[targetIdx].raw_date);
  }
}

export function copyReportMarkdown() {
  if (!state.currentReportData || !state.currentReportData.content) {
    alert('복사할 보고서 내용이 없습니다.');
    return;
  }
  navigator.clipboard.writeText(state.currentReportData.content)
    .then(() => alert('일일 퀀트 보고서 마크다운 원문이 클립보드에 복사되었습니다.'))
    .catch(() => alert('클립보드 복사에 실패했습니다.'));
}

export function downloadReportMarkdown() {
  if (!state.currentReportData || !state.currentReportData.content) {
    alert('다운로드할 보고서 데이터가 없습니다.');
    return;
  }
  const blob = new Blob([state.currentReportData.content], { type: 'text/markdown;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = state.currentReportData.filename || 'daily_quant_report.md';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

export function openReportInNewTab() {
  const query = [];
  if (state.currentReportDate) query.push(`date=${encodeURIComponent(state.currentReportDate)}`);
  if (state.currentReportType === 'market_context') query.push('type=market_context');
  const qs = query.length > 0 ? `?${query.join('&')}` : '';
  window.open(`/reports.html${qs}`, '_blank');
}

// --- 24h 종목 시세 흐름 및 전략 분석 보고서 관련 로직 ---
export async function fetchAnalysis24hList(selectTarget) {
  try {
    const res = await fetch(getApiBaseUrl() + '/api/analysis-24h');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    state.analysis24hList = data.reports || [];

    const selectEl = document.getElementById('analysis-24h-select');
    if (selectEl) {
      selectEl.innerHTML = '';
      if (state.analysis24hList.length === 0) {
        selectEl.innerHTML = '<option value="">24h 디렉터리에 분석 보고서가 없습니다</option>';
      } else {
        state.analysis24hList.forEach((rep) => {
          const opt = document.createElement('option');
          opt.value = rep.filename;
          // 파일명 접미사로 거래소를 구분해 기존 응답 필드는 유지한다.
          const exchangeMatch = rep.filename.match(/_(BITHUMB|UPBIT)\.md$/);
          opt.textContent = `[${exchangeMatch ? `${exchangeMatch[1]} / ` : ''}${rep.symbol}] ${rep.title} (최신: ${rep.date}) [${formatFileSize(rep.size)}]`;
          selectEl.appendChild(opt);
        });
      }
    }

    let target = selectTarget;
    if (!target && state.analysis24hList.length > 0) {
      target = state.analysis24hList[0].filename;
    }
    if (target) {
      loadAnalysis24h(target);
    } else {
      const loadingEl = document.getElementById('analysis-24h-loading');
      const errorEl = document.getElementById('analysis-24h-error');
      const errorMsg = document.getElementById('analysis-24h-error-msg');
      if (loadingEl) loadingEl.classList.add('hidden');
      if (errorEl) errorEl.classList.remove('hidden');
      if (errorMsg) errorMsg.textContent = '현재 확인 가능한 24h 종목 분석 보고서 파일이 없습니다.';
    }
  } catch (err) {
    console.error('24h 보고서 목록 로드 오류:', err);
    const loadingEl = document.getElementById('analysis-24h-loading');
    const errorEl = document.getElementById('analysis-24h-error');
    const errorMsg = document.getElementById('analysis-24h-error-msg');
    if (loadingEl) loadingEl.classList.add('hidden');
    if (errorEl) errorEl.classList.remove('hidden');
    if (errorMsg) errorMsg.textContent = `24h 보고서 목록을 가져오는 데 실패했습니다: ${err.message}`;
  }
}

export async function loadAnalysis24h(target) {
  state.isAnalysis24hLoading = true;
  const loadingEl = document.getElementById('analysis-24h-loading');
  const errorEl = document.getElementById('analysis-24h-error');
  const errorMsg = document.getElementById('analysis-24h-error-msg');
  const bodyEl = document.getElementById('analysis-24h-content-body');
  const selectEl = document.getElementById('analysis-24h-select');

  if (loadingEl) loadingEl.classList.remove('hidden');
  if (errorEl) errorEl.classList.add('hidden');
  if (bodyEl) bodyEl.classList.add('hidden');

  try {
    const param = target ? `?file=${encodeURIComponent(target)}` : '';
    const res = await fetch(getApiBaseUrl() + '/api/analysis-24h' + param);
    const data = await res.json();

    if (!res.ok || !data.success) {
      throw new Error(data.message || `HTTP ${res.status}`);
    }

    state.currentAnalysis24hData = data;
    state.currentAnalysis24hTarget = data.filename || target;

    if (selectEl && state.currentAnalysis24hTarget) {
      selectEl.value = state.currentAnalysis24hTarget;
    }

    // 메타 정보 표시
    const titleEl = document.getElementById('analysis-24h-header-title');
    const symbolBadge = document.getElementById('analysis-24h-badge-symbol');
    const symbolMeta = document.getElementById('analysis-24h-meta-symbol');
    const dateEl = document.getElementById('analysis-24h-meta-date');
    const filenameEl = document.getElementById('analysis-24h-meta-filename');
    const sizeEl = document.getElementById('analysis-24h-meta-size');

    if (titleEl) titleEl.textContent = data.title || `${data.symbol} 24시간 시세 분석 보고서`;
    if (symbolBadge) symbolBadge.textContent = data.symbol || '-';
    if (symbolMeta) symbolMeta.textContent = data.symbol || '-';
    if (dateEl) dateEl.textContent = data.date || '-';
    if (filenameEl) {
      filenameEl.textContent = data.filename || '-';
      filenameEl.title = data.filename || '-';
    }
    if (sizeEl) sizeEl.textContent = formatFileSize(data.size);

    // 마크다운 파싱 및 본문 주입
    if (bodyEl) {
      const rawHtml = renderMarkdown(data.content);
      bodyEl.innerHTML = rawHtml;

      const tables = bodyEl.querySelectorAll('table');
      tables.forEach(tbl => {
        if (!tbl.parentElement.classList.contains('table-container')) {
          const wrapper = document.createElement('div');
          wrapper.className = 'table-container';
          tbl.parentNode.insertBefore(wrapper, tbl);
          wrapper.appendChild(tbl);
        }
      });

      bodyEl.classList.remove('hidden');
    }

    updateAnalysis24hNavButtons();
  } catch (err) {
    console.error('24h 보고서 내용 로드 오류:', err);
    if (errorEl) errorEl.classList.remove('hidden');
    if (errorMsg) errorMsg.textContent = err.message || '24h 보고서 데이터를 불러오지 못했습니다.';
  } finally {
    state.isAnalysis24hLoading = false;
    if (loadingEl) loadingEl.classList.add('hidden');
  }
}

export function updateAnalysis24hNavButtons() {
  const prevBtn = document.getElementById('analysis-24h-prev-btn');
  const nextBtn = document.getElementById('analysis-24h-next-btn');
  if (!state.analysis24hList || state.analysis24hList.length === 0) {
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    return;
  }

  const currentIndex = state.analysis24hList.findIndex(r => r.filename === state.currentAnalysis24hTarget);
  if (currentIndex === -1) {
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    return;
  }

  if (prevBtn) prevBtn.disabled = (currentIndex >= state.analysis24hList.length - 1);
  if (nextBtn) nextBtn.disabled = (currentIndex <= 0);
}

export function navigateAnalysis24h(direction) {
  if (!state.analysis24hList || state.analysis24hList.length === 0) return;
  const currentIndex = state.analysis24hList.findIndex(r => r.filename === state.currentAnalysis24hTarget);
  if (currentIndex === -1) return;

  const nextIndex = currentIndex - direction;
  if (nextIndex >= 0 && nextIndex < state.analysis24hList.length) {
    const nextTarget = state.analysis24hList[nextIndex].filename;
    loadAnalysis24h(nextTarget);
  }
}

export function copyAnalysis24hMarkdown() {
  if (!state.currentAnalysis24hData || !state.currentAnalysis24hData.content) {
    alert('복사할 24h 보고서 내용이 아직 로드되지 않았습니다.');
    return;
  }
  navigator.clipboard.writeText(state.currentAnalysis24hData.content)
    .then(() => alert('24h 분석 보고서 마크다운 원문이 클립보드에 복사되었습니다.'))
    .catch(err => {
      console.error('복사 실패:', err);
      const textarea = document.createElement('textarea');
      textarea.value = state.currentAnalysis24hData.content;
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand('copy');
      document.body.removeChild(textarea);
      alert('24h 분석 보고서 마크다운 원문이 클립보드에 복사되었습니다.');
    });
}

export function downloadAnalysis24hMarkdown() {
  if (!state.currentAnalysis24hData || !state.currentAnalysis24hData.content) {
    alert('다운로드할 24h 보고서 데이터가 없습니다.');
    return;
  }
  const blob = new Blob([state.currentAnalysis24hData.content], { type: 'text/markdown;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = state.currentAnalysis24hData.filename || 'analysis_24h.md';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

export function openAnalysis24hInNewTab() {
  const fileParam = state.currentAnalysis24hTarget ? `?file=${encodeURIComponent(state.currentAnalysis24hTarget)}` : '';
  window.open(`/analysis_24h.html${fileParam}`, '_blank');
}
