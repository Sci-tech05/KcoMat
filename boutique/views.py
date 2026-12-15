import json
from urllib.parse import urlencode
import logging
from django.db.models import Count, Q
from django.utils.cache import patch_vary_headers
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.conf import settings
from django.core.mail import EmailMessage
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils import timezone
from .models import Produit, CategorieProduit, Panier, PanierItem, Commande, CommandeItem
from core import tranches
from core.admin_security import staff_verifie
from core.acces import acces_autorise
from core.avis import resume as resume_avis
from core.notifications_admin import notifier_admin
from .forms import CommandeForm
from core.pdf_invoices import build_invoice_response
from api.fedapay_service import create_fedapay_transaction, verify_fedapay_payment, limite_callbacks


logger = logging.getLogger(__name__)


SESSION_COMMANDES_KEY = 'kcomat_commandes'


def _verify_commande_payment(commande, candidate_id=None):
    """Valide le paiement : transaction de CETTE commande, montant total exact."""
    validated_id = verify_fedapay_payment(
        stored_transaction_id=commande.fedapay_transaction_id,
        candidate_transaction_id=candidate_id,
        expected_amount=commande.montant_premier_paiement,
        expected_type='commande',
        ref_key='commande_id',
        expected_ref=commande.pk,
    )
    if validated_id and validated_id != commande.fedapay_transaction_id:
        commande.fedapay_transaction_id = validated_id
        commande.save(update_fields=['fedapay_transaction_id'])
    return bool(validated_id)


def _remember_commande(request, commande):
    """Memorise en session les commandes passees par un visiteur (non connecte)."""
    ids = set(request.session.get(SESSION_COMMANDES_KEY, []))
    ids.add(commande.pk)
    request.session[SESSION_COMMANDES_KEY] = sorted(ids)


def _check_commande_access(request, commande):
    """Seul le proprietaire (compte ou session d'origine) ou le staff accede a la commande."""
    user = request.user
    if staff_verifie(request) or (user.is_authenticated and commande.utilisateur_id == user.pk):
        return
    if commande.utilisateur_id is None and commande.pk in request.session.get(SESSION_COMMANDES_KEY, []):
        return
    if acces_autorise(request, commande):          # lien signé d'un e-mail de relance
        return
    raise PermissionDenied("Acces refuse a cette commande.")


def _get_panier(request):
    """Récupère ou crée le panier de la session/utilisateur."""
    if not request.session.session_key:
        request.session.create()
    if request.user.is_authenticated:
        panier, _ = Panier.objects.get_or_create(utilisateur=request.user)
    else:
        panier, _ = Panier.objects.get_or_create(session_key=request.session.session_key, utilisateur=None)
    return panier


def _finalize_paid_commande(commande, request=None):
    """Applique les effets de bord une seule fois quand une commande passe en payee."""
    # Decrementer le stock a la validation du paiement (et non au checkout).
    for order_item in commande.items.select_related('produit').all():
        if not order_item.produit:
            continue
        product = order_item.produit
        product.stock = max(product.stock - order_item.quantite, 0)
        product.save(update_fields=['stock'])

    # Retirer du panier uniquement les quantites correspondant a cette commande.
    paniers = []
    if commande.utilisateur_id:
        panier_user = Panier.objects.filter(utilisateur=commande.utilisateur).first()
        if panier_user:
            paniers.append(panier_user)
    elif request is not None and request.session.session_key:
        panier_session = Panier.objects.filter(session_key=request.session.session_key, utilisateur=None).first()
        if panier_session:
            paniers.append(panier_session)

    if not paniers:
        return

    ordered_quantities = {}
    for order_item in commande.items.all():
        if order_item.produit_id:
            ordered_quantities[order_item.produit_id] = ordered_quantities.get(order_item.produit_id, 0) + order_item.quantite

    for panier in paniers:
        panier_items = panier.items.filter(produit_id__in=list(ordered_quantities.keys())).select_related('produit')
        for panier_item in panier_items:
            qty_to_remove = ordered_quantities.get(panier_item.produit_id, 0)
            if qty_to_remove <= 0:
                continue
            if panier_item.quantite <= qty_to_remove:
                panier_item.delete()
            else:
                panier_item.quantite -= qty_to_remove
                panier_item.save(update_fields=['quantite'])


