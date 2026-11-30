"""Crée ou met à jour les guides à partir d'un dossier produit par le générateur de PDF.

Le dossier contient guides.json (une fiche par guide) et, pour chaque guide, son PDF, sa couverture et un
aperçu. Les guides sont retrouvés par leur slug : une nouvelle importation remplace les fichiers et les textes
mais garde le prix, la publication et l'ordre réglés dans l'admin.

    python manage.py importer_guides prive/guides/sortie
"""
import json
from pathlib import Path

from django.core.files import File
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from boutique.models import Produit
from guides.models import PRIX_PAR_DEFAUT, Guide

TEXTES = ['titre', 'accroche', 'description', 'sommaire', 'niveau', 'carte', 'nb_pages']
FICHIERS = {'fichier_pdf': 'pdf', 'couverture': 'couverture', 'apercu': 'apercu'}


class Command(BaseCommand):
    help = "Crée ou met à jour les guides numériques depuis un dossier contenant guides.json."

    def add_arguments(self, parser):
        parser.add_argument('dossier', help="Dossier contenant guides.json, les PDF et les images.")
        parser.add_argument('--brouillon', action='store_true', help="Créer les nouveaux guides sans les publier.")

    def handle(self, dossier, brouillon=False, **options):
        dossier = Path(dossier)
        manifeste = dossier / 'guides.json'
        if not manifeste.exists():
            raise CommandError(f"{manifeste} introuvable.")
        fiches = json.loads(manifeste.read_text(encoding='utf-8'))
        for ordre, fiche in enumerate(fiches, start=1):
            with transaction.atomic():
                self._importer(dossier, fiche, ordre, brouillon)

    def _importer(self, dossier, fiche, ordre, brouillon):
        guide = Guide.objects.filter(slug=fiche['slug']).first()
        nouveau = guide is None
        if nouveau:
            guide = Guide(slug=fiche['slug'], prix=PRIX_PAR_DEFAUT, actif=not brouillon, ordre=ordre)
        for champ in TEXTES:
            if champ in fiche:
                setattr(guide, champ, fiche[champ])
        for champ, cle in FICHIERS.items():
            if not fiche.get(cle):
                continue
            chemin = dossier / fiche[cle]
            if not chemin.exists():
                raise CommandError(f"{chemin} introuvable.")
            ancien = getattr(guide, champ)
            if ancien:
                ancien.delete(save=False)
            with chemin.open('rb') as fh:
                getattr(guide, champ).save(chemin.name, File(fh), save=False)
        guide.full_clean()
        guide.save()
        composants = Produit.objects.filter(slug__in=fiche.get('composants', []))
        guide.composants.set(composants)
        manquants = set(fiche.get('composants', [])) - set(composants.values_list('slug', flat=True))
        etat = 'créé' if nouveau else 'mis à jour'
        self.stdout.write(self.style.SUCCESS(f"{guide.titre} : {etat}"))
        if manquants:
            self.stdout.write(f"  composants absents de la boutique : {', '.join(sorted(manquants))}")
