import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import F
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render

from .models import AchatGuide, Guide

logger = logging.getLogger(__name__)


def _guide_visible(request, slug):
    qs = Guide.objects.all() if request.user.is_staff else Guide.objects.filter(actif=True)
    return get_object_or_404(qs, slug=slug)


def liste(request):
    guides = list(Guide.objects.filter(actif=True))
    achetes = set()
    if request.user.is_authenticated:
        achetes = set(AchatGuide.objects.filter(utilisateur=request.user, payee_le__isnull=False)
                      .values_list('guide_id', flat=True))
    for g in guides:
        g.achete = g.pk in achetes
    return render(request, 'guides/liste.html', {'guides': guides})


def detail(request, slug):
    guide = _guide_visible(request, slug)
    autres = Guide.objects.filter(actif=True).exclude(pk=guide.pk)[:3]
    return render(request, 'guides/detail.html', {
        'guide': guide,
        'acces': guide.acces(request.user),
        'composants': guide.composants.filter(actif=True),
        'autres': autres,
    })


@login_required
def telecharger(request, slug):
    guide = _guide_visible(request, slug)
    if not guide.acces(request.user):
        messages.info(request, "Ce guide se télécharge après l'achat.")
        return redirect(guide.get_absolute_url())
    if not guide.fichier_pdf:
        raise Http404("Ce guide n'a pas de PDF.")
    try:
        fichier = guide.fichier_pdf.open('rb')
    except OSError:
        logger.exception("PDF du guide #%s introuvable", guide.pk)
        messages.error(request, "Le fichier est momentanément indisponible. Contactez-nous, nous vous l'envoyons.")
        return redirect(guide.get_absolute_url())
    AchatGuide.objects.filter(guide=guide, utilisateur=request.user).update(telechargements=F('telechargements') + 1)
    return FileResponse(fichier, as_attachment=True, filename=f"kcomat-{guide.slug}.pdf",
                        content_type='application/pdf')
