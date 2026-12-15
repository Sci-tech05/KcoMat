"""Achat d'un guide numérique (FedaPay).

Le paiement est vérifié auprès de FedaPay (montant, devise, achat concerné) au retour du navigateur ou par
le webhook ; le guide est alors envoyé par e-mail et reste téléchargeable depuis sa page et le tableau de bord.
"""
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.mail import EmailMessage
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from api.fedapay_service import create_fedapay_transaction, verify_fedapay_payment, limite_callbacks
from core import tranches
from core.notifications_admin import notifier_admin
from core.pdf_invoices import build_invoice_response

from .models import AchatGuide, Guide

logger = logging.getLogger(__name__)

TYPE_PAIEMENT = 'guide_numerique'
PIECE_JOINTE_MAX = 8 * 1024 * 1024   # au-delà, le PDF n'est pas joint à l'e-mail (lien de téléchargement seul)


def _verifier(achat, candidate_id=None):
    valide = verify_fedapay_payment(
        stored_transaction_id=achat.fedapay_transaction_id,
        candidate_transaction_id=candidate_id,
        expected_amount=achat.montant,
        expected_type=TYPE_PAIEMENT,
        ref_key='achat_id',
        expected_ref=achat.pk,
    )
    if valide and valide != achat.fedapay_transaction_id:
        achat.fedapay_transaction_id = valide
        achat.save(update_fields=['fedapay_transaction_id'])
    return bool(valide)


def confirmer(achat, candidate_id=None, request=None):
    """Enregistre le paiement en attente ; True si le guide est (désormais) payé."""
    if achat.paye:
        return True
    if not achat.fedapay_transaction_id and not candidate_id:
        return False
    if not _verifier(achat, candidate_id):
        return False
    if AchatGuide.objects.filter(pk=achat.pk, payee_le__isnull=True).update(payee_le=timezone.now()):
        achat.refresh_from_db()
        _apres_paiement(achat, request)
    return True


def facture(achat):
    client = achat.utilisateur
    return build_invoice_response(
        filename=f'facture-guide-{achat.pk}.pdf',
        title='Facture guide numerique',
        invoice_number=f'GUIDE-{achat.pk:06d}',
        customer_name=client.get_full_name() or client.username,
        customer_email=client.email,
        customer_phone='',
        customer_address='',
        status_label='Payee' if achat.paye else 'En attente de paiement',
        items=[{'description': f"Guide numerique - {achat.guide.titre}", 'quantity': 1,
                'unit_price': achat.montant, 'subtotal': achat.montant}],
        total_amount=achat.montant,
        note='Produit numerique : telechargement immediat depuis votre espace KcoMat.',
    )


def _apres_paiement(achat, request=None):
    guide, client = achat.guide, achat.utilisateur
    nom = client.get_full_name() or client.username
    try:
        notifier_admin(
            type_evenement='paiement',
            sujet=f"Guide vendu : {guide.titre} — {nom}",
            titre="Guide numérique vendu",
            intro=f"{nom} a acheté le guide « {guide.titre} » ({tranches.fcfa(achat.montant)}).",
            details=[('Guide', guide.titre), ('Client', nom), ('E-mail', client.email),
                     ('Montant', tranches.fcfa(achat.montant)), ('Transaction FedaPay', achat.fedapay_transaction_id)],
            objet=achat, repondre_a=client.email,
        )
    except Exception:
        logger.exception("Notification de la vente du guide #%s impossible", achat.pk)
    if not client.email:
        return
    page = guide.get_absolute_url()
    if request is not None:
        page = request.build_absolute_uri(page)
    lignes = [f"Bonjour {client.first_name or nom},", "",
              f"Merci pour votre achat du guide « {guide.titre} ».", ""]
    joindre = False
    if guide.fichier_pdf:
        try:
            joindre = guide.fichier_pdf.size <= PIECE_JOINTE_MAX
        except OSError:
            logger.exception("PDF du guide #%s introuvable", guide.pk)
        lignes.append("Le PDF est joint à ce message." if joindre else "Téléchargez le PDF depuis la page du guide.")
    if guide.lien_video:
        lignes.append(f"Vidéo du guide : {guide.lien_video}")
    lignes += [f"Le guide reste disponible à tout moment, une fois connecté(e) : {page}", "",
               "Bonne réalisation !", "L'équipe KcoMat", settings.KCOMAT_INFO['phone']]
    try:
        message = EmailMessage(subject=f"KcoMat — Votre guide : {guide.titre}", body='\n'.join(lignes),
                               to=[client.email], reply_to=[settings.KCOMAT_INFO['email']])
        if joindre:
            with guide.fichier_pdf.open('rb') as fh:
                message.attach(f"kcomat-{guide.slug}.pdf", fh.read(), 'application/pdf')
        message.attach(f'facture-guide-{achat.pk}.pdf', facture(achat).content, 'application/pdf')
        message.send(fail_silently=False)
    except Exception:
        logger.exception("Guide payé #%s non envoyé par e-mail", achat.pk)


