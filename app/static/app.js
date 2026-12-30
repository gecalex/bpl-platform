/* БПЛ: клиентские улучшения без внешних библиотек. */
(function () {
  'use strict';

  // Подтверждение опасных действий.
  document.querySelectorAll('form[data-confirm]').forEach(function (form) {
    form.addEventListener('submit', function (ev) {
      if (!window.confirm(form.getAttribute('data-confirm'))) ev.preventDefault();
    });
  });

  // Копирование ID/ссылок.
  document.querySelectorAll('[data-copy]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var text = btn.getAttribute('data-copy');
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(function () {
        var old = btn.textContent; btn.textContent = 'Скопировано'; setTimeout(function () { btn.textContent = old; }, 1200);
      });
    });
  });

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function idsHtml(item) {
    var bits = [];
    if (item.vin) bits.push('VIN: ' + esc(item.vin));
    if (item.factory_no) bits.push('Заводской №: ' + esc(item.factory_no));
    if (item.plate) bits.push('Госномер: ' + esc(item.plate));
    return bits.length ? '<div class="small mono card-ids"><span>' + bits.join('</span><span>') + '</span></div>' : '';
  }

  function cardHtml(item) {
    var photo = item.photo_url ? '<img src="' + esc(item.photo_url) + '" alt="" loading="lazy" style="width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:8px;margin-bottom:.5rem">' : '';
    return '<a class="list-card" href="' + esc(item.url) + '">' + photo +
      '<div class="meta"><span>' + esc(item.region_name || 'Регион не указан') + '</span><span>' + esc(item.category || '') + '</span></div>' +
      '<h3>' + esc(item.title) + '</h3>' +
      '<div class="small muted">' + esc([item.brand, item.model, item.year].filter(Boolean).join(' ')) + '</div>' +
      idsHtml(item) +
      (item.reward_terms ? '<p class="small" style="margin:.45rem 0 0"><b>Вознаграждение:</b> ' + esc(item.reward_terms) + '</p>' : '') +
      '</a>';
  }

  // -------------------------------------------------------------------------
  // Каталог: фильтры, пагинация и синхронизация с URL (F5 сохраняет фильтры).
  // -------------------------------------------------------------------------
  var filters = document.getElementById('catalog-filters');
  var results = document.getElementById('catalog-results');
  var countEl = document.getElementById('catalog-count');
  var pager = document.getElementById('catalog-pager');
  var state = { page: 1, pages: 1, loading: false };

  function catalogQuery(page) {
    var params = new URLSearchParams();
    if (filters) {
      var fd = new FormData(filters);
      ['q', 'region', 'category'].forEach(function (k) {
        var v = (fd.get(k) || '').toString().trim();
        if (v) params.set(k, v);
      });
    }
    if (page && page > 1) params.set('page', String(page));
    return params;
  }

  function catalogUrl(page) {
    var qs = catalogQuery(page).toString();
    return '/catalog' + (qs ? '?' + qs : '');
  }

  function bindPagerLink(a, page) {
    a.addEventListener('click', function (ev) {
      if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey || ev.button !== 0) return;
      ev.preventDefault();
      load(page);
    });
  }

  function renderPager(data) {
    if (!pager) return;
    pager.innerHTML = '';
    if (data.pages <= 1) return;
    function link(label, page, cls) {
      var a = document.createElement('a');
      a.className = 'btn btn-sm' + (cls ? ' ' + cls : '');
      a.href = catalogUrl(page);
      a.setAttribute('data-page', String(page));
      a.textContent = label;
      bindPagerLink(a, page);
      return a;
    }
    if (data.page > 1) pager.appendChild(link('← Назад', data.page - 1));
    for (var p = 1; p <= data.pages; p++) {
      var a = link(String(p), p, p === data.page ? 'btn-primary' : '');
      if (p === data.page) a.setAttribute('aria-current', 'page');
      pager.appendChild(a);
    }
    if (data.page < data.pages) pager.appendChild(link('Вперёд →', data.page + 1));
    var label = document.createElement('span');
    label.className = 'small muted';
    label.textContent = 'Страница ' + data.page + ' из ' + data.pages;
    pager.appendChild(label);
  }

  function load(page) {
    if (!filters || !results || state.loading) return;
    state.loading = true;
    var safePage = page || 1;
    var apiParams = catalogQuery(safePage);
    if (!apiParams.has('page')) apiParams.set('page', '1');
    apiParams.set('per_page', '12');
    results.setAttribute('aria-busy', 'true');
    fetch('/api/listings?' + apiParams.toString(), { headers: { 'Accept': 'application/json' } })
      .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .then(function (data) {
        state.page = data.page; state.pages = data.pages;
        if (!data.items.length) {
          results.innerHTML = '<div class="empty">Ничего не найдено. Попробуйте изменить фильтры.</div>';
        } else {
          results.innerHTML = '<div class="grid grid-3">' + data.items.map(cardHtml).join('') + '</div>';
        }
        if (countEl) countEl.textContent = 'Найдено объявлений: ' + data.total;
        renderPager(data);
        if (window.history && window.history.replaceState) {
          window.history.replaceState(null, '', catalogUrl(data.page));
        }
      })
      .catch(function (err) {
        results.innerHTML = '<div class="alert alert-danger">Не удалось загрузить объявления: ' + esc(err.message) + '. Обновите страницу.</div>';
      })
      .finally(function () {
        state.loading = false;
        results.removeAttribute('aria-busy');
      });
  }

  if (filters && results) {
    if (pager) {
      pager.querySelectorAll('a[data-page]').forEach(function (a) {
        bindPagerLink(a, parseInt(a.getAttribute('data-page'), 10) || 1);
      });
    }
    var timer = null;
    filters.addEventListener('submit', function (ev) { ev.preventDefault(); load(1); });
    filters.querySelectorAll('select').forEach(function (el) { el.addEventListener('change', function () { load(1); }); });
    var qInput = filters.querySelector('input[name=q]');
    if (qInput) qInput.addEventListener('input', function () {
      clearTimeout(timer); timer = setTimeout(function () { load(1); }, 350);
    });
    var resetBtn = filters.querySelector('[data-reset]');
    if (resetBtn) resetBtn.addEventListener('click', function (ev) {
      ev.preventDefault();
      filters.reset();
      if (qInput) qInput.value = '';
      filters.querySelectorAll('select').forEach(function (s) { s.value = ''; });
      load(1);
    });
  }

  // -------------------------------------------------------------------------
  // Карта: контур России + центры регионов; фильтры q/category/region без
  // перезагрузки и перерисовка SVG. Контур (map.html #map-outline-data)
  // посчитан той же проекцией x(lon)/y(lat) под viewBox 760x420.
  // -------------------------------------------------------------------------
  var mapRoot = document.getElementById('map-root');
  var mapSide = document.getElementById('map-side');
  var mapFilters = document.getElementById('map-filters');
  var mapCount = document.getElementById('map-count');

  if (mapRoot && mapSide) {
    (function () {
      var W = 760, H = 420;
      var outlineNode = document.getElementById('map-outline-data');
      var outlinePath = outlineNode ? outlineNode.querySelector('path') : null;
      var OUTLINE_D = outlinePath ? outlinePath.getAttribute('d') : '';
      var mapState = { selectedSlug: '', seq: 0, timer: null };

      // Равноугольная проекция с cos(60°) по долготе; долготы к востоку от
      // 180° (Чукотка) сдвинуты на +360 — та же система, что у контура.
      function x(lon) { return 23.1 + (lon - 19) * 4.15; }
      function y(lat) { return 39.85 + (82 - lat) * 8.3; }

      function filterValue(name) {
        if (!mapFilters) return '';
        var el = mapFilters.querySelector('[name="' + name + '"]');
        return el ? String(el.value || '').trim() : '';
      }

      function catalogLink(reg) {
        var params = new URLSearchParams();
        params.set('region', reg.slug);
        var qv = filterValue('q');
        var cv = filterValue('category');
        if (qv) params.set('q', qv);
        if (cv) params.set('category', cv);
        return '/catalog?' + params.toString();
      }

      function showRegion(reg) {
        mapState.selectedSlug = reg.slug;
        mapSide.innerHTML = '<h2>' + esc(reg.name) + '</h2>' +
          '<p class="small muted">Объявлений в регионе: ' + reg.count + '</p>' +
          (reg.items.length ? reg.items.map(function (it) {
            return '<p><a href="' + esc(it.url) + '"><b>' + esc(it.title) + '</b></a><br><span class="small muted">' +
              esc([it.brand, it.model, it.year].filter(Boolean).join(' ')) + '</span>' + idsHtml(it) + '</p>';
          }).join('') : '<div class="empty">В этом регионе пока нет опубликованных объявлений.</div>') +
          (reg.count > reg.items.length ? '<p class="small"><a href="' + esc(catalogLink(reg)) + '">Показать все объявления региона →</a></p>' : '');
      }

      // Разводит слипшиеся точки (город и область с почти одинаковым центром):
      // меньший круг отодвигается от большего, пока зазоры не станут >= 4px.
      function spreadDots(points) {
        var placed = [];
        points.slice().sort(function (a, b) { return b.r - a.r; }).forEach(function (p) {
          for (var pass = 0; pass < 8; pass++) {
            var moved = false;
            for (var i = 0; i < placed.length; i++) {
              var q = placed[i];
              var dx = p.px - q.px, dy = p.py - q.py;
              var dist = Math.sqrt(dx * dx + dy * dy);
              var min = p.r + q.r + 4;
              if (dist >= min) continue;
              if (dist < 0.01) {
                var ang = (placed.length + 1) * 1.9;
                dx = Math.cos(ang); dy = Math.sin(ang); dist = 1;
              }
              var push = min - dist;
              p.px += dx / dist * push;
              p.py += dy / dist * push;
              moved = true;
            }
            if (!moved) break;
          }
          p.px = Math.max(12, Math.min(W - 12, p.px));
          p.py = Math.max(12, Math.min(H - 12, p.py));
          placed.push(p);
        });
      }

      function render(regions, total) {
        if (mapCount) mapCount.textContent = 'Найдено объявлений: ' + total;
        if (!regions.length) {
          mapRoot.innerHTML = '<div class="empty">Пока нет данных для карты.</div>';
          return;
        }
        var selected = filterValue('region') || mapState.selectedSlug;
        if (!regions.some(function (r) { return r.slug === selected; })) selected = '';
        var maxCount = Math.max.apply(null, regions.map(function (r) { return r.count; }).concat([1]));
        var points = [];
        regions.forEach(function (reg) {
          var flat = Number(reg.lat), flon = Number(reg.lon);
          if (!isFinite(flat) || !isFinite(flon)) { return; }
          points.push({
            reg: reg,
            px: x(flon),
            py: y(flat),
            r: reg.count ? 7 + 6 * Math.sqrt(reg.count / maxCount) : 5.5
          });
        });
        spreadDots(points);
        var svg = '<svg class="map-svg" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="Карта регионов России">';
        if (OUTLINE_D) {
          svg += '<path class="map-outline" d="' + OUTLINE_D + '"></path>';
        } else {
          svg += '<rect x="0" y="0" width="' + W + '" height="' + H + '" fill="#f9f6ee"></rect>';
        }
        points.forEach(function (p) {
          var reg = p.reg;
          var cls = 'map-dot' + (reg.count ? '' : ' zero') + (selected && selected === reg.slug ? ' active' : '');
          svg += '<g tabindex="0" role="button" aria-label="' + esc(reg.name) + ': ' + reg.count + ' объявлений" data-slug="' + esc(reg.slug) + '">' +
            '<title>' + esc(reg.name) + ': ' + reg.count + ' объявлений</title>' +
            '<circle class="' + cls + '" cx="' + p.px.toFixed(1) + '" cy="' + p.py.toFixed(1) + '" r="' + p.r.toFixed(1) + '"></circle>' +
            (reg.count ? '<text class="map-count" x="' + p.px.toFixed(1) + '" y="' + (p.py + 3.5).toFixed(1) + '" text-anchor="middle">' + reg.count + '</text>' : '') +
            '</g>';
        });
        svg += '</svg>';
        var buttons = regions.map(function (reg) {
          return '<button type="button" class="btn btn-sm" data-slug="' + esc(reg.slug) + '">' + esc(reg.name) + ' · ' + reg.count + '</button>';
        }).join(' ');
        mapRoot.innerHTML = svg + '<div class="row mt-1" data-map-legend>' + buttons + '</div>';

        function pick(slug) {
          var reg = regions.filter(function (r) { return r.slug === slug; })[0];
          if (!reg) return;
          mapState.selectedSlug = reg.slug;
          var regionSel = mapFilters ? mapFilters.querySelector('select[name=region]') : null;
          if (regionSel && regionSel.value !== reg.slug) {
            regionSel.value = reg.slug;
            fetchMap();
          } else {
            showRegion(reg);
          }
        }
        mapRoot.querySelectorAll('[data-slug]').forEach(function (el) {
          el.addEventListener('click', function () { pick(el.getAttribute('data-slug')); });
          el.addEventListener('keydown', function (ev) {
            if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); pick(el.getAttribute('data-slug')); }
          });
        });
        var preferred = selected;
        var first = regions.filter(function (r) { return r.slug === preferred; })[0] ||
          regions.filter(function (r) { return r.count > 0; })[0] || regions[0];
        if (first) showRegion(first);
      }

      function fetchMap() {
        var params = new URLSearchParams();
        ['q', 'category', 'region'].forEach(function (k) {
          var v = filterValue(k);
          if (v) params.set(k, v);
        });
        var seq = ++mapState.seq;
        fetch('/api/map' + (params.toString() ? '?' + params.toString() : ''), { headers: { 'Accept': 'application/json' } })
          .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
          .then(function (data) {
            if (seq !== mapState.seq) return;
            render(data.regions || [], data.total || 0);
          })
          .catch(function (err) {
            if (seq !== mapState.seq) return;
            mapRoot.innerHTML = '<div class="alert alert-danger">Не удалось загрузить карту: ' + esc(err.message) + '</div>';
          });
      }

      if (mapFilters) {
        mapFilters.addEventListener('submit', function (ev) { ev.preventDefault(); fetchMap(); });
        mapFilters.querySelectorAll('select').forEach(function (el) {
          el.addEventListener('change', function () { fetchMap(); });
        });
        var mq = mapFilters.querySelector('input[name=q]');
        if (mq) mq.addEventListener('input', function () {
          clearTimeout(mapState.timer);
          mapState.timer = setTimeout(fetchMap, 350);
        });
        var mapReset = mapFilters.querySelector('[data-map-reset]');
        if (mapReset) mapReset.addEventListener('click', function (ev) {
          ev.preventDefault();
          mapFilters.reset();
          if (mq) mq.value = '';
          mapFilters.querySelectorAll('select').forEach(function (s) { s.value = ''; });
          mapState.selectedSlug = '';
          fetchMap();
        });
      }
      fetchMap();
    })();
  }
})();
