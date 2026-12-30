import { LitElement, html, svg, css } from "./vendor/lit-core.min.js";

// Spec 019 : consommation électrique et part du chauffage
// (`heatwise/get_consumption`). Colonnes empilées par heure ou par jour,
// tableau de détail, et réglages du suivi. Lecture seule : rien ici n'agit
// sur les radiateurs.

const PERIODS = [
  { id: "day", label: "Jour" },
  { id: "week", label: "Semaine" },
  { id: "month", label: "Mois" },
];

// Ordre d'empilement, du bas vers le haut. L'estimé garde sa couleur propre :
// il n'est jamais mêlé au chauffage calculé (FR-007).
const SERIES = [
  { id: "heating", label: "Chauffage" },
  { id: "estimated", label: "Estimé (non piloté)" },
  { id: "devices", label: "Appareils mesurés" },
  { id: "other", label: "Reste" },
];

const ROLES = [
  { id: "", label: "Non suivi" },
  { id: "index", label: "Index du compteur" },
  { id: "device", label: "Appareil mesuré" },
];

const CHART_HEIGHT = 240;
const MARGIN = { top: 12, right: 4, bottom: 22, left: 36 };

function kwh(value) {
  if (value === null || value === undefined) return "—";
  const digits = Math.abs(value) >= 100 ? 0 : Math.abs(value) >= 10 ? 1 : 2;
  return `${value.toLocaleString("fr-FR", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })} kWh`;
}

function percent(value) {
  return `${Math.round(value * 100)} %`;
}

function degrees(value) {
  return `${value.toLocaleString("fr-FR", { maximumFractionDigits: 1 })} °C`;
}

// Pas d'axe rond (1, 2 ou 5 × 10ⁿ) pour environ quatre graduations.
function niceStep(max) {
  const raw = max / 4;
  const power = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 5, 10].map((m) => m * power).find((s) => s >= raw);
}