def _build_commande_invoice_response(commande):
    items = []
    for item in commande.items.all():
        image_path = ''
        if item.produit and item.produit.image:
            try:
                image_path = item.produit.image.path
            except Exception:
                image_path = ''
        items.append({
            'description': item.nom_produit,
            'image_path': image_path,
            'quantity': item.quantite,
            'unit_price': item.prix_unitaire,
            'subtotal': item.sous_total(),
        })

    return build_invoice_response(
        filename=f'facture-commande-{commande.pk}.pdf',
        title='Facture commande',
        invoice_number=f'CMD-{commande.pk:06d}',
        customer_name=f'{commande.prenom} {commande.nom}',
        customer_email=commande.email,
        customer_phone=commande.telephone,
        customer_address=commande.adresse_livraison,
        status_label=_libelle_paiement(commande),
        items=items,
        total_amount=commande.montant_total,
        note=_note_paiement(commande),
    )


def _libelle_paiement(commande):
    if not commande.premier_paiement_recu:
        return 'En attente de paiement'
    if commande.reste_a_payer:
        return '1re tranche payee (50 %)'
    return 'Payee'


def _note_paiement(commande):
    if not commande.en_deux_tranches:
        return 'Merci pour votre achat chez KcoMat.'
    note = (f"Paiement en 2 tranches - 1re tranche : {tranches.fcfa(commande.montant_premier_paiement)}, "
            f"solde : {tranches.fcfa(commande.montant_solde)}.")
    if commande.premier_paiement_recu:
        note += (f" Reste a payer : {tranches.fcfa(commande.reste_a_payer)}." if commande.reste_a_payer
                 else " Commande entierement reglee.")
    return note


def _send_commande_invoice_email(commande):
    recipient = (commande.email or '').strip()
    if not recipient:
        return

    invoice_response = _build_commande_invoice_response(commande)
    invoice_filename = f'facture-commande-{commande.pk}.pdf'
    subject = f'KcoMat - Votre facture commande #{commande.pk}'
    body = (
        f"Bonjour {commande.prenom} {commande.nom},\n\n"
        f"Votre paiement a ete confirme.\n"
        f"Veuillez trouver votre facture en piece jointe.\n\n"
        f"Commande: #{commande.pk}\n"
        f"Montant total: {tranches.fcfa(commande.montant_total)}\n"
        f"Deja paye: {tranches.fcfa(commande.montant_paye)}\n"
        + (f"Reste a payer (2e tranche): {tranches.fcfa(commande.reste_a_payer)}, a regler depuis la page de suivi "
           f"de votre commande avant l'expedition.\n" if commande.reste_a_payer else "")
        + "\n"
        "Merci pour votre confiance.\n"
        "KcoMat"
    )

    message = EmailMessage(
        subject=subject,
        body=body,
        to=[recipient],
    )
    message.attach(invoice_filename, invoice_response.content, 'application/pdf')
    message.send(fail_silently=False)


