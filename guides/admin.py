from django.contrib import admin
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from .models import AchatGuide, Guide


@admin.register(Guide)
class GuideAdmin(admin.ModelAdmin):
    list_display = ['vignette', 'titre', 'niveau', 'formats_admin', 'prix', 'ventes', 'recettes', 'actif', 'ordre']
    list_display_links = ['vignette', 'titre']
    list_editable = ['prix', 'actif', 'ordre']
    list_filter = ['actif', 'niveau']
    search_fields = ['titre', 'accroche', 'description', 'carte']
    prepopulated_fields = {'slug': ('titre',)}
    autocomplete_fields = ['composants']
    readonly_fields = ['liens']
    fieldsets = (
        (None, {'fields': ('titre', 'slug', 'accroche', 'description', 'sommaire', ('niveau', 'carte'))}),
        ('Contenu vendu', {
            'description': "Le PDF n'a jamais d'adresse publique : seuls les acheteurs (et l'équipe) le téléchargent. "
                           "Le lien vidéo n'est montré qu'aux acheteurs.",
            'fields': ('fichier_pdf', 'lien_video', 'nb_pages', 'liens'),
        }),
        ('Présentation', {'fields': ('couverture', 'apercu', 'composants')}),
        ('Vente', {'fields': (('prix', 'actif', 'ordre'),)}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            n_ventes=Count('achats', filter=Q(achats__payee_le__isnull=False)),
            total_ventes=Sum('achats__montant', filter=Q(achats__payee_le__isnull=False)),
        )

    @admin.display(description='')
    def vignette(self, obj):
        if obj.couverture:
            return format_html('<img src="{}" alt="" style="width:38px;height:54px;object-fit:cover;border-radius:6px">',
                               obj.couverture.url)
        return format_html('<span style="display:inline-block;width:38px;height:54px;border-radius:6px;'
                           'background:linear-gradient(135deg,var(--gd-a),var(--gd-b));{}"></span>', obj.style_couleurs)

    @admin.display(description='Format')
    def formats_admin(self, obj):
        return obj.formats

    @admin.display(description='Ventes', ordering='n_ventes')
    def ventes(self, obj):
        return obj.n_ventes

    @admin.display(description='Recettes (FCFA)', ordering='total_ventes')
    def recettes(self, obj):
        return f"{obj.total_ventes or 0:,}".replace(',', ' ')

    @admin.display(description='Vérifier')
    def liens(self, obj):
        if not obj.pk:
            return "Enregistrez le guide pour obtenir ses liens."
        boutons = [format_html('<a class="btn btn-sm btn-outline-primary" href="{}" target="_blank">Voir la page</a>',
                               obj.get_absolute_url())]
        if obj.fichier_pdf:
            boutons.append(format_html(
                '<a class="btn btn-sm btn-outline-secondary" style="margin-left:.4rem" href="{}">Télécharger le PDF</a>',
                reverse('guides:telecharger', args=[obj.slug])))
        return format_html_join('', '{}', ((b,) for b in boutons))


@admin.register(AchatGuide)
class AchatGuideAdmin(admin.ModelAdmin):
    list_display = ['guide', 'client', 'montant', 'statut', 'payee_le', 'telechargements', 'created_at']
    list_filter = [('payee_le', admin.EmptyFieldListFilter), 'guide']
    search_fields = ['guide__titre', 'utilisateur__username', 'utilisateur__email', 'utilisateur__last_name',
                     'fedapay_transaction_id']
    readonly_fields = ['created_at', 'telechargements']
    autocomplete_fields = ['utilisateur']
    date_hierarchy = 'created_at'

    @admin.display(description='Client', ordering='utilisateur__last_name')
    def client(self, obj):
        user = obj.utilisateur
        return f"{user.get_full_name() or user.username} ({user.email})"

    @admin.display(description='Statut', ordering='payee_le')
    def statut(self, obj):
        if obj.paye:
            return format_html('<span style="color:#047857;font-weight:700">{}</span>', 'Payé')
        return format_html('<span style="color:#B45309">{}</span>', 'En attente')
