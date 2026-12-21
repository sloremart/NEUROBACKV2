from django.urls import path

from gestionhumana import asistencia as asis
from gestionhumana.capacitaciones import CapacitacionDetalleView, CapacitacionesView
from gestionhumana.contratos import ContratosLaboralesView
from gestionhumana.sst import IndicadoresSSTView

urlpatterns = [
    path('contratos/',                     ContratosLaboralesView.as_view(),  name='gh-contratos'),
    path('reloj/estado/',                  asis.EstadoRelojView.as_view(),         name='gh-reloj-estado'),
    path('reloj/sincronizar/',             asis.SincronizarRelojView.as_view(),    name='gh-reloj-sincronizar'),
    path('reloj/importar/',                asis.ImportarArchivoRelojView.as_view(), name='gh-reloj-importar'),
    path('reloj/conciliacion/',            asis.ConciliacionRelojView.as_view(),   name='gh-reloj-conciliacion'),
    path('asistencia/',                    asis.AsistenciaView.as_view(),          name='gh-asistencia'),
    path('asistencia/novedad/',            asis.GestionarNovedadView.as_view(),    name='gh-asistencia-novedad'),
    path('sst/',                           IndicadoresSSTView.as_view(),      name='gh-sst'),
    path('capacitaciones/',                CapacitacionesView.as_view(),      name='gh-capacitaciones'),
    path('capacitaciones/<str:cap_id>/',   CapacitacionDetalleView.as_view(), name='gh-capacitacion-detalle'),
]