def _notifier_admin_commande(commande, request=None):
    """E-mail à l'admin : commande payée, à préparer."""
    articles = '\n'.join(
        f"{item.quantite} × {item.nom_produit} — {item.sous_total():,} FCFA".replace(',', ' ')
        for item in commande.items.all()
    )
    notifier_admin(
        type_evenement='commande', sujet=f"Commande payée #{commande.pk} — {commande.prenom} {commande.nom}",
        titre=f'Nouvelle commande payée #{commande.pk}',
        intro=(f"{commande.prenom} {commande.nom} a payé la 1re tranche (50 %) de sa commande : elle est à préparer ; "
               f"le solde ({tranches.fcfa(commande.reste_a_payer)}) est dû avant l'expédition."
               if commande.reste_a_payer else
               f"{commande.prenom} {commande.nom} a payé sa commande : elle est à préparer et à expédier."),
        details=[
            ('Montant', f"{commande.montant_total:,} FCFA".replace(',', ' ')),
            ('Déjà payé', tranches.fcfa(commande.montant_paye)), ('Reste à payer', tranches.fcfa(commande.reste_a_payer)),
            ('Articles', articles),
            ('Client', f"{commande.prenom} {commande.nom}"), ('E-mail', commande.email), ('Téléphone', commande.telephone),
            ('Livraison', f"{commande.adresse_livraison}\n{commande.ville}"), ('Transaction FedaPay', commande.fedapay_transaction_id),
        ],
        message=commande.notes, objet=commande, repondre_a=commande.email, request=request,
    )


def _mark_commande_paid(commande, request=None):
    if commande.statut == 'payee':
        return
    commande.statut = 'payee'
    commande.payee_le = timezone.now()
    commande.save(update_fields=['statut', 'payee_le'])
    _finalize_paid_commande(commande, request=request)
    _notifier_admin_commande(commande, request=request)
    _send_commande_invoice_email(commande)


def liste_produits(request):
    categories = CategorieProduit.objects.annotate(n=Count('produits', filter=Q(produits__actif=True)))
    cat_slug = request.GET.get('categorie', '').strip()
    search = request.GET.get('q', '').strip()[:80]
    # composants à la une d'abord, puis ordre alphabétique
    produits = Produit.objects.filter(actif=True).select_related('categorie').order_by('-en_vedette', 'nom')
    if cat_slug:
        produits = produits.filter(categorie__slug=cat_slug)
    if search:
        # chaque mot doit apparaître dans le nom, la référence, la description courte ou la catégorie
        for mot in search.split():
            produits = produits.filter(
                Q(nom__icontains=mot) | Q(reference__icontains=mot)
                | Q(description_courte__icontains=mot) | Q(categorie__nom__icontains=mot)
            )
    ctx = {
        'produits': produits,
        'total': Produit.objects.filter(actif=True).count(),
        'categories': categories,
        'cat_active': cat_slug,
        'search': search,
        'url_tous': reverse('boutique:liste'),
        'title': 'Boutique — Composants Électroniques',
    }
    # Recherche / filtre sans rechargement : seulement les résultats, les pastilles et le compteur
    # (sauf restauration d'historique par htmx, qui attend la page complète)
    if request.htmx and not request.htmx.history_restore_request:
        reponse = render(request, 'boutique/_resultats_htmx.html', ctx)
        # adresse propre dans la barre du navigateur (sans « ?q=&categorie= » vides), partageable
        params = urlencode([(k, v) for k, v in (('categorie', cat_slug), ('q', search)) if v])
        reponse['HX-Push-Url'] = ctx['url_tous'] + (f'?{params}' if params else '')
    else:
        reponse = render(request, 'boutique/liste.html', ctx)
    patch_vary_headers(reponse, ['HX-Request'])
    return reponse


def detail_produit(request, slug):
    produit = get_object_or_404(Produit, slug=slug, actif=True)
    produits_similaires = Produit.objects.filter(
        actif=True, categorie=produit.categorie
    ).exclude(pk=produit.pk)[:4]
    ctx = {
        'produit': produit,
        'produits_similaires': produits_similaires,
        'avis': resume_avis(produit, request.user),
        'title': produit.nom,
    }
    return render(request, 'boutique/detail.html', ctx)


