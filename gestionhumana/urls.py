from django.urls import path

from gestionhumana.capacitaciones import CapacitacionDetalleView, CapacitacionesView
from gestionhumana.contratos import ContratosLaboralesView

urlpatterns = [
    path('contratos/',                     ContratosLaboralesView.as_view(),  name='gh-contratos'),
    path('capacitaciones/',                CapacitacionesView.as_view(),      name='gh-capacitaciones'),
    path('capacitaciones/<str:cap_id>/',   CapacitacionDetalleView.as_view(), name='gh-capacitacion-detalle'),
]