@login_required
def acheter(request, slug):
    guide = get_object_or_404(Guide.objects.filter(actif=True), slug=slug)
    page = guide.get_absolute_url()
    if guide.acces(request.user):
        return redirect(page)
    achat, _ = AchatGuide.objects.get_or_create(guide=guide, utilisateur=request.user,
                                                defaults={'montant': guide.prix})
    if confirmer(achat, request.GET.get('id'), request):          # retour de FedaPay
        messages.success(request, "Merci pour votre achat ! Votre guide est prêt : téléchargez-le ci-dessous "
                                  "(il vous a aussi été envoyé par e-mail).")
        return redirect(page)

    achat.montant = guide.prix          # prix du moment (modifiable dans l'admin)
    app_url = settings.FEDAPAY_APP_URL or request.build_absolute_uri('/').rstrip('/')
    retour = app_url + reverse('guides:acheter', args=[slug])
    user = request.user
    try:
        data = create_fedapay_transaction({
            'amount': achat.montant,
            'description': f"Guide KcoMat - {guide.titre}"[:255],
            'currency': settings.PAYMENT_CONFIG['currency'],
            'country': settings.PAYMENT_CONFIG['country'],
            'customer': {'firstname': user.first_name or user.username, 'lastname': user.last_name or user.username,
                         'email': user.email},
            'callback_url': app_url + reverse('guides:callback', args=[achat.pk]),
            'metadata': {'source': 'KcoMat', 'type': TYPE_PAIEMENT, 'achat_id': str(achat.pk),
                         'success_url': retour, 'cancel_url': app_url + page},
        })
    except Exception:
        logger.exception("Transaction du guide (achat #%s) impossible", achat.pk)
        data = {}
    if not data.get('success') or not data.get('transaction_id'):
        messages.error(request, "Le paiement en ligne n'a pas pu démarrer (" + str(data.get('error', 'erreur inconnue'))
                       + "). Réessayez dans un instant.")
        return redirect(page)
    achat.fedapay_transaction_id = str(data['transaction_id'])
    achat.save(update_fields=['montant', 'fedapay_transaction_id'])
    return render(request, 'guides/paiement.html', {
        'guide': guide,
        'achat': achat,
        'token': data.get('token', ''),
        'checkout_url': data.get('checkout_url', ''),
        'sandbox': settings.FEDAPAY_SANDBOX,
        'title': f"Paiement — {guide.titre}",
    })


@csrf_exempt
@limite_callbacks
def callback(request, pk):
    """Retour navigateur (GET) ou webhook FedaPay (POST) : paiement revérifié auprès de FedaPay."""
    achat = get_object_or_404(AchatGuide.objects.select_related('guide', 'utilisateur'), pk=pk)
    if request.method == 'GET':
        confirmer(achat, request.GET.get('id'), request)
        return redirect(achat.guide.get_absolute_url())
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            if data.get('name') == 'transaction.approved':
                confirmer(achat, data.get('data', {}).get('transaction', {}).get('id'))
        except Exception:
            logger.exception("Webhook du guide (achat #%s) illisible", achat.pk)
    return HttpResponse(status=200)
