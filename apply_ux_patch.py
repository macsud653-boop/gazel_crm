from pathlib import Path
import re
import shutil
import sys

ROOT = Path(".")
WAREHOUSE_HTML = ROOT / "app" / "templates" / "warehouse.html"
ORDERS_HTML = ROOT / "app" / "templates" / "orders.html"

for p in (WAREHOUSE_HTML, ORDERS_HTML):
    if not p.exists():
        print(f"Ошибка: файл {p} не найден. Запустите скрипт из C:\\gazel_crm")
        sys.exit(1)


def backup(path: Path):
    shutil.copy2(path, path.with_suffix(path.suffix + ".bak_ux"))


# ==================== 1. СВОРАЧИВАЕМЫЙ ЖУРНАЛ В warehouse.html ====================
backup(WAREHOUSE_HTML)
wh_text = WAREHOUSE_HTML.read_text(encoding="utf-8")

JOURNAL_COLLAPSE_BLOCK = r"""<!-- СВОРАЧИВАЕМЫЙ ЖУРНАЛ ПОСТАВОК И СПИСАНИЙ -->
<style id="wh-journal-collapse-css">
.wh-journal-details {
  margin-top: 18px;
  border-radius: 14px;
  border: 1px solid rgba(255, 255, 255, 0.09);
  background: rgba(15, 23, 38, 0.55);
  overflow: hidden;
}
.wh-journal-summary {
  list-style: none;
  cursor: pointer;
  padding: 14px 18px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-weight: 700;
  font-size: 15px;
  color: #f8fafc;
  user-select: none;
  transition: background 0.18s ease;
}
.wh-journal-summary::-webkit-details-marker {
  display: none;
}
.wh-journal-summary:hover {
  background: rgba(255, 255, 255, 0.04);
}
.wh-journal-chevron {
  display: inline-block;
  margin-right: 10px;
  font-size: 12px;
  color: #fbbf24;
  transition: transform 0.2s ease;
}
.wh-journal-details[open] .wh-journal-chevron {
  transform: rotate(90deg);
}
.wh-journal-hint {
  font-size: 12px;
  font-weight: 500;
  color: #94a3b8;
}
.wh-journal-body {
  padding: 0 14px 14px 14px;
}
</style>

<script id="wh-journal-collapse-js">
(function() {
  function initCollapsibleJournal() {
    const headings = document.querySelectorAll('h2, h3, h4');
    let targetHeading = null;
    for (const h of headings) {
      if (/Журнал поставок и списаний/i.test(h.textContent || '')) {
        targetHeading = h;
        break;
      }
    }
    if (!targetHeading || targetHeading.closest('.wh-journal-details')) return;

    const nextEl = targetHeading.nextElementSibling;
    if (!nextEl) return;

    const details = document.createElement('details');
    details.className = 'wh-journal-details';

    const summary = document.createElement('summary');
    summary.className = 'wh-journal-summary';
    const titleText = targetHeading.textContent.trim();
    summary.innerHTML =
      `<span><span class="wh-journal-chevron">▶</span>${titleText}</span>` +
      `<span class="wh-journal-hint">Развернуть</span>`;

    details.addEventListener('toggle', () => {
      const hint = summary.querySelector('.wh-journal-hint');
      if (hint) hint.textContent = details.open ? 'Свернуть' : 'Развернуть';
    });

    const body = document.createElement('div');
    body.className = 'wh-journal-body';

    targetHeading.parentNode.insertBefore(details, targetHeading);
    body.appendChild(nextEl);
    details.appendChild(summary);
    details.appendChild(body);
    targetHeading.remove();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initCollapsibleJournal);
  } else {
    initCollapsibleJournal();
  }
})();
</script>"""

if 'id="wh-journal-collapse-css"' in wh_text:
    wh_text = re.sub(
        r'<!-- СВОРАЧИВАЕМЫЙ ЖУРНАЛ.*?</script>',
        lambda _: JOURNAL_COLLAPSE_BLOCK,
        wh_text,
        count=1,
        flags=re.DOTALL,
    )
else:
    wh_text = wh_text.replace("{% endblock %}", "\n" + JOURNAL_COLLAPSE_BLOCK + "\n{% endblock %}", 1)


