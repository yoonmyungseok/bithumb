/**
 * 대시보드 공용 XSS 방어 및 안전 마크다운/HTML 정제 유틸리티
 */

export function escapeHtml(text) {
  if (text === null || text === undefined) return '';
  return String(text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function sanitizeHtmlFallback(rawHtml) {
  if (!rawHtml) return '';
  const str = String(rawHtml);
  try {
    const parser = new DOMParser();
    const doc = parser.parseFromString(str, 'text/html');
    const blockedTags = ['script', 'iframe', 'object', 'embed', 'style', 'link', 'meta', 'base', 'form'];
    blockedTags.forEach((tag) => {
      doc.querySelectorAll(tag).forEach((el) => el.remove());
    });
    doc.querySelectorAll('*').forEach((el) => {
      for (const attr of Array.from(el.attributes)) {
        const name = attr.name.toLowerCase();
        const val = String(attr.value || '').trim().toLowerCase();
        if (name.startsWith('on')) {
          el.removeAttribute(attr.name);
        } else if ((name === 'href' || name === 'src' || name === 'xlink:href') &&
                   (val.startsWith('javascript:') || val.startsWith('vbscript:') || val.startsWith('data:text/html'))) {
          el.removeAttribute(attr.name);
        }
      }
    });
    return doc.body ? doc.body.innerHTML : '';
  } catch (_err) {
    return escapeHtml(str);
  }
}

export function sanitizeHtml(rawHtml) {
  if (!rawHtml) return '';
  if (typeof window !== 'undefined' && window.DOMPurify && typeof window.DOMPurify.sanitize === 'function') {
    return window.DOMPurify.sanitize(String(rawHtml), { USE_PROFILES: { html: true } });
  }
  return sanitizeHtmlFallback(rawHtml);
}