class HeatwiseConsumption extends LitElement {
  static properties = {
    hass: { attribute: false },
    rooms: { attribute: false },
    _period: { state: true },
    _offset: { state: true },
    _data: { state: true },
    _error: { state: true },
    _active: { state: true },
    _width: { state: true },
    _config: { state: true },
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
      --hw-heating: #f47230;
      --hw-estimated: #00b894;
      --hw-devices: #257de0;
      --hw-other: #a3a19c;
      font-family: var(--paper-font-body1_-_font-family, inherit);
      color: var(--hw-text);
    }
    :host([dark]) {
      --hw-heating: #e76624;
      --hw-estimated: #00a888;
      --hw-devices: #338ced;
      --hw-other: #7d7b77;
    }
    .header,
    .controls {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px 12px;
      padding-bottom: 12px;
    }
    .header h2 {
      flex: 1;
      margin: 0;
      font-size: 18px;
      font-weight: 600;
    }
    h3 {
      margin: 20px 0 8px;
      font-size: 14px;
      font-weight: 600;
    }
    button {
      font: inherit;
      cursor: pointer;
    }
    .icon-button {
      display: flex;
      align-items: center;
      justify-content: center;
      width: 36px;
      height: 36px;
      border: none;
      background: transparent;
      border-radius: 8px;
      color: var(--hw-text-secondary);
      --mdc-icon-size: 20px;
    }
    .icon-button:hover:not(:disabled) {
      background: var(--hw-border);
    }
    .icon-button:disabled {
      opacity: 0.35;
      cursor: default;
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
      padding: 8px 12px;
      font-size: 13px;
    }
    .periods button + button {
      border-left: 1px solid var(--hw-border);
    }
    .periods button.active {
      background: var(--hw-accent);
      color: #fff;
    }
    .range {
      display: inline-flex;
      align-items: center;
      font-size: 14px;
      font-weight: 600;
    }
    .tiles {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
      gap: 8px;
      margin-bottom: 16px;
    }
    .tile,
    .card {
      border: 1px solid var(--hw-border);
      border-radius: 12px;
      background: var(--hw-card);
      padding: 12px 14px;
    }
    .tile .value {
      font-size: 21px;
      font-weight: 600;
    }
    .muted,
    .hint {
      color: var(--hw-text-secondary);
      font-size: 13px;
    }
    .error {
      color: var(--error-color, #b3261e);
      font-size: 13px;
    }
    .chart {
      position: relative;
    }
    svg {
      display: block;
      width: 100%;
    }
    .axis {
      font-size: 11px;
      fill: var(--hw-text-secondary);
    }
    .grid {
      stroke: var(--hw-border);
      stroke-width: 1;
    }
    .slot {
      fill: transparent;
      outline: none;
    }
    .slot.active {
      fill: var(--hw-text);
      fill-opacity: 0.06;
    }
    .tooltip {
      position: absolute;
      top: 4px;
      z-index: 1;
      pointer-events: none;
      min-width: 180px;
      padding: 8px 10px;
      border: 1px solid var(--hw-border);
      border-radius: 8px;
      background: var(--hw-card);
      box-shadow: 0 4px 14px rgba(0, 0, 0, 0.15);
      font-size: 12px;
    }
    .tooltip div,
    .legend span {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .tooltip b {
      margin-left: auto;
      padding-left: 12px;
      font-variant-numeric: tabular-nums;
    }
    .swatch {
      flex-shrink: 0;
      width: 10px;
      height: 10px;
      border-radius: 3px;
    }
    .legend {
      display: flex;
      flex-wrap: wrap;
      gap: 6px 14px;
      margin-top: 8px;
      font-size: 12px;
      color: var(--hw-text-secondary);
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 14px;
    }
    td {
      padding: 7px 0;
      border-top: 1px solid var(--hw-border);
    }
    tr:first-child td {
      border-top: none;
    }
    td.number {
      text-align: right;
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }
    td .muted {
      display: block;
      font-size: 12px;
    }
    .config-row {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
      padding: 7px 0;
      border-top: 1px solid var(--hw-border);
      font-size: 14px;
    }
    .config-row .name {
      flex: 1 1 200px;
      min-width: 0;
      overflow-wrap: anywhere;
    }
    .config-row .name .muted {
      display: block;
      font-size: 12px;
    }
    input,
    select {
      box-sizing: border-box;
      min-height: 36px;
      padding: 6px 8px;
      border: 1px solid var(--hw-border);
      border-radius: 8px;
      background: var(--hw-card);
      color: var(--hw-text);
      font: inherit;
      font-size: 14px;
    }
    input[type="number"] {
      width: 84px;
      text-align: right;
    }
    .actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 14px;
    }
    .button {
      min-height: 38px;
      padding: 8px 14px;
      border: 1px solid var(--hw-border);
      border-radius: 9px;
      background: var(--hw-card);
      color: var(--hw-text);
      font-size: 14px;
      font-weight: 600;
    }
    .button.primary {
      border-color: transparent;
      background: var(--hw-accent);
      color: #fff;
    }
  `;

  constructor() {
    super();
    this.rooms = [];
    this._period = "day";
    this._offset = 0;
    this._data = null;
    this._error = null;
    this._active = null;
    this._width = 0;
    this._config = null;
    this._request = 0;
    this._timer = null;
    this._resize = new ResizeObserver(([entry]) => {
      this._width = Math.round(entry.contentRect.width);
    });
  }

  connectedCallback() {
    super.connectedCallback();
    // Nouveau relevé toutes les 5 minutes.
    this._timer = setInterval(() => this._offset === 0 && this._load(), 5 * 60 * 1000);
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    clearInterval(this._timer);
    this._resize.disconnect();
    this._observed = null;
  }

  updated(changed) {
    if (changed.has("hass")) {
      const dark = !!(this.hass && this.hass.themes && this.hass.themes.darkMode);
      this.toggleAttribute("dark", dark);
    }
    if ((changed.has("hass") && !this._request) || changed.has("_period") || changed.has("_offset")) {
      this._load();
    }
    const chart = this.renderRoot.querySelector(".chart");
    if (chart !== this._observed) {
      this._resize.disconnect();
      if (chart) this._resize.observe(chart);
      this._observed = chart;
    }
  }

  async _load() {
    if (!this.hass) return;
    const request = ++this._request;
    try {
      const data = await this.hass.connection.sendMessagePromise({
        type: "heatwise/get_consumption",
        period: this._period,
        offset: this._offset,
      });
      if (request === this._request) {
        this._data = data;
        this._error = null;
      }
    } catch (err) {
      if (request === this._request) {
        this._error =
          err && err.code === "history_unavailable"
            ? "Consommation indisponible (base d'historique inutilisable)."
            : "Lecture de la consommation impossible.";
      }
    }
  }

  _setPeriod(period) {
    this._period = period;
    this._offset = 0;
    this._active = null;
  }

  _move(step) {
    this._offset = Math.min(0, this._offset + step);
    this._active = null;
  }

  _close() {
    this.dispatchEvent(new CustomEvent("close", { bubbles: true, composed: true }));
  }

  _rangeLabel() {
    const start = new Date(this._data.start);
    if (this._data.period === "day") {
      return start.toLocaleDateString("fr-FR", { weekday: "long", day: "numeric", month: "long" });
    }
    if (this._data.period === "month") {
      return start.toLocaleDateString("fr-FR", { month: "long", year: "numeric" });
    }
    const last = new Date(new Date(this._data.end).getTime() - 12 * 3600e3);
    const day = { day: "numeric", month: "short" };
    return `${start.toLocaleDateString("fr-FR", day)} – ${last.toLocaleDateString("fr-FR", day)}`;
  }

  // --- Réglages du suivi ---

  async _openConfig() {
    if (this._config) {
      this._config = null;
      return;
    }
    try {
      const { settings, energy_sources: found } = await this.hass.connection.sendMessagePromise({
        type: "heatwise/get_settings",
      });
      const roles = {};
      settings.energy_entity_ids.forEach((id) => (roles[id] = "index"));
      settings.measured_entity_ids.forEach((id) => (roles[id] = "device"));
      const listed = new Set(found.map((s) => s.entity_id));
      const missing = Object.keys(roles)
        .filter((id) => !listed.has(id))
        .map((id) => ({ entity_id: id, name: `${id} (introuvable)`, kwh: null }));
      this._config = {
        sources: [...found, ...missing],
        roles,
        heaters: settings.unmanaged_heaters.map((h) => ({ ...h, power_w: String(h.power_w) })),
        error: null,
      };
    } catch (err) {
      this._error = "Lecture des réglages impossible.";
    }
  }

  _setHeater(index, changes) {
    const heaters = this._config.heaters.map((h, i) => (i === index ? { ...h, ...changes } : h));
    this._config = { ...this._config, heaters, error: null };
  }

  async _saveConfig() {
    const { roles, heaters } = this._config;
    const ids = (role) => Object.keys(roles).filter((id) => roles[id] === role);
    const cleaned = heaters.map((h) => ({
      name: h.name,
      power_w: Number(h.power_w),
      room_id: h.room_id || null,
    }));
    if (cleaned.some((h) => !Number.isInteger(h.power_w))) {
      this._config = { ...this._config, error: "La puissance doit être un nombre entier de watts." };
      return;
    }
    try {
      await this.hass.connection.sendMessagePromise({
        type: "heatwise/update_settings",
        energy_entity_ids: ids("index"),
        measured_entity_ids: ids("device"),
        unmanaged_heaters: cleaned,
      });
      this._config = null;
      this._load();
    } catch (err) {
      const message = err && err.code === "invalid_energy_setting" ? err.message : null;
      this._config = { ...this._config, error: message || "Enregistrement impossible." };
    }
  }

  _renderConfig() {
    const { sources, roles, heaters, error } = this._config;
    return html`
      <div class="card">
        <h3 style="margin-top: 0">Capteurs d'énergie</h3>
        <p class="hint">
          « Index du compteur » : le ou les index de toute la maison (avec un Linky, un par
          tranche tarifaire). « Appareil mesuré » : une borne de recharge ou une prise qui mesure
          sa propre énergie ; choisir son énergie totale, pas celle de la session.
        </p>
        ${sources.length ? "" : html`<p class="hint">Aucun capteur d'énergie trouvé.</p>`}
        ${sources.map(
          (source) => html`<div class="config-row">
            <span class="name">
              ${source.name}
              <span class="muted">
                ${source.entity_id}${source.kwh === null ? "" : ` — ${kwh(source.kwh)}`}
              </span>
            </span>
            <select
              aria-label="Rôle de ${source.name}"
              @change=${(event) => {
                this._config = {
                  ...this._config,
                  roles: { ...roles, [source.entity_id]: event.target.value },
                  error: null,
                };
              }}
            >
              ${ROLES.map(
                (role) => html`<option
                  value=${role.id}
                  ?selected=${(roles[source.entity_id] || "") === role.id}
                >
                  ${role.label}
                </option>`
              )}
            </select>
          </div>`
        )}

        <h3>Radiateurs non pilotés par Heatwise</h3>
        <p class="hint">
          Leur consommation est estimée en cherchant des sauts de leur puissance au compteur
          électrique choisi dans les paramètres Heatwise. Une pièce avec sonde permet d'écarter les
          erreurs ; sans elle, un appareil de même puissance peut être compté à tort.
        </p>
        ${heaters.map(
          (heater, index) => html`<div class="config-row">
            <input
              type="text"
              class="name"
              placeholder="Nom"
              aria-label="Nom du radiateur"
              .value=${heater.name}
              @input=${(event) => this._setHeater(index, { name: event.target.value })}
            />
            <label>
              <input
                type="number"
                min="100"
                max="5000"
                aria-label="Puissance en watts"
                .value=${heater.power_w}
                @input=${(event) => this._setHeater(index, { power_w: event.target.value })}
              />
              W
            </label>
            <select
              aria-label="Pièce du radiateur"
              @change=${(event) => this._setHeater(index, { room_id: event.target.value || null })}
            >
              <option value="" ?selected=${!heater.room_id}>Sans pièce</option>
              ${this.rooms.map(
                (room) => html`<option value=${room.room_id} ?selected=${room.room_id === heater.room_id}>
                  ${room.name}${room.has_sensor ? "" : " (sans sonde)"}
                </option>`
              )}
            </select>
            <button
              class="icon-button"
              aria-label="Retirer ce radiateur"
              title="Retirer ce radiateur"
              @click=${() => {
                this._config = {
                  ...this._config,
                  heaters: heaters.filter((_, i) => i !== index),
                  error: null,
                };
              }}
            >
              <ha-icon icon="mdi:trash-can-outline"></ha-icon>
            </button>
          </div>`
        )}
        ${error ? html`<p class="error" role="alert">${error}</p>` : ""}
        <div class="actions">
          <button
            class="button"
            @click=${() => {
              this._config = {
                ...this._config,
                heaters: [...heaters, { name: "", power_w: "", room_id: null }],
              };
            }}
          >
            Ajouter un radiateur
          </button>
          <button class="button primary" @click=${this._saveConfig}>Enregistrer</button>
        </div>
      </div>
    `;
  }

  // --- Affichage ---

  _renderTiles() {
    const { totals } = this._data;
    const heating = totals.heating + totals.estimated;
    const tile = (label, value, note) => html`<div class="tile">
      <div class="muted">${label}</div>
      <div class="value">${value}</div>
      <div class="muted">${note}</div>
    </div>`;
    return html`<div class="tiles">
      ${tile(
        "Consommation totale",
        kwh(totals.total),
        totals.outdoor === null ? "" : `${degrees(totals.outdoor)} dehors en moyenne`
      )}
      ${tile(
        "Chauffage",
        kwh(heating),
        totals.share === null
          ? "part inconnue"
          : `${percent(totals.share)} de la consommation relevée`
      )}
      ${tile("Appareils mesurés", kwh(totals.devices), "")}
      ${tile("Reste", kwh(totals.other), "")}
    </div>`;
  }

  _slotLabel(bucket, long) {
    const start = new Date(bucket.start);
    if (this._data.period === "day") {
      const hour = start.getHours();
      return long ? `${hour} h – ${(hour + 1) % 24} h` : `${hour} h`;
    }
    return start.toLocaleDateString(
      "fr-FR",
      long
        ? { weekday: "long", day: "numeric", month: "long" }
        : this._data.period === "week"
          ? { weekday: "short", day: "numeric" }
          : { day: "numeric" }
    );
  }

  _renderChart() {
    const { buckets } = this._data;
    const width = this._width;
    if (!width) return "";
    const sums = buckets.map((b) => SERIES.reduce((sum, s) => sum + (b[s.id] || 0), 0));
    const highest = Math.max(...sums);
    if (!highest) return html`<p class="hint">Aucune consommation connue sur cette période.</p>`;
    const step = niceStep(highest);
    const top = Math.ceil(highest / step) * step;
    const plotWidth = width - MARGIN.left - MARGIN.right;
    const plotHeight = CHART_HEIGHT - MARGIN.top - MARGIN.bottom;
    const slot = plotWidth / buckets.length;
    const bar = Math.min(24, Math.max(3, slot * 0.7));
    const y = (value) => MARGIN.top + plotHeight * (1 - value / top);
    const base = y(0);
    const every = Math.ceil((this._data.period === "week" ? 44 : 30) / slot);
    const ticks = [];
    for (let value = 0; value <= top + step / 2; value += step) ticks.push(value);

    const column = (bucket, i) => {
      const x = MARGIN.left + slot * i + (slot - bar) / 2;
      const parts = SERIES.filter((s) => bucket[s.id] > 0);
      let level = 0;
      return parts.map((s, rank) => {
        const y0 = y(level);
        level += bucket[s.id];
        const last = rank === parts.length - 1;
        // 2 px de fond entre deux parts ; arrondi au seul sommet.
        const y1 = y(level) + (last ? 0 : 2);
        const h = Math.max(0, y0 - y1);
        if (h < 0.5) return "";
        const r = last ? Math.min(4, h, bar / 2) : 0;
        return svg`<path
          fill="var(--hw-${s.id})"
          d="M${x},${y0}v${-(h - r)}q0,${-r} ${r},${-r}h${bar - 2 * r}q${r},0 ${r},${r}v${h - r}z"
        ></path>`;
      });
    };

    return html`
      <svg height=${CHART_HEIGHT} viewBox="0 0 ${width} ${CHART_HEIGHT}" role="group"
        aria-label="Consommation en kWh, par ${this._data.period === "day" ? "heure" : "jour"}"
        @pointerleave=${() => (this._active = null)}>
        ${ticks.map(
          (value) => svg`<line class="grid" x1=${MARGIN.left} x2=${width - MARGIN.right} y1=${y(value)} y2=${y(value)}></line>
            <text class="axis" text-anchor="end" x=${MARGIN.left - 6} y=${y(value) + 4}>${value.toLocaleString("fr-FR", { maximumFractionDigits: 2 })}</text>`
        )}
        ${buckets.map(column)}
        ${buckets.map(
          (bucket, i) => svg`
            ${i % every === 0
              ? svg`<text class="axis" text-anchor="middle" x=${MARGIN.left + slot * (i + 0.5)} y=${base + 16}>${this._slotLabel(bucket, false)}</text>`
              : ""}
            <rect class="slot ${this._active === i ? "active" : ""}" tabindex="0" role="img"
              aria-label="${this._slotLabel(bucket, true)} : ${kwh(bucket.total)}, chauffage ${kwh(bucket.heating)}"
              x=${MARGIN.left + slot * i} y=${MARGIN.top} width=${slot} height=${plotHeight}
              @pointerenter=${() => (this._active = i)}
              @pointerdown=${() => (this._active = i)}
              @focus=${() => (this._active = i)}
              @blur=${() => (this._active = null)}></rect>`
        )}
      </svg>
      ${this._active === null ? "" : this._renderTooltip(buckets[this._active], slot)}
    `;
  }

  _renderTooltip(bucket, slot) {
    const x = MARGIN.left + slot * (this._active + 0.5);
    const side =
      x < this._width / 2 ? `left: ${x + slot / 2 + 6}px` : `right: ${this._width - x + slot / 2 + 6}px`;
    return html`<div class="tooltip" style=${side}>
      <div><strong>${this._slotLabel(bucket, true)}</strong></div>
      ${SERIES.map(
        (s) => html`<div>
          <i class="swatch" style="background: var(--hw-${s.id})"></i>${s.label}<b>${kwh(bucket[s.id])}</b>
        </div>`
      )}
      <div>Total<b>${kwh(bucket.total)}</b></div>
      ${bucket.outdoor === null ? "" : html`<div>Dehors<b>${degrees(bucket.outdoor)}</b></div>`}
    </div>`;
  }

  _renderDetail() {
    const { rooms, heaters, devices, indexes } = this._data;
    const basis = {
      measured: "puissance mesurée au compteur",
      nominal: "puissance nominale",
      missing: "puissance des radiateurs à indiquer dans les paramètres de la pièce",
    };
    const row = (name, note, value) => html`<tr>
      <td>${name}${note ? html`<span class="muted">${note}</span>` : ""}</td>
      <td class="number">${value}</td>
    </tr>`;
    const section = (title, rows) =>
      rows.length ? html`<h3>${title}</h3><div class="card"><table>${rows}</table></div>` : "";
    return html`
      ${section(
        "Chauffage par pièce",
        rooms.map((r) => row(r.name, basis[r.basis], kwh(r.kwh)))
      )}
      ${section(
        "Radiateurs non pilotés (estimation)",
        heaters.map((h) =>
          row(h.name, `${h.runs} marche${h.runs > 1 ? "s" : ""} repérée${h.runs > 1 ? "s" : ""}`, kwh(h.kwh))
        )
      )}
      ${section("Appareils mesurés", devices.map((d) => row(d.name, "", kwh(d.kwh))))}
      ${section("Index du compteur", indexes.map((i) => row(i.name, "", kwh(i.kwh))))}
    `;
  }

  _renderCoverage() {
    const { recorded_since: since, start } = this._data;
    if (!since) {
      return html`<p class="hint">
        Aucun index du compteur enregistré : seul le chauffage calculé est affiché. Choisir les
        index dans les réglages du suivi (roue dentée).
      </p>`;
    }
    if (new Date(since) > new Date(start)) {
      const day = new Date(since).toLocaleDateString("fr-FR", { day: "numeric", month: "long" });
      const hour = new Date(since).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
      return html`<p class="hint">
        Compteur enregistré depuis le ${day} à ${hour} : le total, la part et le reste ne portent
        que sur la durée relevée ; le chauffage affiché couvre toute la période.
      </p>`;
    }
    return "";
  }

  render() {
    return html`
      <div class="header">
        <h2>Consommation électrique</h2>
        <button
          class="icon-button"
          aria-label="Réglages du suivi"
          title="Réglages du suivi"
          aria-expanded=${!!this._config}
          @click=${this._openConfig}
        >
          <ha-icon icon="mdi:cog"></ha-icon>
        </button>
        <button class="icon-button" aria-label="Fermer" title="Fermer" @click=${this._close}>
          <ha-icon icon="mdi:close"></ha-icon>
        </button>
      </div>
      ${this._config ? this._renderConfig() : this._renderBody()}
    `;
  }

  _renderBody() {
    return html`
      <div class="controls">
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
        <div class="range">
          <button class="icon-button" aria-label="Période précédente" @click=${() => this._move(-1)}>
            <ha-icon icon="mdi:chevron-left"></ha-icon>
          </button>
          ${this._data ? this._rangeLabel() : ""}
          <button
            class="icon-button"
            aria-label="Période suivante"
            ?disabled=${this._offset === 0}
            @click=${() => this._move(1)}
          >
            <ha-icon icon="mdi:chevron-right"></ha-icon>
          </button>
        </div>
      </div>
      ${this._error ? html`<p class="error" role="alert">${this._error}</p>` : ""}
      ${this._data
        ? html`
            ${this._renderTiles()}
            <div class="card">
              <div class="chart">${this._renderChart()}</div>
              <div class="legend">
                ${SERIES.map(
                  (s) => html`<span>
                    <i class="swatch" style="background: var(--hw-${s.id})"></i>${s.label}
                  </span>`
                )}
              </div>
            </div>
            ${this._renderCoverage()} ${this._renderDetail()}
          `
        : this._error
          ? ""
          : html`<p class="hint">Chargement…</p>`}
    `;
  }
}

customElements.define("heatwise-consumption", HeatwiseConsumption);
