// 대시보드 14일 자산 Canvas 차트·일일 이력 테이블·TradingView 종목 차트 모달 모듈

import { state } from '/src/modules/state.js';
import {
  formatKrw,
  formatPct,
  formatSignedKrw,
} from '/src/modules/formatters.js';

// Render Daily Performance Canvas Chart (14일 자산 추이 및 일일 손익 히스토그램)
export function renderDailyPerformanceChart(history) {
  const canvas = document.getElementById('daily_pnl_canvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;

  const rect = canvas.getBoundingClientRect();
  const width = rect.width || canvas.parentElement.clientWidth || 600;
  const height = rect.height || 160;
  const dpr = window.devicePixelRatio || 1;

  canvas.width = width * dpr;
  canvas.height = height * dpr;
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, width, height);

  if (!history || history.length === 0) {
    ctx.fillStyle = '#64748b';
    ctx.font = '12px sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText('표시할 일일 자산 변동 데이터가 없습니다.', width / 2, height / 2);
    return;
  }

  // 최근 14일 날짜 오름차순 정렬
  const items = [...history].sort((a, b) => (a.date || '').localeCompare(b.date || '')).slice(-14);
  const n = items.length;
  if (n === 0) return;

  // 데이터 범위 추출
  const pnls = items.map(d => Number(d.realized_pnl_krw || 0));
  const equities = items.map(d => Number(d.start_equity || 0));

  const maxPnl = Math.max(...pnls, 1000);
  const minPnl = Math.min(...pnls, -1000);
  const absMaxPnl = Math.max(Math.abs(maxPnl), Math.abs(minPnl));

  const maxEq = Math.max(...equities);
  const minEq = Math.min(...equities);
  const eqRange = Math.max(maxEq - minEq, 1);

  const padLeft = 10;
  const padRight = 10;
  const padTop = 20;
  const padBottom = 26;
  const chartW = width - padLeft - padRight;
  const chartH = height - padTop - padBottom;

  // 제로 라인 (손익 = 0)
  const zeroY = padTop + chartH * (absMaxPnl / (absMaxPnl * 2));

  // 제로 라인 점선 가이드
  ctx.beginPath();
  ctx.strokeStyle = 'rgba(100, 116, 139, 0.35)';
  ctx.lineWidth = 1;
  ctx.setLineDash([3, 3]);
  ctx.moveTo(padLeft, zeroY);
  ctx.lineTo(width - padRight, zeroY);
  ctx.stroke();
  ctx.setLineDash([]);

  const slotW = chartW / n;
  const barW = Math.max(6, Math.min(24, slotW * 0.55));

  // 1. 손익 막대 그리기
  items.forEach((item, i) => {
    const pnl = pnls[i];
    const cx = padLeft + slotW * i + slotW / 2;
    const barH = (Math.abs(pnl) / absMaxPnl) * (chartH / 2 - 4);

    ctx.fillStyle = pnl >= 0 ? '#10b981' : '#f43f5e';
    if (pnl >= 0) {
      ctx.fillRect(cx - barW / 2, zeroY - barH, barW, Math.max(2, barH));
    } else {
      ctx.fillRect(cx - barW / 2, zeroY, barW, Math.max(2, barH));
    }

    // 날짜 레이블 (MM-DD)
    const dateStr = String(item.date || '').slice(5);
    ctx.fillStyle = '#94a3b8';
    ctx.font = '10px monospace';
    ctx.textAlign = 'center';
    ctx.fillText(dateStr || `${i + 1}`, cx, height - 8);
  });

  // 2. 기준 자산 추이 라인 그리기 (Line Chart)
  if (equities.some(eq => eq > 0)) {
    ctx.beginPath();
    ctx.strokeStyle = '#60a5fa';
    ctx.lineWidth = 2;
    const eqPoints = items.map((item, i) => {
      const cx = padLeft + slotW * i + slotW / 2;
      const normEq = (equities[i] - minEq) / eqRange;
      const cy = padTop + (chartH - 8) * (1 - normEq) + 4;
      return { x: cx, y: cy, val: equities[i] };
    });

    eqPoints.forEach((pt, i) => {
      if (i === 0) ctx.moveTo(pt.x, pt.y);
      else ctx.lineTo(pt.x, pt.y);
    });
    ctx.stroke();

    // 포인트 원형 닷
    eqPoints.forEach(pt => {
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, 3, 0, Math.PI * 2);
      ctx.fillStyle = '#1e3a8a';
      ctx.fill();
      ctx.strokeStyle = '#93c5fd';
      ctx.lineWidth = 1.5;
      ctx.stroke();
    });
  }

  // 설정 변경 이력 마커 표시 (해당 날짜에 세로 점선 + ⚙️)
  const historyList = Array.isArray(state.configHistory) ? state.configHistory : [];
  const byDate = {};
  historyList.forEach(ev => {
    if (ev && ev.date_kst) {
      if (!byDate[ev.date_kst]) byDate[ev.date_kst] = [];
      byDate[ev.date_kst].push(ev);
    }
  });

  const matchedNotes = [];
  items.forEach((d, i) => {
    const dateStr = d && d.date ? String(d.date) : '';
    if (!dateStr || !byDate[dateStr]) return;
    const cx = padLeft + i * slotW + slotW / 2;
    ctx.save();
    ctx.setLineDash([3, 3]);
    ctx.strokeStyle = '#f59e0b';
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.moveTo(cx, padTop - 4);
    ctx.lineTo(cx, height - padBottom);
    ctx.stroke();
    ctx.restore();

    ctx.fillStyle = '#fbbf24';
    ctx.font = '10px sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText('⚙', cx, 11);

    const ev = byDate[dateStr][0];
    const summaryTxt = (ev.changes || []).slice(0, 2).map(c => c.label || c.key).join(', ');
    matchedNotes.push(`${dateStr}: ${ev.label ? `[${ev.label}] ` : ''}${summaryTxt}`);
  });

  const notesEl = document.getElementById('daily_chart_change_notes');
  if (notesEl) {
    if (matchedNotes.length > 0) {
      notesEl.classList.remove('hidden');
      notesEl.textContent = `⚙️ 설정 변경 이력 마커 — ${matchedNotes.slice(0, 3).join(' | ')}`;
    } else {
      notesEl.classList.add('hidden');
      notesEl.textContent = '';
    }
  }

  canvas._chartMeta = { items, pnls, equities, padLeft, slotW, width, byDate };
  if (!canvas._tooltipBound) {
    canvas._tooltipBound = true;
    const showTooltipAt = (clientX) => {
      const meta = canvas._chartMeta;
      const tip = document.getElementById('daily_chart_tooltip');
      if (!meta || !tip || !meta.items || meta.items.length === 0) return;
      const cRect = canvas.getBoundingClientRect();
      const relX = clientX - cRect.left;
      const idx = Math.floor((relX - meta.padLeft) / meta.slotW);
      if (idx < 0 || idx >= meta.items.length) {
        tip.classList.add('hidden');
        return;
      }
      const item = meta.items[idx];
      const dateStr = String(item.date || '-');
      const pnl = meta.pnls[idx] || 0;
      const eq = meta.equities[idx] || 0;
      const lines = [
        `📅 ${dateStr}`,
        `실현 손익: ${formatSignedKrw(pnl)}`,
        `기준 자산: ${formatKrw(eq)}`,
      ];
      if (meta.byDate[dateStr] && meta.byDate[dateStr].length > 0) {
        const ev = meta.byDate[dateStr][0];
        const summaryTxt = (ev.changes || []).slice(0, 2).map(c => c.label || c.key).join(', ');
        lines.push(`⚙️ 설정 변경: ${summaryTxt || ev.label || '이력 있음'}`);
      }
      tip.textContent = lines.join('\n');
      tip.classList.remove('hidden');
      const leftPx = Math.min(Math.max(relX + 10, 8), Math.max(8, cRect.width - 210));
      tip.style.left = `${leftPx}px`;
      tip.style.top = '8px';
    };
    canvas.addEventListener('mousemove', (e) => showTooltipAt(e.clientX));
    canvas.addEventListener('touchstart', (e) => {
      if (e.touches && e.touches[0]) showTooltipAt(e.touches[0].clientX);
    }, { passive: true });
    canvas.addEventListener('mouseleave', () => {
      const tip = document.getElementById('daily_chart_tooltip');
      if (tip) tip.classList.add('hidden');
    });
  }
}

