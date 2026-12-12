from pathlib import Path
import re
import shutil
import sys

BASE_HTML = Path("app/templates/base.html")
if not BASE_HTML.exists():
    print("Ошибка: файл app/templates/base.html не найден. Запустите из C:\\gazel_crm")
    sys.exit(1)

shutil.copy2(BASE_HTML, BASE_HTML.with_suffix(".html.bak_menu152"))
text = BASE_HTML.read_text(encoding="utf-8")

# Удаляем старый блок выдвижного меню, если он остался в повреждённом виде
text = re.sub(r"<!-- ЕДИНОЕ ВЫДВИЖНОЕ БОКОВОЕ МЕНЮ.*?</script>\s*", "", text, flags=re.DOTALL)

SIDEBAR_FIX = r"""<!-- ЕДИНОЕ ВЫДВИЖНОЕ БОКОВОЕ МЕНЮ (v1.5.2) -->
<style id="hs-v152-css">
.hs-v152-hide-rail {
  display: none !important;
}
aside.sidebar,
nav.sidebar,
.sidebar {
  position: fixed !important;
  top: 0 !important;
  left: 0 !important;
  bottom: 0 !important;
  width: 68px !important;
  min-width: 68px !important;
  max-width: 68px !important;
  padding: 12px 9px !important;
  z-index: 9000 !important;
  overflow-x: hidden !important;
  overflow-y: auto !important;
  background: rgba(11, 17, 28, 0.96) !important;
  backdrop-filter: blur(18px) !important;
  border-right: 1px solid rgba(255, 255, 255, 0.09) !important;
  transition: width 0.22s cubic-bezier(0.22, 1, 0.36, 1),
              max-width 0.22s cubic-bezier(0.22, 1, 0.36, 1),
              box-shadow 0.22s ease !important;
  scrollbar-width: none;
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
  margin-left: 68px !important;
  width: calc(100% - 68px) !important;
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
}
.hs-v152-icon {
  width: 20px;
  height: 20px;
  min-width: 20px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.hs-v152-text {
  opacity: 0;
  transform: translateX(-6px);
  transition: opacity 0.15s ease, transform 0.15s ease;
  white-space: nowrap;
}
.sidebar:hover .hs-v152-text {
  opacity: 1;
  transform: translateX(0);
}
.sidebar:not(:hover) .hs-v152-collapse-hide {
  opacity: 0 !important;
  max-width: 0 !important;
  max-height: 0 !important;
  padding: 0 !important;
  margin: 0 !important;
  border: 0 !important;
  overflow: hidden !important;
  pointer-events: none !important;
}
@media print {
  .sidebar, .hs-v152-hide-rail { display: none !important; }
  main, .main, .content, .main-content { margin-left: 0 !important; width: 100% !important; }
}
</style>

<script id="hs-v152-js">
(function() {
  function setupSidebar() {
    const navLink = document.querySelector('.sidebar .nav-link, .nav-link');
    if (!navLink) return;
    const sidebar = navLink.closest('aside, nav, .sidebar');
    if (!sidebar) return;
    sidebar.classList.add('sidebar');

    // Прячем отдельную левую полоску с иконками, если она выводится рядом
    document.querySelectorAll('aside, nav, div').forEach(el => {
      if (el === sidebar || el.contains(sidebar) || sidebar.contains(el)) return;
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.width <= 76 && r.height > 300 && r.left <= 20) {
        el.classList.add('hs-v152-hide-rail');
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
      if (a.querySelector('.hs-v152-icon')) return;
      const href = a.getAttribute('href') || '';
      const label = a.textContent.replace(/^✨\s*/, '').trim();
      const svg = icons[href] || icons['/'];
      a.setAttribute('title', label);
      a.innerHTML = `<span class="hs-v152-icon">${svg}</span><span class="hs-v152-text">${label}</span>`;
    });

    // Скрываем текстовые подписи логотипа и нижнего блока при свёрнутом меню
    sidebar.querySelectorAll('span, div, button, a').forEach(el => {
      if (el.closest('.nav-link') || el.classList.contains('hs-v152-icon') || el.classList.contains('hs-v152-text')) return;
      if (el.querySelector('.nav-link, .hs-v152-icon')) return;
      const t = (el.textContent || '').trim();
      if (t && !/^[Гv\d\.]+$/i.test(t) && el.children.length === 0) {
        el.classList.add('hs-v152-collapse-hide');
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', setupSidebar);
  } else {
    setupSidebar();
  }
})();
</script>"""

if "</body>" in text:
    text = text.replace("</body>", "\n" + SIDEBAR_FIX + "\n</body>", 1)
else:
    text += "\n" + SIDEBAR_FIX

BASE_HTML.write_text(text, encoding="utf-8")
print("[OK] Выдвижное боковое меню восстановлено в app/templates/base.html")