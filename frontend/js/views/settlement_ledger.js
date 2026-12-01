export const settlementLedgerView = `
<section class="view settlement-ledger" v-if="tab===2">
  <header class="view-head"><h2>结算流水</h2><p class="muted">草案、升正与正式入账</p></header>
  <div class="toolbar">
    <select v-model.number="selectedPeriod"><option v-for="p in periods" :key="p.id" :value="p.id">{{p.period_code}}</option></select>
    <button class="btn accent" v-if="canDispatch" @click="doPostFormal">正式结算回写</button>
    <button class="btn" v-if="canDispatch" :disabled="promoteDisabled" :title="promoteDisabled ? '须先封存本时段出清快照且存在草案' : '草案一键升正'" @click="doPromote">草案升正</button>
    <span class="pill" :class="promoteDisabled ? 'draft' : 'formal'">{{ promoteDisabled ? '未具备升正条件（缺封存快照/草案）' : '可升正：封存快照齐套' }}</span>
  </div>
  <div class="ledger-summary">
    <span>正式条数 {{ formalCount }}</span>
    <span>草案条数 {{ draftCount }}</span>
    <span>累计电量 {{ totalEnergy }} MWh</span>
  </div>
  <table class="data-table stripe">
    <thead><tr><th>时段</th><th>机组</th><th>电量</th><th>电价</th><th>金额</th><th>性质</th><th>快照号</th></tr></thead>
    <tbody>
      <tr v-for="row in filteredLedger" :key="row.id" :class="row.entry_kind">
        <td>{{ row.period_code }}</td><td>{{ row.unit_code }}</td>
        <td class="num">{{ row.energy_mwh }}</td><td class="num">{{ row.price_yuan_mwh }}</td>
        <td class="num">{{ row.amount_yuan }}</td><td><span class="pill" :class="row.entry_kind">{{ row.entry_kind }}</span></td>
        <td class="num">{{ row.snapshot_id ?? '—' }}</td>
      </tr>
    </tbody>
  </table>
  <p class="hint">无已封存出清快照时禁止草案升正；升正后正式行须绑定同时段封存快照号。</p>
</section>`;
