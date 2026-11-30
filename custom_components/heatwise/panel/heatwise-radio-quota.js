import { LitElement, html, svg, css } from "./vendor/lit-core.min.js";

// Spec 015 : quota d'émission radio du dongle. État courant (poussé par le
// panneau à chaque relevé) et historique minute par minute
// (`heatwise/get_radio_quota_history`) : courbe du quota restant, trames
// émises et trames jetées (mises en évidence, FR-012).

const PERIODS = [
  { id: "24h", label: "24 h" },
  { id: "7d", label: "7 jours" },
];

const WIDTH = 1000;
const QUOTA_HEIGHT = 200;
const BARS_HEIGHT = 60;
const GAP = 16;
const AXIS_HEIGHT = 20;
const HEIGHT = QUOTA_HEIGHT + GAP + BARS_HEIGHT + AXIS_HEIGHT;

function seconds(ms) {
  return (ms / 1000).toFixed(1).replace(".", ",");
}

function time(iso) {
  return new Date(iso).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
}

class HeatwiseRadioQuota extends LitElement {
  static properties = {
    hass: { attribute: false },
    quota: { attribute: false },
    _period: { state: true },
    _history: { state: true },
    _error: { state: true },
  };

  static styles = css`
    :host {
      display: block;
      box-sizing: border-box;
      --hw-border: var(--divider-color, #e5e3de);
      --hw-card: var(--card-background-color, #ffffff);
      --hw-text: var(--primary-text-color, #1f1f1d);
      --hw-text-secondary: var(--secondary-text-color, #726f6a);
      --hw-accent: var(--primary-color, #0b84c4);
      --hw-sent: #78909c;
      --hw-discarded: #d32f2f;
      --hw-low: #d97706;
      font-family: var(--paper-font-body1_-_font-family, inherit);
      color: var(--hw-text);
    }
    .header {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
      padding-bottom: 12px;
    }
    .header h2 {
      margin: 0;
      font-size: 18px;
      font-weight: 600;
    }
    .icon-button {
      flex-shrink: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      width: 32px;
      height: 32px;
      border: none;
      background: transparent;
      border-radius: 8px;
      color: var(--hw-text-secondary);
      cursor: pointer;
      --mdc-icon-size: 18px;
    }
    .icon-button:hover {
      background: var(--hw-border);
    }
    .status {
      display: flex;
      flex-wrap: wrap;
      gap: 8px 24px;
      padding: 12px 16px;
      margin-bottom: 16px;
      border: 1px solid var(--hw-border);
      border-radius: 12px;
      background: var(--hw-card);
      font-size: 14px;
    }
    .status .value {
      font-size: 22px;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
    }
    .status .muted {
      color: var(--hw-text-secondary);
    }
    .status.low {
      border-color: rgba(249, 115, 22, 0.4);
      background: rgba(249, 115, 22, 0.08);
    }
    .periods {
      display: inline-flex;
      border: 1px solid var(--hw-border);
      border-radius: 8px;
      overflow: hidden;
    }
    .periods button {
      border: none;
      background: var(--hw-card);
      color: var(--hw-text-secondary);
      padding: 6px 12px;
      font: inherit;
      font-size: 13px;
      cursor: pointer;
    }
    .periods button + button {
      border-left: 1px solid var(--hw-border);
    }
    .periods button.active {
      background: var(--hw-accent);
      color: #fff;
    }
    .legend {
      display: flex;
      flex-wrap: wrap;
      gap: 6px 14px;
      margin: 10px 0;
      font-size: 12px;
      color: var(--hw-text-secondary);
    }
    .legend span {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .swatch-line {
      width: 16px;
      height: 0;
      border-top: 2px solid;
    }
    .swatch-band {
      width: 12px;
      height: 12px;
      border-radius: 3px;
    }
    svg {
      width: 100%;
      height: auto;
      display: block;
      background: var(--hw-card);
      border: 1px solid var(--hw-border);
      border-radius: 12px;
    }
    .axis {
      font-size: 11px;
      fill: var(--hw-text-secondary);
    }
    .grid {
      stroke: var(--hw-border);
      stroke-width: 1;
    }
    .discards {
      margin-top: 8px;
      font-size: 13px;
    }
    .discards.alert {
      color: var(--hw-discarded);
      font-weight: 600;
    }
    .hint,
    .error {
      color: var(--hw-text-secondary);
      font-size: 13px;
    }
    .error {
      color: var(--error-color, #b3261e);
    }
  `;