// Render Daily Asset & Performance History Table
export function renderDailyHistoryTable(history) {
  renderDailyPerformanceChart(history);
  const tbody = document.getElementById('daily_history_tbody');
  if (!tbody) return;

  if (!history || history.length === 0) {
    tbody.innerHTML = `
      <tr>
        <td colspan="7" class="p-6 text-center text-slate-500">
          <div class="text-2xl mb-1">📅</div>
          <div class="text-xs font-medium">기록된 일일 자산 변동 데이터가 없습니다.</div>
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = history.map(item => {
    const pnlKrw = Number(item.realized_pnl_krw || 0);
    const pnlPct = Number(item.pnl_pct || 0);
    const isProfit = pnlKrw >= 0;
    const pnlCls = isProfit ? (pnlKrw > 0 ? 'text-emerald-400 font-bold' : 'text-slate-300') : 'text-rose-400 font-bold';
    const pnlSign = pnlKrw > 0 ? '+' : '';
    const pnlPctCls = isProfit ? (pnlPct > 0 ? 'text-emerald-400' : 'text-slate-400') : 'text-rose-400';

    const totalTrades = Number(item.total_trades || 0);
    const winTrades = Number(item.win_trades || 0);
    const winRate = Number(item.win_rate || (totalTrades > 0 ? (winTrades / totalTrades * 100) : 0));

    const isKillSwitch = Boolean(item.kill_switch_active);
    const riskStatusBadge = isKillSwitch
      ? '<span class="px-2 py-0.5 rounded text-[11px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40">🛑 킬스위치</span>'
      : (totalTrades > 0
        ? '<span class="px-2 py-0.5 rounded text-[11px] font-medium bg-emerald-500/20 text-emerald-300 border border-emerald-500/30">🟢 정상 운용</span>'
        : '<span class="px-2 py-0.5 rounded text-[11px] font-medium bg-slate-800 text-slate-400 border border-slate-700">⚪ 대기</span>');

    return `
      <tr class="hover:bg-slate-800/40 transition-colors border-b border-slate-800/80">
        <td class="p-3 whitespace-nowrap font-mono text-xs text-slate-300 font-semibold">
          ${item.date || '-'}
        </td>
        <td class="p-3 whitespace-nowrap font-medium text-slate-200 text-xs">
          ${formatKrw(item.start_equity || 0)}
        </td>
        <td class="p-3 whitespace-nowrap text-xs ${pnlCls}">
          ${pnlSign}${formatKrw(pnlKrw)}
        </td>
        <td class="p-3 whitespace-nowrap text-xs font-mono font-bold ${pnlPctCls}">
          ${formatPct(pnlPct)}
        </td>
        <td class="p-3 whitespace-nowrap text-xs text-slate-300">
          <span class="font-bold ${winTrades > 0 ? 'text-emerald-400' : 'text-slate-300'}">${winTrades}</span> / <span class="text-slate-400">${totalTrades} 회</span>
        </td>
        <td class="p-3 whitespace-nowrap text-xs font-mono">
          ${totalTrades > 0 ? `<span class="font-bold ${winRate >= 60 ? 'text-emerald-400' : (winRate >= 50 ? 'text-blue-400' : 'text-amber-400')}">${winRate.toFixed(1)}%</span>` : '<span class="text-slate-500">-</span>'}
        </td>
        <td class="p-3 whitespace-nowrap text-xs">
          ${riskStatusBadge}
        </td>
      </tr>
    `;
  }).join('');
}

// Chart Modal Handler (TradingView 심볼 & 거래소 명시 연동)
export function showChartModal(market, exchange) {
  const modal = document.getElementById('chart-modal');
  const container = document.getElementById('chart-container');
  const titleEl = document.getElementById('chart-coin-title');
  if (!modal || !container) return;

  state.selectedCoin = market;
  const cleanSymbol = market.replace('KRW-', '');

  // 거래소 판별: 파라미터 exchange > activeExchange > 기본값 upbit
  let targetEx = (exchange || state.activeExchange || 'upbit').toLowerCase();
  if (targetEx === 'combined') {
    targetEx = 'upbit';
  }
  const tvPrefix = 'UPBIT';
  const exNameKo = '업비트';

  if (titleEl) titleEl.innerText = `[${exNameKo}] ${market} 실시간 인터랙티브 차트 (TradingView)`;

  // 모바일 뷰포트 높이 비율에 맞춘 유연한 차트 위젯 높이 산출 (상단바/헤더 고려 300~440px)
  const isMobile = window.innerWidth < 640;
  const chartHeight = isMobile
    ? Math.min(Math.max(Math.floor(window.innerHeight * 0.58), 300), 440)
    : 480;

  container.innerHTML = `
    <div id="tradingview_widget" style="height: ${chartHeight}px; width: 100%;"></div>
  `;

  if (window.TradingView) {
    new window.TradingView.widget({
      autosize: true,
      symbol: `${tvPrefix}:${cleanSymbol}KRW`,
      interval: '15',
      timezone: 'Asia/Seoul',
      theme: 'dark',
      style: '1',
      locale: 'kr',
      toolbar_bg: '#0b0e14',
      enable_publishing: false,
      allow_symbol_change: true,
      container_id: 'tradingview_widget',
    });
  } else {
    container.innerHTML = `
      <div class="p-12 text-center text-slate-400">
        <p class="mb-2">트레이딩뷰 차트 로드 중...</p>
        <a href="https://www.tradingview.com/symbols/${cleanSymbol}KRW/" target="_blank" class="text-blue-400 hover:underline">TradingView에서 직접 보기 ↗</a>
      </div>
    `;
  }

  modal.classList.remove('hidden');
}

export function closeChartModal() {
  const modal = document.getElementById('chart-modal');
  if (modal) modal.classList.add('hidden');
}
