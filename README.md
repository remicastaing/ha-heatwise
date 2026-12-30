# Heatwise

Pilotage intelligent de radiateurs pilotés par thermostat X2D (Delta Dore)
pour Home Assistant.

Développé et documenté dans le dépôt privé
[HA-perso](https://github.com/remicastaing/HA-perso). Ce dépôt est publié
automatiquement à chaque version (voir `CLAUDE.md` du dépôt privé).

## Statut

Une première implémentation (association matérielle, pièces/radiateurs,
programmation, régulation automatique) a été développée puis abandonnée :
le périmètre couvert par les user stories était trop large pour une
première itération. Voir
`specs/001-heatwise-heating-control-abandoned/STATUS.md` du dépôt privé.

L'itération `specs/002-heatwise-panel-pieces/` a reconstruit la première
brique visuelle : un panneau personnalisé affichant les pièces, avec
création de pièce depuis le panneau.

L'itération `specs/003-heatwise-ajout-radiateur/` a ajouté l'appairage
d'un radiateur au dongle RFPlayer et son pilotage manuel marche/arrêt.
Les itérations suivantes ont ajouté la programmation (spec 005), les
sondes (specs 006 et 007) puis la régulation automatique de chaque pièce
(`specs/008-heatwise-regulation-auto/`), puis le renommage et la
suppression d'une pièce depuis le panneau
(`specs/009-heatwise-renommer-supprimer-piece/`), l'historique
des températures et de l'hygrométrie
(`specs/010-heatwise-historique-mesures/`), et enfin la chauffe 1 h d'une
pièce, l'affichage de la version et des mises à jour, et le renvoi
périodique des ordres (`specs/011-heatwise-panneau-maj-chauffe/`, 20 min
depuis la 0.0.26),
l'assistant IA via MCP (`specs/012-heatwise-mcp-llm-api/`) et la
température extérieure avec l'historique de toute la maison
(`specs/013-heatwise-banc-thermique/`).

Le protocole radio est documenté en détail dans `docs/rfplayer-x2d.md` du
dépôt privé (essais réels sur du matériel Delta Dore / RFPlayer).

## Installation

### Via HACS

1. Ajouter ce dépôt comme dépôt personnalisé HACS (catégorie « Intégration »).
2. Installer « Heatwise », puis redémarrer Home Assistant.
3. Paramètres → Appareils et services → Ajouter une intégration → Heatwise
   → renseigner le **port du dongle RFPlayer** (voir ci-dessous).

### Port du dongle RFPlayer

Le port est demandé à l'installation, et peut être modifié plus tard
depuis Paramètres → Appareils et services → Heatwise → **Reconfigurer**.
Deux formes sont acceptées :

- un chemin de périphérique série, par exemple `/dev/ttyUSB0` (dongle
  branché directement sur le Raspberry Pi) ;
- une URL réseau `socket://hôte:port`, utile en développement quand le
  dongle est branché sur un autre ordinateur et relayé par
  `dev/tools/rfplayer_bridge.py` du dépôt privé (ex.
  `socket://mon-mac:4000`).

Une installation qui date d'avant cette itération (aucun port renseigné)
continue de fonctionner : le panneau et les pièces restent disponibles,
seul l'ajout ou le pilotage d'un radiateur nécessite de renseigner le
port au préalable (via « Reconfigurer »).

## Configuration

Toute la configuration se fait depuis le panneau **Heatwise** de la barre
latérale (jamais depuis les paramètres de l'intégration, hors port du
dongle ci-dessus) :

1. **Créer une pièce** avec le bouton « + Créer une pièce » — une pièce
   Heatwise est directement une Zone Home Assistant (Paramètres → Zones).
2. **Associer une sonde** (température et humidité) : bouton
   « + Thermomètre » du pavé d'une pièce sans sonde → choisir un capteur
   de température parmi ceux de Home Assistant (la sonde doit d'abord
   être appairée, par exemple via ZHA) ; le capteur d'humidité du même
   appareil est présélectionné → « Associer ». L'association est
   enregistrée dans les réglages natifs de la Zone (Paramètres → Zones),
   et l'appareil de la sonde est rangé dans la pièce. Une sonde déjà
   associée à une pièce n'est pas proposée pour une autre. Le pavé
   affiche ensuite la température et l'humidité en direct ; il indique
   « Sonde indisponible » si Home Assistant la déclare indisponible ou
   si aucune mesure n'est arrivée depuis plus d'une heure, et une icône
   de pile faible à 20 % ou moins. La section « Sonde » des paramètres
   de la pièce permet de la changer ou de la dissocier. Une sonde choisie
   directement dans Paramètres → Zones est prise en compte de la même
   façon.

   **Sonde neuve (Zigbee, ZHA)** : dans la même fenêtre, « Appairer une
   nouvelle sonde » ouvre le réseau Zigbee 3 minutes et affiche la
   manipulation à faire sur la sonde. Dès que la sonde a rejoint le
   réseau et que ses capteurs existent, elle est associée
   automatiquement à la pièce (température et, s'il existe, humidité) ;
   elle garde le nom donné par Home Assistant. « Arrêter » ou fermer la
   fenêtre referme le réseau. Un appareil qui ne mesure pas la
   température reste dans Home Assistant sans être associé. Si ZHA
   termine la configuration d'une sonde sans créer ses capteurs (cas
   fréquent avec les sondes sur pile qui se réannoncent pendant leur
   configuration), Heatwise recharge l'intégration ZHA une fois — les
   appareils Zigbee sont indisponibles quelques secondes — puis associe
   la sonde. Le bouton
   n'apparaît que si l'intégration ZHA est chargée. Limite connue : la
   détection s'appuie sur un message interne de ZHA, à revérifier après
   une mise à jour majeure de Home Assistant.
3. **Ajouter un radiateur** : bouton « + Radiateur » (sur le pavé d'une
   pièce sans radiateur, ou depuis ses paramètres) →
   1. mettre le récepteur du radiateur en attente d'appairage (le message
      affiché décrit la manipulation et prévient que cela remplace tout
      thermostat qui pilote actuellement ce radiateur) → « C'est fait » ;
   2. vérifier que le voyant TH du récepteur passe au vert fixe, puis
      « Appairage réussi » (ou « Réessayer »/« Abandonner » sinon) ;
   3. **test de chauffe** (facultatif, « Passer le test » pour l'éviter,
      environ 3 min) : Heatwise envoie un ordre de chauffe ; vérifier que
      le voyant rouge du récepteur s'allume (« Oui »), puis qu'il s'éteint
      après l'ordre d'arrêt (« Oui »). Le récepteur ignore un ordre reçu
      moins de 2 min après le précédent : le panneau affiche le temps
      d'attente avant chaque ordre. Sur « Non », renvoyer l'ordre, reprendre
      l'appairage ou abandonner. Le radiateur est arrêté de lui-même au plus
      tard 2 min 30 après l'ordre de chauffe (même si le panneau est
      fermé) ; abandonner l'arrête puis le dissocie ;
   4. ajuster le nom proposé par défaut (« <pièce> n°x ») si besoin, puis
      « Enregistrer ».