@require_POST
def ajouter_panier(request, slug):
    """Ajoute un produit au panier (HTMX ou normal)."""
    if not request.user.is_authenticated:
        messages.warning(request, "🔒 Connectez-vous d'abord pour ajouter un produit au panier !")
        referer = request.META.get('HTTP_REFERER', reverse('boutique:liste'))
        if request.htmx:
            response = HttpResponse()
            response['HX-Redirect'] = referer
            return response
        return redirect(referer)

    produit = get_object_or_404(Produit, slug=slug, actif=True)
    quantite = int(request.POST.get('quantite', 1))
    panier = _get_panier(request)
    item, created = PanierItem.objects.get_or_create(panier=panier, produit=produit)
    if not created:
        item.quantite += quantite
    else:
        item.quantite = quantite
    if item.quantite > produit.stock:
        item.quantite = produit.stock
    item.save()
    messages.success(request, f"✅ {produit.nom} ajouté au panier !")
    if request.htmx:
        return render(
            request,
            'boutique/partials/cart_badge.html',
            {'cart_count': panier.nombre_articles()},
        )
    return redirect('boutique:panier')


def voir_panier(request):
    panier = _get_panier(request)
    items = panier.items.select_related('produit').all()
    ctx = {
        'panier': panier,
        'items': items,
        'title': 'Mon Panier',
    }
    return render(request, 'boutique/panier.html', ctx)


def _veut_json(request):
    return request.headers.get('X-Requested-With') == 'fetch' or 'application/json' in request.headers.get('Accept', '')


def _etat_panier(panier, **extra):
    """Totaux du panier pour la mise à jour sans rechargement (static/js/panier.js)."""
    items = list(panier.items.select_related('produit'))
    nombre = sum(i.quantite for i in items)
    return JsonResponse({
        'ok': True,
        'nombre_articles': nombre,
        'total': int(sum(i.sous_total() for i in items)),
        'vide': not items,
        **extra,
    })


@require_POST
def supprimer_item(request, item_id):
    panier = _get_panier(request)
    supprimes, _ = PanierItem.objects.filter(pk=item_id, panier=panier).delete()
    if _veut_json(request):
        return _etat_panier(panier, supprime=bool(supprimes))
    messages.info(request, "Article retiré du panier.")
    return redirect('boutique:panier')


@require_POST
def modifier_quantite(request, item_id):
    panier = _get_panier(request)
    try:
        quantite = int(request.POST.get('quantite', 1))
    except (TypeError, ValueError):
        quantite = 1
    item = get_object_or_404(PanierItem.objects.select_related('produit'), pk=item_id, panier=panier)
    if quantite < 1:
        item.delete()
        item_data = {'supprime': True}
    else:
        item.quantite = max(1, min(quantite, item.produit.stock))
        item.save(update_fields=['quantite'])
        item_data = {'quantite': item.quantite, 'sous_total': int(item.sous_total())}
    if _veut_json(request):
        return _etat_panier(panier, item=item_data)
    return redirect('boutique:panier')


def checkout(request):
    panier = _get_panier(request)
    if panier.nombre_articles() == 0:
        messages.warning(request, "Votre panier est vide.")
        return redirect('boutique:liste')

    if request.method == 'POST':
        form = CommandeForm(request.POST)
    elif request.user.is_authenticated:
        profil = getattr(request.user, 'profil_kcomat', None)
        last_commande = Commande.objects.filter(utilisateur=request.user).order_by('-created_at').first()
        form = CommandeForm(initial={
            'prenom': request.user.first_name,
            'nom': request.user.last_name,
            'email': request.user.email,
            'telephone': getattr(profil, 'telephone', '') or (last_commande.telephone if last_commande else ''),
            'adresse_livraison': getattr(profil, 'adresse', '') or (last_commande.adresse_livraison if last_commande else ''),
            'ville': last_commande.ville if last_commande else '',
        })
    else:
        form = CommandeForm()

    if request.method == 'POST' and form.is_valid():
        commande = form.save(commit=False)
        if request.user.is_authenticated:
            commande.utilisateur = request.user
        commande.montant_total = panier.total()
        commande.save()
        _remember_commande(request, commande)
        # Créer les items de commande
        for item in panier.items.select_related('produit').all():
            CommandeItem.objects.create(
                commande=commande,
                produit=item.produit,
                nom_produit=item.produit.nom,
                prix_unitaire=item.produit.prix,
                quantite=item.quantite,
            )
        # Initier paiement Fedapay
        return redirect('boutique:paiement', pk=commande.pk)
    total = panier.total()
    ctx = {
        'panier': panier,
        'form': form,
        'premiere_tranche': tranches.premiere_tranche(total),
        'solde': tranches.solde(total),
        'title': 'Finaliser ma commande',
    }
    return render(request, 'boutique/checkout.html', ctx)