  constructor() {
    super();
    this._period = "24h";
    this._history = null;
    this._error = null;
    this._requested = null;
  }

  updated(changed) {
    // Nouveau relevé (chaque minute) ou changement de période : relire.
    if ((changed.has("hass") && !this._requested) || changed.has("_period") || changed.has("quota")) {
      this._load();
    }
  }

  async _load() {
    if (!this.hass) return;
    const period = this._period;
    this._requested = period;
    try {
      const history = await this.hass.connection.sendMessagePromise({
        type: "heatwise/get_radio_quota_history",
        period,
      });
      if (this._requested === period) {
        this._history = history;
        this._error = null;
      }
    } catch (err) {
      this._error =
        err && err.code === "history_unavailable"
          ? "Historique indisponible (base d'historique inutilisable)."
          : "Lecture de l'historique impossible.";
    }
  }

  _setPeriod(period) {
    this._period = period;
  }

  _close() {
    this.dispatchEvent(new CustomEvent("close", { bubbles: true, composed: true }));
  }

  _renderStatus() {
    const q = this.quota;
    if (!q || !q.available) {
      return html`<div class="status">
        <div>
          <div class="value">Indisponible</div>
          <div class="muted">
            ${q && q.read_at
              ? `Dernière lecture à ${time(q.read_at)}.`
              : "Le dongle n'a pas encore répondu, ou n'est pas configuré."}
          </div>
        </div>
      </div>`;
    }
    const low = q.wait_seconds > 0 || q.pending_orders > 0;
    return html`<div class="status ${low ? "low" : ""}">
      <div>
        <div class="value">${seconds(q.remaining_ms)} s</div>
        <div class="muted">sur ${seconds(q.capacity_ms)} s — lu à ${time(q.read_at)}</div>
      </div>
      <div>
        <div class="value">${q.pending_orders}</div>
        <div class="muted">ordre(s) en attente</div>
      </div>
      <div>
        <div class="value">${q.wait_seconds > 0 ? `${q.wait_seconds} s` : "—"}</div>
        <div class="muted">
          ${q.wait_seconds > 0
            ? "avant qu'un ordre puisse partir"
            : `quota suffisant (un ordre ≈ ${seconds(q.order_cost_ms)} s)`}
        </div>
      </div>
    </div>`;
  }

