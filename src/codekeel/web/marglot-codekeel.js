/* Marglot Tiling App adapter for CodeKeel (龙骨) — per-window repo switcher inside host.tools */
'use strict';

(() => {
  if (!window.Tiling || !window.CodeKeelUI) return;

  window.Tiling.app('codekeel', {
    plugin: 'codekeel',
    label: '龙骨',
    icon: 'notes',
    launchItems: () => [{ hint: '分层代码地图：连接图、依赖矩阵、目录树', state: { view: 'graph' } }],
    create(host) {
      let winState = {
        repo: (host.state && host.state.repo) || '',
        view: (host.state && host.state.view) || 'graph',
        level: typeof (host.state && host.state.level) === 'number' ? host.state.level : null,
        scope: (host.state && host.state.scope) || null,
        selectedNode: (host.state && host.state.selectedNode) || null,
      };

      // Per-window repository selector inside host.tools (Section 11.1-11.2: never global, never host.onTitleClick)
      host.tools.replaceChildren();
      const repoPicker = document.createElement('select');
      repoPicker.className = 'ck-select';
      repoPicker.setAttribute('aria-label', '本窗仓库');
      host.tools.append(repoPicker);

      const pane = document.createElement('div');
      pane.style.width = '100%';
      pane.style.height = '100%';
      host.body.append(pane);

      const isLight = document.documentElement.dataset.theme === 'light';
      const ui = window.CodeKeelUI.mount(pane, {
        apiBase: '/api/codekeel',
        hideRepoPicker: true,
        showThemePicker: false,
        theme: isLight ? 'orbital-light' : 'obsidian-dark',
        initialRepo: winState.repo,
        initialView: winState.view,
        initialLevel: winState.level,
        initialScope: winState.scope,
        initialNode: winState.selectedNode,
        fetchJson: async (path) => {
          const clean = path.startsWith('/') ? path.slice(1) : path;
          if (host.env && typeof host.env.api === 'function') {
            return host.env.api('codekeel/' + clean);
          }
          const res = await fetch('/api/codekeel/' + clean, { headers: { Accept: 'application/json' } });
          return res.json();
        },
        onReposLoaded(repos, activeRepo) {
          repoPicker.innerHTML = (repos || [])
            .map((r) => {
              const opt = document.createElement('option');
              opt.value = r.name;
              opt.textContent = r.name;
              return opt.outerHTML;
            })
            .join('');
          if (!activeRepo && (repos || []).length > 1) {
            repoPicker.insertAdjacentHTML('afterbegin', '<option value="">选择仓库…</option>');
          }
          repoPicker.value = activeRepo || '';
        },
        onStateChange(next) {
          winState = { ...winState, ...next };
          if (next.repo && repoPicker.value !== next.repo) {
            repoPicker.value = next.repo;
          }
        },
      });

      const onRepoChange = () => {
        if (repoPicker.value) {
          void ui.setRepo(repoPicker.value);
        }
      };
      repoPicker.addEventListener('change', onRepoChange);

      function open(target) {
        if (!target) return true;
        void ui.openTarget(target);
        return true;
      }

      return {
        open,
        serialize: () => ({ ...winState }),
        destroy() {
          repoPicker.removeEventListener('change', onRepoChange);
          ui.destroy();
          pane.remove();
          host.tools.replaceChildren();
        },
      };
    },
  });

  window.Tiling.registerLink('codekeel', ({ env, link, from }) =>
    env.showApp(
      'codekeel',
      { repo: link.repo },
      { repo: link.repo, subsystem: link.subsystem, symbol: link.symbol || null },
      from
    )
  );
})();
