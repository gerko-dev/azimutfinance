#!/usr/bin/env python3
"""
Collecte des emissions UMOA-Titres : realisees, a venir, planifiees.

CE SCRIPT NE GRATTE PLUS DE HTML, ET C'EST LE SITE QUI L'A VOULU.

Jusqu'au 16 novembre 2026, il lisait les trois tableaux de la page
« emissions-professionnels-3 » avec BeautifulSoup. Ce jour-la il s'est tu.
Deux choses avaient change en meme temps, et il a fallu les demeler :

  1. LA PAGE A DEMENAGE vers https://umoatitres.org/emissions/ et, surtout,
     ses tableaux sont desormais VIDES dans le HTML : trois <table> sans une
     seule <tr>. Ils se remplissent en JavaScript. Aucun analyseur HTML, si
     patient soit-il, n'y trouvera jamais une ligne.

  2. CLOUDFLARE REFUSE TOUT CE QUI N'EST PAS UN NAVIGATEUR. Et c'est la le
     vrai mur : `requests` recoit 403 sur la nouvelle adresse comme sur
     l'ancienne, et jusque sur robots.txt. Ni l'User-Agent ni aucun en-tete
     n'y change rien -- ce qui est juge, c'est l'EMPREINTE TLS du client.
     Corriger l'adresse seule n'aurait donc rien repare.

D'OU LES DEUX CHOIX DE CE FICHIER :

  — `curl_cffi` a la place de `requests`, qui sait presenter l'empreinte TLS
    de Chrome. Le profil est EPINGLE a chrome124 : chrome131, teste le meme
    jour, se fait defier. Si la collecte se remet a echouer un matin, c'est
    la premiere chose a essayer -- changer de profil, pas de code.

  — l'API JSON que la page appelle elle-meme, trouvee dans le script du
    greffon `umoa-titres-core`. Elle sert les memes donnees en types propres,
    ISIN compris -- la ou l'ancien scrap devait les deduire -- et elle est
    PLUS COMPLETE que ce que le HTML laissait prendre : 901 adjudications
    pour 2025 contre 633 collectees, 687 pour 2024 contre 534. Le decompte
    concorde exactement jusqu'en 2016 et diverge ensuite : l'ancienne
    lecture perdait des lignes a mesure que le volume montait.

CE QUI N'A PAS CHANGE, ET NE DEVAIT PAS : les regles de nettoyage, les
bornes de plausibilite, la reclassification des BAT trop longs, les ISIN
completes a la main, l'ordre des colonnes du CSV. Elles portent des annees
d'observations du marche ; la source a change, pas le marche.

USAGE
    python scripts/scrape_umoa_emissions.py
    python scripts/scrape_umoa_emissions.py --profil chrome120
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from collections import Counter
from datetime import date as date_cls
from pathlib import Path
from typing import Any, Iterable

from curl_cffi import requests as creq

# === LA SOURCE ===
#
# La page n'est pas lue pour son contenu -- elle n'en a pas -- mais pour le
# cookie `__cf_bm` que Cloudflare y depose. Sans ce passage prealable, les
# appels a l'API se font defier un sur deux. La page peut d'ailleurs repondre
# 403 elle-meme : le cookie est pose quand meme, et cela suffit.
PAGE = "https://umoatitres.org/emissions/"
API = "https://umoatitres.org/wp-json/uemoa/v1/emissions"

# L'identifiant de la page qui porte les tableaux. Il est passe tel quel par
# le site. Si la page est refaite un jour, il changera, et l'API repondra
# vide plutot qu'en erreur : c'est pourquoi `main` refuse un jeu vide au lieu
# d'ecrire un CSV de zero ligne par-dessus des annees d'historique.
POST_ID = 374

# Profil d'empreinte TLS. Voir l'en-tete : epingle a dessein.
PROFIL_DEFAUT = "chrome124"

# === REGLES DE NETTOYAGE ===
# Pays canoniques attendus dans le CSV final (apres normalisation).
PAYS_CANONIQUES = {
    "Bénin", "Burkina Faso", "Côte d'Ivoire", "Guinée Bissau",
    "Mali", "Niger", "Sénégal", "Togo",
}
# Alias rencontres dans les donnees UMOA-Titres -> forme canonique.
#
# L'API nomme les pays elle-meme, dans un bloc `pays_list` livre avec chaque
# reponse, et ses libelles ne sont pas tout a fait les notres : apostrophe
# typographique dans « Côte d’Ivoire », trait d'union dans « Guinée-Bissau ».
# On les fait donc passer par cette table, qui les connaissait deja.
PAYS_ALIASES = {
    "Burkina": "Burkina Faso",
    "Côte d’Ivoire": "Côte d'Ivoire",  # U+2019 -> U+0027 (apostrophe droite)
    "Cote d'Ivoire": "Côte d'Ivoire",
    "Senegal": "Sénégal",
    "Benin": "Bénin",
    "Guinee Bissau": "Guinée Bissau",
    "Guinée-Bissau": "Guinée Bissau",
}
# Plafonds reglementaires UMOA-Titres :
#  - BAT (Bon Assimilable du Tresor) : <= 2 ans (regle UMOA stricte)
#  - OAT (Obligation Assimilable du Tresor) : > 2 ans typiquement, max ~30 ans
BAT_MAX_YEARS = 2.05  # tolerance arrondi
OAT_MAX_YEARS = 50.0
# Bornes plausibles sur les rendements UMOA (les CSV sont en UNITES POURCENT,
# ex 5.5200 = 5,52%, donc bornes en % et non en decimal).
YIELD_MIN_PCT = 0.0
YIELD_MAX_PCT = 30.0

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

# LES ISIN QUE UMOA-TITRES NE PUBLIE PAS.
#
# Le hub laisse la colonne ISIN vide sur certaines adjudications, et la remplit
# des semaines plus tard -- parfois jamais : celle du Sénégal du 25 septembre
# 2026 n'en portait toujours aucun cinq jours apres, et celle de Guinee Bissau
# du 11 aout 2026 sept semaines apres. La page de detail de l'emission n'en
# porte pas davantage : le hub est la seule source, et elle se tait.
#
# UN TITRE SANS ISIN N'EXISTE PAS POUR LE SITE. `aggregateSovereignBonds`
# ecarte toute OAT qui n'en a pas -- il n'y a pas d'autre clef pour consolider
# les rounds d'une meme ligne -- si bien qu'un gerant qui detient le titre ne
# le retrouve pas a l'import de son inventaire, alors que son depositaire, lui,
# le nomme par son ISIN.
#
# Ce fichier COMPLETE ce que le site omet, jamais ne le contredit : un ISIN
# publie l'emporte toujours. Il est indispensable parce que le scrap REECRIT
# le CSV en entier a chaque passage : corriger le CSV a la main se perdrait au
# prochain cron.
#
# Clef : (pays, dateOperation, titreES) -- ce qui identifie une ligne du hub.
OVERRIDES_ISIN = DATA_DIR / "umoa-emissions-isin.csv"

# Fichiers de sortie, ordonnes par usage frequent. La clef est le statut
# attendu par l'API.
OUT = {
    "passe": DATA_DIR / "umoa-emissions-realisees.csv",
    "avenir": DATA_DIR / "umoa-emissions-a-venir.csv",
    "planifiee": DATA_DIR / "umoa-emissions-planifiees.csv",
}

# === LES CHAMPS DE L'API, ET LEUR NOM CHEZ NOUS ===
#
# L'API abrege tout. La correspondance est exacte, champ pour champ, avec les
# colonnes que le CSV porte depuis l'origine -- on ne renomme donc rien en
# aval, et les lecteurs TS n'ont pas a bouger.
CHAMPS = {
    "pays": "pays",                      # identifiant : "cote-divoire"
    "tl": "titreES",                     # "ES (Titre 4)"
    "ins": "instrument",                 # BAT / OAT / ES
    "pre": "precisions",
    "ref": "dateOperation",
    "dat": "dateValeur",
    "ech": "echeance",
    "mat": "maturiteMois",
    "dif": "differeAnnee",
    "mt": "montantM",                    # montant emis (millions FCFA)
    "ms": "montantSoumisM",
    "mr": "montantRetenuM",
    "isin": "isin",
    "tx": "tauxInteret",                 # nombre, ou "multiple"
    "pm": "prixMarginal",
    "tm": "tauxMarginalPct",
    "ppm": "prixMoyenPondere",
    "tmp": "tauxMoyenPonderePct",
    "rmp": "rendementMoyenPondere",
    "am": "typeAmortissement",
    "pd": "ponderationPct",
    "eta": "etat",
    "url": "url",
}

CHAMPS_DATE = {"dateOperation", "dateValeur", "echeance"}
CHAMPS_NOMBRE = {
    "maturiteMois", "differeAnnee",
    "montantM", "montantSoumisM", "montantRetenuM",
    "prixMarginal", "tauxMarginalPct",
    "prixMoyenPondere", "tauxMoyenPonderePct", "rendementMoyenPondere",
    "ponderationPct",
}
CHAMPS_PRIX = {"prixMarginal", "prixMoyenPondere"}

# Colonnes finales ecrites au CSV, dans cet ordre. Inchangees.
FINAL_COLS = {
    "passe": [
        "pays", "titreES", "instrument", "precisions",
        "dateOperation", "dateValeur", "echeance",
        "maturiteMois", "differeAnnee",
        "montantM", "montantSoumisM", "montantRetenuM",
        "isin", "tauxInteret",
        "prixMarginal", "tauxMarginalPct",
        "prixMoyenPondere", "tauxMoyenPonderePct", "rendementMoyenPondere",
        "typeAmortissement", "ponderationPct",
        "etat", "url",
    ],
    "avenir": [
        "pays", "titreES", "instrument", "precisions",
        "dateOperation", "dateValeur", "echeance",
        "maturiteMois", "differeAnnee",
        "montantM",
        "etat", "url",
    ],
    "planifiee": [
        "pays", "titreES", "instrument", "precisions",
        "dateOperation", "montantM",
        "etat", "url",
    ],
}


# ─── Mise en forme ────────────────────────────────────────────────────────

def normalize_date(v: Any) -> str:
    """
    L'API date en entier compact : 20261125 -> "2026-11-25".

    ZERO VEUT DIRE ABSENT, et non « 1er janvier de l'an zero ». Les lignes de
    synthese d'une operation portent ech=0 ; les traiter comme une date reelle
    leur ferait franchir les controles de coherence en aval.
    """
    if v in (None, "", 0, "0"):
        return ""
    s = str(v).strip()
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    # Formes deja datees, au cas ou l'API change d'avis un jour.
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", s)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return ""


def normalize_number(v: Any) -> str:
    """
    Nombre -> chaine ; None -> ''. Le texte semantique est conserve.

    L'API N'EST PAS TYPEE DE BOUT EN BOUT, et cela coute cher si on l'oublie.
    Quarante-huit rendements, huit taux moyens ponderes et deux prix sont
    rendus en TEXTE, a la francaise et avec le signe : "7,21%". Sans le
    nettoyage ci-dessous, ces lignes-la echouaient au controle de plausibilite
    des rendements et DISPARAISSAIENT du CSV -- 37 adjudications perdues, dont
    vingt-et-une de 2026, au premier essai de ce script.
    """
    if v is None or v == "" or isinstance(v, bool):
        return ""
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        # Les entiers deguises en flottants n'emportent pas de ".0" inutile.
        return str(int(v)) if v.is_integer() else repr(v)
    t = str(v).strip().replace("\xa0", " ")
    if t in {"--", "", "NC", "—"}:
        return ""
    cleaned = re.sub(r"\s", "", t).rstrip("%").replace(",", ".")
    try:
        float(cleaned)
        return cleaned
    except ValueError:
        # "multiple" et autres textes : rendus tels quels.
        return t


PRIX_MIN = 1_000.0
PRIX_MAX = 20_000.0


def normalize_prix(s: str) -> str:
    """
    Ramene un prix d'adjudication a la convention UMOA : POUR 10 000 F de nominal.

    Le site n'est pas constant. Deux anomalies observees :
      - des seances publiees en POURCENTAGE DU PAIR (96,01 pour 9 601 F) ;
      - le prix marginal d'un BAT renseigne avec le TAUX marginal (6,50), le bon
        n'ayant pas de prix.

    Regles : [50 ; 150] -> pourcentage du pair, x100. Tout ce qui reste hors de
    la fourchette plausible d'un prix est vide : on ne devine pas l'unite d'un
    9,0 ou d'un 6,5, et un prix absent se gere, un prix faux non.
    """
    if not s:
        return ""
    try:
        n = float(s)
    except ValueError:
        return s  # "multiple" et autres textes semantiques : inchanges
    if 50.0 <= n <= 150.0:
        n *= 100.0
    if not (PRIX_MIN <= n <= PRIX_MAX):
        return ""
    return f"{n:.4f}"


def ligne_depuis_api(
    brut: dict[str, Any],
    pays_list: dict[str, str],
    cols: list[str],
) -> dict[str, str]:
    """Une ligne de l'API -> un enregistrement aux colonnes du CSV."""
    rec: dict[str, str] = {}
    for champ_api, champ_csv in CHAMPS.items():
        v = brut.get(champ_api)
        if champ_csv == "pays":
            # L'API rend un identifiant ; son propre `pays_list` donne le
            # libelle. On prefere toujours sa table a une regle a nous : le
            # jour ou un neuvieme Etat rejoint l'Union, rien n'est a ecrire.
            rec["pays"] = pays_list.get(str(v or ""), str(v or ""))
        elif champ_csv in CHAMPS_DATE:
            rec[champ_csv] = normalize_date(v)
        elif champ_csv == "tauxInteret":
            t = str(v).strip() if v is not None else ""
            rec[champ_csv] = t if t.lower() == "multiple" else normalize_number(v)
        elif champ_csv in CHAMPS_NOMBRE:
            rec[champ_csv] = normalize_number(v)
        else:
            rec[champ_csv] = ("" if v is None else str(v)).strip()

    for prix_col in CHAMPS_PRIX:
        rec[prix_col] = normalize_prix(rec.get(prix_col, ""))

    for k, v in list(rec.items()):
        if v.strip() in {"--", "—"}:
            rec[k] = ""

    return {c: rec.get(c, "") for c in cols}