  _renderChart() {
    const h = this._history;
    if (!h) return html`<p class="hint">Chargement…</p>`;
    const n = h.remaining_ms.length;
    if (!n || h.remaining_ms.every((v) => v === null)) {
      return html`<p class="hint">Aucun relevé sur cette période.</p>`;
    }
    const x = (i) => (i / n) * WIDTH;
    const step = WIDTH / n;
    const capacity = (this.quota && this.quota.capacity_ms) || 36000;
    const yQuota = (ms) => QUOTA_HEIGHT - (Math.min(ms, capacity) / capacity) * (QUOTA_HEIGHT - 8);

    // Courbe du quota : un segment par suite de cases sans trou.
    const segments = [];
    let current = [];
    h.remaining_ms.forEach((v, i) => {
      if (v === null) {
        if (current.length) segments.push(current);
        current = [];
      } else {
        current.push(`${(x(i) + step / 2).toFixed(1)},${yQuota(v).toFixed(1)}`);
      }
    });
    if (current.length) segments.push(current);

    // Barres : trames émises (gris) et jetées (rouge, au-dessus).
    const barsTop = QUOTA_HEIGHT + GAP;
    const totals = h.sent.map((s, i) => (s || 0) + (h.discarded[i] || 0));
    const maxFrames = Math.max(1, ...totals);
    const yBar = (count) => (count / maxFrames) * BARS_HEIGHT;
    const barWidth = Math.max(step - 0.5, 0.5);

    const start = new Date(h.start).getTime();
    const end = new Date(h.end).getTime();
    const tickMs = this._period === "24h" ? 3 * 3600e3 : 24 * 3600e3;
    const ticks = [];
    for (let t = Math.ceil(start / tickMs) * tickMs; t < end; t += tickMs) {
      const d = new Date(t);
      ticks.push({
        x: ((t - start) / (end - start)) * WIDTH,
        label:
          this._period === "24h"
            ? d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" })
            : d.toLocaleDateString("fr-FR", { weekday: "short", day: "numeric" }),
      });
    }
    const orderLine = yQuota((this.quota && this.quota.order_cost_ms) || 1000);

    return html`
      <svg viewBox="0 0 ${WIDTH} ${HEIGHT}" role="img" aria-label="Historique du quota d'émission radio">
        ${[0, 0.5, 1].map(
          (f) => svg`<line class="grid" x1="0" x2=${WIDTH} y1=${yQuota(capacity * f)} y2=${yQuota(capacity * f)}></line>
            <text class="axis" x="4" y=${yQuota(capacity * f) - 3}>${seconds(capacity * f)} s</text>`
        )}
        <line x1="0" x2=${WIDTH} y1=${orderLine} y2=${orderLine} stroke="var(--hw-low)" stroke-dasharray="4 4"></line>
        ${segments.map(
          (points) =>
            svg`<polyline fill="none" stroke="var(--hw-accent)" stroke-width="2" points=${points.join(" ")}></polyline>`
        )}
        <line class="grid" x1="0" x2=${WIDTH} y1=${barsTop + BARS_HEIGHT} y2=${barsTop + BARS_HEIGHT}></line>
        ${h.sent.map((s, i) =>
          s ? svg`<rect x=${x(i)} width=${barWidth} y=${barsTop + BARS_HEIGHT - yBar(s)} height=${yBar(s)} fill="var(--hw-sent)"></rect>` : ""
        )}
        ${h.discarded.map((d, i) =>
          d
            ? svg`<rect x=${x(i)} width=${Math.max(barWidth, 3)} y=${barsTop + BARS_HEIGHT - yBar((h.sent[i] || 0) + d)} height=${yBar(d)} fill="var(--hw-discarded)"><title>${d} trame(s) jetée(s)</title></rect>`
            : ""
        )}
        ${ticks.map(
          (t) => svg`<line class="grid" x1=${t.x} x2=${t.x} y1="0" y2=${barsTop + BARS_HEIGHT}></line>
            <text class="axis" x=${t.x + 3} y=${HEIGHT - 6}>${t.label}</text>`
        )}
      </svg>
    `;
  }

  _renderDiscards() {
    const h = this._history;
    if (!h) return "";
    const total = h.discarded.reduce((sum, d) => sum + (d || 0), 0);
    const sent = h.sent.reduce((sum, s) => sum + (s || 0), 0);
    if (!total) {
      return html`<p class="discards">${sent} trame(s) émise(s), aucune trame jetée sur la période.</p>`;
    }
    const minutes = h.discarded.filter((d) => d).length;
    return html`<p class="discards alert">
      ${total} trame(s) jetée(s) faute de quota sur la période (${minutes} case(s), en rouge) —
      des ordres ont pu se perdre.
    </p>`;
  }

  render() {
    return html`
      <div class="header">
        <h2>Quota d'émission radio</h2>
        <button class="icon-button" aria-label="Fermer" @click=${this._close}>
          <ha-icon icon="mdi:close"></ha-icon>
        </button>
      </div>
      ${this._renderStatus()}
      <div class="periods" role="group" aria-label="Période">
        ${PERIODS.map(
          (p) => html`<button
            class=${p.id === this._period ? "active" : ""}
            aria-pressed=${p.id === this._period}
            @click=${() => this._setPeriod(p.id)}
          >
            ${p.label}
          </button>`
        )}
      </div>
      <div class="legend">
        <span><i class="swatch-line" style="border-color: var(--hw-accent)"></i>Quota restant</span>
        <span><i class="swatch-line" style="border-color: var(--hw-low); border-top-style: dashed"></i>Coût d'un ordre</span>
        <span><i class="swatch-band" style="background: var(--hw-sent)"></i>Trames émises</span>
        <span><i class="swatch-band" style="background: var(--hw-discarded)"></i>Trames jetées</span>
      </div>
      ${this._error ? html`<p class="error">${this._error}</p>` : this._renderChart()}
      ${this._error ? "" : this._renderDiscards()}
      <p class="hint">
        Le dongle ne peut émettre que 36 s par heure sur la fréquence des radiateurs ; au-delà, il
        jette les trames sans prévenir. Heatwise fait attendre les ordres quand le quota manque.
        En 7 jours, chaque case de 15 min montre le quota le plus bas et le total des trames.
      </p>
    `;
  }
}

customElements.define("heatwise-radio-quota", HeatwiseRadioQuota);
