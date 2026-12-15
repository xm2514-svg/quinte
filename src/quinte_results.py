"""QUINTE-X — Recupere l'arrivee du Quinte+ d'hier (API PMU) et archive un comparatif.

Sorties :
  data/historique/YYYY-MM-DD.json  arrivee + prediction + rapports PMU officiels + bilan du jour
  data/bilan.json                  bilan cumule (mises, gains, solde, par mois)
Les fichiers sont commit + push directement (utile sur GitHub Actions runner ou local).

    python src/quinte_results.py              # J-1 (+ complete les rapports manquants des 7 derniers jours)
    python src/quinte_results.py --rattrapage # complete les rapports de tout l'historique
"""

import json
import os
import subprocess
import sys
import urllib.request
from datetime import date, timedelta

from paths import BASE as HERE

UA = {"User-Agent": "Mozilla/5.0"}

# --- Jeu reel de Xavier : champ reduit 6 chevaux (6 combinaisons) ---
MISE_JOUR = 4.0        # euros debites chaque jour
COEF_GAIN = 2 / 3      # gain reel = rapport PMU pour 2 EUR x 2/3
                       # (verifie le 27/08/2026 : desordre 978,60 EUR pour 2 EUR -> 652 EUR touches)
RAPPORTS_JOURS_RECENTS = 7   # jours d'historique a completer si les rapports manquaient

# Priorite PMU : une combinaison ne touche que son meilleur gain
_RANG = {"Ordre": 0, "Désordre": 1, "Bonus 4": 2, "Bonus 4sur5": 3, "Bonus 3": 4}


def _fetch(url):
    req = urllib.request.Request(url, headers=UA)
    return json.loads(urllib.request.urlopen(req, timeout=15).read())


def find_quinte(target_pmu):
    prog = _fetch(f"https://offline.turfinfo.api.pmu.fr/rest/client/61/programme/{target_pmu}")
    for r in prog.get("programme", {}).get("reunions", []):
        for c in r.get("courses", []):
            for p in (c.get("paris") or []):
                if "QUINTE_PLUS" in str(p.get("typePari", "")):
                    return {
                        "reunion": r["numOfficiel"],
                        "course": c["numOrdre"],
                        "hippodrome": r["hippodrome"]["libelleCourt"],
                        "libelle": c.get("libelle"),
                    }
    return None


def fetch_arrivee(target_pmu, reunion, course):
    url = (f"https://offline.turfinfo.api.pmu.fr/rest/client/61/programme/{target_pmu}"
           f"/R{reunion}/C{course}")
    course_data = _fetch(url)
    ordre = course_data.get("ordreArrivee")
    if not ordre:
        return None
    return [{"rang": i + 1, "numero": grp[0]} for i, grp in enumerate(ordre)]


def fetch_rapports(target_pmu, reunion, course):
    """Rapports definitifs du Quinte+ (API PMU). None si pas encore publies."""
    url = (f"https://offline.turfinfo.api.pmu.fr/rest/client/61/programme/{target_pmu}"
           f"/R{reunion}/C{course}/rapports-definitifs")
    data = _fetch(url)
    pari = next((p for p in (data or []) if p.get("typePari") == "QUINTE_PLUS"), None)
    if not pari or not pari.get("rapports"):
        return None
    rapports = []
    for r in pari["rapports"]:
        libelle = r.get("libelle", "").replace("Quinté+ ", "")
        rapports.append({
            "type": libelle.split(" +")[0],          # "Ordre + Tirelire" -> "Ordre"
            "libelle": libelle,
            "combinaison": [int(x) for x in str(r.get("combinaison", "")).split("-") if x.isdigit()],
            "pour_2_euros": r.get("dividendePourUneMiseDeBase", 0) / 100,
        })
    return {"rembourse": bool(pari.get("rembourse")), "rapports": rapports}


