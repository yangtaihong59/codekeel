/* CodeKeel 连接导图：布局（纯函数，可用 node 单独测试）与 SVG / 矩阵绘制。
 *
 * 画法固定：使用方在上，被使用方在下，所以正常依赖一律向下；
 * 向上的线只有两种：内层依赖外层，或互相依赖。这两种才用醒目颜色。
 */
'use strict';

(function (global) {
  const NODE_W = 212;
  const NODE_H = 66;
  const LANE_W = 18; // 长连接穿过中间行时占用的通道
  const GAP_X = 26;
  const GAP_Y = 40;
  const BAND_GAP = 14;
  const BAND_PAD = 13;
  const GUTTER = 148; // 左侧层名
  const MAX_PER_ROW = 7;

  const edgeKey = (e) => `${e.src}=>${e.dst}`;

  // ------------------------------------------------------------------
  // 布局
  // ------------------------------------------------------------------

  /** 从宽到窄逐条加入连接；会形成环的那条记为回边。宽的保留，窄的更可能是多出来的那条。 */
  function splitBackEdges(edges) {
    const next = new Map();
    const reaches = (from, target) => {
      const stack = [from];
      const seen = new Set(stack);
      while (stack.length) {
        const cur = stack.pop();
        if (cur === target) return true;
        for (const n of next.get(cur) || []) {
          if (!seen.has(n)) {
            seen.add(n);
            stack.push(n);
          }
        }
      }
      return false;
    };
    const forward = [];
    const back = [];
    const ordered = [...edges].sort((a, b) => b.width - a.width || edgeKey(a).localeCompare(edgeKey(b)));
    for (const e of ordered) {
      if (reaches(e.dst, e.src)) {
        back.push(e);
      } else {
        if (!next.has(e.src)) next.set(e.src, new Set());
        next.get(e.src).add(e.dst);
        forward.push(e);
      }
    }
    return { forward, back, next };
  }

  /** 另有间接路径可达的连接；默认收起，选中节点时才画。 */
  function findImplied(forward, next) {
    const implied = new Set();
    for (const e of forward) {
      const stack = [...(next.get(e.src) || [])].filter((n) => n !== e.dst);
      const seen = new Set(stack);
      while (stack.length) {
        const cur = stack.pop();
        if (cur === e.dst) {
          implied.add(edgeKey(e));
          break;
        }
        for (const n of next.get(cur) || []) {
          if (!seen.has(n)) {
            seen.add(n);
            stack.push(n);
          }
        }
      }
    }
    return implied;
  }

  function longestPathRanks(ids, forward) {
    const inside = new Set(ids);
    const rank = new Map(ids.map((id) => [id, 0]));
    const own = forward.filter((e) => inside.has(e.src) && inside.has(e.dst));
    for (let pass = 0, changed = true; changed && pass <= ids.length; pass++) {
      changed = false;
      for (const e of own) {
        if (rank.get(e.dst) < rank.get(e.src) + 1) {
          rank.set(e.dst, rank.get(e.src) + 1);
          changed = true;
        }
      }
    }
    return rank;
  }

  /** 把节点分成若干条带：声明了层号就按层号；否则按依赖方向；范围外邻居放在上下两侧。 */
  function makeBands(nodes, edges, layerNames) {
    const inner = nodes.filter((n) => !n.is_external);
    const outer = nodes.filter((n) => n.is_external);
    const bands = [];
    if (outer.length) {
      const innerIds = new Set(inner.map((n) => n.id));
      const uses = new Map();
      for (const e of edges) {
        if (innerIds.has(e.dst)) uses.set(e.src, (uses.get(e.src) || 0) + e.width);
        if (innerIds.has(e.src)) uses.set(e.dst, (uses.get(e.dst) || 0) - e.width);
      }
      const callers = outer.filter((n) => (uses.get(n.id) || 0) > 0);
      const callees = outer.filter((n) => (uses.get(n.id) || 0) <= 0);
      if (callers.length) bands.push({ title: '谁在使用', sub: '', nodes: callers, outer: true });
      bands.push({ title: '当前范围', sub: '', nodes: inner });
      if (callees.length) bands.push({ title: '使用了谁', sub: '', nodes: callees, outer: true });
      return bands;
    }
    const layered = inner.length > 0 && inner.every((n) => typeof n.layer === 'number');
    const distinct = new Set(inner.map((n) => n.layer));
    if (!layered || distinct.size < 2) return [{ title: '', sub: '', nodes: inner }];
    const names = new Map((layerNames || []).map((l) => [l.layer, l.name]));
    return [...distinct]
      .sort((a, b) => b - a)
      .map((layer) => ({
        title: names.get(layer) || `第 ${layer} 层`,
        sub: names.get(layer) ? `第 ${layer} 层` : '',
        nodes: inner.filter((n) => n.layer === layer),
      }));
  }

  /** 保序的最小二乘位置：每个元素尽量靠近期望位置，同时不重叠。 */
  function placeRow(items, desired) {
    const offsets = [];
    let acc = 0;
    items.forEach((it, i) => {
      if (i > 0) acc += (items[i - 1].w + it.w) / 2 + (items[i - 1].lane && it.lane ? 6 : GAP_X);
      offsets.push(acc);
    });
    const blocks = [];
    items.forEach((it, i) => {
      blocks.push({ sum: desired[i] - offsets[i], n: 1 });
      while (blocks.length > 1) {
        const b = blocks[blocks.length - 1];
        const a = blocks[blocks.length - 2];
        if (a.sum / a.n <= b.sum / b.n) break;
        a.sum += b.sum;
        a.n += b.n;
        blocks.pop();
      }
    });
    let i = 0;
    for (const b of blocks) {
      for (let k = 0; k < b.n; k++, i++) items[i].cx = b.sum / b.n + offsets[i];
    }
  }

  function countCrossings(rows, links) {
    const at = new Map();
    rows.forEach((row) => row.forEach((it, i) => at.set(it.id, i)));
    let total = 0;
    const byRow = new Map();
    for (const l of links) {
      if (!byRow.has(l.row)) byRow.set(l.row, []);
      byRow.get(l.row).push([at.get(l.a), at.get(l.b)]);
    }
    for (const pairs of byRow.values()) {
      for (let i = 0; i < pairs.length; i++) {
        for (let j = i + 1; j < pairs.length; j++) {
          if ((pairs[i][0] - pairs[j][0]) * (pairs[i][1] - pairs[j][1]) < 0) total++;
        }
      }
    }
    return total;
  }

  function layout(nodes, edges, options) {
    const opts = options || {};
    const known = new Set(nodes.map((n) => n.id));
    const usable = edges.filter((e) => known.has(e.src) && known.has(e.dst) && e.src !== e.dst);
    const bands = makeBands(nodes, usable, opts.layers);
    const bandOf = new Map();
    bands.forEach((b, i) => b.nodes.forEach((n) => bandOf.set(n.id, i)));

    // 先按条带挑出向上的连接，再在剩下的连接里找环
    const upward = usable.filter((e) => bandOf.get(e.src) > bandOf.get(e.dst));
    const { forward, back, next } = splitBackEdges(usable.filter((e) => !upward.includes(e)));
    const implied = findImplied(forward, next);
    const isOuter = (id) => Boolean(bands[bandOf.get(id)].outer);
    const reachable = (from, target) => {
      const stack = [from];
      const seen = new Set(stack);
      while (stack.length) {
        const cur = stack.pop();
        if (cur === target) return true;
        for (const e of usable) {
          if (e.src === cur && !seen.has(e.dst)) {
            seen.add(e.dst);
            stack.push(e.dst);
          }
        }
      }
      return false;
    };
    const kinds = new Map();
    for (const e of forward) kinds.set(edgeKey(e), implied.has(edgeKey(e)) ? 'implied' : 'main');
    for (const e of back) kinds.set(edgeKey(e), 'cycle');
    for (const e of upward) {
      // 邻居既使用当前范围、又被它使用时，两边就是互相依赖
      const mutual = isOuter(e.src) || isOuter(e.dst) || reachable(e.dst, e.src);
      kinds.set(edgeKey(e), mutual ? 'cycle' : 'upward');
    }

    // 行：条带内按依赖先后分行，太宽的行再折行
    const rows = [];
    const rowOf = new Map();
    bands.forEach((band, bi) => {
      band.firstRow = rows.length;
      const ids = band.nodes.map((n) => n.id);
      const rank = longestPathRanks(ids, forward);
      // 与别处没有任何连接的节点放到最后一行，不占据“最上层使用者”的位置
      const linked = new Set(usable.flatMap((e) => [e.src, e.dst]));
      for (const id of ids) if (!linked.has(id)) rank.set(id, ids.length + 1);
      const byRank = new Map();
      for (const id of ids) {
        if (!byRank.has(rank.get(id))) byRank.set(rank.get(id), []);
        byRank.get(rank.get(id)).push(id);
      }
      for (const r of [...byRank.keys()].sort((a, b) => a - b)) {
        const group = byRank.get(r);
        const size = Math.ceil(group.length / Math.ceil(group.length / MAX_PER_ROW));
        for (let i = 0; i < group.length; i += size) {
          group.slice(i, i + size).forEach((id) => rowOf.set(id, rows.length));
          rows.push(group.slice(i, i + size).map((id) => ({ id, w: NODE_W, band: bi })));
        }
      }
      band.lastRow = rows.length - 1;
    });

    // 跨多行的主干连接在中间行占一条通道，避免线从节点背后穿过
    const links = [];
    const lanes = new Map();
    for (const e of usable) {
      const key = edgeKey(e);
      if (kinds.get(key) === 'implied') continue;
      const down = rowOf.get(e.src) < rowOf.get(e.dst);
      const [top, bottom] = down ? [e.src, e.dst] : [e.dst, e.src];
      const chain = [top];
      for (let r = rowOf.get(top) + 1; r < rowOf.get(bottom); r++) {
        const lane = { id: `${key}#${r}`, w: LANE_W, lane: true };
        rows[r].push(lane);
        chain.push(lane.id);
      }
      chain.push(bottom);
      lanes.set(key, chain);
      for (let i = 0; i + 1 < chain.length; i++) {
        links.push({ a: chain[i], b: chain[i + 1], row: rowOf.get(top) + i });
      }
    }

    // 重心法排序减少交叉，保留交叉最少的一次
    const above = new Map();
    const below = new Map();
    for (const l of links) {
      if (!below.has(l.a)) below.set(l.a, []);
      if (!above.has(l.b)) above.set(l.b, []);
      below.get(l.a).push(l.b);
      above.get(l.b).push(l.a);
    }
    let best = rows.map((r) => [...r]);
    let bestCross = countCrossings(rows, links);
    for (let sweep = 0; sweep < 16 && bestCross > 0; sweep++) {
      const downward = sweep % 2 === 0;
      const order = rows.map((_, i) => (downward ? i : rows.length - 1 - i));
      const at = new Map();
      rows.forEach((row) => row.forEach((it, i) => at.set(it.id, (i + 0.5) / row.length)));
      for (const r of order) {
        const ref = downward ? above : below;
        const score = new Map(
          rows[r].map((it) => {
            const near = ref.get(it.id) || [];
            return [it.id, near.length ? near.reduce((s, id) => s + at.get(id), 0) / near.length : at.get(it.id)];
          })
        );
        rows[r].sort((a, b) => score.get(a.id) - score.get(b.id));
        rows[r].forEach((it, i) => at.set(it.id, (i + 0.5) / rows[r].length));
      }
      const cross = countCrossings(rows, links);
      if (cross < bestCross) {
        bestCross = cross;
        best = rows.map((r) => [...r]);
      }
    }

    // 横坐标：反复向相邻行的平均位置靠拢
    const item = new Map();
    best.forEach((row) => {
      placeRow(row, row.map(() => 0));
      const mid = (row[0].cx + row[row.length - 1].cx) / 2;
      row.forEach((it) => {
        it.cx -= mid;
        item.set(it.id, it);
      });
    });
    for (let pass = 0; pass < 24; pass++) {
      const seq = pass % 2 === 0 ? best : [...best].reverse();
      for (const row of seq) {
        const desired = row.map((it) => {
          const near = [...(above.get(it.id) || []), ...(below.get(it.id) || [])];
          return near.length ? near.reduce((s, id) => s + item.get(id).cx, 0) / near.length : it.cx;
        });
        placeRow(row, desired);
      }
    }

    // 纵坐标与条带
    let y = 0;
    const titled = bands.some((b) => b.title);
    const outBands = bands.map((band) => {
      const y0 = y;
      y += BAND_PAD;
      for (let r = band.firstRow; r <= band.lastRow; r++) {
        best[r].forEach((it) => (it.y = y));
        y += NODE_H + (r < band.lastRow ? GAP_Y : 0);
      }
      y += BAND_PAD;
      const out = { title: band.title, sub: band.sub, outer: Boolean(band.outer), y0, y1: y };
      y += BAND_GAP;
      return out;
    });
    let minX = Infinity;
    let maxX = -Infinity;
    for (const it of item.values()) {
      minX = Math.min(minX, it.cx - it.w / 2);
      maxX = Math.max(maxX, it.cx + it.w / 2);
    }
    const shift = (titled ? GUTTER : BAND_PAD) - minX;
    for (const it of item.values()) it.cx += shift;

    return {
      width: maxX + shift + BAND_PAD,
      height: Math.max(0, y - BAND_GAP),
      titled,
      engine: 'compact',
      orthogonal: false,
      bands: outBands,
      nodes: new Map(nodes.map((n) => [n.id, { x: item.get(n.id).cx - NODE_W / 2, y: item.get(n.id).y, cx: item.get(n.id).cx }])),
      order: best.flat().filter((it) => !it.lane).map((it) => it.id),
      edges: routeEdges(usable, kinds, lanes, item, rowOf),
      crossings: bestCross,
    };
  }

  /**
   * Mount Slot D: Offline `elkjs` layered orthogonal layout (`BRANDES_KOEPF` + `LAYER_SWEEP` +
   * native layer partitioning). Gracefully falls back to synchronous `layout()` if ELK is absent.
   */
  async function layoutWithElk(nodes, edges, options) {
    const opts = options || {};
    const ElkCtor = opts.ELK || (typeof global !== 'undefined' && global.ELK);
    const base = layout(nodes, edges, opts);
    if (typeof ElkCtor !== 'function' || !nodes.length) {
      return base;
    }

    const known = new Set(nodes.map((n) => n.id));
    const usable = edges.filter((e) => known.has(e.src) && known.has(e.dst) && e.src !== e.dst);
    const bands = makeBands(nodes, usable, opts.layers);
    const bandOf = new Map();
    bands.forEach((b, i) => b.nodes.forEach((n) => bandOf.set(n.id, i)));
    const kindByKey = new Map(base.edges.map((r) => [r.key, r.kind]));
    const titled = bands.some((b) => b.title);

    // Feed non-implied edges into ELK so crossing minimization optimizes the primary architectural spine
    const primaryEdges = usable.filter((e) => kindByKey.get(edgeKey(e)) !== 'implied');
    const elkGraph = {
      id: 'codekeel-root',
      layoutOptions: {
        'elk.algorithm': 'layered',
        'elk.direction': 'DOWN',
        'elk.edgeRouting': 'ORTHOGONAL',
        'elk.partitioning.activate': bands.length > 1 ? 'true' : 'false',
        'elk.spacing.nodeNode': String(GAP_X),
        'elk.spacing.edgeNode': '18',
        'elk.spacing.edgeEdge': '12',
        'elk.layered.spacing.nodeNodeBetweenLayers': String(GAP_Y + 14),
        'elk.layered.spacing.edgeNodeBetweenLayers': '20',
        'elk.layered.crossingMinimization.strategy': 'LAYER_SWEEP',
        'elk.layered.nodePlacement.strategy': 'BRANDES_KOEPF',
        'elk.layered.considerModelOrder.strategy': 'NODES_AND_EDGES',
      },
      children: nodes.map((n) => ({
        id: n.id,
        width: NODE_W,
        height: NODE_H,
        layoutOptions:
          bands.length > 1 ? { 'elk.partitioning.partition': String(bandOf.get(n.id) || 0) } : {},
      })),
      edges: primaryEdges.map((e) => ({
        id: edgeKey(e),
        sources: [e.src],
        targets: [e.dst],
      })),
    };

    try {
      const elk = new ElkCtor();
      const laid = await elk.layout(elkGraph);
      const shiftX = titled ? GUTTER : BAND_PAD;
      const shiftY = BAND_PAD;

      const nodePos = new Map();
      let maxX = 0;
      let maxY = 0;
      for (const ch of laid.children || []) {
        const x = (ch.x || 0) + shiftX;
        const y = (ch.y || 0) + shiftY;
        nodePos.set(ch.id, { x, y, cx: x + NODE_W / 2 });
        maxX = Math.max(maxX, x + NODE_W);
        maxY = Math.max(maxY, y + NODE_H);
      }

      // Compute clean horizontal band containers from ELK's partitioned node coordinates
      const outBands = [];
      for (let bi = 0; bi < bands.length; bi++) {
        const b = bands[bi];
        const ys = b.nodes.map((n) => nodePos.get(n.id)).filter(Boolean);
        if (!ys.length) continue;
        const y0 = Math.min(...ys.map((p) => p.y)) - BAND_PAD;
        const y1 = Math.max(...ys.map((p) => p.y + NODE_H)) + BAND_PAD;
        outBands.push({ title: b.title, sub: b.sub, outer: Boolean(b.outer), y0, y1 });
      }

      const elkSectionByKey = new Map();
      for (const ee of laid.edges || []) {
        if (ee.sections && ee.sections.length) {
          const sec = ee.sections[0];
          const pts = [
            [sec.startPoint.x + shiftX, sec.startPoint.y + shiftY],
            ...(sec.bendPoints || []).map((bp) => [bp.x + shiftX, bp.y + shiftY]),
            [sec.endPoint.x + shiftX, sec.endPoint.y + shiftY],
          ];
          for (const pt of pts) {
            maxX = Math.max(maxX, pt[0] + 12);
            maxY = Math.max(maxY, pt[1] + 12);
          }
          elkSectionByKey.set(ee.id, pts);
        }
      }

      const outEdges = usable.map((e) => {
        const key = edgeKey(e);
        const kind = kindByKey.get(key) || 'main';
        const elkPts = elkSectionByKey.get(key);
        if (elkPts && elkPts.length >= 2) {
          return { edge: e, key, kind, points: elkPts, orthogonal: true };
        }
        // Implied edges: clean direct connector between ELK-placed endpoints
        const s = nodePos.get(e.src);
        const t = nodePos.get(e.dst);
        const down = s.y <= t.y;
        const pts = down
          ? [[s.cx, s.y + NODE_H], [t.cx, t.y]]
          : [[s.cx, s.y], [t.cx, t.y + NODE_H]];
        return { edge: e, key, kind, points: pts, orthogonal: false };
      });

      const order = [...nodePos.entries()]
        .sort((a, b) => a[1].y - b[1].y || a[1].x - b[1].x || a[0].localeCompare(b[0]))
        .map(([id]) => id);

      return {
        width: Math.max(maxX + BAND_PAD, (laid.width || 0) + shiftX + BAND_PAD),
        height: Math.max(maxY + BAND_PAD, (laid.height || 0) + shiftY * 2),
        titled,
        engine: 'elk',
        orthogonal: true,
        bands: outBands,
        nodes: nodePos,
        order,
        edges: outEdges,
        crossings: base.crossings,
      };
    } catch (_err) {
      return base;
    }
  }

  /** 端口沿节点边缘排开；线段在行间用竖直切线的曲线连接。 */
  function routeEdges(edges, kinds, lanes, item, rowOf) {
    const ports = new Map();
    const plan = edges.map((e) => {
      const key = edgeKey(e);
      const down = rowOf.get(e.src) < rowOf.get(e.dst);
      const [top, bottom] = down ? [e.src, e.dst] : [e.dst, e.src];
      return { e, key, kind: kinds.get(key), down, chain: lanes.get(key) || [top, bottom] };
    });
    const addPort = (id, side, group, key, towards) => {
      const k = `${id}|${side}|${group}`;
      if (!ports.has(k)) ports.set(k, []);
      ports.get(k).push({ key, towards });
    };
    for (const p of plan) {
      const c = p.chain;
      const group = p.kind === 'implied' ? 'implied' : 'shown';
      addPort(c[0], 'bottom', group, p.key, item.get(c[1]).cx);
      addPort(c[c.length - 1], 'top', group, p.key, item.get(c[c.length - 2]).cx);
    }
    const portX = new Map();
    for (const [k, list] of ports) {
      const [id, side] = k.split('|');
      list.sort((a, b) => a.towards - b.towards || a.key.localeCompare(b.key));
      const step = Math.min(24, (NODE_W - 48) / Math.max(1, list.length - 1));
      list.forEach((p, i) =>
        portX.set(`${p.key}|${side}`, item.get(id).cx + (i - (list.length - 1) / 2) * step)
      );
    }
    return plan.map((p) => {
      const c = p.chain;
      const pts = [[portX.get(`${p.key}|bottom`), item.get(c[0]).y + NODE_H]];
      for (const id of c.slice(1, -1)) {
        const lane = item.get(id);
        pts.push([lane.cx, lane.y], [lane.cx, lane.y + NODE_H]);
      }
      pts.push([portX.get(`${p.key}|top`), item.get(c[c.length - 1]).y]);
      if (!p.down) pts.reverse();
      return { edge: p.e, key: p.key, kind: p.kind, points: pts };
    });
  }

  function pathOfOrthogonal(points, radius) {
    if (points.length <= 2) {
      return `M ${points[0][0].toFixed(1)} ${points[0][1].toFixed(1)} L ${points[points.length - 1][0].toFixed(1)} ${points[points.length - 1][1].toFixed(1)}`;
    }
    const r = radius == null ? 6 : radius;
    let d = `M ${points[0][0].toFixed(1)} ${points[0][1].toFixed(1)}`;
    for (let i = 1; i < points.length - 1; i++) {
      const [px, py] = points[i - 1];
      const [cx, cy] = points[i];
      const [nx, ny] = points[i + 1];
      const d1 = Math.hypot(cx - px, cy - py);
      const d2 = Math.hypot(nx - cx, ny - cy);
      if (d1 < 1 || d2 < 1) continue;
      const rad = Math.min(r, d1 / 2, d2 / 2);
      const bx = cx - ((cx - px) / d1) * rad;
      const by = cy - ((cy - py) / d1) * rad;
      const ax = cx + ((nx - cx) / d2) * rad;
      const ay = cy + ((ny - cy) / d2) * rad;
      d += ` L ${bx.toFixed(1)} ${by.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)}, ${ax.toFixed(1)} ${ay.toFixed(1)}`;
    }
    const last = points[points.length - 1];
    d += ` L ${last[0].toFixed(1)} ${last[1].toFixed(1)}`;
    return d;
  }

  function pathOf(points, orthogonal) {
    if (orthogonal) return pathOfOrthogonal(points, 6);
    let d = `M ${points[0][0].toFixed(1)} ${points[0][1].toFixed(1)}`;
    for (let i = 1; i < points.length; i++) {
      const [x0, y0] = points[i - 1];
      const [x1, y1] = points[i];
      const my = (y0 + y1) / 2;
      d +=
        Math.abs(x0 - x1) < 0.5
          ? ` L ${x1.toFixed(1)} ${y1.toFixed(1)}`
          : ` C ${x0.toFixed(1)} ${my.toFixed(1)}, ${x1.toFixed(1)} ${my.toFixed(1)}, ${x1.toFixed(1)} ${y1.toFixed(1)}`;
    }
    return d;
  }

  // ------------------------------------------------------------------
  // 绘制
  // ------------------------------------------------------------------
  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  /** 按估算宽度折行：中文算 1 个字宽，其余算 0.55；英文不拆词，标点不放行首。 */
  function wrapText(text, em, maxLines) {
    const widthOf = (t) => [...t].reduce((w, ch) => w + (ch.charCodeAt(0) > 0x2e7f ? 1 : 0.55), 0);
    const clip = (t, limit) => {
      let out = '';
      for (const ch of t) {
        if (widthOf(out + ch) > limit) break;
        out += ch;
      }
      return out;
    };
    const tokens =
      String(text || '').trim().match(/[\u2e80-\u9fff\uff00-\uffef][，。；：、！？）」》]*|[^\s\u2e80-\u9fff\uff00-\uffef]+|\s+|./gu) || [];
    const lines = [''];
    for (const token of tokens) {
      const cur = lines[lines.length - 1];
      if (widthOf(cur + token) <= em) {
        lines[lines.length - 1] = cur + token;
      } else if (lines.length === maxLines) {
        lines[lines.length - 1] = clip(cur + token, em - 1).trimEnd() + '…';
        return lines;
      } else if (token.trim()) {
        if (cur) lines.push('');
        lines[lines.length - 1] = widthOf(token) > em ? clip(token, em - 1) + '…' : token;
      }
    }
    return lines.filter(Boolean);
  }

  /** 数字放在连接的某一端；选中节点时只显示远端那个，不会在节点旁挤成一堆。 */
  function countPill(cls, end, toward, w, count) {
    const y = end[1] + (toward[1] < end[1] ? -19 : 19);
    return (
      `<g class="ck-edge-count ${cls}"><rect x="${(end[0] - w / 2).toFixed(1)}" y="${(y - 9).toFixed(1)}" width="${w}" height="18" rx="9"></rect>` +
      `<text x="${end[0].toFixed(1)}" y="${y.toFixed(1)}">${esc(count)}</text></g>`
    );
  }

  /** 名字太长时省略中间：路径类名字的区别往往在末尾。 */
  function shortName(name, max) {
    if (name.length <= max) return name;
    const tail = Math.floor((max - 1) / 2);
    return `${name.slice(0, max - 1 - tail)}…${name.slice(-tail)}`;
  }

  const MARKERS = ['main', 'warn', 'out', 'in'];

  function renderSvg(lay, nodes, selectedId, highlight) {
    const hl = highlight || {};
    const mfasEdgeSet = new Set(hl.cutEdges || []);
    const cycleNodeSet = new Set(hl.cycleNodes || []);
    const bands = lay.bands
      .filter((b) => b.title)
      .map((b) => {
        const titleLines = wrapText(b.title, 10.5, 2);
        const cy = (b.y0 + b.y1) / 2;
        const baseY = cy - ((titleLines.length - 1) * 7.5) - (b.sub ? 8 : 0);
        const titleSvg = titleLines
          .map((t, i) => `<text class="ck-band-title" x="14" y="${(baseY + i * 15).toFixed(1)}">${esc(t)}</text>`)
          .join('');
        const subY = baseY + titleLines.length * 15 + 2;
        return (
          `<g class="ck-band${b.outer ? ' is-outer' : ''}">` +
          `<rect class="ck-band-box" x="0" y="${b.y0}" width="${lay.width}" height="${b.y1 - b.y0}"></rect>` +
          titleSvg +
          (b.sub ? `<text class="ck-band-sub" x="14" y="${subY.toFixed(1)}">${esc(b.sub)}</text>` : '') +
          '</g>'
        );
      })
      .join('');

    const edges = lay.edges
      .map((r) => {
        const sure = ((r.edge.by_confidence || {})['确定'] || 0) > 0;
        const d = pathOf(r.points, Boolean(r.orthogonal));
        const width = Math.min(3, 1.1 + 0.28 * Math.log2(r.edge.width || 1));
        const pillW = 14 + 7 * String(r.edge.width).length;
        const isMfasCut = mfasEdgeSet.has(r.key);
        return (
          `<g class="ck-edge is-${r.kind}${sure ? '' : ' is-soft'}${isMfasCut ? ' is-mfas-cut' : ''}" data-edge-src="${esc(r.edge.src)}" data-edge-dst="${esc(r.edge.dst)}">` +
          `<title>${esc(`${r.edge.src} → ${r.edge.dst}：${r.edge.width} 处连接${isMfasCut ? '（MFAS 最小破环切口）' : ''}，点击查看`)}</title>` +
          `<path class="ck-edge-hit" d="${d}"></path>` +
          `<path class="ck-edge-line" d="${d}" stroke-width="${(isMfasCut ? 3.2 : width).toFixed(2)}"></path>` +
          countPill('at-src', r.points[0], r.points[1], pillW, r.edge.width) +
          countPill('at-dst', r.points[r.points.length - 1], r.points[r.points.length - 2], pillW, r.edge.width) +
          '</g>'
        );
      })
      .join('');

    const cards = nodes
      .map((n) => {
        const p = lay.nodes.get(n.id);
        const cls = ['ck-node'];
        if (n.is_planned) cls.push('is-planned');
        if (n.is_external) cls.push('is-external');
        if (selectedId === n.id) cls.push('is-selected');
        if (cycleNodeSet.has(n.id)) cls.push('is-cycle-member');
        const title = shortName(n.name || n.id, n.issue_count ? 21 : 25);
        const lines = wrapText(n.summary || (n.child_count ? `${n.child_count} 个${n.level === 0 ? '子系统' : n.level === 1 ? '文件' : '函数或类'}` : ''), 17, 2);
        const badge = n.issue_count
          ? `<g class="ck-node-issue"><circle cx="${NODE_W - 17}" cy="17" r="9"></circle><text x="${NODE_W - 17}" y="17">${n.issue_count}</text></g>`
          : '';
        return (
          `<g class="${cls.join(' ')}" data-graph-node="${esc(n.id)}" data-node-level="${n.level}" data-can-drill="${n.can_drill ? 1 : 0}" transform="translate(${p.x.toFixed(1)},${p.y})">` +
          `<title>${esc([n.id, n.role, n.summary].filter(Boolean).join('\n'))}</title>` +
          `<rect class="ck-node-box" width="${NODE_W}" height="${NODE_H}" rx="8"></rect>` +
          `<text class="ck-node-title" x="12" y="21">${esc(title)}</text>` +
          lines.map((t, i) => `<text class="ck-node-note" x="12" y="${39 + i * 15}">${esc(t)}</text>`).join('') +
          badge +
          '</g>'
        );
      })
      .join('');

    const markers = MARKERS.map(
      (m) =>
        `<marker id="ck-arrow-${m}" class="ck-arrow-${m}" viewBox="0 0 8 8" refX="7.4" refY="4" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" orient="auto"><path d="M0 .8 7.6 4 0 7.2z"></path></marker>`
    ).join('');

    return (
      `<svg class="ck-svg" role="img" aria-label="CodeKeel 连接导图"><defs>${markers}</defs>` +
      `<g class="ck-viewport">${bands}<g class="ck-edges">${edges}</g>${cards}</g></svg>`
    );
  }

  /** 依赖矩阵：行使用列。按层排好后，正常依赖都在对角线右上方。 */
  function renderMatrix(lay, nodes, edges) {
    const byId = new Map(nodes.map((n) => [n.id, n]));
    const order = lay.order;
    const cell = new Map(edges.map((e) => [edgeKey(e), e]));
    const kind = new Map(lay.edges.map((r) => [r.key, r.kind]));
    const max = Math.max(1, ...edges.map((e) => e.width));
    const head = order.map((id, i) => `<th scope="col" title="${esc(id)}" data-col="${i}">${i + 1}</th>`).join('');
    const body = order
      .map((src, r) => {
        const tds = order
          .map((dst, c) => {
            if (r === c) return '<td class="is-self"></td>';
            const key = `${src}=>${dst}`;
            const e = cell.get(key);
            if (!e) return `<td data-col="${c}"></td>`;
            const odd = kind.get(key) === 'cycle' || kind.get(key) === 'upward';
            const heat = (0.16 + 0.6 * (Math.log2(e.width + 1) / Math.log2(max + 1))).toFixed(2);
            return (
              `<td data-col="${c}" class="is-used${odd ? ' is-odd' : ''}" style="--heat:${heat}">` +
              `<button type="button" data-edge-src="${esc(src)}" data-edge-dst="${esc(dst)}" title="${esc(`${src} → ${dst}：${e.width} 处连接`)}">${e.width}</button></td>`
            );
          })
          .join('');
        return (
          `<tr><th scope="row"><span class="ck-dsm-no">${r + 1}</span>` +
          `<button type="button" class="ck-link-btn" data-card-node="${esc(src)}" title="${esc(byId.get(src).summary || src)}">${esc(byId.get(src).name)}</button></th>${tds}</tr>`
        );
      })
      .join('');
    return `<div class="ck-dsm-scroll"><table class="ck-dsm"><thead><tr><th class="ck-dsm-corner">行使用列</th>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
  }

  const api = { layout, layoutWithElk, renderSvg, renderMatrix, wrapText, NODE_W, NODE_H };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else global.CodeKeelGraph = api;
})(typeof window !== 'undefined' ? window : globalThis);
