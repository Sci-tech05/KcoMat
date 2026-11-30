"""Guides numériques : tutoriels PDF (et vidéo facultative) vendus à l'unité.

Le PDF est rangé dans settings.DOCUMENTS_PRIVES_ROOT/guides, hors de /media/ : il n'a pas d'adresse publique
et n'est servi que par la vue de téléchargement, aux acheteurs et au staff. Le lien vidéo (Google Drive…)
n'est montré qu'aux acheteurs.
"""
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.validators import FileExtensionValidator
from django.db import models
from django.urls import reverse
from django.utils.text import slugify

PRIX_PAR_DEFAUT = 500

# Niveau : libellé, couleurs de la carte (dégradé)
NIVEAUX = {
    'debutant': ('Débutant', '#10B981', '#0A84FF'),
    'intermediaire': ('Intermédiaire', '#0A84FF', '#8B5CF6'),
    'avance': ('Avancé', '#8B5CF6', '#EC4899'),
}


class GuidesPrivesStorage(FileSystemStorage):
    """PDF des guides, hors de /media/ (dossier lu à chaque accès pour suivre override_settings)."""

    @property
    def base_location(self):
        return settings.DOCUMENTS_PRIVES_ROOT / 'guides'

    @property
    def location(self):
        return str(self.base_location)

    @property
    def base_url(self):
        return None


def _stockage_prive():
    return GuidesPrivesStorage()


class Guide(models.Model):
    NIVEAU_CHOICES = [(cle, valeurs[0]) for cle, valeurs in NIVEAUX.items()]

    titre = models.CharField(max_length=160)
    slug = models.SlugField(unique=True, blank=True, max_length=180)
    accroche = models.CharField(max_length=240, help_text="Une ou deux phrases affichées sur la carte du guide.")
    description = models.TextField(help_text="Présentation complète. Une ligne vide sépare les paragraphes.")
    sommaire = models.TextField("Contenu du guide", blank=True, help_text="Un chapitre par ligne.")
    niveau = models.CharField(max_length=20, choices=NIVEAU_CHOICES, default='debutant')
    carte = models.CharField("Carte utilisée", max_length=60, blank=True, help_text="Ex. « ESP32 », « Arduino Uno ».")
    couverture = models.ImageField(upload_to='guides/', blank=True, null=True,
                                   help_text="Image de couverture (format portrait A4 conseillé).")
    apercu = models.ImageField("Aperçu d'une page", upload_to='guides/', blank=True, null=True,
                               help_text="Image d'une page intérieure, montrée avant l'achat.")
    fichier_pdf = models.FileField(
        "Fichier PDF", upload_to='', storage=_stockage_prive, blank=True,
        validators=[FileExtensionValidator(['pdf'])],
        help_text="Jamais public : téléchargeable seulement par les acheteurs.")
    lien_video = models.URLField(
        "Lien de la vidéo", blank=True,
        help_text="Lien Google Drive, YouTube (non répertoriée)… Montré seulement aux acheteurs. Sur Drive : "
                  "« Partager » → « Tous les utilisateurs disposant du lien ».")
    nb_pages = models.PositiveSmallIntegerField("Nombre de pages", null=True, blank=True)
    composants = models.ManyToManyField('boutique.Produit', blank=True, related_name='guides',
                                        verbose_name="Composants utilisés",
                                        help_text="Proposés à l'achat sur la page du guide.")
    prix = models.PositiveIntegerField("Prix (FCFA)", default=PRIX_PAR_DEFAUT, help_text="0 = guide gratuit.")
    actif = models.BooleanField("Publié", default=True)
    ordre = models.PositiveSmallIntegerField(default=0, help_text="Les plus petits nombres s'affichent en premier.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['ordre', '-created_at']
        verbose_name = "Guide numérique"
        verbose_name_plural = "Guides numériques"

    def __str__(self):
        return self.titre

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.titre)[:170] or 'guide'
            slug, n = base, 2
            while Guide.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug, n = f"{base}-{n}", n + 1
            self.slug = slug
        super().save(*args, **kwargs)

    def clean(self):
        if not self.fichier_pdf and not self.lien_video:
            raise ValidationError("Ajoutez le fichier PDF, le lien de la vidéo, ou les deux.")

    def get_absolute_url(self):
        return reverse('guides:detail', args=[self.slug])

    @property
    def gratuit(self):
        return self.prix == 0

    @property
    def niveau_libelle(self):
        return NIVEAUX.get(self.niveau, NIVEAUX['debutant'])[0]

    @property
    def style_couleurs(self):
        _, a, b = NIVEAUX.get(self.niveau, NIVEAUX['debutant'])
        return f"--gd-a:{a};--gd-b:{b}"

    @property
    def formats(self):
        """« PDF + vidéo », « PDF » ou « Vidéo »."""
        if self.fichier_pdf and self.lien_video:
            return 'PDF + vidéo'
        return 'PDF' if self.fichier_pdf else 'Vidéo'

    def sommaire_list(self):
        return [l.strip().lstrip('-•*–').strip() for l in (self.sommaire or '').splitlines() if l.strip().lstrip('-•*–').strip()]

    def paragraphes(self):
        return [p.strip() for p in (self.description or '').replace('\r\n', '\n').split('\n\n') if p.strip()]

    def acces(self, user):
        """True si l'utilisateur peut télécharger le guide (acheteur, staff, ou guide gratuit)."""
        if not user.is_authenticated:
            return False
        if user.is_staff or self.gratuit:
            return True
        return self.achats.filter(utilisateur=user, payee_le__isnull=False).exists()


class AchatGuide(models.Model):
    guide = models.ForeignKey(Guide, on_delete=models.PROTECT, related_name='achats')
    utilisateur = models.ForeignKey(User, on_delete=models.CASCADE, related_name='achats_guides', verbose_name="Compte")
    montant = models.PositiveIntegerField("Montant (FCFA)", default=0)
    fedapay_transaction_id = models.CharField("Transaction FedaPay", max_length=100, blank=True)
    payee_le = models.DateTimeField("Payé le", null=True, blank=True)
    telechargements = models.PositiveIntegerField("Téléchargements", default=0)
    created_at = models.DateTimeField("Créé le", auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Achat de guide"
        verbose_name_plural = "Achats de guides"
        constraints = [models.UniqueConstraint(fields=['guide', 'utilisateur'], name='achat_guide_unique')]

    def __str__(self):
        return f"{self.guide} — {self.utilisateur}"

    @property
    def paye(self):
        return self.payee_le is not None
