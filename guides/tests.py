import io
import json
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import AchatGuide, Guide

PDF = b'%PDF-1.4\n% guide de test\n'


class GuideTestCase(TestCase):
    """Fichiers privés et médias dans un dossier temporaire."""

    def setUp(self):
        cache.clear()
        self.dossier = Path(tempfile.mkdtemp())
        reglages = override_settings(DOCUMENTS_PRIVES_ROOT=self.dossier / 'prives', MEDIA_ROOT=self.dossier / 'media')
        reglages.enable()
        self.addCleanup(reglages.disable)
        self.addCleanup(shutil.rmtree, self.dossier, ignore_errors=True)
        self.user = User.objects.create_user('awa', 'awa@example.com', 'pw-awa-12345', first_name='Awa',
                                             last_name='Dossou')

    def creer_guide(self, **kwargs):
        guide = Guide(titre='Brancher un DHT22 sur un ESP32', accroche='Température et humidité.',
                      description='Un guide complet.', lien_video=kwargs.pop('lien_video', ''), **kwargs)
        guide.fichier_pdf.save('dht22.pdf', ContentFile(PDF), save=False)
        guide.save()
        return guide


class CatalogueTests(GuideTestCase):
    def test_prix_par_defaut_500_et_pdf_jamais_public(self):
        guide = self.creer_guide()
        self.assertEqual(guide.prix, 500)
        self.assertTrue(guide.fichier_pdf.path.startswith(str(self.dossier / 'prives' / 'guides')))
        self.assertIsNone(guide.fichier_pdf.storage.base_url)
        r = self.client.get(reverse('guides:liste'))
        self.assertContains(r, guide.titre)
        self.assertContains(r, '500')

    def test_lien_video_cache_avant_achat(self):
        guide = self.creer_guide(lien_video='https://drive.google.com/file/d/secret/view')
        r = self.client.get(guide.get_absolute_url())
        self.assertContains(r, 'Vidéo incluse')
        self.assertNotContains(r, 'drive.google.com')
        self.assertNotContains(r, reverse('guides:telecharger', args=[guide.slug]))

    def test_pdf_ou_video_obligatoire(self):
        guide = Guide(titre='Vide', accroche='a', description='d')
        with self.assertRaises(ValidationError):
            guide.full_clean()

    def test_brouillon_invisible(self):
        guide = self.creer_guide(actif=False)
        self.assertEqual(self.client.get(guide.get_absolute_url()).status_code, 404)
        self.assertNotContains(self.client.get(reverse('guides:liste')), guide.titre)


class TelechargementTests(GuideTestCase):
    def test_telechargement_refuse_sans_achat(self):
        guide = self.creer_guide()
        url = reverse('guides:telecharger', args=[guide.slug])
        self.assertEqual(self.client.get(url).status_code, 302)            # anonyme : connexion
        self.client.force_login(self.user)
        self.assertRedirects(self.client.get(url), guide.get_absolute_url())
        AchatGuide.objects.create(guide=guide, utilisateur=self.user, montant=500)   # non payé
        self.assertRedirects(self.client.get(url), guide.get_absolute_url())

    def test_guide_gratuit_et_staff(self):
        guide = self.creer_guide(prix=0)
        self.client.force_login(self.user)
        r = self.client.get(reverse('guides:telecharger', args=[guide.slug]))
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertEqual(b''.join(r.streaming_content), PDF)
        payant = self.creer_guide()
        admin = User.objects.create_user('admin', 'admin@example.com', 'x', is_staff=True)
        self.client.force_login(admin)
        r = self.client.get(reverse('guides:telecharger', args=[payant.slug]))
        self.assertEqual(r['Content-Type'], 'application/pdf')