def paiement_commande(request, pk):
    """Initie le paiement de la commande via le service FedaPay."""
    commande = get_object_or_404(Commande, pk=pk)
    _check_commande_access(request, commande)
    if commande.statut not in ['en_attente']:
        messages.info(request, "Cette commande a déjà été traitée.")
        return redirect('boutique:liste')

    app_url = settings.FEDAPAY_APP_URL or request.build_absolute_uri('/').rstrip('/')
    callback_url = f"{app_url}/boutique/commande/{commande.pk}/callback/"
    success_url = settings.FEDAPAY_SUCCESS_URL or f"{app_url}/boutique/commande/{commande.pk}/succes/"
    cancel_url = settings.FEDAPAY_CANCEL_URL or f"{app_url}/boutique/panier/"

    transaction_payload = {
        'amount': commande.montant_premier_paiement,
        'description': f"Commande KcoMat #{commande.pk}" + (" - 1re tranche (50 %)" if commande.en_deux_tranches else ""),
        'currency': settings.PAYMENT_CONFIG['currency'],
        'country': settings.PAYMENT_CONFIG['country'],
        'customer': {
            'firstname': commande.prenom,
            'lastname': commande.nom,
            'email': commande.email,
            'phone': commande.telephone,
        },
        'callback_url': callback_url,
        'metadata': {
            'source': 'KcoMat',
            'type': 'commande',
            'commande_id': str(commande.pk),
            'success_url': success_url,
            'cancel_url': cancel_url,
        }
    }

    try:
        data = create_fedapay_transaction(transaction_payload)
        if not data.get('success') or not data.get('transaction_id'):
            logger.warning("FedaPay create transaction failed (boutique): response=%s", data)
            messages.error(request, "Impossible de créer la transaction de paiement: " + data.get('error', 'Erreur inconnue'))
        else:
            transaction_id = data['transaction_id']
            token = data['token']
            checkout_url = data.get('checkout_url', '')

            commande.fedapay_transaction_id = str(transaction_id)
            commande.save(update_fields=['fedapay_transaction_id'])

            logger.info("FedaPay transaction created (boutique): %s", transaction_id)
            ctx = {
                'commande': commande,
                'title': 'Paiement de la commande',
                'fedapay_public_key': settings.FEDAPAY_PUBLIC_KEY,
                'transaction_id': transaction_id,
                'token': token,
                'checkout_url': checkout_url,
                'sandbox': settings.FEDAPAY_SANDBOX,
            }
            return render(request, 'boutique/paiement_checkout.html', ctx)
    except Exception as e:
        logger.exception("Unexpected error creating transaction (boutique): %s", e)
        messages.error(request, "Une erreur inattendue est survenue lors de l'initialisation du paiement.")

    return redirect('boutique:panier')


@csrf_exempt
@limite_callbacks
def callback_commande(request, pk):
    commande = get_object_or_404(Commande, pk=pk)
    if request.method == 'GET':
        if commande.statut == 'en_attente' and _verify_commande_payment(commande, request.GET.get('id')):
            try:
                _mark_commande_paid(commande)
            except Exception as e:
                logger.exception("Erreur callback GET commande #%s: %s", commande.pk, e)
        return redirect('boutique:succes_commande', pk=commande.pk)

    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            event = data.get('name', '')
            transaction = data.get('data', {}).get('transaction', {})
            if (
                event == 'transaction.approved'
                and commande.statut == 'en_attente'
                and _verify_commande_payment(commande, transaction.get('id'))
            ):
                _mark_commande_paid(commande)
        except Exception as e:
            logger.exception("Erreur callback commande #%s: %s", commande.pk, e)
    return HttpResponse(status=200)