4. Le bouton « paramètres » (icône ⚙) de chaque pièce liste ses
   radiateurs, chacun avec une icône indiquant s'il chauffe. Cliquer sur
   l'icône allume ou éteint manuellement ce radiateur ; une chauffe
   manuelle s'arrête automatiquement après 1 h.

   **Chauffer 1 h** : le bouton « Chauffer 1 h » en pied de pavé (ou sur
   la ligne, en affichage liste) met en chauffe tous les radiateurs de la
   pièce et suspend sa régulation ; le pavé affiche « Chauffe manuelle
   jusqu'à HH:MM ». Un nouvel appui relance l'heure ; « Arrêter la
   chauffe » y met fin aussitôt. À l'échéance, les radiateurs reçoivent
   un ordre d'arrêt et la pièce reprend son fonctionnement normal. La
   chauffe est acceptée même si la sonde est indisponible ou en mode
   vacances ; un redémarrage de Home Assistant l'annule.
5. **Régulation automatique** : toute pièce qui a au moins un radiateur
   et une sonde est régulée, sans réglage à activer. Ses radiateurs
   chauffent quand la température mesurée passe sous « consigne −
   0,3 °C » et s'arrêtent dès que la consigne est atteinte (consigne
   courante de la programmation). Le pavé indique l'état : « Chauffe »,
   « Consigne atteinte », « Régulée », « Arrêt de sécurité » (avec la
   raison), « Régulation suspendue (manuel) jusqu'à HH:MM » ou « Non
   régulée ». Une action manuelle sur un radiateur suspend la régulation
   de toute la pièce pendant 1 h. Une pièce sans sonde n'est jamais
   chauffée par la régulation.
