"""
Protection anti-spam des formulaires publics (contact, devis, partenariats, candidatures).

Trois barrières, invisibles pour un visiteur normal :
- champ piège (« kx_site ») caché aux humains : un robot qui le remplit est refusé ;
- jeton horodaté et signé (« kx_jeton ») : envoi refusé s'il est absent, falsifié,
  trop rapide (moins de ANTISPAM_DELAI_MIN secondes après l'affichage) ou trop vieux ;
- limite d'envois par adresse IP et par formulaire (ANTISPAM_MAX_PAR_HEURE).

Désactivable avec ANTISPAM_ACTIF=False (c'est le cas par défaut pendant les tests,
sauf ceux qui l'activent explicitement).
"""
import time

from django import forms
from django.conf import settings
from django.core import signing
from django.core.cache import cache

SEL = 'kcomat.antispam'
MESSAGE_ROBOT = "Votre envoi n'a pas pu être vérifié. Rechargez la page puis réessayez."
MESSAGE_TROP_RAPIDE = "Envoi trop rapide : prenez quelques secondes pour relire puis renvoyez le formulaire."
MESSAGE_EXPIRE = "Le formulaire a expiré. Rechargez la page puis renvoyez votre message."
MESSAGE_LIMITE = "Trop d'envois depuis votre connexion. Réessayez dans une heure ou écrivez-nous sur WhatsApp."


def _ip(request):
    if request is None:
        return ''
    if getattr(settings, 'ADMIN_TRUST_X_FORWARDED_FOR', False):
        transmise = request.META.get('HTTP_X_FORWARDED_FOR', '')
        if transmise:
            return transmise.split(',')[0].strip()
    return request.META.get('HTTP_X_REAL_IP') or request.META.get('REMOTE_ADDR', '')


def nouveau_jeton():
    return signing.dumps(int(time.time()), salt=SEL)


class AntiSpamMixin(forms.Form):
    """À placer avant forms.ModelForm / forms.Form. Accepte un argument `request` (limite par IP)."""

    antispam_nom = 'formulaire'

    kx_site = forms.CharField(required=False, label="Ne pas remplir ce champ",
                              widget=forms.TextInput(attrs={'autocomplete': 'off', 'tabindex': '-1'}))
    kx_jeton = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, request=None, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)
        self.fields['kx_jeton'].initial = nouveau_jeton()

    def clean(self):
        cleaned = super().clean()
        if not getattr(settings, 'ANTISPAM_ACTIF', True):
            return cleaned
        if cleaned.get('kx_site'):
            raise forms.ValidationError(MESSAGE_ROBOT, code='antispam')
        try:
            affiche_le = signing.loads(cleaned.get('kx_jeton') or '', salt=SEL,
                                       max_age=getattr(settings, 'ANTISPAM_DUREE_MAX', 60 * 60 * 24))
        except signing.SignatureExpired:
            raise forms.ValidationError(MESSAGE_EXPIRE, code='antispam')
        except signing.BadSignature:
            raise forms.ValidationError(MESSAGE_ROBOT, code='antispam')
        if time.time() - affiche_le < getattr(settings, 'ANTISPAM_DELAI_MIN', 3):
            raise forms.ValidationError(MESSAGE_TROP_RAPIDE, code='antispam')
        ip = _ip(self.request)
        # Seuls les envois par ailleurs valides comptent : corriger une faute de saisie ne pénalise pas
        if ip and not self.errors:
            cle = f'kx-antispam:{self.antispam_nom}:{ip}'
            cache.add(cle, 0, 3600)
            try:
                envois = cache.incr(cle)
            except ValueError:
                cache.set(cle, 1, 3600)
                envois = 1
            if envois > getattr(settings, 'ANTISPAM_MAX_PAR_HEURE', 5):
                raise forms.ValidationError(MESSAGE_LIMITE, code='antispam')
        return cleaned
