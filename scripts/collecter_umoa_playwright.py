#!/usr/bin/env python3
"""
Collecte des emissions UMOA-Titres par navigateur reel.

POURQUOI CE DETOUR. umoatitres.org est derriere Cloudflare, et le filtre a
deux etages. Le premier juge l'EMPREINTE TLS du client : `requests` est
refuse partout, `curl_cffi` avec l'empreinte de Chrome passe. Le second juge
l'ADRESSE, et celui-la ne se contourne pas par une empreinte : depuis un
runner GitHub (Azure, AS8075), les DIX-SEPT profils essayes le 29 novembre
2026 ont ete refuses — quatre en blocage sec, treize par un defi JavaScript.

CE SONT CES TREIZE-LA QUI LAISSENT UNE PORTE. Un defi JavaScript n'est pas
un mur : c'est un calcul que le navigateur execute, et au terme duquel
Cloudflare depose un cookie `cf_clearance`. Un vrai Chromium sait le faire.
D'ou ce script : on ouvre la page pour de bon, on laisse le defi se resoudre,
puis ON DEMANDE LES DONNEES DEPUIS LE CONTEXTE DE LA PAGE — meme origine,
memes cookies, meme empreinte, exactement ce que fait le site lui-meme.

CE QU'IL NE FAIT PAS : nettoyer, filtrer, ecrire des CSV. Il depose le JSON
brut, et `scrape_umoa_emissions.py --depuis` s'en saisit. La separation est
voulue : les regles de nettoyage portent des annees d'observations du marche
et ne doivent pas dependre de la facon dont les octets sont arrives.

USAGE
    python scripts/collecter_umoa_playwright.py [dossier_de_sortie]
    xvfb-run -a python scripts/collecter_umoa_playwright.py    (sur un runner)
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

PAGE = "https://umoatitres.org/emissions/"
API = "https://umoatitres.org/wp-json/uemoa/v1/emissions"
POST_ID = 374

# Les trois jeux, et le nom de fichier sous lequel on les depose.
STATUTS = {"passe": "realisees", "avenir": "a-venir", "planifiee": "planifiees"}

# CE QU'ON ATTEND, C'EST LA LEVEE DU DEFI, ET RIEN D'AUTRE.
#
# Premiere version de ce script : on attendait `table.uemoa-table`, le
# squelette des tableaux. Mauvais temoin, et pour une raison qui ne se voit
# qu'a l'execution — `wait_for_selector` exige par defaut un element
# VISIBLE, or ce tableau reste masque tant que le JavaScript ne l'a pas
# rempli. Le script declarait donc l'echec sur une page parfaitement
# chargee, et aurait fait passer un defaut a moi pour un refus de
# Cloudflare.
#
# Le titre suffit, et ne depend d'aucun detail interne du site : la page de
# defi s'intitule « Just a moment… », la vraie « Émissions | UMOA Titres ».
# On n'a pas besoin des tableaux : les donnees se demandent a l'API.
TITRE_DEFI = "just a moment"
ATTENTE_DEFI_S = 90


def collecter(sortie: Path) -> int:
    sortie.mkdir(parents=True, exist_ok=True)
    manques: list[str] = []

    with sync_playwright() as pw:
        # HEADFUL, SOUS XVFB, ET C'EST DELIBERE. Le mode sans tete se
        # reconnait a une dizaine de signaux que Cloudflare sait lire. Un
        # ecran virtuel coute deux secondes au demarrage et supprime la
        # question.
        navigateur = pw.chromium.launch(
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        # UN CONTEXTE QUI RESSEMBLE A CELUI D'UN GERANT D'ABIDJAN : langue,
        # fuseau, taille d'ecran. Ce sont des signaux faibles, mais ils se
        # contredisent facilement — un navigateur francais en UTC sur un
        # ecran de 800x600 se remarque.
        contexte = navigateur.new_context(
            locale="fr-FR",
            timezone_id="Africa/Abidjan",
            viewport={"width": 1440, "height": 900},
        )
        page = contexte.new_page()

        print(f"→ ouverture de {PAGE}", flush=True)
        page.goto(PAGE, wait_until="domcontentloaded", timeout=90_000)
        print(f"   titre initial : {page.title()!r}", flush=True)

        debut = time.monotonic()
        while TITRE_DEFI in page.title().lower():
            if time.monotonic() - debut > ATTENTE_DEFI_S:
                print(f"   titre apres {ATTENTE_DEFI_S} s : {page.title()!r}", flush=True)
                print(
                    "\nLE DEFI N'A PAS ETE RESOLU. Cloudflare refuse ce navigateur, "
                    "ou cette adresse, malgre un Chromium authentique. La page et sa "
                    "capture sont deposees a cote, pour qu'on voie ce qui a ete servi.",
                    file=sys.stderr,
                )
                (sortie / "echec-page.html").write_text(page.content(), encoding="utf-8")
                page.screenshot(path=str(sortie / "echec-page.png"))
                navigateur.close()
                return 2
            page.wait_for_timeout(2000)

        cookies = {c["name"] for c in contexte.cookies()}
        print(f"   page chargee — titre {page.title()!r}", flush=True)
        print(f"   cookies : {sorted(cookies)}", flush=True)
        if "cf_clearance" in cookies:
            print("   un defi a bien ete resolu (cf_clearance present)", flush=True)

        # ─── Les trois jeux, demandes depuis la page ──────────────────────
        for statut, nom in STATUTS.items():
            # 503 N'EST PAS UNE PANNE : le cache du greffon se construit, et
            # le site lui-meme reessaie jusqu'a vingt fois.
            for essai in range(1, 13):
                reponse = page.evaluate(
                    """async ({ api, statut, postId }) => {
                        const r = await fetch(
                            `${api}?status=${statut}&post_id=${postId}`,
                            { credentials: 'include',
                              headers: { accept: 'application/json' } },
                        );
                        return { status: r.status, corps: await r.text() };
                    }""",
                    {"api": API, "statut": statut, "postId": POST_ID},
                )
                if reponse["status"] == 200:
                    break
                time.sleep(4)

            if reponse["status"] != 200:
                print(f"   {statut:10} HTTP {reponse['status']} — abandonne", flush=True)
                manques.append(statut)
                continue

            try:
                data = json.loads(reponse["corps"])
            except json.JSONDecodeError:
                print(f"   {statut:10} reponse illisible ({len(reponse['corps'])} o)", flush=True)
                manques.append(statut)
                continue

            lignes = data.get("rows", []) if isinstance(data, dict) else data
            # UN JEU VIDE NE S'ECRIT PAS. Mieux vaut un fichier absent, que
            # l'etape suivante signalera, qu'un fichier vide qu'elle croira.
            if not lignes:
                print(f"   {statut:10} 200 mais aucune ligne — abandonne", flush=True)
                manques.append(statut)
                continue

            cible = sortie / f"umoa-{nom}.json"
            cible.write_text(reponse["corps"], encoding="utf-8")
            print(
                f"   {statut:10} {len(lignes):>6} enregistrements "
                f"({essai} essai(s)) → {cible.name}",
                flush=True,
            )

        navigateur.close()

    if manques:
        print(f"\nJeux manquants : {', '.join(manques)}", file=sys.stderr)
        return 1
    print("\nLes trois jeux sont collectes.")
    return 0


if __name__ == "__main__":
    dossier = Path(sys.argv[1] if len(sys.argv) > 1 else ".umoa-brut")
    sys.exit(collecter(dossier))