# ==================== 2. ЖИВОЙ ПОИСК ЗАПЧАСТЕЙ (В orders.html И warehouse.html) ====================
PART_SEARCH_WIDGET = r"""<!-- ЖИВОЙ ПОИСК ПО ЗАПЧАСТЯМ ВМЕСТО ДЛИННЫХ ВЫПАДАЮЩИХ СПИСКОВ -->
<style id="part-search-css">
.ps-wrap {
  position: relative;
  width: 100%;
  min-width: 190px;
}
.ps-input-row {
  position: relative;
  display: flex;
  align-items: center;
}
.ps-input {
  width: 100%;
  padding-right: 28px !important;
}
.ps-clear {
  position: absolute;
  right: 7px;
  top: 50%;
  transform: translateY(-50%);
  background: transparent;
  border: none;
  color: #94a3b8;
  cursor: pointer;
  font-size: 15px;
  line-height: 1;
  padding: 2px 5px;
  display: none;
}
.ps-clear:hover {
  color: #f8fafc;
}
.ps-dropdown {
  position: fixed;
  z-index: 10500;
  background: #0d1422;
  border: 1px solid rgba(245, 158, 11, 0.45);
  border-radius: 12px;
  box-shadow: 0 16px 42px rgba(0, 0, 0, 0.78);
  max-height: 280px;
  overflow-y: auto;
  display: none;
  padding: 4px;
}
.ps-item {
  padding: 8px 11px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 12.5px;
  line-height: 1.38;
  color: #e2e8f0;
  border-bottom: 1px solid rgba(255, 255, 255, 0.05);
  transition: background 0.12s ease;
}
.ps-item:last-child {
  border-bottom: none;
}
.ps-item:hover,
.ps-item.active {
  background: rgba(245, 158, 11, 0.22);
  color: #ffffff;
}
.ps-empty {
  padding: 12px;
  text-align: center;
  font-size: 12.5px;
  color: #94a3b8;
}
</style>

<script id="part-search-js">
(function() {
  let activeDropdown = null;
  let activeOwner = null;

  function closeActiveDropdown() {
    if (activeDropdown) {
      activeDropdown.style.display = 'none';
      activeDropdown = null;
      activeOwner = null;
    }
  }

  function isPartSelect(sel) {
    if (!sel || sel.tagName !== 'SELECT' || sel.dataset.psBound === '1') return false;
    const id = (sel.id || '').toLowerCase();
    const name = (sel.name || '').toLowerCase();
    const cls = (sel.className || '').toLowerCase();
    if (id.includes('part') || name.includes('part') || cls.includes('part')) return true;
    const firstOpt = sel.options && sel.options[0] ? (sel.options[0].textContent || '') : '';
    return /выберите запчасть|со склада/i.test(firstOpt);
  }

  function buildOptionsList(sel) {
    const items = [];
    Array.from(sel.options).forEach(opt => {
      if (!opt.value) return;
      const label = (opt.textContent || '').trim();
      items.push({
        value: opt.value,
        label: label,
        search: label.toLowerCase(),
      });
    });
    return items;
  }

  function enhancePartSelect(sel) {
    if (!isPartSelect(sel)) return;
    sel.dataset.psBound = '1';

    const wrap = document.createElement('div');
    wrap.className = 'ps-wrap';

    const row = document.createElement('div');
    row.className = 'ps-input-row';

    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'ps-input';
    input.autocomplete = 'off';
    input.placeholder = '🔍 Поиск запчасти (название, артикул, ГЗ-...)';

    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'ps-clear';
    clearBtn.title = 'Очистить выбор';
    clearBtn.textContent = '×';

    const dropdown = document.createElement('div');
    dropdown.className = 'ps-dropdown';
    document.body.appendChild(dropdown);

    row.appendChild(input);
    row.appendChild(clearBtn);
    wrap.appendChild(row);

    sel.parentNode.insertBefore(wrap, sel);
    sel.style.display = 'none';
    wrap.appendChild(sel);

    function syncFromSelect() {
      const chosen = sel.options[sel.selectedIndex];
      if (chosen && chosen.value) {
        input.value = chosen.textContent.trim();
        clearBtn.style.display = 'block';
      } else {
        input.value = '';
        clearBtn.style.display = 'none';
      }
    }
    syncFromSelect();

    let highlightedIdx = -1;
    let currentMatches = [];

    function positionDropdown() {
      const rect = input.getBoundingClientRect();
      dropdown.style.left = rect.left + 'px';
      dropdown.style.top = (rect.bottom + 4) + 'px';
      dropdown.style.width = Math.max(rect.width, 320) + 'px';
    }

    function renderDropdown(query) {
      const all = buildOptionsList(sel);
      const tokens = (query || '').toLowerCase().trim().split(/\s+/).filter(Boolean);
      currentMatches = tokens.length
        ? all.filter(it => tokens.every(t => it.search.includes(t)))
        : all;

      dropdown.innerHTML = '';
      highlightedIdx = -1;

      if (!currentMatches.length) {
        dropdown.innerHTML = '<div class="ps-empty">Ничего не найдено</div>';
      } else {
        currentMatches.slice(0, 60).forEach((it, idx) => {
          const div = document.createElement('div');
          div.className = 'ps-item' + (it.value === sel.value ? ' active' : '');
          div.textContent = it.label;
          div.addEventListener('mousedown', (e) => {
            e.preventDefault();
            selectItem(it);
          });
          dropdown.appendChild(div);
        });
      }

      positionDropdown();
      dropdown.style.display = 'block';
      activeDropdown = dropdown;
      activeOwner = wrap;
    }

    function selectItem(it) {
      sel.value = it.value;
      input.value = it.label;
      clearBtn.style.display = 'block';
      closeActiveDropdown();
      sel.dispatchEvent(new Event('change', { bubbles: true }));
    }

    clearBtn.addEventListener('click', () => {
      sel.value = '';
      input.value = '';
      clearBtn.style.display = 'none';
      sel.dispatchEvent(new Event('change', { bubbles: true }));
      input.focus();
      renderDropdown('');
    });

    input.addEventListener('focus', () => {
      const chosen = sel.options[sel.selectedIndex];
      const q = (chosen && chosen.value && input.value.trim() === chosen.textContent.trim()) ? '' : input.value;
      if (q === '') input.select();
      renderDropdown(q);
    });

    input.addEventListener('input', () => {
      clearBtn.style.display = input.value ? 'block' : 'none';
      renderDropdown(input.value);
    });

    input.addEventListener('keydown', (e) => {
      const rows = dropdown.querySelectorAll('.ps-item');
      if (!rows.length || dropdown.style.display === 'none') return;
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        highlightedIdx = Math.min(highlightedIdx + 1, rows.length - 1);
        rows.forEach((r, i) => r.classList.toggle('active', i === highlightedIdx));
        rows[highlightedIdx].scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        highlightedIdx = Math.max(highlightedIdx - 1, 0);
        rows.forEach((r, i) => r.classList.toggle('active', i === highlightedIdx));
        rows[highlightedIdx].scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'Enter' && highlightedIdx >= 0 && currentMatches[highlightedIdx]) {
        e.preventDefault();
        selectItem(currentMatches[highlightedIdx]);
      } else if (e.key === 'Escape') {
        closeActiveDropdown();
      }
    });

    input.addEventListener('blur', () => {
      setTimeout(() => {
        if (activeOwner === wrap) closeActiveDropdown();
        syncFromSelect();
      }, 150);
    });

    // Отслеживаем программное изменение select (например, при открытии редактирования ЗН)
    const obs = new MutationObserver(syncFromSelect);
    obs.observe(sel, { childList: true, attributes: true, attributeFilter: ['value'] });
    const origDesc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
    if (origDesc && origDesc.set) {
      Object.defineProperty(sel, 'value', {
        get() { return origDesc.get.call(this); },
        set(v) {
          origDesc.set.call(this, v);
          syncFromSelect();
        },
      });
    }
  }

  function scanAllPartSelects(root) {
    (root || document).querySelectorAll('select').forEach(enhancePartSelect);
  }

  document.addEventListener('click', (e) => {
    if (activeOwner && !activeOwner.contains(e.target) && activeDropdown && !activeDropdown.contains(e.target)) {
      closeActiveDropdown();
    }
  });
  window.addEventListener('scroll', closeActiveDropdown, true);
  window.addEventListener('resize', closeActiveDropdown);

  function boot() {
    scanAllPartSelects(document);
    const bodyObs = new MutationObserver((mutations) => {
      for (const m of mutations) {
        m.addedNodes.forEach(node => {
          if (node.nodeType === 1) {
            if (node.tagName === 'SELECT') enhancePartSelect(node);
            else scanAllPartSelects(node);
          }
        });
      }
    });
    bodyObs.observe(document.body, { childList: true, subtree: true });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
</script>"""