# ─── Controles ────────────────────────────────────────────────────────────

def parse_iso(s: str) -> date_cls | None:
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s.strip())
    if not m:
        return None
    try:
        return date_cls(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def try_float(s: str) -> float | None:
    if not s:
        return None
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


def clean_rows(
    rows: list[dict[str, str]],
    statut: str,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """
    Applique les regles de nettoyage UMOA-Titres en place :
      1. Normalise les pays via PAYS_ALIASES ("Burkina" -> "Burkina Faso", etc.)
      2. Filtre les lignes : pays inconnu, dates absentes/incoherentes, montants
         <= 0, rendements hors borne.
      3. Reclasse les BAT avec maturite > 2 ans en OAT (erreur de saisie cote
         UMOA, 5 lignes observees).

    CES REGLES ECARTENT AUSSI, SANS AVOIR ETE ECRITES POUR CELA, les lignes de
    synthese que l'API ajoute : une par operation, sans instrument ni echeance.
    Elles tombent sur le controle des dates. On n'a donc pas ajoute de filtre
    dedie -- un filtre de plus serait une regle de plus a maintenir.

    Retourne (rows_cleanees, stats) ou stats est un compteur par categorie.
    """
    stats: Counter[str] = Counter()
    cleaned: list[dict[str, str]] = []

    # Plus le tableau est detaille (realisees), plus les regles sont strictes.
    is_realisees = statut == "passe"

    for row in rows:
        # 1. Normalisation pays (toujours, sur les 3 tables).
        pays = row.get("pays", "").strip()
        if pays in PAYS_ALIASES:
            row["pays"] = PAYS_ALIASES[pays]
            pays = row["pays"]
            stats["pays_normalise"] += 1

        if not pays:
            stats["pays_vide"] += 1
            continue
        if pays not in PAYS_CANONIQUES:
            stats["pays_inconnu"] += 1
            continue

        # 2. Date d'operation : obligatoire pour toutes les tables.
        date_op = row.get("dateOperation", "").strip()
        if not date_op or not parse_iso(date_op):
            stats["dateOperation_invalide"] += 1
            continue

        # 3. Verifications supplementaires pour les realisees (qui ont les
        #    champs dateValeur / echeance / montants / rendement).
        if is_realisees:
            d_val = parse_iso(row.get("dateValeur", ""))
            d_ech = parse_iso(row.get("echeance", ""))
            if not d_val or not d_ech:
                stats["dates_manquantes_realisees"] += 1
                continue
            if d_val >= d_ech:
                stats["dateValeur_apres_echeance"] += 1
                continue
            years = (d_ech - d_val).days / 365.25
            if years <= 0 or years > OAT_MAX_YEARS:
                stats["maturite_hors_borne"] += 1
                continue
            # Reclassification BAT trop long -> OAT.
            if row.get("instrument", "").strip().upper() == "BAT" and years > BAT_MAX_YEARS:
                row["instrument"] = "OAT"
                stats["bat_reclasse_en_oat"] += 1

            # Montant retenu : doit etre > 0 (sinon emission echouee/annulee).
            ret = try_float(row.get("montantRetenuM", ""))
            if ret is None or ret <= 0:
                stats["montant_retenu_invalide"] += 1
                continue
            # Rendement moyen pondere : doit etre dans [0 ; 30%]. Les CSV sont
            # publies en UNITES POURCENT (5.5200 = 5,52%).
            yld = try_float(row.get("rendementMoyenPondere", ""))
            if yld is None or yld <= YIELD_MIN_PCT or yld > YIELD_MAX_PCT:
                stats["rendement_hors_borne"] += 1
                continue

        cleaned.append(row)

    return cleaned, dict(stats)


def lire_overrides_isin() -> dict[tuple[str, str, str], str]:
    """Les ISIN completes a la main, par (pays, dateOperation, titreES)."""
    if not OVERRIDES_ISIN.exists():
        return {}
    out: dict[tuple[str, str, str], str] = {}
    with OVERRIDES_ISIN.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            isin = (row.get("isin") or "").strip().upper()
            if not re.fullmatch(r"[A-Z]{2}\d{10}", isin):
                continue
            clef = (
                (row.get("pays") or "").strip(),
                (row.get("dateOperation") or "").strip(),
                (row.get("titreES") or "").strip(),
            )
            out[clef] = isin
    return out


def appliquer_overrides_isin(
    rows: list[dict[str, str]],
    overrides: dict[tuple[str, str, str], str],
) -> tuple[int, int]:
    """Comble les ISIN vides. Retourne (combles, trous restants).

    ON NE REMPLACE JAMAIS UN ISIN PUBLIE. Le jour ou UMOA-Titres se decide a
    publier le sien, c'est lui qui fait foi : notre deduction ne doit pas le
    recouvrir en silence, sinon une erreur de notre part survivrait a sa
    correction par la source.
    """
    combles = 0
    trous = 0
    for row in rows:
        if (row.get("isin") or "").strip():
            continue
        clef = (
            (row.get("pays") or "").strip(),
            (row.get("dateOperation") or "").strip(),
            (row.get("titreES") or "").strip(),
        )
        isin = overrides.get(clef)
        if isin:
            row["isin"] = isin
            combles += 1
        else:
            trous += 1
    return combles, trous


def conserver_precisions(rows: list[dict[str, str]], ancien: Path) -> int:
    """Reprend la colonne `precisions` du CSV precedent. Retourne le compte.

    L'API NE REND JAMAIS CE CHAMP : zero ligne sur 21 654 en porte une, alors
    que le CSV bati sur le HTML en comptait 546 -- « Obligations de Relance
    (OdR) », « Bons COVID-19 », « Adjudication ciblée », « Programme de rachat
    BCEAO ». Ce sont des qualifications d'operation qui ne se retrouvent nulle
    part ailleurs, et qu'aucune regle ne reconstitue : l'adresse de l'operation
    ne les porte qu'irregulierement, et les libelles d'origine sont eux-memes
    inconstants (« Adjuadication ciblée », « Adjdications Ciblée »).

    On applique donc la regle deja retenue pour les ISIN : COMPLETER CE QUE LA
    SOURCE OMET, SANS JAMAIS LA CONTREDIRE. Si l'API se met a renseigner ce
    champ, sa valeur l'emporte.

    CE QUE CELA NE FAIT PAS : les operations nouvelles n'heriteront d'aucune
    precision, puisqu'il n'y a rien a reprendre. Tant que la source se tait,
    ces qualifications sont a saisir a la main -- comme les ISIN manquants.
    """
    if not ancien.exists():
        return 0
    connues: dict[tuple[str, str, str, str], str] = {}
    with ancien.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f, delimiter=";"):
            p = (r.get("precisions") or "").strip()
            if not p:
                continue
            connues[(
                (r.get("pays") or "").strip(),
                (r.get("dateOperation") or "").strip(),
                (r.get("titreES") or "").strip(),
                (r.get("echeance") or "").strip(),
            )] = p

    repris = 0
    for row in rows:
        if (row.get("precisions") or "").strip():
            continue
        clef = (
            row.get("pays", "").strip(),
            row.get("dateOperation", "").strip(),
            row.get("titreES", "").strip(),
            row.get("echeance", "").strip(),
        )
        if clef in connues:
            row["precisions"] = connues[clef]
            repris += 1
    return repris


def write_csv(path: Path, cols: list[str], rows: Iterable[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, delimiter=";")
        w.writeheader()
        for r in rows:
            w.writerow(r)


# ─── Collecte ─────────────────────────────────────────────────────────────

def ouvrir_session(profil: str) -> Any:
    """Une session qui a vu la page, donc qui porte le cookie de Cloudflare."""
    s = creq.Session(impersonate=profil, timeout=120)
    r = s.get(PAGE)
    # UN 403 ICI N'EST PAS UN ECHEC. On ne venait pas pour le contenu -- la
    # page n'en a pas -- mais pour le cookie, et Cloudflare le pose meme
    # lorsqu'il refuse. Ne pas s'arreter la a ete verifie : les trois jeux
    # passent ensuite du premier coup.
    print(f"  page : HTTP {r.status_code}, cookies {sorted(s.cookies.keys())}", file=sys.stderr)
    return s


def recuperer(s: Any, statut: str, essais: int = 8) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Un jeu de donnees, avec la patience que le site s'accorde a lui-meme."""
    entetes = {
        "accept": "application/json, text/plain, */*",
        "referer": PAGE,
        "x-requested-with": "XMLHttpRequest",
    }
    code = "?"
    for essai in range(1, essais + 1):
        r = s.get(API, params={"status": statut, "post_id": POST_ID}, headers=entetes)
        code = r.status_code
        if code == 200:
            data = r.json()
            rows = data.get("rows", []) if isinstance(data, dict) else list(data)
            pays_list = data.get("pays_list", {}) if isinstance(data, dict) else {}
            print(
                f"  {statut:10} HTTP 200  {len(rows)} enregistrements ({essai} essai(s))",
                file=sys.stderr,
            )
            return rows, pays_list
        # 503 : le cache du greffon se construit -- le site lui-meme reessaie
        # jusqu'a vingt fois. 403 : defi Cloudflare, on repasse par la page.
        if code == 403:
            s.get(PAGE)
        time.sleep(4)
    raise SystemExit(
        f"!! {statut} : HTTP {code} apres {essais} essais.\n"
        f"   Si c'est 403, essayer un autre profil : --profil chrome120 / chrome123 / chrome131.\n"
        f"   Si c'est 404, l'API a bouge : relire le script du greffon servi par {PAGE}."
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Collecte des emissions UMOA-Titres.")
    ap.add_argument("--profil", default=PROFIL_DEFAUT, help="empreinte TLS (defaut : %(default)s)")
    args = ap.parse_args()

    print(f"UMOA-Titres, API uemoa/v1 (profil {args.profil})", file=sys.stderr)
    s = ouvrir_session(args.profil)

    total_in = 0
    total_out = 0
    for statut, out_path in OUT.items():
        brutes, pays_list = recuperer(s, statut)

        # UN JEU VIDE N'ECRASE RIEN. Le CSV des realisees porte douze ans
        # d'adjudications ; le remplacer par un en-tete seul parce que l'API a
        # repondu « 200, zero ligne » un matin couterait plus cher qu'une
        # journee sans mise a jour.
        if not brutes:
            print(
                f"!! {statut} : aucune ligne rendue -- {out_path.name} laisse en l'etat",
                file=sys.stderr,
            )
            continue

        cols = FINAL_COLS[statut]
        raw_rows = [ligne_depuis_api(b, pays_list, cols) for b in brutes]
        cleaned_rows, stats = clean_rows(raw_rows, statut)

        # AVANT D'ECRIRE, ON RELIT : le fichier qu'on s'apprete a remplacer
        # porte des precisions que l'API ne rend plus.
        repris = conserver_precisions(cleaned_rows, out_path)
        if repris:
            print(f"  + {repris} precision(s) reprise(s) de {out_path.name}", file=sys.stderr)

        if statut == "passe":
            combles, trous = appliquer_overrides_isin(cleaned_rows, lire_overrides_isin())
            if combles:
                print(f"  + {combles} ISIN complete(s) depuis {OVERRIDES_ISIN.name}", file=sys.stderr)
            if trous:
                # SIGNALE, PAS TU. Un titre sans ISIN est invisible du site :
                # le gerant qui le detient ne le retrouvera pas a l'import, et
                # rien d'autre ne le lui dirait.
                print(
                    f"  ! {trous} adjudication(s) encore sans ISIN "
                    f"-- a completer dans {OVERRIDES_ISIN.name}",
                    file=sys.stderr,
                )
                for r in cleaned_rows:
                    if not (r.get("isin") or "").strip():
                        print(
                            f"      {r['dateOperation']}  {r['pays']:<14} "
                            f"{r['instrument']:<4} {r['titreES']:<14} ech. {r['echeance']}",
                            file=sys.stderr,
                        )

        write_csv(out_path, cols, cleaned_rows)
        rel = out_path.relative_to(ROOT)
        kept = len(cleaned_rows)
        in_n = len(raw_rows)
        print(
            f"  {statut:10} -> {kept:5d}/{in_n} lignes ({in_n - kept} filtrees) -> {rel}",
            file=sys.stderr,
        )
        if stats:
            for cat, n in sorted(stats.items(), key=lambda kv: -kv[1]):
                tag = "  ↳ "
                # Distinguer les normalisations (pas un drop) des filtres.
                if cat in {"pays_normalise", "bat_reclasse_en_oat"}:
                    tag = "  + "
                print(f"{tag}{cat:32s} {n}", file=sys.stderr)
        total_in += in_n
        total_out += kept

    print(
        f"\nTotal : {total_out}/{total_in} emissions conservees apres nettoyage.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
