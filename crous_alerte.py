#!/usr/bin/env python3
"""
Alerte logement Crous -> notification sur le telephone (via ntfy).

Le script ouvre la page de recherche publique de trouverunlogement.lescrous.fr
(zone de Marseille par defaut) et envoie une notification ntfy des qu'un
logement apparait. Il retient les logements deja signales (fichier
etat_crous.json) pour ne pas te notifier en boucle pour la meme offre.

Utilisation :
    python crous_alerte.py --topic MON_TOPIC --test      # notification de test
    python crous_alerte.py --topic MON_TOPIC             # une verification
    python crous_alerte.py --topic MON_TOPIC --boucle 10 # verifie toutes les 10 min

Le topic peut aussi etre donne par la variable d'environnement NTFY_TOPIC
(c'est ce qu'utilise GitHub Actions).
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# Recherche Crous sur la zone de Marseille (annee 2026-2027 = outil n°48).
# Pour une autre ville : fais la recherche sur le site, puis copie l'adresse
# de la page de resultats ici (ou passe-la avec --url).
URL_PAR_DEFAUT = (
    "https://trouverunlogement.lescrous.fr/tools/48/search"
    "?bounds=5.2286902_43.3910329_5.5324758_43.1696228"
)
SERVEUR_NTFY = "https://ntfy.sh"
FICHIER_ETAT = Path(__file__).with_name("etat_crous.json")
ECHECS_AVANT_ALERTE = 4  # nb de verifications ratees d'affilee avant de prevenir
HEURE_BILAN = 8          # bilan quotidien envoye a partir de 8h (heure de Paris)

ENTETES = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9",
}


def log(message):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


# ---------------------------------------------------------------- etat ----
def charger_etat():
    try:
        return json.loads(FICHIER_ETAT.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {"ids": [], "nombre": 0, "echecs": 0}


def sauver_etat(etat):
    FICHIER_ETAT.write_text(
        json.dumps(etat, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------------------------------------------------------- analyse page --
def analyser_page(html):
    """Renvoie (nombre de logements, {id: nom}) ou leve ValueError."""
    texte = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)

    if re.search(r"Aucun logement trouv", texte, re.IGNORECASE):
        return 0, {}

    m = re.search(r"(\d+)\s+logements?\s+trouv", texte, re.IGNORECASE)
    if not m:
        raise ValueError("format de page inconnu (le site a peut-etre change)")
    nombre = int(m.group(1))

    # Chaque logement a un lien du type /tools/48/accommodations/12345
    logements = {}
    soupe = BeautifulSoup(html, "html.parser")
    for lien in soupe.find_all("a", href=re.compile(r"/accommodations/\d+")):
        ident = re.search(r"/accommodations/(\d+)", lien["href"]).group(1)
        nom = " ".join(lien.get_text(" ", strip=True).split())
        if len(nom) > len(logements.get(ident, "")):
            logements[ident] = nom
    return nombre, logements


def recuperer_page(url):
    reponse = requests.get(url, headers=ENTETES, timeout=30)
    reponse.raise_for_status()
    return reponse.text


# -------------------------------------------------------- notification ---
def notifier(topic, titre, message, url=None, priorite=4):
    donnees = {
        "topic": topic,
        "title": titre,
        "message": message,
        "priority": priorite,
        "tags": ["house"],
    }
    if url:
        donnees["click"] = url
    r = requests.post(SERVEUR_NTFY, json=donnees, timeout=30)
    r.raise_for_status()
    log(f"Notification envoyee : {titre}")


# ---------------------------------------------------------- verification --
def bilan_du_jour_a_faire(etat):
    """Vrai lors de la 1re verification apres 8h (Paris), une fois par jour."""
    maintenant = datetime.now(ZoneInfo("Europe/Paris"))
    return (
        HEURE_BILAN <= maintenant.hour < HEURE_BILAN + 2
        and etat.get("dernier_bilan") != maintenant.date().isoformat()
    )


def verifier(topic, url, bilan=False):
    etat = charger_etat()
    bilan = bilan or bilan_du_jour_a_faire(etat)
    if bilan:
        etat["dernier_bilan"] = datetime.now(ZoneInfo("Europe/Paris")).date().isoformat()
    try:
        nombre, logements = analyser_page(recuperer_page(url))
    except Exception as erreur:  # reseau, site en panne, format change...
        etat["echecs"] = etat.get("echecs", 0) + 1
        log(f"Echec de la verification ({etat['echecs']} d'affilee) : {erreur}")
        if bilan:
            notifier(
                topic,
                "Bilan Crous : probleme",
                f"Le robot tourne, mais la verification de ce matin a echoue.\n"
                f"Erreur : {erreur}",
                url,
                priorite=3,
            )
        elif etat["echecs"] == ECHECS_AVANT_ALERTE:
            notifier(
                topic,
                "Alerte Crous : verification impossible",
                f"Le script n'arrive plus a lire le site depuis "
                f"{ECHECS_AVANT_ALERTE} essais.\nDerniere erreur : {erreur}",
                url,
                priorite=3,
            )
        sauver_etat(etat)
        return

    anciens = set(etat.get("ids", []))
    nouveaux = {i: n for i, n in logements.items() if i not in anciens}
    log(f"{nombre} logement(s) trouve(s), {len(nouveaux)} nouveau(x)")

    a_signaler = nouveaux or (nombre > 0 and etat.get("nombre", 0) == 0)
    if a_signaler:
        lignes = [f"- {nom or 'logement ' + i}" for i, nom in nouveaux.items()]
        message = (
            f"{nombre} logement(s) disponible(s) sur la zone surveillee.\n"
            + ("\n".join(lignes[:10]) + "\n" if lignes else "")
            + "Connecte-toi vite pour verifier la date d'entree et reserver."
        )
        notifier(topic, "Logement Crous disponible !", message, url, priorite=5)

    if bilan:
        notifier(
            topic,
            "Bilan Crous : tout fonctionne",
            f"Le robot verifie le site toutes les 10 min.\n"
            f"Ce matin : {nombre} logement(s) sur la zone surveillee.",
            url,
            priorite=3,
        )

    etat.update({"ids": sorted(logements), "nombre": nombre, "echecs": 0})
    sauver_etat(etat)


def main():
    p = argparse.ArgumentParser(description="Alerte logement Crous via ntfy")
    p.add_argument("--topic", default=os.environ.get("NTFY_TOPIC") or None,
                   help="nom de ton topic ntfy (ou variable NTFY_TOPIC)")
    p.add_argument("--url", default=os.environ.get("CROUS_URL") or URL_PAR_DEFAUT,
                   help="adresse de la page de recherche Crous")
    p.add_argument("--boucle", type=int, default=0, metavar="MINUTES",
                   help="verifier en continu toutes les N minutes")
    p.add_argument("--test", action="store_true",
                   help="envoyer une notification de test et quitter")
    p.add_argument("--bilan", action="store_true",
                   default=os.environ.get("BILAN", "").lower() == "true",
                   help="forcer l'envoi du bilan (sinon : automatique vers 8h)")
    args = p.parse_args()

    if not args.topic:
        sys.exit("Erreur : indique ton topic ntfy avec --topic (ou NTFY_TOPIC).")

    if args.test:
        notifier(args.topic, "Test alerte Crous",
                 "Si tu lis ceci, les notifications marchent.", args.url)
        return

    if args.boucle <= 0:
        verifier(args.topic, args.url, bilan=args.bilan)
        return

    log(f"Surveillance toutes les {args.boucle} min (Ctrl+C pour arreter)")
    while True:
        try:
            verifier(args.topic, args.url)
        except Exception as erreur:
            log(f"Erreur inattendue : {erreur}")
        time.sleep(args.boucle * 60)


if __name__ == "__main__":
    main()
