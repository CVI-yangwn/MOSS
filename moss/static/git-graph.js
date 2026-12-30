const GitGraphLanes = {
  props: { model: { type: Object, required: true } },
  emits: ['layout'],
  mounted() {
    this.draw();
    this.sizeObserver = new ResizeObserver(() => {
      if (this.rowHeight !== this.measureRow()) this.draw();
    });
    this.sizeObserver.observe(this.$el);
  },
  beforeUnmount() { this.sizeObserver.disconnect(); },
  watch: {
    model: { handler: 'draw', flush: 'post' },
  },
  methods: {
    measureRow() { return parseFloat(getComputedStyle(this.$el).getPropertyValue('--row-height')); },
    draw() {
      const { rows, head, more } = this.model;
      const commits = rows.map(commit => ({ hash: commit.working ? '*' : commit.sha, parentHashes: commit.parents }));
      const lookup = Object.fromEntries(commits.map((commit, index) => [commit.hash, index]));
      if (more) {
        for (const row of rows) {
          for (const parent of row.parents) {
            if (lookup[parent] !== undefined) continue;
            lookup[parent] = commits.length;
            commits.push({ hash: parent, parentHashes: [] });
          }
        }
      }
      const graphColours = ['#0085d9', '#d9008f', '#00d90a', '#d98500', '#a300d9', '#ff0000',
        '#00d9cc', '#e138e8', '#85d900', '#dc5b23', '#6f24d6', '#ffcc00'];
      this.rowHeight = this.measureRow();
      const grid = { x: 16, y: this.rowHeight, offsetX: 8, offsetY: this.rowHeight / 2, expandY: 0 };
      this.$el.replaceChildren();
      const graph = new GitGraphRenderer(this.$el.id, { grid, graphColours, graphStyle: 'rounded' });
      graph.loadCommits(commits, head, lookup);
      graph.render(null);
      this.$el.querySelectorAll('circle').forEach((node, index) => {
        if (index >= rows.length) node.remove();
      });
      this.$emit('layout', {
        width: Math.max(64, graph.getWidth() + 16),
        colours: rows.map((row, index) => graphColours[graph.getVertexColour(index)]),
      });
    },
  },
  template: '<div id="moss-commit-graph" class="git-lanes" aria-hidden="true"></div>',
};

