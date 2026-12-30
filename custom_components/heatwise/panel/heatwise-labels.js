// Libellés partagés par le panneau et le graphique d'historique
// (spec 008, repris par la spec 010).

// « 14:32 » si c'est aujourd'hui, « le 09/10 à 14:32 » sinon.
export function formatMoment(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  const time = date.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
  if (date.toDateString() === new Date().toDateString()) {
    return time;
  }
  const day = date.toLocaleDateString("fr-FR", { day: "2-digit", month: "2-digit" });
  return `le ${day} à ${time}`;
}

// Spec 008 : libellé de l'état de régulation d'une pièce (contrat
// websocket-api.md). `kind` choisit le style : heating, manual, ok, idle,
// alert. Spec 011 : `heating` (facultatif, au moins un radiateur de la
// pièce en chauffe) distingue une chauffe manuelle en cours d'une simple
// suspension — y compris pour une pièce sans sonde. Le graphique
// d'historique ne le passe pas et garde ses libellés.
export function regulationLabel(regulation, heating = false) {
  const { status, reason, suspended_until: until } = regulation;
  if (until && heating) {
    return {
      kind: "manual",
      icon: "mdi:fire",
      text: `Chauffe manuelle jusqu'à ${formatMoment(until)}`,
    };
  }
  switch (status) {
    case "heating":
      // Spec 017 : chauffe lancée d'après la température projetée.
      if (reason === "anticipated_start") {
        return { kind: "heating", icon: "mdi:fire", text: "Chauffe (relance anticipée)" };
      }
      return { kind: "heating", icon: "mdi:fire", text: "Chauffe" };
    case "idle":
      if (reason === "target_reached") {
        return { kind: "ok", icon: "mdi:check-circle-outline", text: "Consigne atteinte" };
      }
      // Spec 016 : coupure avant la consigne, reprise retardée.
      if (reason === "anticipated_stop") {
        return { kind: "ok", icon: "mdi:chart-bell-curve-cumulative", text: "Arrêt anticipé" };
      }
      // Spec 016 US5 : sonde muette tolérée, température stable.
      if (reason === "sensor_silent") {
        return { kind: "idle", icon: "mdi:thermometer-check", text: "Sonde silencieuse (température stable)" };
      }
      if (reason === "min_off") {
        return { kind: "idle", icon: "mdi:timer-sand", text: "Attente après arrêt" };
      }
      // La chaleur encore stockée suffit : la reprise attend.
      if (reason === "stored_heat") {
        return { kind: "idle", icon: "mdi:heat-wave", text: "Chaleur stockée, reprise différée" };
      }
      // Spec 017 : la chaleur arriverait après la fin du créneau.
      if (reason === "slot_ending") {
        return { kind: "idle", icon: "mdi:timer-off-outline", text: "Fin de créneau proche" };
      }
      return { kind: "idle", icon: "mdi:thermostat-auto", text: "Régulée" };
    case "safety_stop": {
      const why = {
        sensor_unavailable: "sonde indisponible",
        sensor_stale: "sonde muette",
        dongle_unreachable: "dongle injoignable",
      }[reason] || reason;
      return { kind: "alert", icon: "mdi:alert-outline", text: `Arrêt de sécurité : ${why}` };
    }
    case "suspended":
      return {
        kind: "idle",
        icon: "mdi:hand-back-right-outline",
        text: `Régulation suspendue (manuel)${until ? ` jusqu'à ${formatMoment(until)}` : ""}`,
      };
    case "not_regulated":
      return {
        kind: "idle",
        icon: "mdi:thermostat-off",
        text:
          reason === "rfplayer_not_configured"
            ? "Non régulée : dongle non configuré"
            : "Non régulée : pas de sonde",
      };
    case "no_radiator":
      // Historique uniquement (spec 010) : pièce sans radiateur.
      return { kind: "idle", icon: "mdi:radiator-off", text: "Sans radiateur" };
    default:
      return null;
  }
}


// Spec 012 (FR-013b) : consigne temporaire en cours sur une pièce, ou
// `null`. Partagé par le pavé et la ligne.
export function temporaryTargetLabel(regulation) {
  const temporary = regulation && regulation.temporary_target;
  if (!temporary || regulation.target_source !== "temporary") {
    return null;
  }
  return `Temporaire jusqu'à ${formatMoment(temporary.until)}`;
}