def calcul_bilan(selection, rap):
    """Bilan du jour pour le champ reduit de la selection (toutes les combinaisons de 5)."""
    from itertools import combinations
    if not selection or not rap:
        return None
    if rap.get("rembourse"):
        return {"mise": MISE_JOUR, "gain": MISE_JOUR, "solde": 0.0, "gains": [], "rembourse": True}
    gains = []
    for combi in combinations(selection, 5):
        best = None
        for r in rap["rapports"]:
            t, c = r["type"], r["combinaison"]
            if t == "Ordre":
                ok = list(combi) == c
            elif t == "Désordre":
                ok = set(combi) == set(c)
            else:                                   # bonus : chevaux tous dans la combinaison
                ok = bool(c) and set(c) <= set(combi)
            if ok and (best is None or _RANG.get(t, 9) < _RANG.get(best["type"], 9)):
                best = r
        if best:
            gains.append({"combinaison": list(combi), "type": best["type"],
                          "rapport_2_euros": best["pour_2_euros"],
                          "gain": round(best["pour_2_euros"] * COEF_GAIN, 2)})
    gain = round(sum(g["gain"] for g in gains), 2)
    return {"mise": MISE_JOUR, "gain": gain, "solde": round(gain - MISE_JOUR, 2), "gains": gains}


def completer_rapports(record):
    """Ajoute rapports + bilan a un record d'historique. True si le record a change."""
    if record.get("rapports") and record.get("bilan"):
        return False
    y, m, d = record["date"].split("-")
    c = record["course"]
    try:
        rap = fetch_rapports(f"{d}{m}{y}", c["reunion"], c["course"])
    except Exception as e:
        print(f"[WARN] rapports {record['date']} : {e}")
        return False
    if not rap:
        print(f"[WARN] rapports {record['date']} pas encore publies")
        return False
    record["rapports"] = rap
    sel = (record.get("predictions") or {}).get("top5")
    record["bilan"] = calcul_bilan(sel, rap)
    return True


def maj_bilan_global(hist_dir):
    """Recalcule data/bilan.json a partir de tout l'historique."""
    jours, par_mois = [], {}
    for f in sorted(hist_dir.glob("*.json")):
        b = json.loads(f.read_text(encoding="utf-8")).get("bilan")
        if not b:
            continue
        jours.append((f.stem, b))
        pm = par_mois.setdefault(f.stem[:7], {"mise": 0.0, "gain": 0.0})
        pm["mise"] += b["mise"]
        pm["gain"] += b["gain"]
    mise = sum(b["mise"] for _, b in jours)
    gain = sum(b["gain"] for _, b in jours)
    meilleur = max(jours, key=lambda j: j[1]["gain"], default=None)
    out = {
        "regles": {"mise_jour": MISE_JOUR, "coef_gain": round(COEF_GAIN, 4),
                   "formule": "champ reduit 6 chevaux, gain = rapport PMU 2 EUR x coef"},
        "periode": [jours[0][0], jours[-1][0]] if jours else None,
        "nb_jours": len(jours),
        "nb_jours_gagnants": sum(1 for _, b in jours if b["gain"] > 0),
        "mise_totale": round(mise, 2),
        "gain_total": round(gain, 2),
        "solde": round(gain - mise, 2),
        "roi_pct": round(100 * (gain - mise) / mise, 1) if mise else None,
        "meilleur_jour": {"date": meilleur[0], "gain": meilleur[1]["gain"]} if meilleur else None,
        "par_mois": {k: {"mise": round(v["mise"], 2), "gain": round(v["gain"], 2),
                         "solde": round(v["gain"] - v["mise"], 2)} for k, v in sorted(par_mois.items())},
    }
    path = hist_dir.parent / "bilan.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[BILAN] {out['nb_jours']} jours | mise {out['mise_totale']} EUR | "
          f"gains {out['gain_total']} EUR | solde {out['solde']:+} EUR")
    return path


def rattraper(hist_dir, derniers_jours=None):
    """Complete les rapports manquants. Retourne la liste des fichiers modifies."""
    fichiers = sorted(hist_dir.glob("*.json"))
    if derniers_jours:
        fichiers = fichiers[-derniers_jours:]
    modifies = []
    for f in fichiers:
        rec = json.loads(f.read_text(encoding="utf-8"))
        if completer_rapports(rec):
            f.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
            modifies.append(f)
    return modifies


def git_commit_push(file_path, message):
    """Commit + push le(s) fichier(s). Echoue silencieusement si pas dans un repo git."""
    try:
        subprocess.run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"],
                       check=False, cwd=HERE, capture_output=True)
        subprocess.run(["git", "config", "user.name", "github-actions[bot]"],
                       check=False, cwd=HERE, capture_output=True)
        paths = file_path if isinstance(file_path, (list, tuple)) else [file_path]
        subprocess.run(["git", "add", *[str(p.relative_to(HERE)) for p in paths]],
                       check=True, cwd=HERE, capture_output=True)
        # Si rien a ajouter (deja stage), git diff --cached est vide
        r = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=HERE)
        if r.returncode == 0:
            print("[GIT] Rien a committer")
            return
        subprocess.run(["git", "commit", "-m", message],
                       check=True, cwd=HERE, capture_output=True)
        subprocess.run(["git", "push"], check=True, cwd=HERE, capture_output=True)
        print(f"[GIT] Push OK : {message}")
    except subprocess.CalledProcessError as e:
        print(f"[GIT] Echec (non bloquant) : {e}")
    except Exception as e:
        print(f"[GIT] Erreur non geree : {e}")