def succes_commande(request, pk):
    commande = get_object_or_404(Commande, pk=pk)
    _check_commande_access(request, commande)
    if commande.statut == 'en_attente':
        if _verify_commande_payment(commande, request.GET.get('id')):
            try:
                _mark_commande_paid(commande, request=request)
            except Exception as e:
                logger.exception("Erreur envoi facture email commande #%s: %s", commande.pk, e)
                messages.warning(request, "Paiement confirme, mais l'envoi automatique de la facture a echoue. Vous pouvez la telecharger depuis votre espace.")
        else:
            messages.warning(request, "Paiement en attente de confirmation FedaPay. Rechargez cette page dans quelques secondes.")
    ctx = {
        'commande': commande,
        'title': 'Commande confirmée !',
    }
    return render(request, 'boutique/succes_commande.html', ctx)


def facture_panier_pdf(request):
    panier = _get_panier(request)
    items_qs = panier.items.select_related('produit').all()
    if not items_qs:
        return HttpResponse('Panier vide.', status=400)

    items = []
    for item in items_qs:
        image_path = ''
        if item.produit.image:
            try:
                image_path = item.produit.image.path
            except Exception:
                image_path = ''
        items.append({
            'description': item.produit.nom,
            'image_path': image_path,
            'quantity': item.quantite,
            'unit_price': item.produit.prix,
            'subtotal': item.sous_total(),
        })

    customer_name = 'Client KcoMat'
    customer_email = ''
    customer_phone = ''
    customer_address = ''
    if request.user.is_authenticated:
        full_name = f"{request.user.first_name} {request.user.last_name}".strip()
        customer_name = full_name or request.user.username
        customer_email = request.user.email
        profil = getattr(request.user, 'profil_kcomat', None)
        if profil:
            customer_phone = profil.telephone or ''
            customer_address = profil.adresse or ''

    return build_invoice_response(
        filename='facture-panier-kcomat.pdf',
        title='Facture pro forma (Panier)',
        invoice_number=f'PAN-{panier.pk or 0}-{timezone.now().strftime("%Y%m%d%H%M")}',
        customer_name=customer_name,
        customer_email=customer_email,
        customer_phone=customer_phone,
        customer_address=customer_address,
        status_label='Non payée',
        items=items,
        total_amount=panier.total(),
        note='Cette facture est une estimation avant validation definitive de la commande.',
    )


def _verify_solde_payment(commande, candidate_id=None):
    """Valide la 2e tranche : transaction de CETTE commande, montant du solde exact."""
    validated_id = verify_fedapay_payment(
        stored_transaction_id=commande.fedapay_solde_id,
        candidate_transaction_id=candidate_id,
        expected_amount=commande.montant_solde,
        expected_type='commande_solde',
        ref_key='commande_id',
        expected_ref=commande.pk,
    )
    if validated_id and validated_id != commande.fedapay_solde_id:
        commande.fedapay_solde_id = validated_id
        commande.save(update_fields=['fedapay_solde_id'])
    return bool(validated_id)


def _solde_en_attente(commande):
    return commande.reste_a_payer > 0 and commande.premier_paiement_recu and commande.statut != 'annulee'


def _mark_solde_paid(commande, request=None):
    """Une seule fois, même si le webhook et le retour navigateur arrivent ensemble."""
    if not Commande.objects.filter(pk=commande.pk, solde_paye_le__isnull=True).update(solde_paye_le=timezone.now()):
        return
    commande.refresh_from_db()
    notifier_admin(
        type_evenement='commande', sujet=f"Solde payé — commande #{commande.pk} ({commande.prenom} {commande.nom})",
        titre=f'Commande #{commande.pk} entièrement réglée',
        intro=f"{commande.prenom} {commande.nom} a payé la 2e tranche : la commande peut être expédiée.",
        details=[('Montant total', tranches.fcfa(commande.montant_total)), ('Solde reçu', tranches.fcfa(commande.montant_solde)),
                 ('Transaction FedaPay', commande.fedapay_solde_id)],
        objet=commande, repondre_a=commande.email, request=request,
    )
    _send_commande_invoice_email(commande)