6. L'en-tête du panneau affiche la **version** de Heatwise et regroupe
   les actions générales ; un bouton y bascule l'affichage entre pavés et
   liste (choix mémorisé par navigateur).

   **Mises à jour** : si une entité `update` annonce les versions de
   Heatwise (installation via la Marketplace de Home Assistant ou via
   HACS), le panneau lui demande de vérifier
   le dépôt à son ouverture (au plus une fois par heure) ; cliquer sur la
   version dans l'en-tête force la vérification. Quand une version plus récente existe, un bandeau
   l'indique, avec le lien vers les notes de version et un bouton
   « Mettre à jour » : après confirmation, la version est installée puis
   Home Assistant redémarre automatiquement, et la page se recharge
   d'elle-même avec le nouveau panneau. Sans HACS, seule la version
   s'affiche. La vérification passe par la commande du magasin
   (`marketplace/repository/refresh` ou `hacs/repository/refresh`, non
   documentées), à défaut par `homeassistant.update_entity` ;
   « Actualiser les informations » dans le magasin reste possible.
7. **Renommer une pièce** : section « Pièce » des paramètres de la pièce
   → modifier le nom → « Renommer ». La Zone Home Assistant est renommée
   (Paramètres → Zones affiche le même nom) ; radiateurs, programmation
   et sonde ne changent pas, aucun appareil n'est renommé. Un nom vide
   ou déjà porté par une autre pièce (casse et espaces ignorés) est
   refusé.
8. **Supprimer une pièce** : bouton « Supprimer la pièce » en bas de ses
   paramètres. Tant que la pièce a des radiateurs, la suppression est
   refusée : supprimez-les d'abord (icône corbeille, qui éteint puis
   dissocie chaque récepteur). Sinon, une confirmation récapitule ce qui
   disparaît : la Zone et la programmation de la pièce sont supprimées ;
   la sonde reste dans Home Assistant, sans zone. Aucun ordre radio
   n'est envoyé.

   **Pièce supprimée dans Paramètres → Zones** : Heatwise éteint ses
   radiateurs (nouvel essai chaque minute si le dongle est injoignable),
   efface sa programmation et la retire de la régulation. Les radiateurs
   ne sont pas dissociés automatiquement : ils apparaissent dans
   l'encart « Radiateurs sans pièce » de la vue principale, d'où on les
   supprime (arrêt puis dissociation). Un radiateur sans pièce ne
   chauffe jamais. Une pièce recréée ensuite sous le même nom part
   vierge.

   L'historique d'une pièce supprimée est conservé mais n'est plus
   consultable ; une pièce recréée sous le même nom repart avec un
   historique vide.
9. **Historique** : icône « courbe » du pavé, ou bouton « Historique »
   des paramètres de la pièce. Le graphique montre la température et
   l'humidité mesurées, la consigne (en pointillés) et, en fond, les
   périodes de chauffe, de régulation suspendue, d'arrêt de sécurité ou
   de pièce non régulée, sur 24 h, 7 jours ou 30 jours. Toucher ou
   survoler la courbe affiche les valeurs et l'état à cet instant. Une
   sonde indisponible, muette depuis plus d'1 h, ou Home Assistant
   arrêté laissent un trou : aucune valeur n'est inventée.

   Chaque point est la moyenne des mesures valables reçues pendant
   l'intervalle. La fréquence d'enregistrement se règle dans les
   paramètres Heatwise (icône ⚙ de la barre d'outils) : de 1 à 60 min,
   10 min par défaut, prise en compte immédiatement. L'historique est
   conservé sans limite de durée dans `heatwise_history.db` (dossier de
   configuration de Home Assistant, inclus dans ses sauvegardes) :
   environ 1 Mo par pièce et par an à 10 min, dix fois plus à 1 min.
   Le bouton « Télécharger la base d'historique » de ces paramètres
   (administrateurs seulement) en fournit une copie complète, sans effet
   sur l'enregistrement ni sur la régulation.
10. **Température extérieure** : dans les paramètres Heatwise (icône ⚙),
   choisir un capteur de température ou une entité météo. Sa valeur
   actuelle s'affiche dans la barre d'outils et elle est enregistrée dans
   l'historique avec les mêmes règles que les sondes des pièces (pour une
   entité météo : la température actuelle, jamais la prévision). Elle
   n'a **aucun effet sur la régulation** : elle sert à l'analyse.
   L'historique de chaque pièce affiche la courbe extérieure, masquable.
