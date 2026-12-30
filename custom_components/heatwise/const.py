"""Constantes partagées du plugin Heatwise."""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "heatwise"

# Événement émis après toute modification de la programmation ou des
# paramètres généraux (spec 005), avec `{"room_ids": [...] | None}`
# (`None` = modification concernant toute la maison). Cf.
# `specs/005-heatwise-calendrier/research.md` R7.
EVENT_SCHEDULE_UPDATED = "heatwise_schedule_updated"

# --- Appairage d'une sonde Zigbee (spec 007) ---
# ZHA est facultatif : Heatwise n'importe rien de
# `homeassistant.components.zha` et n'appelle que ce qui suit
# (cf. specs/007-heatwise-appairage-sonde/research.md R2, R3).
ZHA_DOMAIN = "zha"
ZHA_SERVICE_PERMIT = "permit"
# Signal dispatcher interne de ZHA (`ZHA_GW_MSG`), non garanti stable :
# celui que relaie la commande `zha/devices/permit` au frontend (R3).
ZHA_GW_MSG_SIGNAL = "zha_gateway_message"
ZHA_MSG_DEVICE_JOINED = "device_joined"
ZHA_MSG_DEVICE_FULLY_INITIALIZED = "device_fully_initialized"
# Cluster Zigbee « Temperature Measurement », lu dans la signature de
# l'appareil pour distinguer une non-sonde d'une sonde dont ZHA n'a pas
# créé les entités (research R4bis).
ZHA_TEMPERATURE_CLUSTER = 0x0402

# Délais de la session d'appairage (R5).
PAIRING_DURATION = timedelta(seconds=180)
PAIRING_CONFIG_TIMEOUT = timedelta(seconds=120)
PAIRING_ENTITIES_TIMEOUT = timedelta(seconds=10)
PAIRING_SETTLE_DELAY = timedelta(seconds=2)
# Attente des capteurs après le rechargement de ZHA qui répare une sonde
# appairée sans capteurs (research R4ter).
PAIRING_RELOAD_ENTITIES_TIMEOUT = timedelta(seconds=30)

# --- Régulation automatique (spec 008) ---
# Événement émis quand l'état de régulation d'une ou plusieurs pièces
# change, avec `{"room_ids": [...]}` (research R8).
EVENT_REGULATION_UPDATED = "heatwise_regulation_updated"
# Spec 015 : état du quota d'émission radio du dongle, après chaque relevé.
EVENT_RADIO_QUOTA_UPDATED = "heatwise_radio_quota_updated"
# Capacité du quota d'émission sur 868,35 MHz : 1 % de l'heure (36 s).
QUOTA_CAPACITY_MS = 36000
# Signal dispatcher interne émis après ajout ou suppression d'un
# radiateur : la régulation réévalue toutes les pièces (research R4).
SIGNAL_RADIATORS_CHANGED = "heatwise_radiators_changed"
# Réévaluation au moins chaque minute à défaut d'événement (FR-007).
REGULATION_TICK = timedelta(seconds=60)
# Renvoi de l'ordre courant de chaque radiateur, sous la coupure matérielle
# d'1 h du récepteur X2D. 20 min (5 min en spec 011) : le quota d'émission
# du dongle (36 s/h sur 868,35 MHz, ≈ 1 s par ordre) ne permet pas plus
# d'une quarantaine d'ordres par heure, tous radiateurs confondus
# (constaté le 2026-11-30, cf. docs/rfplayer-x2d.md).
REGULATION_RESEND = timedelta(minutes=20)
# --- Vérification des ordres au compteur (spec 018) ---
# Observation : verdicts seulement ; renvoi : un ordre non suivi est
# renvoyé une fois, puis signalé.
ORDER_CHECK_OBSERVE = "observe"
ORDER_CHECK_RESEND = "resend"
ORDER_CHECK_MODES = (ORDER_CHECK_OBSERVE, ORDER_CHECK_RESEND)
RADIATOR_POWER_MIN = 100
RADIATOR_POWER_MAX = 5000
# --- Consommation électrique (spec 019) ---
ENERGY_RECORD_MINUTES = 5
# Ordres suivis pris en compte pour la puissance réelle d'une pièce.
CALIBRATION_PERIOD = timedelta(days=30)

# Période des décomptes affichés par radiateur.
ORDER_CHECK_PERIOD = timedelta(days=7)
# Suspension de la régulation d'une pièce après une action manuelle
# (FR-015, research R6).
MANUAL_SUSPENSION = timedelta(hours=1)

