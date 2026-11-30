"""
Doublons d'inscription : une même personne ne s'inscrit qu'une fois à une même offre,
formation ou à un même webinaire.

Deux inscriptions sont considérées comme venant de la même personne si elles ont
la même adresse e-mail (sans tenir compte des majuscules), ou les mêmes prénom et nom
(sans tenir compte des accents, des majuscules, des espaces ni de l'ordre prénom / nom :
« Awa DOSSOU » = « dossou awa » = « Àwa  Dossou »).
"""
import re
import unicodedata

NON_LETTRES = re.compile(r'[^a-z0-9]+')


def cle_nom(prenom, nom):
    """Clé de comparaison d'un prénom + nom ('' si vide)."""
    texte = unicodedata.normalize('NFKD', f"{prenom or ''} {nom or ''}")
    texte = ''.join(c for c in texte if not unicodedata.combining(c)).lower()
    return ' '.join(sorted(m for m in NON_LETTRES.split(texte) if m))


def trouver_doublon(queryset, prenom='', nom='', email=''):
    """(inscription existante, 'email' | 'nom') dans queryset, ou (None, '').

    queryset : les inscriptions déjà enregistrées pour la même offre / formation / le même webinaire
    (champs prenom, nom, email).
    """
    email = (email or '').strip()
    if email:
        existante = queryset.filter(email__iexact=email).first()
        if existante:
            return existante, 'email'
    cle = cle_nom(prenom, nom)
    if cle:
        for existante in queryset.only('pk', 'prenom', 'nom', 'email'):
            if cle_nom(existante.prenom, existante.nom) == cle:
                return queryset.get(pk=existante.pk), 'nom'
    return None, ''
