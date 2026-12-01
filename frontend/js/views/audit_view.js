export const auditView = `
<section class="view audit" v-if="tab===9">
  <header class="view-head"><h2>操作审计</h2><p class="muted">关闸、出清、封存、结算与改报锁争用留痕</p></header>
  <ul class="audit-feed">
    <li v-for="a in auditRows" :key="a.id" :class="a.action === '改报锁争用' ? 'contended' : ''">
      <time>{{ a.created_at }}</time>
      <strong>{{ a.actor }}</strong>
      <span>{{ a.action }}</span>
      <code>{{ a.target }}</code>
      <em v-if="a.action === '改报锁争用'" class="side">{{ a.detail_side }}</em>
    </li>
  </ul>
</section>`;