11. **Historique de toute la maison** : bouton « Historique » de la barre
   d'outils. Un graphique par pièce, les uns sous les autres (température,
   humidité, consigne, états de régulation et extérieur), sur une période
   commune (24 h, 7 jours, 30 jours) ; la courbe extérieure se masque pour
   tous les graphiques depuis la légende.
12. **Arrêt anticipé** (radiateurs à accumulation) : un radiateur à
   stéatite continue de chauffer la pièce après sa coupure, et la règle
   classique (arrêt à la consigne) fait dépasser la consigne de près de
   2 °C. Dans les paramètres de la pièce, section « Régulation », choisir :
   - **Classique** (par défaut) : chauffe sous consigne − 0,3 °C, arrêt à
     la consigne ;
   - **Observation** : régulation classique ; Heatwise calcule où il
     aurait coupé, et l'historique le montre (repère en pointillés, pic
     prévu) ;
   - **Anticipé** : Heatwise décide d'après la température que la pièce
     aura, pas d'après celle qu'elle a (la sonde ne voit la chaleur
     qu'environ 30 min après l'ordre) :
     - *arrêt anticipé* : coupe dès que le pic prévu après la coupure
       atteint la consigne + 0,2 °C, au plus tôt 10 min après le début de
       la chauffe ;
     - *relance anticipée* : relance quand la température prévue à la fin
       du retard au démarrage passera sous consigne − 0,3 °C, sans
       attendre que la sonde y soit — jamais avant que la chaleur de la
       chauffe précédente soit arrivée, ni moins de 15 min après une
       coupure ;
     - *préchauffage* : avant un créneau plus chaud d'au moins 0,5 °C,
       commence à chauffer pour que la consigne soit atteinte au début du
       créneau (avance = retard + écart à combler / vitesse de montée, au
       plus 2 h). La consigne affichée et historisée reste celle du
       programme ; le panneau indique « Préchauffage pour 21° … ». Une
       consigne temporaire posée à la main n'est pas préchauffée ;
     - en fin de créneau, plus de relance si la chaleur arriverait après
       sa fin.

     L'arrêt à la consigne reste garanti et les sécurités sont inchangées.
     En **Observation**, relances et préchauffages sont calculés, affichés
     et enregistrés (repères en pointillés) sans être appliqués.

   Heatwise apprend seul, pour chaque pièce équipée d'une sonde et d'un
   radiateur, combien la pièce monte encore après une coupure selon la
   chaleur stockée dans la stéatite, à partir des cycles de chauffe des
   14 derniers jours de l'historique (recalcul toutes les 15 min). Sont
   écartés les cycles douteux : chauffe manuelle, coupure de sécurité,
   sonde muette, reprise avant le pic, chauffe sans effet, chaleur non
   commandée (appoint), ordres radio jetés par le dongle. L'apprentissage
   est « prêt » à partir de 3 cycles exploitables et d'une erreur moyenne
   de prévision du pic d'au plus 0,5 °C ; il repart de zéro si les
   radiateurs de la pièce changent. Tant qu'il n'est pas prêt, après un
   redémarrage sans historique récent, ou après deux pics consécutifs
   nettement hors cible (plus de 0,6 °C sous la consigne ou plus de
   0,8 °C au-dessus), une pièce en mode anticipé est régulée comme en
   classique, et le panneau l'indique avec la raison.

   Heatwise apprend aussi, sur les mêmes cycles, le **retard au
   démarrage** (temps entre l'ordre de marche et la première hausse de
   0,2 °C, sur les départs à froid ; prêt à partir de 3 cycles
   concordants) et la **vitesse de montée** (°C/h une fois le retard
   passé, sur les chauffes d'au moins retard + 15 min ; une chauffe
   suffit). Ils ne s'apprennent qu'avec un historique au pas de 2 min au
   plus (réglage « Fréquence d'enregistrement » à 1 min conseillé). Une
   valeur prête est conservée quand les cycles récents manquent, avec sa
   date. Sans retard appris, pas de relance anticipée ; sans vitesse, pas
   de préchauffage ; si l'arrêt anticipé n'est pas effectif, ni l'un ni
   l'autre.

   **Ordres radio** : après chaque coupure décidée par la régulation
   (tous modes), l'ordre d'arrêt est répété une fois 3 min plus tard.
   L'heure réelle d'émission de chaque ordre (ou son abandon) est
   enregistrée dans la table `emission` de la base d'historique, avec
   l'heure de la demande ; un cycle dont un ordre est parti plus d'une
   minute après sa demande est écarté de l'apprentissage (« ordre émis en
   retard »).
