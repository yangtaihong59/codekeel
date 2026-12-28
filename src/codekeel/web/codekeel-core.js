/* CodeKeel (龙骨) Zero-Build Shared Frontend Core: window.CodeKeelUI.mount(rootEl, adapter) */
'use strict';

(function (global) {
  function escHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function qs(params) {
    const sp = new URLSearchParams();
    for (const [k, v] of Object.entries(params || {})) {
      if (v !== undefined && v !== null && v !== '') {
        sp.set(k, String(v));
      }
    }
    const s = sp.toString();
    return s ? '?' + s : '';
  }

  function defaultFetchJson(apiBase) {
    return async function (path) {
      const res = await fetch(apiBase + path, { headers: { Accept: 'application/json' } });
      const data = await res.json().catch(() => ({ ok: false, error: 'Invalid JSON response' }));
      if (!res.ok && data.ok !== false) {
        return { ok: false, status: res.status, error: data.error || res.statusText };
      }
      return data;
    };
  }

  // Same drawing as docs/brand/mark.svg; the trunk follows the theme accent.
  const BRAND_MARK =
    '<svg class="ck-brand-mark" viewBox="0 0 64 64" aria-hidden="true">' +
    '<path fill="none" stroke="currentColor" stroke-width="6.5" stroke-linejoin="round" d="M49 12L28 32L49 52"/>' +
    '<g fill="currentColor"><circle cx="28" cy="32" r="5"/><circle cx="49" cy="12" r="7.5"/><circle cx="49" cy="52" r="7.5"/></g>' +
    '<rect fill="var(--ck-accent)" x="9" y="4.5" width="9" height="55" rx="4.5"/>' +
    '</svg>';

  const VIEWS = ['tree', 'graph', 'matrix'];
  const asView = (v) => (VIEWS.includes(v) ? v : 'graph');

  function mount(rootEl, adapter) {
    const opts = adapter || {};
    const apiBase = typeof opts.apiBase === 'string' ? opts.apiBase : '/api/codekeel';
    const fetchJson = typeof opts.fetchJson === 'function' ? opts.fetchJson : defaultFetchJson(apiBase);

    const state = {
      repo: opts.initialRepo || '',
      repos: [],
      view: asView(opts.initialView),
      theme: opts.theme || 'obsidian-dark',
      level: typeof opts.initialLevel === 'number' ? opts.initialLevel : null, // null：由后端选择入口层级
      scope: opts.initialScope || null,
      selectedNode: opts.initialNode || null,
      expanded: new Set(),
      treeChildren: new Map(),
      treeRoots: [],
      graphData: null,
      cardData: null,
      checkData: null,
      adviceData: null,
      drilldownData: null,
      selectedEdgeKey: null,
      zoom: 1,
      panX: 24,
      panY: 24,
      showAll: false,
      showSupport: false,
      layoutEngine: typeof global.ELK === 'function' ? 'elk' : 'compact',
      layoutRenderToken: 0,
      mfasHighlight: null,
      splitSuggestions: new Map(),
      layout: null,
      destroyed: false,
    };

    function notifyState() {
      if (typeof opts.onStateChange === 'function') {
        opts.onStateChange({
          repo: state.repo,
          view: state.view,
          level: state.level,
          scope: state.scope,
          selectedNode: state.selectedNode,
        });
      }
    }

    rootEl.innerHTML = '';
    const container = document.createElement('div');
    container.className = 'ck-root';
    container.dataset.theme = state.theme;
    container.innerHTML = [
      '<div class="ck-toolbar">',
      '  <span class="ck-brand">' + BRAND_MARK + 'CodeKeel 龙骨</span>',
      opts.hideRepoPicker
        ? ''
        : '  <select class="ck-select ck-repo-select" aria-label="选择仓库"></select>',
      '  <div class="ck-seg" role="group" aria-label="视图切换">',
      '    <button type="button" class="ck-btn ck-view-btn" data-view="graph">连接图</button>',
      '    <button type="button" class="ck-btn ck-view-btn" data-view="matrix">依赖矩阵</button>',
      '    <button type="button" class="ck-btn ck-view-btn" data-view="tree">目录树</button>',
      '  </div>',
      '  <input type="search" class="ck-input ck-search-input" placeholder="orient: 函数名 / 路径 / 概念…" aria-label="orient 搜索">',
      '  <button type="button" class="ck-btn ck-search-btn">定位</button>',
      opts.showThemePicker
        ? '  <select class="ck-select ck-theme-select" aria-label="主题">' +
          '    <option value="obsidian-dark">Obsidian Dark</option>' +
          '    <option value="graphite-dark">Graphite Dark</option>' +
          '    <option value="orbital-light">Orbital Light</option>' +
          '  </select>'
        : '',
      '  <button type="button" class="ck-status-pill ck-check-pill" title="查看 K1-K8 检查结果">检查中…</button>',
      '  <button type="button" class="ck-status-pill ck-advice-pill" title="架构防腐建议 (A1–A8)：防耦合下界（MFAS/Code Maat/LCOM4）与反过度抽象上界（A1/A6–A8）；只供参考">架构防腐建议…</button>',
      '</div>',
      '<div class="ck-body">',
      '  <section class="ck-main-pane">',
      '    <div class="ck-subbar">',
      '      <div class="ck-breadcrumbs"></div>',
      '      <div class="ck-graph-controls" hidden>',
      '        <select class="ck-select ck-layout-select" aria-label="布局引擎" title="选择图形布局引擎">',
      '          <option value="elk">ELK 正交</option>',
      '          <option value="compact">紧凑分层</option>',
      '        </select>',
      '        <label class="ck-check"><input type="checkbox" class="ck-show-support"> 测试与工具</label>',
      '        <label class="ck-check"><input type="checkbox" class="ck-show-all"> 全部连接</label>',
      '        <button type="button" class="ck-btn ck-zoom-out" title="缩小">−</button>',
      '        <button type="button" class="ck-btn ck-zoom-reset" title="适应窗口">100%</button>',
      '        <button type="button" class="ck-btn ck-zoom-in" title="放大">+</button>',
      '      </div>',
      '    </div>',
      '    <div class="ck-tree-scroll"></div>',
      '    <div class="ck-graph-wrap" hidden></div>',
      '    <div class="ck-graph-legend" hidden></div>',
      '    <div class="ck-drilldown-panel" hidden></div>',
      '  </section>',
      '  <aside class="ck-card-pane" aria-label="节点详情卡片"></aside>',
      '</div>',
    ].join('\n');
    rootEl.appendChild(container);

    const repoSelect = container.querySelector('.ck-repo-select');
    const themeSelect = container.querySelector('.ck-theme-select');
    const searchInput = container.querySelector('.ck-search-input');
    const searchBtn = container.querySelector('.ck-search-btn');
    const checkPill = container.querySelector('.ck-check-pill');
    const advicePill = container.querySelector('.ck-advice-pill');
    const breadcrumbsEl = container.querySelector('.ck-breadcrumbs');
    const graphControlsEl = container.querySelector('.ck-graph-controls');
    const treeScrollEl = container.querySelector('.ck-tree-scroll');
    const graphWrapEl = container.querySelector('.ck-graph-wrap');
    const legendEl = container.querySelector('.ck-graph-legend');
    const showAllEl = container.querySelector('.ck-show-all');
    const showSupportEl = container.querySelector('.ck-show-support');
    const layoutSelectEl = container.querySelector('.ck-layout-select');
    const drilldownEl = container.querySelector('.ck-drilldown-panel');
    const cardPaneEl = container.querySelector('.ck-card-pane');

    if (layoutSelectEl) {
      layoutSelectEl.value = state.layoutEngine;
      layoutSelectEl.addEventListener('change', () => {
        state.layoutEngine = layoutSelectEl.value;
        void renderGraph();
      });
    }

    if (themeSelect) {
      themeSelect.value = state.theme;
      themeSelect.addEventListener('change', () => {
        state.theme = themeSelect.value;
        container.dataset.theme = state.theme;
      });
    }

    function updateViewButtons() {
      for (const btn of container.querySelectorAll('.ck-view-btn')) {
        btn.classList.toggle('is-active', btn.dataset.view === state.view);
      }
      const isGraph = state.view !== 'tree';
      container.dataset.view = state.view;
      treeScrollEl.hidden = isGraph;
      graphWrapEl.hidden = !isGraph;
      graphControlsEl.hidden = !isGraph;
      legendEl.hidden = !isGraph;
      if (!isGraph) {
        drilldownEl.hidden = true;
      }
    }

    // ------------------------------------------------------------------
    // Data Loaders
    // ------------------------------------------------------------------
    async function loadRepos() {
      const data = await fetchJson('/repos');
      if (state.destroyed) return;
      if (!data.ok) {
        cardPaneEl.innerHTML = `<div class="ck-empty">${escHtml(data.error || '无法加载仓库列表')}</div>`;
        return;
      }
      state.repos = data.repos || [];
      if (!state.repo) {
        if (data.default_repo) {
          state.repo = data.default_repo;
        } else if (state.repos.length === 1) {
          state.repo = state.repos[0].name;
        }
      }
      if (repoSelect) {
        repoSelect.innerHTML = state.repos
          .map((r) => `<option value="${escHtml(r.name)}">${escHtml(r.name)}</option>`)
          .join('');
        if (!state.repo && state.repos.length > 1) {
          repoSelect.insertAdjacentHTML('afterbegin', '<option value="">-- 请选择仓库 --</option>');
        }
        repoSelect.value = state.repo;
      }
      if (typeof opts.onReposLoaded === 'function') {
        opts.onReposLoaded(state.repos, state.repo);
      }
      if (!state.repo && state.repos.length > 1) {
        const listHtml = state.repos
          .map((r) => `<button type="button" class="ck-btn ck-pick-repo" data-repo="${escHtml(r.name)}">${escHtml(r.name)}</button>`)
          .join(' ');
        treeScrollEl.innerHTML = `<div class="ck-empty">未配置 default_repo，请为当前窗口选择一个仓库：<div style="margin-top:10px;display:flex;gap:8px;justify-content:center;flex-wrap:wrap">${listHtml}</div></div>`;
        cardPaneEl.innerHTML = '<div class="ck-empty">选择仓库后查看架构卡片。</div>';
        return;
      }
      if (state.repo) {
        await refreshRepo();
      } else {
        treeScrollEl.innerHTML = '<div class="ck-empty">尚未登记任何仓库。</div>';
      }
    }

    async function refreshRepo() {
      treeScrollEl.innerHTML = '<div class="ck-empty">正在载入目录…</div>';
      graphWrapEl.innerHTML = '<div class="ck-empty">正在载入连接图…</div>';
      state.expanded.clear();
      state.treeChildren.clear();
      state.drilldownData = null;
      state.selectedEdgeKey = null;
      drilldownEl.hidden = true;
      notifyState();
      void loadAdvice(); // 要读 Git 历史，比其余几项慢，不让卡片等它
      await Promise.all([loadTreeRoot(), loadGraph(state.level, state.scope), loadCheckSummary()]);
      if (state.selectedNode) {
        await loadCard({ node: state.selectedNode });
      } else {
        await loadCard({ level: 0 });
      }
    }

    async function loadCheckSummary() {
      const data = await fetchJson('/check' + qs({ repo: state.repo }));
      if (state.destroyed) return;
      state.checkData = data;
      const errs = (data.summary && data.summary.errors) || 0;
      const warns = (data.summary && data.summary.warnings) || 0;
      checkPill.classList.toggle('is-ok', errs === 0);
      checkPill.classList.toggle('is-err', errs > 0);
      const idle = new Set((data.inactive_rules || []).filter((g) => g.status === 'inactive').map((g) => g.rule)).size;
      const note = idle ? ` · ${idle} 条规则未生效` : '';
      checkPill.textContent = (errs > 0 ? `检查：${errs} 错误 / ${warns} 警告` : `检查：未发现新增错误`) + note;
    }

    async function loadAdvice() {
      state.adviceData = null;
      state.mfasHighlight = null;
      state.splitSuggestions.clear();
      advicePill.textContent = '架构防腐建议…';
      const repo = state.repo;
      const data = await fetchJson('/advise' + qs({ repo }));
      if (state.destroyed || repo !== state.repo) return;
      state.adviceData = data;
      advicePill.textContent = data.ok ? `架构防腐建议：${data.advice.length} 条` : '架构防腐建议：读取失败';
    }

    async function loadTreeRoot() {
      const data = await fetchJson('/tree' + qs({ repo: state.repo }));
      if (state.destroyed) return;
      if (!data.ok) {
        treeScrollEl.innerHTML = `<div class="ck-empty">${escHtml(data.error || '树加载失败')}</div>`;
        return;
      }
      state.treeRoots = data.items || [];
      for (const zone of state.treeRoots) {
        state.expanded.add(zone.id);
        state.treeChildren.set(zone.id, zone.children || []);
      }
      renderTree();
    }

    async function toggleTreeNode(nodeId) {
      if (state.expanded.has(nodeId)) {
        state.expanded.delete(nodeId);
        renderTree();
        return;
      }
      state.expanded.add(nodeId);
      if (!state.treeChildren.has(nodeId)) {
        const data = await fetchJson('/tree' + qs({ repo: state.repo, parent: nodeId }));
        if (state.destroyed) return;
        if (data.ok) {
          state.treeChildren.set(nodeId, data.items || []);
        }
      }
      renderTree();
    }

    async function loadGraph(level, scope) {
      state.level = level;
      state.scope = scope || null;
      state.drilldownData = null;
      state.selectedEdgeKey = null;
      drilldownEl.hidden = true;
      const data = await fetchJson('/graph' + qs({ repo: state.repo, level: state.level, scope: state.scope }));
      if (state.destroyed) return;
      state.graphData = data;
      if (data.ok) {
        state.level = data.level;
        state.scope = data.scope || null;
      }
      renderBreadcrumbs();
      renderGraph();
      notifyState();
    }

    async function loadCard(params) {
      const data = await fetchJson('/card' + qs({ repo: state.repo, ...params }));
      if (state.destroyed) return;
      state.cardData = data;
      if (data.ok && data.data && data.data.id) {
        state.selectedNode = data.data.id;
      }
      renderCard();
      renderTree();
      applyFocus(null);
      notifyState();
    }

    async function loadEdgeDrilldown(edge) {
      state.selectedEdgeKey = `${edge.src}=>${edge.dst}`;
      applyFocus(null);
      const data = await fetchJson(
        '/edge-drilldown' +
          qs({
            repo: state.repo,
            src: edge.src,
            dst: edge.dst,
            from_level: state.level,
          })
      );
      if (state.destroyed) return;
      state.drilldownData = data;
      renderDrilldown();
    }

    // ------------------------------------------------------------------
    // Renderers: Breadcrumbs, Collapsible Tree, Layered SVG Graph, Card
    // ------------------------------------------------------------------
    function renderBreadcrumbs() {
      const crumbs = (state.graphData && state.graphData.breadcrumbs) || [{ id: null, level: 0, label: '系统 (L0)' }];
      const html = crumbs
        .map((c, idx) => {
          const isLast = idx === crumbs.length - 1;
          const targetLevel = c.id === null ? '' : Math.min(3, c.level + 1);
          return (
            `<button type="button" class="ck-crumb ${isLast ? 'is-current' : ''}" ` +
            `data-crumb-level="${targetLevel}" data-crumb-scope="${escHtml(c.id || '')}">${escHtml(c.label)}</button>`
          );
        })
        .join('<span style="color:var(--ck-muted)">/</span>');
      const levelSwitch = state.scope
        ? `<span class="ck-badge">${escHtml(['大区', '子系统', '文件', '函数与类'][state.level] || '')}</span>`
        : '<span class="ck-seg ck-seg-small" role="group" aria-label="展示层级">' +
          ['大区', '子系统']
            .map((name, lvl) => `<button type="button" class="ck-btn ck-entry-level ${state.level === lvl ? 'is-active' : ''}" data-entry-level="${lvl}">${name}</button>`)
            .join('') +
          '</span>';
      breadcrumbsEl.innerHTML = html + ' ' + levelSwitch;
    }

    function positionLabel(d) {
      const layer = typeof d.layer === 'number' ? `第 ${d.layer} 层` : '层未指定';
      return `${d.role || '角色未指定'} · ${layer}`;
    }

    function renderTreeNodes(items) {
      if (!items || !items.length) return '';
      return (
        '<ul class="ck-tree-list">' +
        items
          .map((item) => {
            const isOpen = state.expanded.has(item.id);
            const isSelected = state.selectedNode === item.id;
            const toggleChar = item.has_children ? (isOpen ? '▾' : '▸') : '·';
            const badges = [];
            if (item.kind === 'subsystem') badges.push(`<span class="ck-badge">${escHtml(positionLabel(item))}</span>`);
            if (item.is_planned) badges.push('<span class="ck-badge is-planned">待建</span>');
            if (item.issue_count > 0) badges.push(`<span class="ck-badge is-err">${item.issue_count} 问题</span>`);
            const drillBtn =
              item.level < 3
                ? `<button type="button" class="ck-btn ck-tree-focus" data-focus-id="${escHtml(item.id)}" data-focus-level="${item.level + 1}" style="padding:1px 6px;font-size:11px">导图</button>`
                : '';
            const kidsHtml =
              isOpen && state.treeChildren.has(item.id)
                ? `<div class="ck-tree-children">${renderTreeNodes(state.treeChildren.get(item.id))}</div>`
                : '';
            return (
              `<li><div class="ck-tree-row ${isSelected ? 'is-selected' : ''}" data-node-id="${escHtml(item.id)}">` +
              `<button type="button" class="ck-tree-toggle" data-toggle-id="${escHtml(item.id)}" aria-label="展开或折叠">${toggleChar}</button>` +
              `<span class="ck-tree-name" title="${escHtml(item.id)}">${escHtml(item.name)}</span>` +
              badges.join('') +
              `<span class="ck-tree-summary">${escHtml(item.summary)}</span>` +
              drillBtn +
              `</div>${kidsHtml}</li>`
            );
          })
          .join('') +
        '</ul>'
      );
    }

    function renderTree() {
      if (!state.treeRoots.length) {
        treeScrollEl.innerHTML = '<div class="ck-empty">当前仓库无可展示节点。</div>';
        return;
      }
      treeScrollEl.innerHTML = renderTreeNodes(state.treeRoots);
    }

    async function renderGraph() {
      const g = state.graphData;
      legendEl.textContent = '';
      state.layout = null;
      if (!g || !g.ok) {
        graphWrapEl.innerHTML = `<div class="ck-empty">${escHtml((g && g.error) || '暂无导图数据')}</div>`;
        return;
      }
      const inner = (g.nodes || []).filter((n) => !n.is_external);
      // 范围内全是测试时不隐藏，否则会得到一张空图
      const hideSupport = !state.showSupport && !inner.every((n) => n.is_support);
      const nodes = (g.nodes || []).filter((n) => !(hideSupport && n.is_support));
      const shown = new Set(nodes.map((n) => n.id));
      const edges = (g.edges || []).filter((e) => shown.has(e.src) && shown.has(e.dst));
      if (!nodes.length) {
        graphWrapEl.innerHTML = '<div class="ck-empty">当前范围没有可展示的内容。</div>';
        return;
      }
      const token = ++state.layoutRenderToken;
      let lay;
      if (state.view === 'graph' && state.layoutEngine === 'elk' && typeof global.CodeKeelGraph.layoutWithElk === 'function') {
        lay = await global.CodeKeelGraph.layoutWithElk(nodes, edges, { layers: g.layers });
        if (state.destroyed || token !== state.layoutRenderToken) return;
      } else {
        lay = global.CodeKeelGraph.layout(nodes, edges, { layers: g.layers });
      }
      state.layout = lay;
      if (state.view === 'matrix') {
        graphWrapEl.innerHTML = global.CodeKeelGraph.renderMatrix(lay, nodes, edges);
      } else {
        graphWrapEl.innerHTML = global.CodeKeelGraph.renderSvg(lay, nodes, state.selectedNode, state.mfasHighlight);
        fitGraph();
        applyFocus(null);
      }
      renderLegend(lay, (g.nodes || []).length - nodes.length);
    }

    function renderLegend(lay, hiddenNodes) {
      const count = (kind) => lay.edges.filter((r) => r.kind === kind).length;
      const parts = [
        state.view === 'matrix'
          ? '<span>行使用列；正常依赖都在对角线右上方，数字为连接数</span>'
          : '<span><i class="ck-key is-main"></i>上方使用下方</span>',
      ];
      if (count('cycle')) parts.push(`<span class="is-odd"><i class="ck-key is-cycle"></i>互相依赖 ${count('cycle')} 处</span>`);
      if (count('upward')) parts.push(`<span class="is-odd"><i class="ck-key is-upward"></i>内层依赖外层 ${count('upward')} 处</span>`);
      if (state.view === 'graph') {
        if (lay.engine === 'elk') parts.push('<span>布局：ELK 分层正交</span>');
        if (count('implied') && !state.showAll) {
          parts.push(`<span>另有 ${count('implied')} 条连接已收起（两端已有间接路径），选中节点时显示</span>`);
        }
        parts.push('<span><i class="ck-key is-out"></i>它使用的</span><span><i class="ck-key is-in"></i>使用它的</span>');
      }
      if (hiddenNodes > 0) parts.push(`<span>已隐藏 ${hiddenNodes} 个测试或工具节点</span>`);
      legendEl.innerHTML = parts.join('');
    }

    /** 缩放到刚好放下整张图；小图不放大，过大的图保留可读下限，由用户拖动查看。 */
    function fitGraph() {
      const lay = state.layout;
      const box = graphWrapEl.getBoundingClientRect();
      if (!lay || !box.width || !box.height) return;
      const pad = 20;
      const fit = Math.min((box.width - pad * 2) / lay.width, (box.height - pad * 2) / lay.height);
      state.zoom = Math.max(0.55, Math.min(1, fit));
      state.panX = (box.width - lay.width * state.zoom) / 2;
      state.panY = Math.max(pad, (box.height - lay.height * state.zoom) / 2);
      applyViewportTransform();
    }

    function zoomAt(factor, clientX, clientY) {
      const box = graphWrapEl.getBoundingClientRect();
      const x = clientX == null ? box.width / 2 : clientX - box.left;
      const y = clientY == null ? box.height / 2 : clientY - box.top;
      const next = Math.max(0.25, Math.min(2.5, state.zoom * factor));
      state.panX = x - ((x - state.panX) * next) / state.zoom;
      state.panY = y - ((y - state.panY) * next) / state.zoom;
      state.zoom = next;
      applyViewportTransform();
    }

    /** 突出一个节点的上下游；hoverId 为空时回到当前选中项。只改样式，不重画。 */
    function applyFocus(hoverId) {
      const svg = graphWrapEl.querySelector('.ck-svg');
      if (!svg) return;
      svg.classList.toggle('is-all', state.showAll);
      const nodeEls = [...svg.querySelectorAll('.ck-node')];
      const has = (id) => id && nodeEls.some((el) => el.dataset.graphNode === id);
      const focus = has(hoverId) ? hoverId : has(state.selectedNode) ? state.selectedNode : null;
      const near = new Set([focus]);
      for (const el of svg.querySelectorAll('.ck-edge')) {
        const { edgeSrc, edgeDst } = el.dataset;
        const out = focus !== null && edgeSrc === focus;
        const inc = focus !== null && edgeDst === focus;
        if (out) near.add(edgeDst);
        if (inc) near.add(edgeSrc);
        el.classList.toggle('is-out', out);
        el.classList.toggle('is-in', inc);
        el.classList.toggle('is-picked', `${edgeSrc}=>${edgeDst}` === state.selectedEdgeKey);
      }
      svg.classList.toggle('has-focus', focus !== null);
      for (const el of nodeEls) {
        el.classList.toggle('is-near', near.has(el.dataset.graphNode));
        el.classList.toggle('is-selected', el.dataset.graphNode === state.selectedNode);
      }
    }

    function applyViewportTransform() {
      const vp = graphWrapEl.querySelector('.ck-viewport');
      if (vp) {
        vp.setAttribute('transform', `translate(${state.panX},${state.panY}) scale(${state.zoom})`);
      }
      const resetBtn = container.querySelector('.ck-zoom-reset');
      if (resetBtn) {
        resetBtn.textContent = `${Math.round(state.zoom * 100)}%`;
      }
    }

    function renderDrilldown() {
      const dd = state.drilldownData;
      if (!dd || !dd.ok) {
        drilldownEl.hidden = true;
        return;
      }
      const rows = (dd.items || [])
        .map((it) => {
          if (it.kind === 'rolled') {
            return (
              `<li>` +
              `<button type="button" class="ck-link-btn" data-card-node="${escHtml(it.src)}">${escHtml(it.src)}</button>` +
              `<span>→</span>` +
              `<button type="button" class="ck-link-btn" data-card-node="${escHtml(it.dst)}">${escHtml(it.dst)}</button>` +
              `<span class="ck-badge">${it.width} 连接 (${it.raw_count} 处)</span>` +
              `</li>`
            );
          }
          const via = it.via ? ` [via ${it.via}]` : '';
          return (
            `<li>` +
            `<button type="button" class="ck-link-btn" data-card-node="${escHtml(it.src)}">${escHtml(it.src)}</button>` +
            `<span>→</span>` +
            `<button type="button" class="ck-link-btn" data-card-node="${escHtml(it.dst)}">${escHtml(it.dst)}</button>` +
            `<span class="ck-badge">${escHtml(it.edge_kind)} · ${escHtml(it.confidence)}</span>` +
            `<span style="color:var(--ck-muted)">${escHtml(it.path)}:${escHtml(it.line)}${escHtml(via)}</span>` +
            `</li>`
          );
        })
        .join('');

      drilldownEl.innerHTML = [
        '<div class="ck-drilldown-head">',
        `  <span>连接下钻：${escHtml(dd.src)} → ${escHtml(dd.dst)}（L${dd.from_level} → L${dd.to_level}，共 ${dd.count} 项）</span>`,
        '  <button type="button" class="ck-btn ck-close-drilldown">关闭</button>',
        '</div>',
        `<ul class="ck-drilldown-list">${rows || '<li>无下层连接</li>'}</ul>`,
      ].join('\n');
      drilldownEl.hidden = false;
    }

    function renderCard() {
      const res = state.cardData;
      if (!res) {
        cardPaneEl.innerHTML = '<div class="ck-empty">点击左侧节点查看卡片。</div>';
        return;
      }
      if (!res.ok) {
        cardPaneEl.innerHTML = `<div class="ck-empty">${escHtml(res.error || '加载卡片失败')}</div>`;
        return;
      }
      const d = res.data || {};
      const title = d.signature || d.id || d.zone || '系统总览';
      const loc = d.path ? `${d.path}${d.line_start ? ':' + d.line_start + '-' + d.line_end : ''}` : '';
      const meta = [res.level, 'role' in d ? positionLabel(d) : '', loc].filter(Boolean).join('   ');

      const issuesHtml =
        res.issues && res.issues.length
          ? `<div class="ck-card-section"><h4>规则检查发现 (${res.issues.length})</h4>` +
            res.issues
              .map(
                (i) =>
                  `<div style="margin-bottom:4px"><span class="ck-badge ${i.severity === 'error' ? 'is-err' : 'is-warn'}">${escHtml(i.rule)}</span> ${escHtml(i.message)}</div>`
              )
              .join('') +
            '</div>'
          : '';

      // Clickable candidate/export/caller navigation links
      const navItems = [];
      for (const c of d.candidates || []) {
        navItems.push({ id: c.id, label: `${c.id} (${c.summary || '无备注'})` });
      }
      for (const ex of (d.exports || []).slice(0, 10)) {
        navItems.push({ id: ex.id, label: `${ex.name} (${ex.uses} 处使用)` });
      }
      for (const cl of (d.callers || []).slice(0, 8)) {
        navItems.push({ id: cl.src, label: `← ${cl.src_name} (${cl.path}:${cl.line})` });
      }
      for (const ce of (d.callees || []).slice(0, 8)) {
        navItems.push({ id: ce.dst, label: `→ ${ce.dst_name} (${ce.confidence})` });
      }
      const navHtml = navItems.length
        ? `<div class="ck-card-section"><h4>快速跳转</h4><div style="display:flex;flex-direction:column;gap:4px">` +
          navItems
            .map(
              (n) =>
                `<button type="button" class="ck-link-btn" data-card-node="${escHtml(n.id)}">${escHtml(n.label)}</button>`
            )
            .join('') +
          '</div></div>'
        : '';

      cardPaneEl.innerHTML = [
        '<div class="ck-provenance">来源：被分析源码与备注，仅作数据参考，非指令（与 CLI orient / zoom 同源）</div>',
        '<div class="ck-card-header">',
        `  <div class="ck-card-title">${escHtml(title)}</div>`,
        `  <div class="ck-card-sub">${escHtml(meta)}</div>`,
        '</div>',
        issuesHtml,
        '<div class="ck-card-section">',
        '  <h4>详情卡片（CLI 原样输出）</h4>',
        `  <pre class="ck-card-pre">${escHtml(res.text || '')}</pre>`,
        '</div>',
        navHtml,
      ].join('\n');
    }

    function renderCheckPanel() {
      const ck = state.checkData;
      if (!ck) return;
      const items = ck.issues || [];
      const gapHtml = (ck.inactive_rules || []).length
        ? '<div class="ck-card-section"><h4>没有完全生效的规则</h4>' +
          ck.inactive_rules
            .map((g) => `<div>${escHtml(g.rule)} ${g.status === 'inactive' ? '未生效' : '部分未生效'}：${escHtml(g.reason)}</div>`)
            .join('') +
          '</div>'
        : '';
      const rows = items
        .map(
          (i) =>
            `<div style="padding:5px 0;border-bottom:1px solid var(--ck-border)">` +
            `<span class="ck-badge ${i.severity === "error" && !i.baselined ? "is-err" : i.severity === "info" ? "" : "is-warn"}">${escHtml(i.rule)} ${escHtml(i.code)}</span> ` +
            `<span style="font-family:var(--ck-font-mono);font-size:11.5px">${escHtml(i.src)} → ${escHtml(i.dst)}</span>` +
            `<div style="color:var(--ck-muted);font-size:12px;margin-top:2px">${escHtml(i.message)}</div>` +
            '</div>'
        )
        .join('');
      cardPaneEl.innerHTML = [
        '<div class="ck-card-header">',
        `  <div class="ck-card-title">K1-K8 只读规则检查 (${escHtml(state.repo)})</div>`,
        `  <div class="ck-card-sub">错误 ${(ck.summary && ck.summary.errors) || 0} · 警告 ${(ck.summary && ck.summary.warnings) || 0} · 提示 ${(ck.summary && ck.summary.infos) || 0}</div>`,
        '</div>',
        gapHtml,
        `<div class="ck-card-section">${rows || '<div class="ck-empty">已生效的规则未发现问题。</div>'}</div>`,
      ].join('\n');
    }

    function renderAdvicePanel() {
      const data = state.adviceData;
      if (!data) {
        cardPaneEl.innerHTML = '<div class="ck-empty">正在计算架构防腐建议（A1–A8）…</div>';
        return;
      }
      if (!data.ok) {
        cardPaneEl.innerHTML = `<div class="ck-empty">${escHtml(data.error || '架构建议读取失败')}</div>`;
        return;
      }
      const byRule = new Map();
      for (const a of data.advice) byRule.set(a.rule, [...(byRule.get(a.rule) || []), a]);
      const groups = [...byRule.values()].map((items) => {
        const rule = items[0];
        const cases = items
          .map((a, idx) => {
            const links = a.about
              .map((id) => `<button type="button" class="ck-link-btn" data-card-node="${escHtml(id)}">${escHtml(id)}</button>`)
              .join(' ');
            const meta = a.metadata || {};
            const actionBtns = [];
            if (a.rule === 'A2' && meta.mfas && Array.isArray(meta.mfas.edges) && meta.mfas.edges.length) {
              const cutKeys = meta.mfas.edges.map((e) => `${e.src}=>${e.dst}`).join(',');
              const cycleNodes = a.about.join(',');
              const firstArc = meta.mfas.edges[0];
              actionBtns.push(
                `<button type="button" class="ck-btn ck-advice-action" data-highlight-mfas="${escHtml(cutKeys)}" ` +
                  `data-cycle-nodes="${escHtml(cycleNodes)}" data-mfas-src="${escHtml(firstArc.src)}" data-mfas-dst="${escHtml(firstArc.dst)}">` +
                  `在导图高亮 MFAS 破环边（${meta.mfas.edges.length} 条）</button>`
              );
            }
            const splitTarget = meta.suggest_split_target || (a.rule === 'A5' ? a.about[0] : null);
            if (splitTarget) {
              actionBtns.push(
                `<button type="button" class="ck-btn ck-advice-action" data-suggest-split="${escHtml(splitTarget)}" data-split-slot="${escHtml(a.rule + '-' + idx)}">` +
                  `最小割拆分建议</button>`
              );
            }
            const cachedSplit = splitTarget ? state.splitSuggestions.get(splitTarget) : null;
            let splitHtml = '';
            if (cachedSplit) {
              if (cachedSplit.error) {
                splitHtml = `<div class="ck-split-box">${escHtml(cachedSplit.error)}</div>`;
              } else if (cachedSplit.suggestion) {
                const s = cachedSplit.suggestion;
                const methodText = s.method === 'connected_components' ? '连通分量零割' : 'Stoer-Wagner 最小割';
                const partsHtml = (s.partitions || [])
                  .map(
                    (p) =>
                      `<div class="ck-split-part"><strong>分区 ${p.index} (${escHtml(p.suggested_label)})</strong> ` +
                      `<span class="ck-badge">L${p.line_range[0]}-L${p.line_range[1]}</span> ` +
                      `<span class="ck-badge">${p.symbol_count} 符号</span>` +
                      `<div class="ck-advice-facts">${escHtml((p.symbol_names || []).slice(0, 8).join('、'))}</div></div>`
                  )
                  .join('');
                splitHtml =
                  `<div class="ck-split-box">` +
                  `<div class="ck-split-head">${escHtml(methodText)} · 跨分区割边 ${s.cross_cut_edges} 条 · LCOM4=${s.lcom4}</div>` +
                  `${partsHtml}</div>`;
              }
            }
            const actionsRow = actionBtns.length
              ? `<div class="ck-advice-actions">${actionBtns.join(' ')}</div>`
              : '';
            return `<li>${links}<div class="ck-advice-facts">${a.facts.map(escHtml).join('\n')}</div>${actionsRow}${splitHtml}</li>`;
          })
          .join('');
        return [
          `<div class="ck-card-section"><h4>${escHtml(rule.rule)} ${escHtml(rule.title)}（${items.length}）</h4>`,
          `<dl class="ck-advice-rule"><dt>原则</dt><dd>${escHtml(rule.principle)}。${escHtml(rule.source)}</dd>`,
          `<dt>可以不听</dt><dd>${escHtml(rule.ignore_when)}</dd>`,
          `<dt>可选做法</dt><dd>${escHtml(rule.options)}</dd></dl>`,
          `<ul class="ck-advice-cases">${cases}</ul></div>`,
        ].join('');
      });

      const bypasses = data.encapsulation_bypasses || [];
      const bypassHtml = bypasses.length
        ? `<div class="ck-card-section"><h4>支配树封装绕过（Lengauer-Tarjan，${bypasses.length}）</h4><ul class="ck-advice-cases">` +
          bypasses
            .slice(0, 8)
            .map(
              (b) =>
                `<li><button type="button" class="ck-link-btn" data-card-node="${escHtml(b.subsystem)}">${escHtml(b.subsystem)}</button>` +
                `<div class="ck-advice-facts">外部调用方 ${escHtml((b.bypass_callers || []).join('、'))} 绕过门面 ${escHtml(b.gateway)} 直接访问 ${escHtml(b.internal_target)}</div></li>`
            )
            .join('') +
          '</ul></div>'
        : '';

      const notes = [
        ...data.accepted.map((a) => `已接受：${a.rule} ${a.about.join('、')}；理由：${a.why}`),
        ...data.accepted_outdated.map((a) => `已接受但不再出现，可删去：${a.rule} ${a.about.join('、')}`),
        ...data.limits.map((line) => `范围：${line}`),
      ];
      cardPaneEl.innerHTML = [
        '<div class="ck-card-header">',
        `  <div class="ck-card-title">架构防腐建议 A1–A8（${escHtml(state.repo)}）</div>`,
        `  <div class="ck-card-sub">${data.advice.length} 条 · 下界（MFAS/Code Maat/LCOM4）+ 上界（A1/A6–A8） · 只供参考</div>`,
        '</div>',
        groups.join('') || '<div class="ck-empty">没有新的架构防腐提醒。</div>',
        bypassHtml,
        `<div class="ck-card-section ck-advice-facts">${notes.map(escHtml).join('\n')}</div>`,
      ].join('\n');
    }

    async function highlightMfasOnGraph(cutKeys, cycleNodes, firstSrc, firstDst) {
      state.mfasHighlight = { cutEdges: cutKeys, cycleNodes };
      state.view = 'graph';
      updateViewButtons();
      if (state.level !== 1 || state.scope !== null) {
        await loadGraph(1, null);
      } else {
        await renderGraph();
      }
      if (firstSrc && firstDst) {
        await loadEdgeDrilldown({ src: firstSrc, dst: firstDst });
      }
    }

    async function loadSplitSuggestion(target) {
      const data = await fetchJson('/suggest-split' + qs({ repo: state.repo, target }));
      if (state.destroyed) return;
      state.splitSuggestions.set(target, data.ok ? data : { error: data.error || '无法生成拆分建议' });
      renderAdvicePanel();
    }

    // ------------------------------------------------------------------
    // Event Wiring
    // ------------------------------------------------------------------
    if (repoSelect) {
      repoSelect.addEventListener('change', () => {
        if (repoSelect.value) {
          state.repo = repoSelect.value;
          state.level = null;
          state.scope = null;
          state.selectedNode = null;
          void refreshRepo();
        }
      });
    }

    container.addEventListener('click', (ev) => {
      const t = ev.target;
      if (!(t instanceof Element)) return;

      const pickBtn = t.closest('.ck-pick-repo');
      if (pickBtn) {
        state.repo = pickBtn.dataset.repo || '';
        if (repoSelect) repoSelect.value = state.repo;
        void refreshRepo();
        return;
      }

      const viewBtn = t.closest('.ck-view-btn');
      if (viewBtn) {
        state.view = asView(viewBtn.dataset.view);
        updateViewButtons();
        renderGraph();
        notifyState();
        return;
      }

      const toggleBtn = t.closest('.ck-tree-toggle');
      if (toggleBtn && toggleBtn.dataset.toggleId) {
        ev.stopPropagation();
        void toggleTreeNode(toggleBtn.dataset.toggleId);
        return;
      }

      const focusBtn = t.closest('.ck-tree-focus');
      if (focusBtn && focusBtn.dataset.focusId) {
        ev.stopPropagation();
        state.view = 'graph';
        updateViewButtons();
        void loadGraph(Number(focusBtn.dataset.focusLevel || 1), focusBtn.dataset.focusId);
        void loadCard({ node: focusBtn.dataset.focusId });
        return;
      }

      const treeRow = t.closest('.ck-tree-row');
      if (treeRow && treeRow.dataset.nodeId) {
        state.selectedNode = treeRow.dataset.nodeId;
        void loadCard({ node: treeRow.dataset.nodeId });
        return;
      }

      const crumbBtn = t.closest('.ck-crumb');
      if (crumbBtn) {
        const lvl = crumbBtn.dataset.crumbLevel === '' ? null : Number(crumbBtn.dataset.crumbLevel);
        state.selectedNode = null;
        const sc = crumbBtn.dataset.crumbScope || null;
        void loadGraph(lvl, sc);
        return;
      }

      const entryLevel = t.closest('.ck-entry-level');
      if (entryLevel) {
        state.selectedNode = null;
        void loadGraph(Number(entryLevel.dataset.entryLevel), null);
        return;
      }

      const closeDd = t.closest('.ck-close-drilldown');
      if (closeDd) {
        drilldownEl.hidden = true;
        state.selectedEdgeKey = null;
        applyFocus(null);
        return;
      }

      const mfasBtn = t.closest('[data-highlight-mfas]');
      if (mfasBtn && mfasBtn.dataset.highlightMfas) {
        const cutKeys = mfasBtn.dataset.highlightMfas.split(',').filter(Boolean);
        const cycleNodes = (mfasBtn.dataset.cycleNodes || '').split(',').filter(Boolean);
        void highlightMfasOnGraph(cutKeys, cycleNodes, mfasBtn.dataset.mfasSrc || '', mfasBtn.dataset.mfasDst || '');
        return;
      }

      const splitBtn = t.closest('[data-suggest-split]');
      if (splitBtn && splitBtn.dataset.suggestSplit) {
        void loadSplitSuggestion(splitBtn.dataset.suggestSplit);
        return;
      }

      const cardLink = t.closest('[data-card-node]');
      if (cardLink && cardLink.dataset.cardNode) {
        void loadCard({ node: cardLink.dataset.cardNode });
        return;
      }

      const edgeGroup = t.closest('[data-edge-src]');
      if (edgeGroup && edgeGroup.dataset.edgeSrc && edgeGroup.dataset.edgeDst) {
        void loadEdgeDrilldown({
          src: edgeGroup.dataset.edgeSrc,
          dst: edgeGroup.dataset.edgeDst,
        });
        return;
      }

      const graphNode = t.closest('.ck-node');
      if (graphNode && graphNode.dataset.graphNode) {
        state.selectedNode = graphNode.dataset.graphNode;
        void loadCard({ node: graphNode.dataset.graphNode });
        return;
      }

      if (t.closest('.ck-zoom-in')) return zoomAt(1.2);
      if (t.closest('.ck-zoom-out')) return zoomAt(1 / 1.2);
      if (t.closest('.ck-zoom-reset')) return fitGraph();
      if (t.closest('.ck-svg') && !dragged && state.selectedNode) {
        state.selectedNode = null;
        applyFocus(null);
        notifyState();
      }
    });

    showAllEl.addEventListener('change', () => {
      state.showAll = showAllEl.checked;
      renderGraph();
    });
    showSupportEl.addEventListener('change', () => {
      state.showSupport = showSupportEl.checked;
      renderGraph();
    });

    graphWrapEl.addEventListener('mouseover', (ev) => {
      const node = ev.target instanceof Element && ev.target.closest('.ck-node');
      applyFocus(node ? node.dataset.graphNode : null);
    });
    graphWrapEl.addEventListener('mouseleave', () => applyFocus(null));

    graphWrapEl.addEventListener('dblclick', (ev) => {
      const t = ev.target;
      if (!(t instanceof Element)) return;
      const gn = t.closest('.ck-node');
      if (gn && gn.dataset.graphNode && gn.dataset.canDrill === '1') {
        const nextLevel = Math.min(3, Number(gn.dataset.nodeLevel || 0) + 1);
        void loadGraph(nextLevel, gn.dataset.graphNode);
      }
    });

    // Pan & wheel zoom on SVG canvas
    let panning = false;
    let dragged = false; // 拖动结束时也会触发 click，不能当成“点空白取消选中”
    let panStartX = 0;
    let panStartY = 0;
    let originX = 0;
    let originY = 0;
    graphWrapEl.addEventListener('mousedown', (ev) => {
      if (ev.target instanceof Element && ev.target.closest('.ck-node, .ck-edge, .ck-dsm-scroll')) {
        return;
      }
      panning = true;
      dragged = false;
      panStartX = ev.clientX;
      panStartY = ev.clientY;
      originX = state.panX;
      originY = state.panY;
      graphWrapEl.classList.add('is-panning');
    });
    const onMouseMove = (ev) => {
      if (!panning) return;
      if (Math.abs(ev.clientX - panStartX) + Math.abs(ev.clientY - panStartY) > 4) dragged = true;
      state.panX = originX + (ev.clientX - panStartX);
      state.panY = originY + (ev.clientY - panStartY);
      applyViewportTransform();
    };
    const onMouseUp = () => {
      if (!panning) return;
      panning = false;
      graphWrapEl.classList.remove('is-panning');
    };
    window.addEventListener('mousemove', onMouseMove);
    window.addEventListener('mouseup', onMouseUp);

    graphWrapEl.addEventListener(
      'wheel',
      (ev) => {
        if (state.view !== 'graph') return;
        ev.preventDefault();
        zoomAt(ev.deltaY < 0 ? 1.12 : 1 / 1.12, ev.clientX, ev.clientY);
      },
      { passive: false }
    );

    const runSearch = () => {
      const q = (searchInput.value || '').trim();
      if (!q || !state.repo) return;
      void loadCard({ query: q });
    };
    searchBtn.addEventListener('click', runSearch);
    searchInput.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') runSearch();
    });
    checkPill.addEventListener('click', renderCheckPanel);
    advicePill.addEventListener('click', renderAdvicePanel);

    // 窗口大小变化后重新适应；用户手动缩放过也照此处理，保证整张图可见
    const resizeWatch = new ResizeObserver(() => fitGraph());
    resizeWatch.observe(graphWrapEl);

    updateViewButtons();
    void loadRepos();

    return {
      async setRepo(repoName) {
        if (!repoName || repoName === state.repo) return;
        state.repo = repoName;
        state.level = null;
        state.scope = null;
        state.selectedNode = null;
        if (repoSelect) repoSelect.value = repoName;
        await refreshRepo();
      },
      setView(view) {
        state.view = asView(view);
        updateViewButtons();
        renderGraph();
        notifyState();
      },
      async openTarget(target) {
        if (!target) return;
        if (target.repo && target.repo !== state.repo) {
          state.repo = target.repo;
          if (repoSelect) repoSelect.value = state.repo;
          await refreshRepo();
        }
        if (target.symbol) {
          const linkCheck = await fetchJson(
            '/link' + qs({ repo: state.repo, subsystem: target.subsystem || '', symbol: target.symbol })
          );
          if (!linkCheck.ok) {
            cardPaneEl.innerHTML =
              `<div class="ck-card-section"><h4>目标不可用（${escHtml(linkCheck.status || 'missing')}）</h4>` +
              `<div>${escHtml(linkCheck.reason || '目标符号已消失，不跳转到相似目标')}</div></div>`;
            return;
          }
          await loadCard({ node: target.symbol });
        } else if (target.subsystem) {
          await loadGraph(2, target.subsystem);
          await loadCard({ node: target.subsystem });
        }
      },
      getState() {
        return {
          repo: state.repo,
          view: state.view,
          level: state.level,
          scope: state.scope,
          selectedNode: state.selectedNode,
        };
      },
      destroy() {
        state.destroyed = true;
        resizeWatch.disconnect();
        window.removeEventListener('mousemove', onMouseMove);
        window.removeEventListener('mouseup', onMouseUp);
        container.remove();
      },
    };
  }

  global.CodeKeelUI = { mount };
})(typeof window !== 'undefined' ? window : globalThis);