class AchatTests(GuideTestCase):
    FETCH = 'api.fedapay_service.fetch_fedapay_transaction'
    CREATE = 'guides.paiement.create_fedapay_transaction'

    def tx(self, achat, montant):
        return {'id': 77, 'status': 'approved', 'amount': montant, 'currency': {'iso': 'XOF'},
                'custom_metadata': {'type': 'guide_numerique', 'achat_id': str(achat.pk)}}

    def test_achat_puis_telechargement_et_email(self):
        guide = self.creer_guide(lien_video='https://drive.google.com/file/d/abc/view')
        self.client.force_login(self.user)
        acheter = reverse('guides:acheter', args=[guide.slug])
        with patch(self.CREATE, return_value={'success': True, 'transaction_id': 77, 'token': 't',
                                              'checkout_url': 'https://checkout.fedapay.com/checkout/t'}) as create:
            r = self.client.get(acheter)
        self.assertContains(r, 'checkout.fedapay.com/checkout/t')
        payload = create.call_args.args[0]
        self.assertEqual((payload['amount'], payload['metadata']['type']), (500, 'guide_numerique'))
        achat = AchatGuide.objects.get()
        self.assertFalse(achat.paye)

        mail.outbox.clear()
        with patch(self.FETCH, return_value=self.tx(achat, 500)):
            self.client.get(reverse('guides:callback', args=[achat.pk]) + '?id=77')
        achat.refresh_from_db()
        self.assertTrue(achat.paye)
        recu = [m for m in mail.outbox if m.to == ['awa@example.com']]
        self.assertEqual(len(recu), 1)
        self.assertIn('drive.google.com/file/d/abc', recu[0].body)
        self.assertEqual(len(recu[0].attachments), 2)          # PDF + facture

        page = self.client.get(guide.get_absolute_url())
        self.assertContains(page, 'Télécharger le PDF')
        self.assertContains(page, 'drive.google.com/file/d/abc')
        r = self.client.get(reverse('guides:telecharger', args=[guide.slug]))
        self.assertEqual(b''.join(r.streaming_content), PDF)
        achat.refresh_from_db()
        self.assertEqual(achat.telechargements, 1)
        self.assertContains(self.client.get(reverse('accounts:dashboard')), 'Mes guides')

    def test_montant_incorrect_refuse(self):
        guide = self.creer_guide()
        achat = AchatGuide.objects.create(guide=guide, utilisateur=self.user, montant=500, fedapay_transaction_id='77')
        with patch(self.FETCH, return_value=self.tx(achat, 100)):
            self.client.post(reverse('guides:callback', args=[achat.pk]),
                             data=json.dumps({'name': 'transaction.approved', 'data': {'transaction': {'id': 77}}}),
                             content_type='application/json')
        achat.refresh_from_db()
        self.assertFalse(achat.paye)

    def test_prix_modifie_dans_l_admin(self):
        guide = self.creer_guide(prix=1000)
        self.client.force_login(self.user)
        with patch(self.CREATE, return_value={'success': True, 'transaction_id': 78, 'token': 't'}) as create:
            self.client.get(reverse('guides:acheter', args=[guide.slug]))
        self.assertEqual(create.call_args.args[0]['amount'], 1000)

    def test_deja_achete_pas_de_nouveau_paiement(self):
        from django.utils import timezone
        guide = self.creer_guide()
        AchatGuide.objects.create(guide=guide, utilisateur=self.user, montant=500, payee_le=timezone.now())
        self.client.force_login(self.user)
        with patch(self.CREATE) as create:
            r = self.client.get(reverse('guides:acheter', args=[guide.slug]))
        create.assert_not_called()
        self.assertRedirects(r, guide.get_absolute_url())


class ImportTests(GuideTestCase):
    def test_import_cree_puis_met_a_jour_sans_toucher_au_prix(self):
        source = self.dossier / 'sortie'
        source.mkdir()
        (source / 'g.pdf').write_bytes(PDF)
        fiche = {'slug': 'mon-guide', 'titre': 'Mon guide', 'accroche': 'a', 'description': 'd', 'sommaire': 'Un\nDeux',
                 'niveau': 'debutant', 'carte': 'ESP32', 'nb_pages': 12, 'composants': ['inexistant'], 'pdf': 'g.pdf'}
        (source / 'guides.json').write_text(json.dumps([fiche]), encoding='utf-8')
        call_command('importer_guides', str(source), stdout=io.StringIO())
        guide = Guide.objects.get(slug='mon-guide')
        self.assertEqual((guide.prix, guide.nb_pages, guide.actif), (500, 12, True))
        Guide.objects.filter(pk=guide.pk).update(prix=750)
        fiche['titre'] = 'Mon guide (v2)'
        (source / 'guides.json').write_text(json.dumps([fiche]), encoding='utf-8')
        call_command('importer_guides', str(source), stdout=io.StringIO())
        guide.refresh_from_db()
        self.assertEqual((guide.titre, guide.prix), ('Mon guide (v2)', 750))
        self.assertEqual(Guide.objects.count(), 1)