13. **Sondes silencieuses** : certaines sondes (Sonoff SNZB-02D) ne
   rapportent la température qu'à chaque variation d'environ 0,2 °C et se
   taisent quand elle est stable. Avec l'option « Tolérer les sondes
   silencieuses » des paramètres Heatwise (activée par défaut), une sonde
   muette depuis plus d'1 h (et moins de 12 h) d'une pièce **qui ne chauffe
   pas**, dont la température a varié d'au plus 0,2 °C dans l'heure
   précédant sa dernière mesure, garde sa dernière valeur : la pièce
   affiche « Sonde silencieuse » au lieu d'un arrêt de sécurité, et
   l'historique n'a pas de trou. Une valeur silencieuse ne déclenche
   jamais de chauffe (une baisse de température produit une nouvelle
   mesure) ; pendant une chauffe, un silence reste un arrêt de sécurité.

   Avec ZHA, une sonde dont la température ne change pas n'est pas muette
   pour autant : elle continue d'émettre, mais ZHA ne met l'état à jour
   que si la valeur diffère. Heatwise date donc la dernière preuve de vie
   d'une sonde ZHA par la dernière trame reçue de l'appareil : tant
   qu'elle a moins d'1 h, la dernière valeur reste une mesure fraîche et
   la pièce est régulée normalement (elle chauffe si la consigne monte).
   Les règles ci-dessus ne s'appliquent qu'à une sonde dont plus aucune
   trame n'arrive.
14. **Vérification des ordres au compteur** (facultatif) : la radio X2D est à
   sens unique, un radiateur ne confirme jamais un ordre. Heatwise peut le
   vérifier à la puissance de toute la maison, donnée par un capteur
   rafraîchi toutes les quelques secondes (module sur compteur
   communicant, pince de mesure…) :
   1. dans les paramètres Heatwise (icône ⚙), choisir le **compteur
      électrique**. Avec un module ZLinky sur compteur Linky, prendre la
      puissance **apparente** (VA) : la puissance active affichée par ZHA
      reste à 0 ;
   2. dans les paramètres de chaque pièce, indiquer la **puissance** de
      chaque radiateur (100 à 5000 W). Une pièce dont un radiateur n'a pas
      la sienne n'est pas vérifiée.

   Environ 1 min 30 après chaque changement d'ordre, Heatwise compare la
   puissance d'avant et d'après : « suivi », « non suivi », « suivi en
   partie » (un radiateur sur deux) ou « indéterminé » avec sa raison (deux
   pièces commandées à moins d'une minute environ, autre appareil mis en
   route, compteur muet…). Le dernier verdict et le décompte sur 7 jours
   s'affichent sous chaque radiateur ; tout est conservé dans la table
   `order_check` de la base d'historique. Un cycle dont un ordre n'a pas été
   suivi est écarté de l'apprentissage.

   Réglage « Ordre non suivi » :
   - **Observation** (par défaut) : rien d'autre n'est fait. À garder
     quelques jours, le temps de voir si les verdicts sont justes ;
   - **Renvoi** : un ordre non suivi, ou suivi en partie, est renvoyé une
     seule fois, s'il est toujours d'actualité. S'il échoue encore, une
     notification de Home Assistant signale la pièce ; elle disparaît au
     premier ordre suivi. Un verdict indéterminé ne déclenche jamais rien.