const GitCommitList = {
  components: { GitGraphLanes },
  props: { panel: { type: Object, required: true } },
  emits: ['scope', 'load', 'toggle', 'copy', 'changes'],
  data() {
    return { query: '', matchIndex: 0, lastJunction: '', layout: { width: 64, colours: [] } };
  },
  computed: {
    graphMode() { return this.panel.tab === 'graph'; },
    headCommit() {
      return this.panel.log.find(commit => commit.refs.some(label => label === 'HEAD' || label.startsWith('HEAD -> ')))
        || (this.panel.head && this.panel.log.find(commit => commit.sha.startsWith(this.panel.head)));
    },
    rows() {
      if (!this.graphMode) return this.panel.log;
      const rows = this.panel.log.slice();
      const head = this.headCommit;
      const current = ['all', 'HEAD', 'refs/heads/' + this.panel.branch].includes(this.panel.graphScope);
      if (current && head && this.panel.total) {
        rows.unshift({ sha: 'working', working: true, subject: '未提交的改动', parents: [head.sha], refs: [] });
      }
      return rows;
    },
    graphModel() { return { rows: this.rows, head: this.headCommit?.sha || null, more: this.panel.logMore }; },
    junctions() {
      const children = new Map();
      for (const row of this.rows) {
        if (row.working) continue;
        for (const parent of row.parents) children.set(parent, (children.get(parent) || 0) + 1);
      }
      return this.rows.filter(row => row.parents.length > 1 || children.get(row.sha) > 1);
    },
    selected() { return this.rows.find(commit => commit.sha === this.panel.openCommit); },
    changedLines() {
      return this.panel.commitFiles.reduce((totals, file) => {
        totals.add += Number(file.add) || 0;
        totals.del += Number(file.del) || 0;
        return totals;
      }, { add: 0, del: 0 });
    },
    branches() {
      return [
        { label: '本地分支', prefix: 'refs/heads/' },
        { label: '远程跟踪分支', prefix: 'refs/remotes/' },
      ].map(group => ({ ...group, refs: this.panel.branches.filter(branch => branch.startsWith(group.prefix)) }))
        .filter(group => group.refs.length);
    },
    loaded() { return new Set(this.panel.log.map(commit => commit.sha)); },
    matches() {
      const term = this.query.trim().toLowerCase();
      if (!term) return [];
      return this.panel.log.filter(commit => [commit.sha, commit.subject, commit.author, ...commit.refs]
        .some(value => value.toLowerCase().includes(term))).map(commit => commit.sha);
    },
    currentMatch() { return this.matches[this.matchIndex]; },
  },
  watch: {
    query() { this.matchIndex = 0; },
    matches(matches) { if (this.matchIndex >= matches.length) this.matchIndex = 0; },
    currentMatch(sha) { if (sha) this.$nextTick(() => this.locate(sha)); },
    'panel.graphScope'() { this.lastJunction = ''; },
    'panel.openCommit'(sha) {
      if (!this.graphMode || !sha) return;
      this.$nextTick(() => this.rowFor(sha)?.scrollIntoView({ block: 'nearest', inline: 'nearest' }));
    },
  },
  methods: {
    toggleRemotes(enabled) {
      const scope = !enabled && this.panel.graphScope.startsWith('refs/remotes/') ? 'all' : this.panel.graphScope;
      this.$emit('scope', scope, enabled);
    },
    date(timestamp, full = false) {
      const date = new Date(timestamp * 1000);
      const pad = number => String(number).padStart(2, '0');
      const day = [date.getFullYear(), pad(date.getMonth() + 1), pad(date.getDate())].join('-');
      return day + ' ' + pad(date.getHours()) + ':' + pad(date.getMinutes()) + (full ? ':' + pad(date.getSeconds()) : '');
    },
    referenceType(label) {
      if (label === 'HEAD' || label.startsWith('HEAD -> ')) return 'head';
      if (label.startsWith('tag: ')) return 'tag';
      return this.panel.branches.includes('refs/remotes/' + label) ? 'remote' : 'branch';
    },
    moveRow(event, direction) {
      const row = event.currentTarget.closest('[data-commit]');
      const target = direction > 0 ? row.nextElementSibling : row.previousElementSibling;
      const button = target?.querySelector('.git-log-open');
      if (!button) return;
      button.focus({ preventScroll: true });
      button.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      if (this.selected && target.dataset.commit !== 'working' && target.dataset.commit !== this.selected.sha) button.click();
    },
    rowFor(sha) { return this.$refs.list?.querySelector(`[data-commit="${CSS.escape(sha)}"]`); },
    nextJunction() {
      const index = this.junctions.findIndex(commit => commit.sha === this.lastJunction);
      const target = this.junctions[index + 1] || this.junctions[0];
      if (!target) return;
      this.lastJunction = target.sha;
      this.locate(target.sha, true);
    },
    locate(sha, focus = false) {
      const row = this.rowFor(sha);
      if (!row) return;
      row.scrollIntoView({ block: 'center', inline: 'nearest' });
      if (focus) row.querySelector('.git-log-open').focus({ preventScroll: true });
    },
    step(direction) {
      const count = this.matches.length;
      if (!count) return;
      this.matchIndex = (this.matchIndex + direction + count) % count;
      if (count === 1) this.locate(this.currentMatch);
    },
  },
  template: `
    <div v-if="graphMode" class="git-graph-bar">
      <label class="git-branch-select">
        <svg class="workspace-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="6" cy="5" r="2.5"/><circle cx="6" cy="19" r="2.5"/><circle cx="18" cy="7" r="2.5"/><path d="M6 7.5v9M18 9.5c0 6-12 2-12 7"/></svg>
        <select aria-label="提交图分支范围" :value="panel.graphScope" @change="$emit('scope', $event.target.value)">
          <option value="all">所有分支</option>
          <option value="HEAD">当前 {{ panel.branch || 'HEAD' }}</option>
          <optgroup v-for="group in branches" :key="group.prefix" :label="group.label">
            <option v-for="branch in group.refs" :key="branch" :value="branch">{{ branch.slice(group.prefix.length) }}</option>
          </optgroup>
        </select>
      </label>
      <label class="git-show-remotes"><input type="checkbox" :checked="panel.graphRemotes" @change="toggleRemotes($event.target.checked)">显示远程分支</label>
      <div class="git-graph-jumps">
        <button :disabled="!headCommit" aria-label="定位 HEAD" title="定位当前提交" @click="lastJunction = ''; locate(headCommit.sha, true)">HEAD</button>
        <button :disabled="!junctions.length" aria-label="定位分叉" :title="junctions.length ? '跳至下一个分叉或合并节点' : '已加载的提交中没有分叉或合并'" @click="nextJunction">
          <svg class="workspace-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="6" cy="5" r="2.5"/><circle cx="18" cy="5" r="2.5"/><circle cx="12" cy="19" r="2.5"/><path d="M6 7.5v2A2.5 2.5 0 0 0 8.5 12h7A2.5 2.5 0 0 0 18 9.5v-2M12 12v4.5"/></svg><span>定位分叉</span>
        </button>
      </div>
      <div class="git-filter">
        <svg class="workspace-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/></svg>
        <input v-model="query" aria-label="查找已加载的提交" placeholder="查找提交、作者或哈希" title="仅在已加载的提交中查找，Enter 跳至下一项" spellcheck="false" autocomplete="off" @keydown.enter.prevent="step($event.shiftKey ? -1 : 1)" @keydown.esc="if (query) { $event.stopPropagation(); query = ''; }">
        <template v-if="query.trim()">
          <span class="git-match-count" role="status">{{ matches.length ? (matchIndex + 1) + '/' + matches.length : '无匹配' }}</span>
          <button class="git-icon" aria-label="上一个匹配提交" :disabled="!matches.length" @click="step(-1)">‹</button>
          <button class="git-icon" aria-label="下一个匹配提交" :disabled="!matches.length" @click="step(1)">›</button>
          <button class="git-icon" aria-label="清空提交查找" @click="query = ''">×</button>
        </template>
      </div>
    </div>
    <section class="git-log-pane" :aria-label="graphMode ? '分支提交图' : '提交历史'" :aria-busy="panel.logLoading">
      <div class="git-files git-history" :key="panel.graphScope + panel.graphRemotes">
        <div v-if="panel.logError" class="git-notice" role="alert"><span>{{ panel.logError }}</span><button @click="$emit('load', true)">重试</button></div>
        <div v-else-if="!panel.log.length" class="git-empty">{{ panel.logLoading ? '正在读取历史…' : '还没有提交' }}</div>
        <div v-if="panel.log.length" class="git-log-list" ref="list" :style="{ '--graph-width': layout.width + 'px' }">
          <div v-if="graphMode" class="git-graph-columns">
            <span>图谱</span><span>提交说明</span><span class="graph-date">日期</span><span class="graph-author">作者</span><span class="graph-sha">哈希</span>
          </div>
          <git-graph-lanes v-if="graphMode" :model="graphModel" @layout="layout = $event"></git-graph-lanes>
          <article v-for="(commit, index) in rows" :key="commit.sha" :data-commit="commit.sha" :style="{ '--ref-color': layout.colours[index] }" :class="[commit.working ? 'git-working' : 'git-entry', { active: panel.openCommit === commit.sha, 'is-match': currentMatch === commit.sha }]">
            <template v-if="graphMode">
              <button class="git-log-open" :aria-expanded="commit.working ? undefined : panel.openCommit === commit.sha" :title="commit.working ? '查看工作区' : commit.subject" @click="commit.working ? $emit('changes') : $emit('toggle', commit)" @keydown.down.prevent="moveRow($event, 1)" @keydown.up.prevent="moveRow($event, -1)">
                <span aria-hidden="true"></span>
                <span class="graph-description">
                  <span v-if="commit.refs.length" class="git-refs" :title="commit.refs.join(' · ')">
                    <span v-for="label in commit.refs" :key="label" :class="'is-' + referenceType(label)" :title="label">
                      <svg class="workspace-icon" viewBox="0 0 24 24" aria-hidden="true">
                        <path v-if="referenceType(label) === 'tag'" d="M3 3h9l10 10-9 9L3 12ZM8 8h.1"/>
                        <path v-else-if="referenceType(label) === 'remote'" d="M6 18h12a4 4 0 0 0 0-8 6 6 0 0 0-12-1 4.5 4.5 0 0 0 0 9Z"/>
                        <g v-else><circle cx="6" cy="5" r="2.5"/><circle cx="6" cy="19" r="2.5"/><circle cx="18" cy="7" r="2.5"/><path d="M6 7.5v9M18 9.5c0 6-12 2-12 7"/></g>
                      </svg><bdi>{{ label.replace('HEAD -> ', 'HEAD → ').replace('tag: ', '') }}</bdi>
                    </span>
                  </span>
                  <span class="git-subject">{{ commit.subject || '（无标题）' }}<template v-if="commit.working"> ({{ panel.total }})</template></span>
                </span>
                <time class="graph-date" :title="commit.working ? '' : date(commit.ts, true)">{{ commit.working ? '' : date(commit.ts) }}</time>
                <span class="graph-author" :title="commit.author">{{ commit.author }}</span>
              </button>
              <button v-if="!commit.working" class="graph-sha" :aria-label="'复制提交哈希 ' + commit.short" :title="'复制 ' + commit.sha" @click="$emit('copy', commit.sha)">{{ commit.short }}</button>
            </template>
            <template v-else>
              <slot name="summary" :commit="commit"></slot>
              <div v-if="panel.openCommit === commit.sha" class="git-commit-files"><slot name="details" :commit="commit"></slot></div>
            </template>
          </article>
        </div>
        <button v-if="panel.logMore" class="git-more git-link" :disabled="panel.logLoading" @click="$emit('load', false)">{{ panel.logLoading ? '加载中…' : '加载更多提交' }}</button>
      </div>
      <section v-if="graphMode && selected" :key="selected.sha" class="git-graph-details" aria-label="提交详情">
        <header>
          <strong>{{ selected.parents.length > 1 ? '合并提交' : '提交详情' }}</strong>
          <button class="git-sha" :title="'复制 ' + selected.sha" @click="$emit('copy', selected.sha)">{{ selected.short }}</button>
          <span class="git-nums">{{ panel.commitFiles.length }} 个文件 <span class="git-add">+{{ changedLines.add }}</span><span class="git-del">−{{ changedLines.del }}</span></span>
          <button class="git-icon" aria-label="关闭提交详情" @click="locate(selected.sha, true); $emit('toggle', selected)">×</button>
        </header>
        <div class="git-inspector">
          <div class="git-commit-info">
            <div class="git-parents"><span>{{ selected.parents.length ? '父提交' : '初始提交' }}</span>
              <button v-for="parent in selected.parents" :key="parent" :disabled="!loaded.has(parent)" :title="loaded.has(parent) ? '定位 ' + parent : '尚未加载，请先加载更多提交'" @click="locate(parent, true)">{{ parent.slice(0, 8) }}</button>
              <span v-if="selected.parents.length > 1">与第一父提交对比</span>
            </div>
            <div>{{ selected.author }} · {{ date(selected.ts, true) }}</div>
            <pre class="git-msg">{{ panel.commitMsg || selected.subject }}</pre>
          </div>
          <div class="git-commit-files"><slot name="details" :commit="selected"></slot></div>
        </div>
      </section>
    </section>`,
};
