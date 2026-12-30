"""Heatwise — panneau de gestion des pièces et pilotage des radiateurs
(spec 002 + spec 003).

`async_setup_entry` enregistre le panneau personnalisé, l'API websocket, et
ouvre la connexion série au dongle RFPlayer si un port est configuré
(FR-022) — l'absence de port ne fait pas échouer le setup (installation
antérieure à la spec 003, cf. `research.md`) : le panneau et les pièces
restent disponibles, seules les commandes radiateurs répondent
`rfplayer_not_configured`. Au démarrage, tous les radiateurs déjà
enregistrés sont forcés à l'arrêt (FR-021, principe I de la constitution),
puis la régulation automatique démarre (spec 008, `regulator.py`) : elle
ne rallume une pièce que sur une mesure valide de sa sonde. L'historique
des mesures (spec 010, `history_recorder.py`) démarre ensuite, puis
l'apprentissage thermique (spec 016, `thermal_learner.py`).
"""
from __future__ import annotations

from pathlib import Path

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from . import history_download, llm_api, radiators, websocket_api
from .const import DOMAIN
from .energy_recorder import EnergyRecorder
from .history_recorder import HistoryRecorder
from .order_checker import OrderChecker
from .radio_quota import QuotaMonitor
from .regulator import Regulator
from .rfplayer_client import EmissionEvent, RFPlayerClient
from .thermal_learner import ThermalLearner

PANEL_DIR = Path(__file__).parent / "panel"
STATIC_URL_PREFIX = "/heatwise_static"
PANEL_URL_PATH = "heatwise"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    # La version fait partie de l'URL des fichiers du panneau : après une
    # mise à jour, le navigateur charge le nouveau JavaScript (panneau et
    # modules importés) au lieu de garder l'ancien en cache.
    version = (await async_get_integration(hass, DOMAIN)).version or "dev"
    static_url = f"{STATIC_URL_PREFIX}/{version}"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(static_url, str(PANEL_DIR), cache_headers=False)]
    )

    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL_PATH,
        webcomponent_name="heatwise-panel",
        module_url=f"{static_url}/heatwise-panel.js",
        sidebar_title="Heatwise",
        sidebar_icon="mdi:radiator",
        require_admin=True,
    )

    websocket_api.async_register_commands(hass)

    port = entry.data.get("port")
    client = RFPlayerClient(port) if port else None
    if client is not None:
        await client.async_connect()
    hass.data.setdefault(DOMAIN, {})["client"] = client
    if client is not None:
        # Spec 017 : heure réelle d'émission de chaque ordre, écrite dans
        # l'historique dès qu'il est démarré (rien avant).
        def _on_emission(event: EmissionEvent) -> None:
            recorder = hass.data.get(DOMAIN, {}).get("history")
            if recorder is not None:
                recorder.on_emission(event)
            # Spec 018 : ordre à vérifier au compteur.
            checker = hass.data.get(DOMAIN, {}).get("order_checker")
            if checker is not None:
                checker.on_emission(event)

        client.on_emission = _on_emission

    # Sécurité (principe I, FR-021) : au démarrage, tous les radiateurs
    # déjà enregistrés repartent éteints, qu'ils aient été en chauffe ou
    # non avant l'arrêt de Home Assistant.
    await radiators.async_force_stop_all(hass, client)

    # Spec 008 : la régulation ne reprend qu'après cet arrêt (FR-011).
    regulator = Regulator(hass, client)
    hass.data[DOMAIN]["regulator"] = regulator

    # Spec 018 : prêt avant le premier ordre de la régulation.
    order_checker = OrderChecker(hass, regulator)
    hass.data[DOMAIN]["order_checker"] = order_checker
    await order_checker.async_start()

    await regulator.async_start()

    # Spec 010 : l'historique lit la régulation, il démarre après elle ;
    # une base inutilisable est journalisée sans bloquer le setup.
    history = HistoryRecorder(hass)
    hass.data[DOMAIN]["history"] = history
    await history.async_start()
    history_download.async_register(hass)

    # Spec 016 : apprentissage thermique des pièces, relu dans
    # l'historique (démarré après lui) ; il fournit au régulateur les
    # chauffes des 8 h qui précèdent son démarrage.
    learner = ThermalLearner(hass)
    hass.data[DOMAIN]["thermal_learner"] = learner
    await learner.async_start(regulator.started_at)
    await regulator.async_evaluate()

    # Spec 015 : relevé du quota d'émission radio du dongle chaque minute,
    # écrit dans la base d'historique (démarré après elle).
    quota_monitor = QuotaMonitor(hass, client)
    hass.data[DOMAIN]["radio_quota"] = quota_monitor
    await quota_monitor.async_start()

    # Spec 019 : relevé de la consommation, dans la même base.
    energy = EnergyRecorder(hass)
    hass.data[DOMAIN]["energy"] = energy
    await energy.async_start()

    # Spec 012 : outils pour assistants IA, publiés par le serveur MCP de
    # Home Assistant et sélectionnables par Assist ; retirés au
    # déchargement de l'entrée (research R1).
    entry.async_on_unload(llm_api.async_register(hass))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    try:
        frontend.async_remove_panel(hass, PANEL_URL_PATH)
    except KeyError:
        pass

    domain_data = hass.data.get(DOMAIN)
    quota_monitor = domain_data.pop("radio_quota", None) if domain_data else None
    if quota_monitor is not None:
        await quota_monitor.async_stop()

    energy = domain_data.pop("energy", None) if domain_data else None
    if energy is not None:
        await energy.async_stop()

    order_checker = domain_data.pop("order_checker", None) if domain_data else None
    if order_checker is not None:
        await order_checker.async_stop()

    learner = domain_data.pop("thermal_learner", None) if domain_data else None
    if learner is not None:
        await learner.async_stop()

    history = domain_data.pop("history", None) if domain_data else None
    if history is not None:
        await history.async_stop()

    # Spec 008 (research R7) : arrêter la régulation, puis les radiateurs
    # (best-effort), pour qu'aucun ne chauffe sans pilote après le
    # déchargement.
    regulator = domain_data.pop("regulator", None) if domain_data else None
    if regulator is not None:
        await regulator.async_stop()
        await radiators.async_force_stop_all(hass, regulator.client)

    # Annuler les minuteries de chauffe manuelle *avant* de fermer le
    # client : une minuterie planifiée par `radiators.async_set_heating`
    # referme sur l'instance de client courante et ne doit jamais
    # s'exécuter après sa fermeture (cf. research.md).
    radiators.async_cancel_all_auto_off_timers(hass)

    if domain_data is not None:
        client = domain_data.pop("client", None)
        if client is not None:
            client.on_emission = None
            await client.async_close()

    return True