def main(rattrapage=False):
    out_dir = HERE / "data" / "historique"
    modifies = []
    try:
        if not rattrapage:
            ecrit = archiver_veille(out_dir)
            if ecrit:
                modifies.append(ecrit)
        # Complete les rapports manquants (publies en retard, ou tout l'historique)
        modifies += [f for f in rattraper(out_dir, None if rattrapage else RAPPORTS_JOURS_RECENTS)
                     if f not in modifies]
    finally:
        if modifies:
            bilan = maj_bilan_global(out_dir)
            if os.environ.get("GITHUB_ACTIONS") == "true":
                git_commit_push(modifies + [bilan],
                                f"auto: results {date.today() - timedelta(days=1)}")
    return 0


def archiver_veille(out_dir):
    """Archive l'arrivee + prediction + rapports du Quinte+ d'hier. Retourne le fichier ecrit."""
    target = date.today() - timedelta(days=1)
    target_pmu = target.strftime("%d%m%Y")
    target_iso = target.strftime("%Y-%m-%d")
    out_path = out_dir / f"{target_iso}.json"

    if out_path.exists():
        print(f"[SKIP] Historique deja present : {out_path.name}")
        return None

    try:
        quinte = find_quinte(target_pmu)
    except Exception as e:
        print(f"[ERREUR] find_quinte : {e}")
        return None

    if not quinte:
        print(f"[SKIP] Aucun Quinte+ trouve le {target_iso}")
        return None

    try:
        arrivee = fetch_arrivee(target_pmu, quinte["reunion"], quinte["course"])
    except Exception as e:
        print(f"[ERREUR] fetch_arrivee : {e}")
        return None

    if not arrivee:
        print(f"[SKIP] Pas d arrivee disponible pour {target_iso}")
        return None

    pred_path = HERE / "data" / "quinte_x_top5.json"
    pred_top5 = None
    pred_date = None
    if pred_path.exists():
        try:
            pred = json.loads(pred_path.read_text(encoding="utf-8"))
            pred_date = pred.get("date")
            if pred_date == target_iso:
                pred_top5 = [c["numero"] for c in pred.get("top5", [])]
        except json.JSONDecodeError:
            print(f"[WARN] quinte_x_top5.json corrompu, predictions ignorees")

    metriques = None
    if pred_top5:
        ar_nums = [a["numero"] for a in arrivee]
        top3 = set(ar_nums[:3])
        top5_real = set(ar_nums[:5])
        pred_set = set(pred_top5)
        favori = pred_top5[0] if pred_top5 else None
        metriques = {
            "nb_top5_pred_dans_top3_reel": len(pred_set & top3),
            "nb_top5_pred_dans_top5_reel": len(pred_set & top5_real),
            "favori_predit": favori,
            "favori_arrive_rang": (ar_nums.index(favori) + 1) if favori in ar_nums else None,
        }

    record = {
        "date": target_iso,
        "course": quinte,
        "arrivee": arrivee,
        "predictions": {
            "top5": pred_top5,
            "date_prediction": pred_date,
        } if pred_top5 else None,
        "metriques": metriques,
    }
    completer_rapports(record)   # rapports PMU + bilan du jour (rien si pas encore publies)

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] Historique ecrit : {out_path}")
    if metriques:
        print(f"     Top5 dans top3 reel : {metriques['nb_top5_pred_dans_top3_reel']}/3")
        print(f"     Top5 dans top5 reel : {metriques['nb_top5_pred_dans_top5_reel']}/5")
    if record.get("bilan"):
        b = record["bilan"]
        print(f"     Bilan du jour : mise {b['mise']} EUR | gain {b['gain']} EUR | solde {b['solde']:+} EUR")

    return out_path


if __name__ == "__main__":
    sys.exit(main(rattrapage="--rattrapage" in sys.argv))