# Добавляем поиск запчастей в warehouse.html
if 'id="part-search-css"' in wh_text:
    wh_text = re.sub(
        r'<!-- ЖИВОЙ ПОИСК ПО ЗАПЧАСТЯМ.*?</script>',
        lambda _: PART_SEARCH_WIDGET,
        wh_text,
        count=1,
        flags=re.DOTALL,
    )
else:
    wh_text = wh_text.replace("{% endblock %}", "\n" + PART_SEARCH_WIDGET + "\n{% endblock %}", 1)

WAREHOUSE_HTML.write_text(wh_text, encoding="utf-8")
print("[OK] Обновлён app/templates/warehouse.html (сворачиваемый журнал + поиск запчастей)")

# Добавляем поиск запчастей в orders.html
backup(ORDERS_HTML)
ord_text = ORDERS_HTML.read_text(encoding="utf-8")
if 'id="part-search-css"' in ord_text:
    ord_text = re.sub(
        r'<!-- ЖИВОЙ ПОИСК ПО ЗАПЧАСТЯМ.*?</script>',
        lambda _: PART_SEARCH_WIDGET,
        ord_text,
        count=1,
        flags=re.DOTALL,
    )
else:
    ord_text = ord_text.replace("{% endblock %}", "\n" + PART_SEARCH_WIDGET + "\n{% endblock %}", 1)

ORDERS_HTML.write_text(ord_text, encoding="utf-8")
print("[OK] Обновлён app/templates/orders.html (живой поиск запчастей в заказ-нарядах)")
print("\nГотово! Обновите страницу в CRM (F5).")