# --- Arrêt anticipé appris (spec 016) ---
# Modes de régulation d'une pièce (research R7) ; absent = classique.
REGULATION_MODE_CLASSIC = "classic"
REGULATION_MODE_OBSERVE = "observe"
REGULATION_MODE_ANTICIPATED = "anticipated"
REGULATION_MODES = (
    REGULATION_MODE_CLASSIC,
    REGULATION_MODE_OBSERVE,
    REGULATION_MODE_ANTICIPATED,
)
# Durées minimales de marche et d'arrêt en mode anticipé (research R5) :
# très au-dessus du délai de ~1 min 30 entre deux trames d'un récepteur.
MIN_ON = timedelta(minutes=10)
MIN_OFF = timedelta(minutes=15)
# Historique de chauffe nécessaire pour connaître la charge de la
# stéatite (4 × la plus grande constante de la grille, research R2).
LATENT_HISTORY = timedelta(hours=8)
# Recalcul périodique de l'apprentissage : un cycle clos est pris en compte
# au plus 15 min après son pic (research R4).
LEARNING_REFRESH = timedelta(minutes=15)
# Bande élargie hors de laquelle un pic compte comme un raté (research R6).
# Spec 017 (R9) : le seuil bas passe de 0,3 à 0,6 °C ; avec un pic visé à
# consigne + 0,2 °C, c'est une erreur de 0,8 °C, signe d'un modèle faux.
MISS_BELOW = 0.6
MISS_ABOVE = 0.8
MISSES_BEFORE_FALLBACK = 2
# --- Pilotage anticipé (spec 017) ---
# Pic visé au-dessus de la consigne par l'arrêt anticipé (research R7).
PEAK_AIM = 0.2
# Préchauffage : avance maximale (et horizon de recherche d'une hausse),
# hausse minimale préchauffée (research R8).
PREHEAT_MAX = timedelta(hours=2)
PREHEAT_MIN_RISE = 0.5
# Répétition de l'ordre d'arrêt après une coupure de régulation, et délai
# au-delà duquel elle est abandonnée (research R11).
STOP_REPEAT_DELAY = timedelta(minutes=3)
STOP_REPEAT_GIVE_UP = timedelta(minutes=10)
# Sonde silencieuse (US5, research R11) : silence toléré au plus 12 h, si
# la température a varié d'au plus 0,2 °C dans l'heure précédant la
# dernière mesure, observée au moins 45 min.
SILENT_MAX = timedelta(hours=12)
SILENT_TREND_WINDOW = timedelta(minutes=60)
SILENT_TREND_MAX = 0.2
SILENT_MIN_OBSERVED = timedelta(minutes=45)
# Événement émis après un recalcul de l'apprentissage, `{"room_ids": [...]}`.
EVENT_THERMAL_LEARNING_UPDATED = "heatwise_thermal_learning_updated"

# --- Historique des mesures (spec 010) ---
# Fréquence d'enregistrement, en minutes (FR-009).
HISTORY_INTERVAL_DEFAULT = 10
HISTORY_INTERVAL_MIN = 1
HISTORY_INTERVAL_MAX = 60
# Base SQLite propre à Heatwise, dans le dossier de configuration HA
# (research R1).
HISTORY_DB_FILENAME = "heatwise_history.db"
# Périodes du graphique et pas minimal de regroupement, en secondes
# (research R6).
HISTORY_PERIODS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
HISTORY_PERIOD_STEPS = {"24h": 60, "7d": 900, "30d": 3600}
# Statut enregistré pour une pièce sans radiateur (data-model.md).
HISTORY_STATUS_NO_RADIATOR = "no_radiator"
# Source de température extérieure (spec 013, research R4) : capteur de
# température ou entité météo.
OUTDOOR_DOMAINS = ("sensor", "weather")
OUTDOOR_DEVICE_CLASS = "temperature"

# --- Assistant IA / MCP (spec 012) ---
# API LLM enregistrée auprès de Home Assistant, publiée par le serveur
# MCP natif (`mcp_server`) et sélectionnable par Assist (research R1).
LLM_API_ID = "heatwise"
LLM_API_NAME = "Heatwise"
# Bornes d'une consigne temporaire (research R10).
TEMPORARY_TARGET_MIN = timedelta(minutes=30)
TEMPORARY_TARGET_MAX = timedelta(hours=24)
# Taille maximale des réponses d'historique (research R8).
LLM_SERIES_MAX_POINTS = 100
LLM_TARGET_CHANGES_MAX = 50
