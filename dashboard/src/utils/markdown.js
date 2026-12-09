/**
 * 대시보드 공용 마크다운 렌더링 및 파일 크기 포맷 유틸리티
 */
import { escapeHtml, sanitizeHtml } from './sanitize.js';

/**
 * 바이트 단위 파일 크기를 읽기 쉬운 문자열로 변환한다.
 */
export function formatFileSize(bytes) {
  if (!bytes || isNaN(bytes)) return '0 B';
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / (1024 * 1024)).toFixed(2) + ' MB';
}

/**
 * 인라인 마크다운 문법(굵게, 기울임, 인라인 코드)을 안전한 HTML로 변환한다.
 */
export function inlineFormat(text) {
  if (!text) return '';
  let s = escapeHtml(text);
  s = s.replace(/\*\*\*(.*?)\*\*\*/g, '<strong><em>$1</em></strong>');
  s = s.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/\*(.*?)\*/g, '<em>$1</em>');
  s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
  return s;
}

/**
 * Marked.js 부재 시 동작하는 안전한 내장 마크다운 폴백 파서.
 */
export function renderMarkdownFallback(md) {
  if (!md) return '';
  const lines = md.split('\n');
  let html = '';
  let inTable = false;
  let inCodeBlock = false;
  let inList = false;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];

    // 코드 블록
    if (line.trim().startsWith('```')) {
      if (!inCodeBlock) {
        inCodeBlock = true;
        html += '<pre><code>';
      } else {
        inCodeBlock = false;
        html += '</code></pre>\n';
      }
      continue;
    }
    if (inCodeBlock) {
      html += escapeHtml(line) + '\n';
      continue;
    }

    // 수평선
    if (/^(\s*[-*_]\s*){3,}$/.test(line)) {
      if (inList) { html += '</ul>\n'; inList = false; }
      if (inTable) { html += '</tbody></table></div>\n'; inTable = false; }
      html += '<hr>\n';
      continue;
    }

    // 표 (Table)
    if (line.trim().startsWith('|') && line.trim().endsWith('|')) {
      const cells = line.trim().slice(1, -1).split('|').map(c => c.trim());
      if (cells.every(c => /^:?-+:?$/.test(c))) {
        continue;
      }
      if (!inTable) {
        inTable = true;
        html += '<div class="table-container"><table><thead><tr>';
        cells.forEach(h => {
          html += `<th>${inlineFormat(h)}</th>`;
        });
        html += '</tr></thead><tbody>\n';
        continue;
      } else {
        html += '<tr>';
        cells.forEach(c => {
          html += `<td>${inlineFormat(c)}</td>`;
        });
        html += '</tr>\n';
        continue;
      }
    } else if (inTable) {
      inTable = false;
      html += '</tbody></table></div>\n';
    }

    // 리스트
    if (/^\s*[-*]\s+/.test(line)) {
      if (!inList) {
        inList = true;
        html += '<ul>\n';
      }
      const text = line.replace(/^\s*[-*]\s+/, '');
      html += `<li>${inlineFormat(text)}</li>\n`;
      continue;
    } else if (inList) {
      inList = false;
      html += '</ul>\n';
    }

    // 헤딩
    if (line.startsWith('# ')) {
      html += `<h1>${inlineFormat(line.slice(2))}</h1>\n`;
      continue;
    }
    if (line.startsWith('## ')) {
      html += `<h2>${inlineFormat(line.slice(3))}</h2>\n`;
      continue;
    }
    if (line.startsWith('### ')) {
      html += `<h3>${inlineFormat(line.slice(4))}</h3>\n`;
      continue;
    }
    if (line.startsWith('#### ')) {
      html += `<h4>${inlineFormat(line.slice(5))}</h4>\n`;
      continue;
    }

    // 인용구
    if (line.startsWith('> ')) {
      html += `<blockquote>${inlineFormat(line.slice(2))}</blockquote>\n`;
      continue;
    }

    // 빈 줄
    if (!line.trim()) {
      continue;
    }

    // 일반 문단
    html += `<p>${inlineFormat(line)}</p>\n`;
  }

  if (inTable) html += '</tbody></table></div>\n';
  if (inList) html += '</ul>\n';
  if (inCodeBlock) html += '</code></pre>\n';

  return html;
}

/**
 * 마크다운 문자열을 HTML로 변환하고 XSS 방어 정제를 적용한다.
 */
export function renderMarkdown(md) {
  if (!md) return '';
  if (typeof window !== 'undefined' && window.marked && typeof window.marked.parse === 'function') {
    try {
      return sanitizeHtml(window.marked.parse(md));
    } catch (e) {
      console.warn('Marked.js 파싱 실패, 내장 렌더러로 전환:', e);
    }
  }
  return sanitizeHtml(renderMarkdownFallback(md));
}