// Spec 016 : modes de régulation d'une pièce.
export const REGULATION_MODES = [
  { value: "classic", label: "Classique", hint: "Chauffe jusqu'à la consigne, comme avant." },
  {
    value: "observe",
    label: "Observation",
    hint: "Régulation classique ; Heatwise montre où il aurait coupé.",
  },
  {
    value: "anticipated",
    label: "Anticipé",
    hint: "Coupe avant la consigne quand la chaleur stockée suffit.",
  },
];

export function modeLabel(mode) {
  const entry = REGULATION_MODES.find((m) => m.value === mode);
  return entry ? entry.label : mode;
}

// Raison pour laquelle le mode anticipé demandé n'est pas appliqué.
export function fallbackLabel(reason) {
  return (
    {
      learning_not_ready: "apprentissage pas encore prêt",
      latent_unknown: "chauffes récentes inconnues (redémarrage)",
      misses: "deux pics hors de la bande de confort",
      error: "erreur de calcul",
    }[reason] || reason
  );
}

// État de l'apprentissage d'une pièce (contracts/websocket-api.md).
export function learningReasonLabel(reason) {
  return (
    {
      not_enough_cycles: "pas assez de cycles exploitables",
      inaccurate: "prévision encore trop imprécise",
      history_unavailable: "historique indisponible",
      radiators_changed: "radiateurs modifiés, apprentissage repris",
      no_sensor: "pas de sonde",
      scattered: "mesures trop dispersées",
      out_of_bounds: "valeur invraisemblable",
    }[reason] || reason
  );
}

export function discardedLabel(reason) {
  return (
    {
      manual: "chauffe manuelle",
      safety: "arrêt de sécurité",
      truncated: "reprise avant le pic",
      gap: "sonde muette",
      no_effect: "chauffe sans effet",
      uncommanded_heat: "chaleur non commandée",
      radio: "ordres radio incertains",
      delayed: "ordre émis en retard",
      unfollowed: "ordre non suivi",
      outlier: "cycle aberrant",
      latent_unknown: "chauffes antérieures inconnues",
    }[reason] || reason
  );
}

// Spec 018 : verdict du compteur sur un ordre (contracts/websocket-api.md).
const CHECK_RESULTS = {
  followed: "Suivi",
  not_followed: "Non suivi",
  partial: "Suivi en partie",
  unknown: "Indéterminé",
};
const CHECK_REASONS = {
  no_data: "compteur muet",
  unstable: "puissance trop variable",
  mismatch: "variation inexpliquée",
  overlap: "ordres trop rapprochés",
  superseded: "ordre inverse entre-temps",
  not_heating: "radiateur déjà éteint",
  unconfirmed: "marche précédente non confirmée",
};

export function orderCheckLabel(last) {
  const order = last.heating ? "Marche" : "Arrêt";
  const retry = last.attempt > 1 ? ", second essai" : "";
  const reason = last.reason ? ` (${CHECK_REASONS[last.reason] || last.reason})` : "";
  const measured =
    last.measured === null || last.measured === undefined
      ? ""
      : ` — ${last.measured} mesurés pour ${last.expected} W attendus`;
  const result = CHECK_RESULTS[last.result] || last.result;
  return `${result}${reason} : ${order.toLowerCase()} ${formatMoment(last.at)}${retry}${measured}`;
}

export function orderCountsLabel(counts) {
  return (
    `Sur 7 jours — suivis : ${counts.followed}, non suivis : ${counts.not_followed}, ` +
    `en partie : ${counts.partial}, indéterminés : ${counts.unknown}`
  );
}

// Spec 017 : repères de l'historique (table `forecast`).
export function forecastLabel(kind) {
  return (
    {
      anticipated_cut: "Arrêt anticipé — pic prévu",
      shadow_cut: "Coupure simulée — pic prévu",
      anticipated_start: "Relance anticipée — température projetée",
      shadow_start: "Relance simulée — température projetée",
      preheat: "Début du préchauffage — consigne visée",
      shadow_preheat: "Préchauffage simulé — consigne visée",
    }[kind] || kind
  );
}
