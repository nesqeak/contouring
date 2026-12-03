#!/usr/bin/env python3
"""Publie un dossier clinique pour tous les utilisateurs : copie les fichiers dans
dossiers/<id>/ et ajoute l'entrée correspondante à dossiers/catalogue.json.

Exemple :
  python3 scripts/ajouter_dossier.py --id orl-01 --titre "Oropharynx T2N1" --categorie ORL \
      --images chemin/vers/CT/ --rtstruct RS.dcm --pdf histoire.pdf \
      --cible CTV_T --cible CTV_N

Le script applique le defacing (suppression définitive du visage, scripts/deface.py) et réécrit les
en-têtes DICOM à partir d'une liste blanche. Pour un scanner de la tête, il produit une image de contrôle
(--controle) et demande une confirmation avant d'écrire quoi que ce soit dans dossiers/.
Le PDF de l'histoire clinique doit être anonymisé avant publication.
Dépendances : pip install pydicom numpy
"""
import argparse, json, pathlib, shutil, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import deface  # noqa: E402
import pydicom  # noqa: E402

CATEGORIES = ['Crâne', 'ORL', 'Sein', 'Poumon', 'Œsophage', 'Foie', 'Pancréas', 'Rein',
              'Col utérin', 'Endomètre', 'Vessie', 'Prostate', 'Rectum', 'Canal anal', 'Os']
RACINE = pathlib.Path(__file__).resolve().parent.parent


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--id', required=True, help='identifiant court (lettres, chiffres, tirets)')
    p.add_argument('--titre', required=True)
    p.add_argument('--categorie', required=True, choices=CATEGORIES)
    p.add_argument('--images', required=True, type=pathlib.Path, help='dossier des images DICOM')
    p.add_argument('--rtstruct', required=True, type=pathlib.Path)
    p.add_argument('--pdf', required=True, type=pathlib.Path)
    p.add_argument('--cible', action='append', required=True, help='structure à contourer (répéter)')
    p.add_argument('--charger', action='append', help='structure non cible à afficher (répéter ; par défaut toutes)')
    p.add_argument('--controle', type=pathlib.Path, help='image PNG de contrôle du defacing (par défaut controle-defacing-<id>.png)')
    a = p.parse_args()

    if not a.id.replace('-', '').isalnum():
        sys.exit("--id : lettres, chiffres et tirets uniquement")
    images = sorted(f for f in a.images.rglob('*') if f.is_file() and not f.name.startswith('.'))
    if not images:
        sys.exit(f"aucun fichier dans {a.images}")

    dest = RACINE / 'dossiers' / a.id
    if dest.exists():
        sys.exit(f"{dest} existe déjà")

    # defacing : en mémoire d'abord, rien n'est écrit avant la confirmation
    V = deface.Volume(images)
    rtss = pydicom.dcmread(str(a.rtstruct))
    norm = lambda t: t.strip().lower()
    voulues = {norm(n) for n in a.cible + (a.charger or [])} if a.charger else None
    rois = [r for r in deface.read_rois(rtss) if voulues is None or norm(r['name']) in voulues]
    rep, det = deface.run(V, rois)
    if rep['applied']:
        ext = [c for c in a.cible if deface.is_external(c)]
        if ext:
            sys.exit(f"la cible {', '.join(ext)} décrit la peau : impossible pour un dossier de la tête (elle révélerait le visage)")
        print(f"Visage détecté : {rep['removedBodyVoxels']} voxels de tissu supprimés définitivement "
              f"(structures protégées : {', '.join(rep['protectedStructures']) or 'aucune'} ; "
              f"retirées : {', '.join(rep['droppedStructures']) or 'aucune'}).")
        if rep['warning']:
            print(f"ATTENTION : les marges de protection conservent {rep['residual']:.1%} des tissus de la zone du visage.")
    if rep['face'] or rep['headPresent'] or a.categorie in ('Crâne', 'ORL'):
        if not rep['face']:
            print("ATTENTION : aucun visage détecté automatiquement. Si un visage est visible sur l'image de contrôle, ne publiez pas ce dossier.")
        ctrl = a.controle or pathlib.Path(f'controle-defacing-{a.id}.png')
        deface.control_png(V, det, ctrl)
        print(f"Image de contrôle (surface de face et de profil) : {ctrl}")
        if input("Après vérification, aucun visage n'est reconnaissable ? [o/N] ").strip().lower() not in ('o', 'oui'):
            sys.exit("Publication annulée : rien n'a été écrit.")
        rep['control'] = {'by': 'script', 'at': rep['date']}

    (dest / 'images').mkdir(parents=True)
    anon = deface.Anonymizer(a.id)
    noms = [f'dossiers/{a.id}/images/{n}' for n in deface.write_series(V, anon, dest / 'images')]
    deface.write_rtss(rtss, anon, dest / 'rtstruct.dcm', set(rep['droppedStructures']))
    shutil.copyfile(a.pdf, dest / 'histoire.pdf')

    cat_path = RACINE / 'dossiers' / 'catalogue.json'
    cat = json.loads(cat_path.read_text(encoding='utf-8')) if cat_path.exists() else {'dossiers': []}
    cat['dossiers'] = [d for d in cat['dossiers'] if d['id'] != a.id]
    cat['dossiers'].append({
        'id': a.id, 'titre': a.titre, 'categorie': a.categorie, 'cibles': a.cible,
        **({'structures': a.cible + a.charger} if a.charger else {}),
        'defacing': rep,
        'pdf': f'dossiers/{a.id}/histoire.pdf', 'rtstruct': f'dossiers/{a.id}/rtstruct.dcm', 'images': noms,
    })
    cat_path.write_text(json.dumps(cat, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    print(f"{a.titre} : {len(noms)} images copiées dans {dest.relative_to(RACINE)}, catalogue mis à jour.")
    print("Les noms des cibles sont vérifiés à l'ouverture : ils doivent correspondre aux ROI du RTSTRUCT.")


if __name__ == '__main__':
    main()