def paiement_solde_commande(request, pk):
    """2e tranche d'une commande payée en deux fois."""
    commande = get_object_or_404(Commande, pk=pk)
    _check_commande_access(request, commande)
    if not _solde_en_attente(commande):
        messages.info(request, "Il n'y a rien à payer pour cette commande.")
        return redirect('boutique:suivi_commande', pk=commande.pk)

    app_url = settings.FEDAPAY_APP_URL or request.build_absolute_uri('/').rstrip('/')
    suivi_url = f"{app_url}{reverse('boutique:suivi_commande', args=[commande.pk])}"
    try:
        data = create_fedapay_transaction({
            'amount': commande.montant_solde,
            'description': f"Commande KcoMat #{commande.pk} - solde (2e tranche)",
            'currency': settings.PAYMENT_CONFIG['currency'],
            'country': settings.PAYMENT_CONFIG['country'],
            'customer': {'firstname': commande.prenom, 'lastname': commande.nom,
                         'email': commande.email, 'phone': commande.telephone},
            'callback_url': f"{app_url}{reverse('boutique:callback_solde', args=[commande.pk])}",
            'metadata': {'source': 'KcoMat', 'type': 'commande_solde', 'commande_id': str(commande.pk),
                         'success_url': suivi_url, 'cancel_url': suivi_url},
        })
    except Exception:
        logger.exception("Création de la transaction du solde de la commande #%s impossible", commande.pk)
        data = {}
    if not data.get('success') or not data.get('transaction_id'):
        messages.error(request, "Le paiement en ligne n'a pas pu démarrer : " + str(data.get('error', 'erreur inconnue')))
        return redirect('boutique:suivi_commande', pk=commande.pk)
    commande.fedapay_solde_id = str(data['transaction_id'])
    commande.save(update_fields=['fedapay_solde_id'])
    return render(request, 'boutique/paiement_checkout.html', {
        'commande': commande,
        'montant_a_payer': commande.montant_solde,
        'libelle_paiement': 'Solde de la commande (2e tranche)',
        'title': 'Paiement du solde',
        'token': data.get('token', ''),
        'checkout_url': data.get('checkout_url', ''),
        'sandbox': settings.FEDAPAY_SANDBOX,
    })


@csrf_exempt
@limite_callbacks
def callback_solde(request, pk):
    commande = get_object_or_404(Commande, pk=pk)
    if request.method == 'GET':
        if _solde_en_attente(commande) and _verify_solde_payment(commande, request.GET.get('id')):
            _mark_solde_paid(commande)
        return redirect('boutique:suivi_commande', pk=commande.pk)
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            transaction = data.get('data', {}).get('transaction', {})
            if (data.get('name') == 'transaction.approved' and _solde_en_attente(commande)
                    and _verify_solde_payment(commande, transaction.get('id'))):
                _mark_solde_paid(commande)
        except Exception as e:
            logger.exception("Erreur callback solde commande #%s: %s", commande.pk, e)
    return HttpResponse(status=200)


def suivi_commande(request, pk):
    """Page de suivi : frise des étapes, articles, adresse et message de l'équipe."""
    commande = get_object_or_404(Commande.objects.prefetch_related('items__produit'), pk=pk)
    _check_commande_access(request, commande)
    # retour de FedaPay après le paiement du solde
    if _solde_en_attente(commande) and commande.fedapay_solde_id and _verify_solde_payment(commande, request.GET.get('id')):
        _mark_solde_paid(commande, request=request)
    return render(request, 'boutique/suivi_commande.html', {
        'commande': commande,
        'etapes': commande.etapes_suivi(),
        'title': f'Suivi de la commande #{commande.pk}',
    })


def facture_commande_pdf(request, pk):
    commande = get_object_or_404(Commande.objects.prefetch_related('items'), pk=pk)
    _check_commande_access(request, commande)

    return _build_commande_invoice_response(commande)

