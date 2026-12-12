from pathlib import Path
import re
import shutil
import sys

BASE_HTML = Path("app/templates/base.html")
if not BASE_HTML.exists():
    print("Ошибка: файл app/templates/base.html не найден. Запустите из C:\\gazel_crm")
    sys.exit(1)

shutil.copy2(BASE_HTML, BASE_HTML.with_suffix(".html.bak_polish"))
text = BASE_HTML.read_text(encoding="utf-8")

text = re.sub(r"<!-- ЕДИНОЕ ВЫДВИЖНОЕ БОКОВОЕ МЕНЮ.*?<!-- /ЕДИНОЕ ВЫДВИЖНОЕ БОКОВОЕ МЕНЮ -->\s*", "", text, flags=re.DOTALL)
text = re.sub(r"<!-- ЕДИНОЕ ВЫДВИЖНОЕ БОКОВОЕ МЕНЮ.*?</script>\s*", "", text, flags=re.DOTALL)

POLISHED_SIDEBAR = r"""<!-- ЕДИНОЕ ВЫДВИЖНОЕ БОКОВОЕ МЕНЮ -->
<style id="hs-clean-css">
.hs-clean-rail {
  display: none !important;
}
aside.sidebar,
nav.sidebar,
.sidebar {
  position: fixed !important;
  top: 0 !important;
  left: 0 !important;
  bottom: 0 !important;
  width: 64px !important;
  min-width: 64px !important;
  max-width: 64px !important;
  padding: 12px 8px !important;
  z-index: 9000 !important;
  overflow-x: hidden !important;
  overflow-y: auto !important;
  background: rgba(10, 16, 27, 0.96) !important;
  backdrop-filter: blur(18px) !important;
  border-right: 1px solid rgba(255, 255, 255, 0.09) !important;
  transition: width 0.22s cubic-bezier(0.22, 1, 0.36, 1),
              max-width 0.22s cubic-bezier(0.22, 1, 0.36, 1),
              box-shadow 0.22s ease !important;
  scrollbar-width: none;
  display: flex !important;
  flex-direction: column !important;
}
.sidebar::-webkit-scrollbar {
  display: none;
}
.sidebar:hover {
  width: 256px !important;
  max-width: 256px !important;
  box-shadow: 18px 0 46px rgba(0, 0, 0, 0.65) !important;
}
main,
.main,
.content,
.main-content,
.page-content {
  margin-left: 64px !important;
  width: calc(100% - 64px) !important;
  max-width: none !important;
}
.sidebar a.nav-link,
.sidebar .nav-link {
  display: flex !important;
  align-items: center !important;
  gap: 12px !important;
  padding: 10px 12px !important;
  margin-bottom: 4px !important;
  border-radius: 12px !important;
  white-space: nowrap !important;
  overflow: hidden !important;
  justify-content: flex-start !important;
}
.sidebar:not(:hover) a.nav-link,
.sidebar:not(:hover) .nav-link {
  justify-content: center !important;
  padding: 10px 0 !important;
  gap: 0 !important;
}
.hs-clean-icon {
  width: 20px;
  height: 20px;
  min-width: 20px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.hs-clean-label {
  display: none;
  white-space: nowrap;
}
.sidebar:hover .hs-clean-label {
  display: inline-block;
}
.sidebar:not(:hover) .hs-clean-hide {
  display: none !important;
}
.sidebar:not(:hover) .hs-clean-center {
  justify-content: center !important;
  align-items: center !important;
}
@media print {
  .sidebar, .hs-clean-rail { display: none !important; }
  main, .main, .content, .main-content { margin-left: 0 !important; width: 100% !important; }
}
</style>

<script id="hs-clean-js">
(function() {
  function polishSidebar() {
    const navLink = document.querySelector('.sidebar .nav-link, .nav-link');
    if (!navLink) return;
    const sidebar = navLink.closest('aside, nav, .sidebar');
    if (!sidebar) return;
    sidebar.classList.add('sidebar');

    document.querySelectorAll('aside, nav, div').forEach(el => {
      if (el === sidebar || el.contains(sidebar) || sidebar.contains(el)) return;
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.width <= 76 && r.height > 300 && r.left <= 20) {
        el.classList.add('hs-clean-rail');
      }
    });

    const icons = {
      '/': '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>',
      '/orders': '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>',
      '/clients': '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/></svg>',
      '/warehouse': '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg>',
      '/finance': '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>',
      '/masters': '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>',
      '/integrations': '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3l1.9 5.8L20 11l-6.1 2.2L12 19l-1.9-5.8L4 11l6.1-2.2z"/></svg>',
      '/sync': '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 10h-1.26A8 8 0 1 0 9 20h9a5 5 0 0 0 0-10z"/></svg>',
    };

    sidebar.querySelectorAll('.nav-link').forEach(a => {
      const existingIcon = a.querySelector('.hs-clean-icon, .hs-v152-icon, .hs-nav-icon');
      const existingLabel = a.querySelector('.hs-clean-label, .hs-v152-text, .hs-nav-label');
      const href = a.getAttribute('href') || '';
      const label = (existingLabel ? existingLabel.textContent : a.textContent).replace(/^✨\s*/, '').trim();
      const svg = icons[href] || (existingIcon ? existingIcon.innerHTML : icons['/']);
      a.setAttribute('title', label);
      a.innerHTML = `<span class="hs-clean-icon">${svg}</span><span class="hs-clean-label">${label}</span>`;
    });

    // Скрываем любые текстовые куски вне иконок при свёрнутом меню
    const walker = document.createTreeWalker(sidebar, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    let n;
    while ((n = walker.nextNode())) {
      if (!n.nodeValue || !n.nodeValue.trim()) continue;
      const parent = n.parentElement;
      if (!parent) continue;
      if (parent.closest('.hs-clean-label')) continue;
      if (parent.closest('.hs-clean-icon')) continue;
      textNodes.push(parent);
    }
    textNodes.forEach(el => {
      el.classList.add('hs-clean-hide');
    });

    // Центрируем контейнеры в свёрнутом состоянии
    sidebar.querySelectorAll('div, a').forEach(el => {
      if (!el.classList.contains('nav-link')) {
        el.classList.add('hs-clean-center');
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', polishSidebar);
  } else {
    polishSidebar();
  }
})();
</script>
<!-- /ЕДИНОЕ ВЫДВИЖНОЕ БОКОВОЕ МЕНЮ -->"""

if "</body>" in text:
    text = text.replace("</body>", "\n" + POLISHED_SIDEBAR + "\n</body>", 1)
else:
    text += "\n" + POLISHED_SIDEBAR

BASE_HTML.write_text(text, encoding="utf-8")
print("[OK] Меню причёсано: в свёрнутом виде только чистые иконки, по наведению выезжает полностью.")