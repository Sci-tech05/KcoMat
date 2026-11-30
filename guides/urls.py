from django.urls import path

from . import paiement, views

app_name = 'guides'

urlpatterns = [
    path('', views.liste, name='liste'),
    path('achat/<int:pk>/callback/', paiement.callback, name='callback'),
    path('<slug:slug>/', views.detail, name='detail'),
    path('<slug:slug>/acheter/', paiement.acheter, name='acheter'),
    path('<slug:slug>/telecharger/', views.telecharger, name='telecharger'),
]