15. **Consommation électrique** (facultatif) : le bouton **Consommation**
   montre, par jour, semaine ou mois, la consommation de la maison et la
   part du chauffage. Dans ses réglages (icône ⚙ de cet écran) :
   1. donner le rôle **Index du compteur** à l'énergie totale de la maison
      (avec un module ZLinky, chaque tranche tarifaire utilisée) ;
   2. donner le rôle **Appareil mesuré** à ce qui compte sa propre énergie :
      borne de recharge, prise connectée (son énergie totale, pas celle de
      la session) ;
   3. déclarer les **radiateurs non pilotés** par Heatwise : nom, puissance
      et, si elle a une sonde, pièce.

   Comment chaque part est obtenue :
   - **total** et **appareils mesurés** : index relevés toutes les 5 minutes,
     à partir du moment où ils sont choisis. Le passé n'est pas récupéré ;
   - **chauffage** : durée de marche des ordres émis × puissance des
     radiateurs (point 14), corrigée par les verdicts du compteur. À partir
     de trois ordres suivis en 30 jours, la puissance mesurée au compteur
     remplace la puissance indiquée ;
   - **estimé** : marches des radiateurs non pilotés, reconnues à un saut de
     leur puissance qu'aucun ordre n'explique. Il faut avoir choisi le
     compteur électrique (point 14). C'est une estimation : un appareil de
     même puissance (chauffe-eau…) peut être compté à tort, surtout sans
     sonde, et une marche de moins de 5 minutes est ignorée ;
   - **reste** : ce qui n'est attribué à rien.

   Ce suivi n'agit jamais sur les radiateurs. Les relevés sont gardés sans
   limite de durée dans la base d'historique (tables `energy_index` et
   `power_step`).

## Assistant IA (MCP)

Heatwise fournit une API d'outils « Heatwise » pour assistants IA. Le
serveur MCP intégré à Home Assistant la publie : un client MCP (Claude
Code, Claude Desktop…) peut alors interroger le chauffage. Heatwise
n'ouvre aucun port : transport et authentification sont ceux de Home
Assistant.

Prérequis : Home Assistant 2026.9 ou plus récent.

1. **Paramètres → Appareils et services → Ajouter une intégration →
   « Model Context Protocol Server »**, puis cocher l'API **Heatwise**
   (avec ou sans « Assist »).
2. **Profil → Sécurité → Jetons d'accès longue durée → Créer un jeton**
   avec un compte **administrateur** : tous les outils Heatwise sont
   réservés aux administrateurs, comme le panneau. Garder le jeton
   hors de tout dépôt.
3. Brancher le client :
   - **Claude Code** :

     ```bash
     claude mcp add --transport http heatwise http://homeassistant.local:8123/api/mcp --header "Authorization: Bearer VOTRE_JETON"
     ```

     puis `claude mcp list` (statut connecté) et `/mcp` dans une session
     pour voir les outils.
   - **Claude Desktop** : ajouter un connecteur personnalisé d'URL
     `http://homeassistant.local:8123/api/mcp` (authentification OAuth
     de Home Assistant), ou passer par la passerelle `mcp-remote` avec
     le jeton.
4. **Assist** (facultatif) : dans les options d'un agent de
   conversation à base de LLM, sélectionner l'API Heatwise. Seule une
   conversation menée par un administrateur identifié (application,
   interface web) peut l'utiliser ; un satellite vocal sans compte
   utilisateur est refusé.

Outils disponibles :

| Outil | Rôle |
|-------|------|
| `list_rooms` | Pièces : température, humidité, consigne, chauffe, état de régulation |
| `get_room` | Détail d'une pièce : sonde, raison de l'état, fin de chauffe manuelle, consigne temporaire, programme actif, radiateurs |
| `get_settings` | Mode vacances, consigne hors plage, fréquence de l'historique, bornes, version |
| `get_schedule` | Programmation d'une pièce, jour par jour (« 06:30–08:00 20.0 ») |
| `get_history` | Historique résumé sur 24 h, 7 j ou 30 j (100 points au plus, statistiques, minutes de chauffe) |
| `set_room_heating` | « Chauffer 1 h » / « Arrêter la chauffe » d'une pièce, comme le bouton du panneau |
| `set_temporary_target` | Consigne temporaire d'une pièce avec sonde : 30 min à 24 h, ou jusqu'à une heure donnée |
| `clear_temporary_target` | Retour immédiat de la pièce à sa programmation |
| `edit_schedule` | Modification durable d'une plage horaire, pour un ou plusieurs jours (tout ou rien) |
| `set_vacation_mode` | Activer ou désactiver le mode vacances |

