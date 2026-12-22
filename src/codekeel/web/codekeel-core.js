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

  function mount(rootEl, adapter) {
    const opts = adapter || {};
    const apiBase = typeof opts.apiBase === 'string' ? opts.apiBase : '/api/codekeel';
    const fetchJson = typeof opts.fetchJson === 'function' ? opts.fetchJson : defaultFetchJson(apiBase);

    const state = {
      repo: opts.initialRepo || '',
      repos: [],
      view: opts.initialView === 'graph' ? 'graph' : 'tree',
      theme: opts.theme || 'obsidian-dark',
      level: typeof opts.initialLevel === 'number' ? opts.initialLevel : 0,
      scope: opts.initialScope || null,
      selectedNode: opts.initialNode || null,
      expanded: new Set(),
      treeChildren: new Map(),
      treeRoots: [],
      graphData: null,
      cardData: null,
      checkData: null,
      drilldownData: null,
      selectedEdgeKey: null,
      zoom: 1,
      panX: 24,
      panY: 24,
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
      '  <span class="ck-brand">龙骨 CodeKeel</span>',
      opts.hideRepoPicker
        ? ''
        : '  <select class="ck-select ck-repo-select" aria-label="选择仓库"></select>',
      '  <div class="ck-seg" role="group" aria-label="视图切换">',
      '    <button type="button" class="ck-btn ck-view-btn" data-view="tree">可折叠树</button>',
      '    <button type="button" class="ck-btn ck-view-btn" data-view="graph">连接导图</button>',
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
      '</div>',
      '<div class="ck-body">',
      '  <section class="ck-main-pane">',
      '    <div class="ck-subbar">',
      '      <div class="ck-breadcrumbs"></div>',
      '      <div class="ck-graph-controls" hidden>',
      '        <button type="button" class="ck-btn ck-zoom-out" title="缩小">−</button>',
      '        <button type="button" class="ck-btn ck-zoom-reset" title="重置视图">100%</button>',
      '        <button type="button" class="ck-btn ck-zoom-in" title="放大">+</button>',
      '      </div>',
      '    </div>',
      '    <div class="ck-tree-scroll"></div>',
      '    <div class="ck-graph-wrap" hidden></div>',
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
    const breadcrumbsEl = container.querySelector('.ck-breadcrumbs');
    const graphControlsEl = container.querySelector('.ck-graph-controls');
    const treeScrollEl = container.querySelector('.ck-tree-scroll');
    const graphWrapEl = container.querySelector('.ck-graph-wrap');
    const drilldownEl = container.querySelector('.ck-drilldown-panel');
    const cardPaneEl = container.querySelector('.ck-card-pane');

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
      const isGraph = state.view === 'graph';
      treeScrollEl.hidden = isGraph;
      graphWrapEl.hidden = !isGraph;
      graphControlsEl.hidden = !isGraph;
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
      state.expanded.clear();
      state.treeChildren.clear();
      state.drilldownData = null;
      state.selectedEdgeKey = null;
      drilldownEl.hidden = true;
      notifyState();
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
      checkPill.textContent = errs > 0 ? `K1-K8: ${errs} 错误 / ${warns} 警告` : `K1-K8: 通过 (${warns} 警告)`;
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
      state.zoom = 1;
      state.panX = 24;
      state.panY = 24;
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
      renderGraph();
      notifyState();
    }

    async function loadEdgeDrilldown(edge) {
      state.selectedEdgeKey = `${edge.src}=>${edge.dst}`;
      renderGraph();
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
      const levelNames = ['L0 大区', 'L1 子系统', 'L2 文件', 'L3 符号'];
      const html = crumbs
        .map((c, idx) => {
          const isLast = idx === crumbs.length - 1;
          const targetLevel = c.id === null ? 0 : Math.min(3, c.level + 1);
          return (
            `<button type="button" class="ck-crumb ${isLast ? 'is-current' : ''}" ` +
            `data-crumb-level="${targetLevel}" data-crumb-scope="${escHtml(c.id || '')}">${escHtml(c.label)}</button>`
          );
        })
        .join('<span style="color:var(--ck-muted)">/</span>');
      const levelTag = `<span class="ck-badge">${escHtml(levelNames[state.level] || 'L' + state.level)}</span>`;
      breadcrumbsEl.innerHTML = html + ' ' + levelTag;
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
            if (item.role) badges.push(`<span class="ck-badge">${escHtml(item.role)} L${escHtml(item.layer)}</span>`);
            else badges.push(`<span class="ck-badge">L${escHtml(item.level)} ${escHtml(item.kind)}</span>`);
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

    function renderGraph() {
      const g = state.graphData;
      if (!g || !g.ok) {
        graphWrapEl.innerHTML = `<div class="ck-empty">${escHtml((g && g.error) || '暂无导图数据')}</div>`;
        return;
      }
      const nodes = g.nodes || [];
      const edges = g.edges || [];
      if (!nodes.length) {
        graphWrapEl.innerHTML = '<div class="ck-empty">当前层级无节点。</div>';
        return;
      }

      // Deterministic layered column layout grouped by `layer` (or kind/external)
      const colMap = new Map();
      for (const n of nodes) {
        const colKey = n.is_external ? 99 : typeof n.layer === 'number' ? n.layer : 0;
        if (!colMap.has(colKey)) colMap.set(colKey, []);
        colMap.get(colKey).push(n);
      }
      const colKeys = [...colMap.keys()].sort((a, b) => a - b);
      const NODE_W = 210;
      const NODE_H = 56;
      const COL_GAP = 100;
      const ROW_GAP = 22;

      const pos = new Map();
      colKeys.forEach((ck, ci) => {
        const colNodes = colMap.get(ck);
        colNodes.forEach((n, ri) => {
          pos.set(n.id, {
            x: 20 + ci * (NODE_W + COL_GAP),
            y: 20 + ri * (NODE_H + ROW_GAP),
            w: NODE_W,
            h: NODE_H,
          });
        });
      });

      const edgeSvgs = edges
        .map((e) => {
          const a = pos.get(e.src);
          const b = pos.get(e.dst);
          if (!a || !b) return '';
          const forward = a.x <= b.x;
          const x1 = forward ? a.x + a.w : a.x;
          const y1 = a.y + a.h / 2;
          const x2 = forward ? b.x : b.x + b.w;
          const y2 = b.y + b.h / 2;
          const dx = Math.max(48, Math.abs(x2 - x1) * 0.45);
          const cx1 = forward ? x1 + dx : x1 - dx;
          const cx2 = forward ? x2 - dx : x2 + dx;
          const sameCol = a.x === b.x;
          const d = sameCol
            ? `M ${a.x + a.w} ${y1} C ${a.x + a.w + 68} ${y1}, ${b.x + b.w + 68} ${y2}, ${b.x + b.w} ${y2}`
            : `M ${x1} ${y1} C ${cx1} ${y1}, ${cx2} ${y2}, ${x2} ${y2}`;
          const mx = sameCol ? a.x + a.w + 52 : (x1 + x2) / 2;
          const my = (y1 + y2) / 2;
          const strokeW = Math.min(5, 1.4 + Math.log2((e.width || 1) + 1));
          const conf = e.by_confidence || {};
          const onlySoft = (conf['确定'] || 0) === 0;
          const dash = onlySoft ? 'stroke-dasharray="5 3"' : '';
          const eKey = `${e.src}=>${e.dst}`;
          const selCls = state.selectedEdgeKey === eKey ? 'is-selected' : '';
          return (
            `<g class="ck-edge-group ${selCls}" data-edge-src="${escHtml(e.src)}" data-edge-dst="${escHtml(e.dst)}">` +
            `  <path class="ck-edge-path" d="${d}" stroke-width="${strokeW.toFixed(2)}" ${dash} marker-end="url(#ck-arrow)"></path>` +
            `  <rect class="ck-edge-pill" x="${mx - 18}" y="${my - 10}" width="36" height="20"></rect>` +
            `  <text class="ck-edge-label" x="${mx}" y="${my}">${escHtml(e.width)}</text>` +
            `</g>`
          );
        })
        .join('\n');

      const nodeSvgs = nodes
        .map((n) => {
          const p = pos.get(n.id);
          if (!p) return '';
          const classes = ['ck-node-group'];
          if (state.selectedNode === n.id) classes.push('is-selected');
          if (n.is_planned) classes.push('is-planned');
          if (n.is_external) classes.push('is-external');
          const title = n.name.length > 24 ? n.name.slice(0, 23) + '…' : n.name;
          const metaParts = [];
          if (n.role) metaParts.push(`${n.role} L${n.layer}`);
          else metaParts.push(`L${n.level} ${n.kind}`);
          if (n.is_planned) metaParts.push('待建');
          if (n.issue_count > 0) metaParts.push(`${n.issue_count} 问题`);
          const drillHint = n.can_drill && !n.is_external ? ' · 双击下钻' : '';
          return (
            `<g class="${classes.join(' ')}" data-graph-node="${escHtml(n.id)}" data-node-level="${n.level}" data-can-drill="${n.can_drill ? '1' : '0'}" transform="translate(${p.x},${p.y})">` +
            `  <rect class="ck-node-box" width="${p.w}" height="${p.h}"></rect>` +
            `  <text class="ck-node-title" x="12" y="23">${escHtml(title)}</text>` +
            `  <text class="ck-node-meta" x="12" y="42">${escHtml(metaParts.join(' · ') + drillHint)}</text>` +
            `</g>`
          );
        })
        .join('\n');

      graphWrapEl.innerHTML = [
        '<svg class="ck-svg" role="img" aria-label="CodeKeel 分层连接导图">',
        '  <defs>',
        '    <marker id="ck-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">',
        '      <path d="M 0 1.5 L 10 5 L 0 8.5 z" fill="currentColor" style="color:var(--ck-edge-certain)"></path>',
        '    </marker>',
        '  </defs>',
        `  <g class="ck-viewport" transform="translate(${state.panX},${state.panY}) scale(${state.zoom})">`,
        edgeSvgs,
        nodeSvgs,
        '  </g>',
        '</svg>',
      ].join('\n');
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
      const title = d.signature || d.id || d.zone || res.level || '系统概览';
      const loc = d.path ? `${d.path}${d.line_start ? ':' + d.line_start + '-' + d.line_end : ''}` : '';
      const meta = [res.level, d.role ? `${d.role} · 第 ${d.layer} 层` : '', loc].filter(Boolean).join('   ');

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
      const rows = items
        .map(
          (i) =>
            `<div style="padding:5px 0;border-bottom:1px solid var(--ck-border)">` +
            `<span class="ck-badge ${i.severity === 'error' ? 'is-err' : 'is-warn'}">${escHtml(i.rule)} ${escHtml(i.code)}</span> ` +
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
        `<div class="ck-card-section">${rows || '<div class="ck-empty">所有规则检查通过。</div>'}</div>`,
      ].join('\n');
    }

    // ------------------------------------------------------------------
    // Event Wiring
    // ------------------------------------------------------------------
    if (repoSelect) {
      repoSelect.addEventListener('change', () => {
        if (repoSelect.value) {
          state.repo = repoSelect.value;
          state.level = 0;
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
        state.view = viewBtn.dataset.view === 'graph' ? 'graph' : 'tree';
        updateViewButtons();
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
        const lvl = Number(crumbBtn.dataset.crumbLevel || 0);
        const sc = crumbBtn.dataset.crumbScope || null;
        void loadGraph(lvl, sc);
        return;
      }

      const closeDd = t.closest('.ck-close-drilldown');
      if (closeDd) {
        drilldownEl.hidden = true;
        state.selectedEdgeKey = null;
        renderGraph();
        return;
      }

      const cardLink = t.closest('[data-card-node]');
      if (cardLink && cardLink.dataset.cardNode) {
        void loadCard({ node: cardLink.dataset.cardNode });
        return;
      }

      const edgeGroup = t.closest('.ck-edge-group');
      if (edgeGroup && edgeGroup.dataset.edgeSrc && edgeGroup.dataset.edgeDst) {
        void loadEdgeDrilldown({
          src: edgeGroup.dataset.edgeSrc,
          dst: edgeGroup.dataset.edgeDst,
        });
        return;
      }

      const graphNode = t.closest('.ck-node-group');
      if (graphNode && graphNode.dataset.graphNode) {
        state.selectedNode = graphNode.dataset.graphNode;
        void loadCard({ node: graphNode.dataset.graphNode });
        return;
      }

      if (t.closest('.ck-zoom-in')) {
        state.zoom = Math.min(2.5, +(state.zoom + 0.15).toFixed(2));
        applyViewportTransform();
        return;
      }
      if (t.closest('.ck-zoom-out')) {
        state.zoom = Math.max(0.4, +(state.zoom - 0.15).toFixed(2));
        applyViewportTransform();
        return;
      }
      if (t.closest('.ck-zoom-reset')) {
        state.zoom = 1;
        state.panX = 24;
        state.panY = 24;
        applyViewportTransform();
      }
    });

    graphWrapEl.addEventListener('dblclick', (ev) => {
      const t = ev.target;
      if (!(t instanceof Element)) return;
      const gn = t.closest('.ck-node-group');
      if (gn && gn.dataset.graphNode && gn.dataset.canDrill === '1') {
        const nextLevel = Math.min(3, Number(gn.dataset.nodeLevel || 0) + 1);
        void loadGraph(nextLevel, gn.dataset.graphNode);
      }
    });

    // Pan & wheel zoom on SVG canvas
    let panning = false;
    let panStartX = 0;
    let panStartY = 0;
    let originX = 0;
    let originY = 0;
    graphWrapEl.addEventListener('mousedown', (ev) => {
      if (ev.target instanceof Element && (ev.target.closest('.ck-node-group') || ev.target.closest('.ck-edge-group'))) {
        return;
      }
      panning = true;
      panStartX = ev.clientX;
      panStartY = ev.clientY;
      originX = state.panX;
      originY = state.panY;
      graphWrapEl.classList.add('is-panning');
    });
    const onMouseMove = (ev) => {
      if (!panning) return;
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
        ev.preventDefault();
        const delta = ev.deltaY < 0 ? 0.1 : -0.1;
        state.zoom = Math.max(0.4, Math.min(2.5, +(state.zoom + delta).toFixed(2)));
        applyViewportTransform();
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

    updateViewButtons();
    void loadRepos();

    return {
      async setRepo(repoName) {
        if (!repoName || repoName === state.repo) return;
        state.repo = repoName;
        state.level = 0;
        state.scope = null;
        state.selectedNode = null;
        if (repoSelect) repoSelect.value = repoName;
        await refreshRepo();
      },
      setView(view) {
        state.view = view === 'graph' ? 'graph' : 'tree';
        updateViewButtons();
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
        window.removeEventListener('mousemove', onMouseMove);
        window.removeEventListener('mouseup', onMouseUp);
        container.remove();
      },
    };
  }

  global.CodeKeelUI = { mount };
})(typeof window !== 'undefined' ? window : globalThis);