Les pièces se désignent par leur nom (casse et accents ignorés) ou leur
identifiant. Les températures vont de 7 à 25 °C par pas de 0,5 ; une
valeur hors bornes est refusée, jamais arrondie.

**Consigne temporaire** : la pièce vise cette température jusqu'à
l'échéance, puis revient seule à sa programmation (au plus une minute
après). Elle est visible et annulable dans le panneau (clic sur la
consigne d'une pièce). Elle cède à une chauffe 1 h en cours, est annulée
par l'activation du mode vacances ou le retrait de la sonde, et n'est
pas conservée au redémarrage de Home Assistant (retour au planning).

Les outils ne peuvent ni créer, renommer ou supprimer une pièce, ni
appairer un appareil, ni piloter un radiateur isolément, ni copier des
plannings ou changer la parité des semaines. Chaque action est inscrite
dans le journal de Home Assistant (`custom_components.heatwise.llm_api`).

## Entités exposées

Aucune : les radiateurs sont pilotés uniquement depuis le panneau
Heatwise (pas d'entité `switch`/`climate`), conformément au choix acté
pour cette itération (cf. `research.md` de la spec 003 — à réévaluer si
une itération future a besoin d'automatisations ou de cartes Lovelace).

## Sécurité

- Le récepteur X2D coupe lui-même le chauffage s'il ne reçoit plus aucun
  ordre pendant une heure. Heatwise limite toute chauffe manuelle à 1 h
  après la dernière action (arrêt explicite envoyé à l'échéance). Pendant
  cette heure, l'ordre de chauffe est renvoyé toutes les 20 min pour
  rattraper une trame perdue ; conséquence acceptée : si Heatwise cessait
  d'émettre juste après un renvoi, la coupure matérielle n'interviendrait
  qu'une heure plus tard (environ 2 h de chauffe au pire).
- Au démarrage de Home Assistant, tous les radiateurs déjà enregistrés
  reçoivent un ordre d'arrêt, quel que soit leur état avant l'arrêt (de
  même qu'un radiateur dont le test de chauffe était en cours pendant un
  ajout) ; la
  régulation reprend ensuite pièce par pièce, sur des mesures valides.
  Au déchargement de l'intégration, la régulation s'arrête et les
  radiateurs reçoivent un ordre d'arrêt.
- Régulation : arrêt de sécurité dès que la sonde est indisponible,
  inconnue, non numérique ou muette depuis plus d'une heure ; l'ordre
  courant de chaque radiateur (marche comme arrêt, y compris pour les
  pièces sans sonde et les radiateurs sans pièce, qui reçoivent l'arrêt)
  est renvoyé toutes les 20 min, avant la coupure matérielle d'1 h. Limite acceptée : une sonde défaillante qui envoie
  régulièrement une valeur trop basse ferait chauffer la pièce.
- Quota d'émission du dongle : sur 868 MHz, le RFPlayer ne peut émettre
  que 36 s par heure (1 %, limite légale) et **jette sans prévenir** les
  trames au-delà. Un ordre de chauffe coûte environ 1 s. Heatwise lit le
  quota restant (`STATUS`) avant chaque ordre ; s'il ne suffit pas, l'ordre
  attend dans une file unique (les changements d'état avant les renvois,
  le dernier ordre d'un radiateur remplaçant celui en attente). Une
  association refusée faute de quota affiche le temps à attendre. Le
  répéteur du dongle est coupé à chaque connexion.
- Suivi du quota radio (spec 015) : la pastille « Radio » de l'en-tête du
  panneau affiche le quota restant (sur 36 s), en orange quand des ordres
  attendent, « indisponible » si le dongle ne répond plus. Un clic ouvre
  l'historique : relevé chaque minute du quota restant et des trames
  émises et jetées (en rouge), sur 24 h ou 7 jours. Les relevés sont
  conservés sans limite dans la base d'historique téléchargeable (table
  `radio_quota`) ; la lecture n'émet rien.
- Si le dongle RFPlayer est injoignable, aucun radiateur n'est ajouté et
  aucun ordre de chauffe/arrêt n'est considéré comme appliqué : un
  message d'erreur clair est affiché dans le panneau.
