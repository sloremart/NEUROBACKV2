"""Pruebas de la auditoría de honorarios (sin base de datos)."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from controlfacturacion.services import honorarios as h


def _tarifa(**k):
    base = dict(cups='930860', grupo='TODOS', tipo='FIJO', valor=Decimal('22000'), porcentaje=None,
                max_puntos=None, escalas='', por_unidad=False, solo_contrato='')
    base.update(k)
    return SimpleNamespace(**base)


MEDICOS = [
    {'codigo': 6, 'nombre': 'PAOLA ANDREA NAVARRO', 'especialidad': 'RADIOLOGIA'},
    {'codigo': 7, 'nombre': 'MARIA LIGIA RIVERO NOCHES', 'especialidad': 'RADIOLOGIA'},
    {'codigo': 14, 'nombre': 'MAIRA ALEJANDRA FORERO', 'especialidad': 'MEDICINA FISICA Y REHABILITACION'},
    {'codigo': 21, 'nombre': 'ANA ELEONORA ROJAS ROJAS', 'especialidad': 'GINECOLOGIA'},
    {'codigo': 49, 'nombre': 'ANA MERCEDES MACHADO PALACIOS', 'especialidad': 'ENFERMERIA EN SALUD FAMILIAR'},
    {'codigo': 60, 'nombre': 'JHON EDINSON MOSQUERA', 'especialidad': 'NEUROLOGIA'},
    {'codigo': 68, 'nombre': 'KAREN HELENA RIZCALA', 'especialidad': 'NEUROLOGIA'},
    {'codigo': 9, 'nombre': 'ISMAEL ALFONSO MARTINEZ FLECHAS', 'especialidad': 'RADIOLOGIA'},
]


class PeriodoTests(SimpleTestCase):
    def test_mes_vencido(self):
        self.assertEqual(h.periodo_anterior(date(2026, 11, 18)), '2026-10')
        self.assertEqual(h.periodo_anterior(date(2027, 1, 5)), '2026-12')

    def test_rango(self):
        self.assertEqual(h.rango_periodo('2026-12'), (date(2026, 12, 1), date(2027, 1, 1)))


class CupsYContratoTests(SimpleTestCase):
    def test_normaliza_ceros_y_sufijo(self):
        self.assertEqual(h.norm_cups('053105'), '53105')
        self.assertEqual(h.norm_cups('053105-10'), '53105-10')
        self.assertEqual(h.cups_base('891509-8'), '891509')
        self.assertEqual(h.norm_cups(891402), '891402')

    def test_excluidos(self):
        for c in ('992990', '998701', '890226'):
            self.assertTrue(h.excluido(c))
        self.assertFalse(h.excluido('998702'))   # sedación de anestesia (escalonado) sí entra

    def test_grupo_sanitas_solo_evento_y_mrc(self):
        self.assertEqual(h.grupo_contrato('SANITAS EVENTO CONTRIBUTIVO'), 'SANITAS')
        self.assertEqual(h.grupo_contrato('SANITAS MRC SUBSIDIADO'), 'SANITAS')
        self.assertEqual(h.grupo_contrato('COLSANITAS PLAN MODULAR'), 'ENTIDADES')
        self.assertEqual(h.grupo_contrato('MEDISANITAS'), 'ENTIDADES')
        self.assertEqual(h.grupo_contrato('PARTICULAR 20% DESCUENTO'), 'PARTICULAR')
        self.assertEqual(h.grupo_contrato('CAPITAL SALUD SUBSIDIADO'), 'ENTIDADES')


class ValorExcelTests(SimpleTestCase):
    def test_tipos(self):
        self.assertEqual(h.interpretar_valor(21000), {'tipo': 'FIJO', 'valor': Decimal('21000')})
        self.assertEqual(h.interpretar_valor('70% del valor total de la fra')['porcentaje'], Decimal('70'))
        punto = h.interpretar_valor('40.000                    ( x punto)')
        self.assertEqual((punto['tipo'], punto['valor']), ('POR_PUNTO', Decimal('40000')))
        maximo = h.interpretar_valor('Max. 4 puntos a c/u 15000')
        self.assertEqual((maximo['valor'], maximo['max_puntos']), (Decimal('15000'), 4))
        self.assertIsNone(h.interpretar_valor('#REF!'))
        self.assertIsNone(h.interpretar_valor(None))


class AsociarMedicoTests(SimpleTestCase):
    def test_nombre_de_pila(self):
        self.assertEqual(h.asociar_medico('PAOLA', MEDICOS), 6)
        self.assertEqual(h.asociar_medico('MAIRA', MEDICOS), 14)          # no se confunde con MARIA
        self.assertEqual(h.asociar_medico('ANA', MEDICOS), 21)            # la enfermera no cuenta

    def test_errores_de_digitacion_y_orden(self):
        self.assertEqual(h.asociar_medico('JHON EDISON MOSQUERA', MEDICOS), 60)
        self.assertEqual(h.asociar_medico('KAREN RISCALIA', MEDICOS), 68)
        self.assertEqual(h.asociar_medico('NAVARRO GUTIERREZ PAOLA ANDREA', MEDICOS), 6)   # Lumier
        self.assertEqual(h.asociar_medico('ALFONSO   MARTINEZ FLECHAS', MEDICOS), 9)
        self.assertEqual(h.asociar_medico('SOFY (HORA)', MEDICOS), None)


class TarifaYCalculoTests(SimpleTestCase):
    def test_por_unidad_multiplica_cantidad(self):
        t = _tarifa(cups='891509', valor=Decimal('34125'), por_unidad=True)
        self.assertEqual(h.calcular_honorario(t, 8, 0)[0], Decimal('273000'))

    def test_por_estudio_avisa_cantidad(self):
        valor, alertas = h.calcular_honorario(_tarifa(valor=Decimal('23295')), 12, 0)
        self.assertEqual(valor, Decimal('23295'))
        self.assertTrue(any('Cantidad 12' in a for a in alertas))

    def test_porcentaje_del_valor_facturado(self):
        t = _tarifa(tipo='PORCENTAJE', valor=None, porcentaje=Decimal('65'))
        self.assertEqual(h.calcular_honorario(t, 1, Decimal('200000'))[0], Decimal('130000'))

    def test_por_punto_con_maximo(self):
        t = _tarifa(tipo='POR_PUNTO', valor=Decimal('15000'), max_puntos=4, por_unidad=True)
        valor, alertas = h.calcular_honorario(t, 10, 0)
        self.assertEqual(valor, Decimal('60000'))
        self.assertTrue(alertas)

    def test_escalonado(self):
        t = _tarifa(tipo='ESCALONADO', valor=None, escalas='400000,500000,600000')
        self.assertEqual(h.calcular_honorario(t, 1, 0, procedimientos_admision=2)[0], Decimal('500000'))
        self.assertEqual(h.calcular_honorario(t, 1, 0, procedimientos_admision=5)[0], Decimal('600000'))

    def test_eleccion_por_grupo(self):
        tarifas = [_tarifa(grupo='ENTIDADES', valor=Decimal('33075')), _tarifa(grupo='SANITAS', valor=Decimal('25305'))]
        self.assertEqual(h.elegir_tarifa(tarifas, '930860', 'SANITAS MRC CONTRIBUTIVO')[0].valor, Decimal('25305'))
        self.assertEqual(h.elegir_tarifa(tarifas, '930860', 'CAPITAL SALUD')[0].valor, Decimal('33075'))
        t, alertas = h.elegir_tarifa(tarifas, '930860', 'PARTICULAR TARIFA PLENA')
        self.assertEqual(t.valor, Decimal('33075'))
        self.assertTrue(any('particular' in a for a in alertas))

    def test_sufijo_pediatrico_y_base(self):
        tarifas = [_tarifa(cups='891402', valor=Decimal('17878')), _tarifa(cups='891402-1', valor=Decimal('26000'))]
        self.assertEqual(h.elegir_tarifa(tarifas, '891402-1', 'X')[0].valor, Decimal('26000'))
        self.assertEqual(h.elegir_tarifa([_tarifa(cups='891509')], '891509-8', 'X')[0].cups, '891509')

    def test_solo_contrato(self):
        tarifas = [_tarifa(cups='879201', solo_contrato='IPS CONSULTORIO')]
        self.assertIsNotNone(h.elegir_tarifa(tarifas, '879201', 'IPS CONSULTORIO MEDICO SALUD OCUPACIONAL')[0])
        self.assertIsNone(h.elegir_tarifa(tarifas, '879201', 'CAPITAL SALUD')[0])


class CruceLumierTests(SimpleTestCase):
    def _e(self, pk, cups, fecha, doc='123', cod=6):
        return SimpleNamespace(pk=pk, documento=doc, cups=cups, fecha=fecha, cod_medico=cod)

    def test_cantidad_consume_varias_filas_y_otro_cups(self):
        lineas = [
            {'sis_deta_id': 1, 'documento': '123', 'cod_servicio': '879201', 'fecha': date(2026, 7, 1), 'cantidad': 2},
            {'sis_deta_id': 2, 'documento': '123', 'cod_servicio': '873431', 'fecha': date(2026, 7, 4), 'cantidad': 1},
        ]
        estudios = [self._e(10, '879201', date(2026, 7, 1)), self._e(11, '879201', date(2026, 7, 2)),
                    self._e(12, '873333', date(2026, 7, 4)), self._e(13, '883101', date(2026, 7, 20))]
        pareja, otro, sin = h.cruzar_lumier(lineas, estudios)
        self.assertEqual([e.pk for e in pareja[1]], [10, 11])
        self.assertEqual([e.pk for e in otro[2]], [12])
        self.assertEqual([e.pk for e in sin], [13])


class ReglasNoviembreTests(SimpleTestCase):
    """Reglas 2026-11-21: por cantidad, doppler, agenda por horas y glosa parcial."""

    def test_monitorizacion_potenciales_e_infiltraciones_por_cantidad(self):
        t = _tarifa(cups='891901', valor=Decimal('23295'), descripcion='MONITORIZACION ELECTROENCEFALOGRAFICA')
        valor, alertas = h.calcular_honorario(t, 12, 0, descripcion='MONITORIZACIÓN ... 12 HORAS')
        self.assertEqual(valor, Decimal('279540'))
        self.assertFalse(alertas)
        pot = _tarifa(cups='954626', valor=Decimal('69000'), descripcion='POTENCIALES EVOCADOS AUDITIVOS')
        self.assertEqual(h.calcular_honorario(pot, 2, 0)[0], Decimal('138000'))
        inf = _tarifa(cups='861401', valor=Decimal('30000'), descripcion='INFILTRACION INTRALESIONAL')
        self.assertEqual(h.calcular_honorario(inf, 3, 0)[0], Decimal('90000'))
        # En particular la tarifa es por estudio (potenciales de Wilder: $150.000)
        part = _tarifa(cups='952303', valor=Decimal('150000'), grupo='PARTICULAR', descripcion='POTENCIALES VISUALES')
        self.assertEqual(h.calcular_honorario(part, 2, 0)[0], Decimal('150000'))

    def test_ecografia_por_cantidad(self):
        eco = _tarifa(cups='881611', valor=Decimal('21000'), descripcion='ECOGRAFIA ARTICULAR DE CODO')
        valor, alertas = h.calcular_honorario(eco, 2, 0)
        self.assertEqual(valor, Decimal('42000'))
        self.assertFalse(alertas)
        self.assertTrue(h.paga_por_cantidad(eco))
        rx = _tarifa(cups='873420', valor=Decimal('6500'), descripcion='RADIOGRAFIA DE RODILLA (AP- LATERAL)')
        self.assertEqual(h.calcular_honorario(rx, 2, 0), (Decimal('13000'), []))
        tac = _tarifa(cups='879111', valor=Decimal('20000'), descripcion='TOMOGRAFIA DE CRANEO')
        self.assertEqual(h.calcular_honorario(tac, 2, 0)[0], Decimal('40000'))
        rm = _tarifa(cups='883101', valor=Decimal('50000'), descripcion='RESONANCIA DE CEREBRO')
        self.assertEqual(h.calcular_honorario(rm, 2, 0)[0], Decimal('100000'))
        dop = _tarifa(cups='882308', valor=Decimal('64437'), descripcion='ECOGRAFIA DOPPLER DE VASOS ARTERIALES')
        self.assertEqual(h.calcular_honorario(dop, 2, 0)[0], Decimal('64437'))

    def test_doppler_por_cantidad(self):
        tarifas = [
            _tarifa(cups='882308', valor=Decimal('64437'), descripcion='ECOGRAFIA DOPPLER DE VASOS ARTERIALES DE MIEMBROS INFERIORES'),
            _tarifa(cups='882308', valor=Decimal('80000'), descripcion='ECOGRAFIA DOPPLER DE VASOS ARTERIALES DE MIEMBROS INFERIORES - BILATERAL'),
            _tarifa(cups='882317', valor=Decimal('80000'), descripcion='ECOGRAFIA DOPPLER DE VASOS VENOSOS DE MIEMBROS INFERIORES - BILATERAL'),
        ]
        uno, alertas = h.elegir_tarifa(tarifas, '882308', 'CAPITAL SALUD', 1)
        self.assertEqual(uno.valor, Decimal('64437'))
        self.assertFalse(alertas)
        dos = h.elegir_tarifa(tarifas, '882308', 'CAPITAL SALUD', 2)[0]
        self.assertEqual(dos.valor, Decimal('80000'))
        self.assertEqual(h.calcular_honorario(dos, 2, 0), (Decimal('80000'), []))
        # 882317 solo trae la fila bilateral: con cantidad 1 se paga la unilateral del médico
        self.assertEqual(h.elegir_tarifa(tarifas, '882317', 'X', 1)[0].valor, Decimal('64437'))

    def test_tarifa_con_sufijo_y_linea_sin_el(self):
        t = h.elegir_tarifa([_tarifa(cups='891402-1', valor=Decimal('26000'))], '891402', 'X')[0]
        self.assertEqual(t.valor, Decimal('26000'))

    def test_paquete_particular_por_cups_de_zeus(self):
        tarifas = [_tarifa(cups='5', grupo='PARTICULAR', valor=Decimal('180000'))]
        self.assertEqual(h.elegir_tarifa(tarifas, '000005', 'PARTICULAR TARIFA PLENA')[0].valor, Decimal('180000'))

    def test_medico_por_hora(self):
        self.assertTrue(h.es_tarifa_hora(_tarifa(encabezado='SOFY (HORA)')))
        self.assertFalse(h.es_tarifa_hora(_tarifa(encabezado='SEBASTIAN POSADA')))

    def test_horas_de_agenda(self):
        bloques = [{'dia': date(2026, 10, 13), 'inicio': '07:30', 'fin': '11:30', 'intervalo': 30, 'cupos': 9},
                   {'dia': date(2026, 10, 13), 'inicio': '13:00', 'fin': '15:30', 'intervalo': 30, 'cupos': 6},
                   {'dia': date(2026, 10, 10), 'inicio': '07:00', 'fin': '11:30', 'intervalo': 30, 'cupos': 10}]
        dias = h.horas_agenda(bloques)
        self.assertEqual([d['dia'].day for d in dias], [10, 13])
        self.assertEqual(dias[0]['horas'], Decimal(5))
        self.assertEqual(dias[0]['bloques'][0]['fin'], '12:00')
        self.assertEqual(dias[1]['horas'], Decimal('7.5'))
        self.assertLess(h.id_agenda(date(2026, 10, 13), 17), 0)
        self.assertNotEqual(h.id_agenda(date(2026, 10, 13), 17), h.id_agenda(date(2026, 10, 13), 13))

    def test_glosa_parcial(self):
        self.assertEqual(h.honorario_final(Decimal('280000'), 'GLOSA', None, Decimal('35000')), Decimal('245000'))
        self.assertEqual(h.honorario_final(Decimal('280000'), 'GLOSA'), Decimal(0))
        self.assertEqual(h.honorario_final(Decimal('280000'), 'OK', Decimal('250000')), Decimal('250000'))
        self.assertEqual(h.honorario_final(Decimal('100'), 'GLOSA', None, Decimal('500')), Decimal(0))


class CategoriaYBolsaTests(SimpleTestCase):
    """Detalle agrupado por categoría, bolsa de bloqueos MRC (Dr. Velasco) y CUPS excluidos por médico (2026-11-25)."""

    def test_categorias(self):
        from controlfacturacion.services import honorarios as h
        self.assertEqual(h.categoria('879111', 'TOMOGRAFIA'), 'TOMOGRAFÍA (TAC)')
        self.assertEqual(h.categoria('883101', ''), 'RESONANCIA')
        self.assertEqual(h.categoria('871121', ''), 'RADIOGRAFÍA (RX)')
        self.assertEqual(h.categoria('1005927-3', 'RADIOGRAFÍA DE CADERA COMPARATIVA'), 'RADIOGRAFÍA (RX)')
        self.assertEqual(h.categoria('890374', ''), 'CONSULTAS')
        self.assertEqual(h.categoria('053105-10', ''), 'BLOQUEOS')
        self.assertEqual(h.categoria('891704', ''), 'ESTUDIOS DEL SUEÑO')
        self.assertEqual(h.categoria('930860', 'ELECTROMIOGRAFIA'), 'PROCEDIMIENTOS')

    def test_bolsa_bloqueos(self):
        from decimal import Decimal
        from controlfacturacion.services import honorarios as h
        # Más de 67 puntos en la clínica: se divide en 67 (tope de la nota técnica)
        valor, texto = h.honorario_bolsa_bloqueo(22, 8, 78)
        self.assertEqual(valor, h._redondear(Decimal(6789478) / Decimal(67) * 8 * Decimal('0.7')))
        self.assertIn('70 %', texto)
        self.assertIn('máximo 67', texto)
        # Menos de 67: se divide por los puntos hechos
        valor, texto = h.honorario_bolsa_bloqueo(22, 10, 50)
        self.assertEqual(valor, h._redondear(Decimal(6789478) / Decimal(50) * 10 * Decimal('0.7')))
        self.assertNotIn('máximo', texto)
        self.assertIsNone(h.honorario_bolsa_bloqueo(3, 10, 226))   # otro médico: tarifa normal
        # Solo los bloqueos del contrato MRC van a la bolsa
        self.assertTrue(h.en_bolsa_bloqueos(22, '053105-10', 'SANITAS MRC CONTRIBUTIVO'))
        self.assertTrue(h.en_bolsa_bloqueos(22, '053105', 'SANITAS MRC SUBSIDIADO'))
        self.assertFalse(h.en_bolsa_bloqueos(22, '053105-10', 'CAPITAL SALUD SUBSIDIADO'))
        self.assertFalse(h.en_bolsa_bloqueos(22, '053105-10', 'SANITAS EVENTO CONTRIBUTIVO'))
        self.assertFalse(h.en_bolsa_bloqueos(3, '053105-10', 'SANITAS MRC CONTRIBUTIVO'))
        # El Dr. Ortega (20) cobra sus bloqueos MRC a su tarifa por punto, no de la bolsa (corrección 2026-12-11)
        self.assertFalse(h.en_bolsa_bloqueos(20, '053105-10', 'SANITAS MRC CONTRIBUTIVO'))
        # El divisor son los puntos MRC de TODA la clínica (Ortega incluido), no solo los del Dr. Velasco
        lineas = [{'cod_servicio': '053105-8', 'contrato': 'SANITAS MRC CONTRIBUTIVO', 'cantidad': 8},     # Velasco
                  {'cod_servicio': '053105-10', 'contrato': 'SANITAS MRC SUBSIDIADO', 'cantidad': 290},  # Ortega
                  {'cod_servicio': '053105-10', 'contrato': 'SANITAS EVENTO CONTRIBUTIVO', 'cantidad': 50},
                  {'cod_servicio': '890274', 'contrato': 'SANITAS MRC CONTRIBUTIVO', 'cantidad': 1}]
        self.assertEqual(h.puntos_bolsa_clinica(lineas), {22: 298})
        # Bloqueo de 10 puntos admisionado con cantidad 1: valen los puntos del CUPS / descripción (dic 2026)
        self.assertEqual(h.puntos_de_bloqueo('053105', 'BLOQUEO DE UNIÓN MIONEURAL 10 PUNTOS', 1), 10)
        self.assertEqual(h.puntos_de_bloqueo('053105-10', 'BLOQUEO DE UNION MIONEURAL', 1), 10)
        self.assertEqual(h.puntos_de_bloqueo('053105-8', 'BLOQUEO DE UNIÓN MIONEURAL 8 PUNTOS', 8), 8)
        self.assertEqual(h.puntos_de_bloqueo('053105-10', 'BLOQUEO 10 PUNTOS', 12), 12)
        self.assertEqual(h.puntos_de_bloqueo('053105', 'BLOQUEO DE UNIÓN MIONEURAL', 1), 1)
        self.assertEqual(h.cantidad_a_pagar(20, '053105', 1, 'BLOQUEO DE UNIÓN MIONEURAL 10 PUNTOS'), 10)
        lineas = [{'cod_servicio': '053105-8', 'descripcion': 'BLOQUEO 8 PUNTOS', 'contrato': 'SANITAS MRC', 'cantidad': 8},
                  {'cod_servicio': '053105', 'descripcion': 'BLOQUEO 10 PUNTOS', 'contrato': 'SANITAS MRC', 'cantidad': 1},
                  {'cod_servicio': '053105', 'descripcion': 'BLOQUEO 10 PUNTOS', 'contrato': 'SANITAS MRC', 'cantidad': 1}]
        self.assertEqual(h.puntos_bolsa_clinica(lineas), {22: 28})

    def test_excluidos_por_medico(self):
        from controlfacturacion.services import honorarios as h
        self.assertTrue(h.excluido_medico('890426', 2))
        self.assertTrue(h.excluido_medico('890202', 2))
        self.assertFalse(h.excluido_medico('890426', 20))
        self.assertFalse(h.excluido_medico('998702', 2))


class ErroresResultadoTests(SimpleTestCase):
    """Pestaña 'Errores en resultados': solo lo que es error de lo que escribió el médico."""

    def test_no_son_error_del_medico(self):
        from controlfacturacion.views_auditoria import errores_resultado
        self.assertEqual(errores_resultado('Ausencia del reporte: 5 días desde el ingreso sin RESULTADO cargado.'), [])
        self.assertEqual(errores_resultado("Paciente no corresponde: documento 'PEDRO PRUEBA', admisión 'JUAN EJEMPLO'."), [])
        # Diagnóstico CIE-10 leído como procedimiento (caso 7711): falso positivo de la IA
        self.assertEqual(errores_resultado(
            "Procedimiento realizado no corresponde al de la admisión: documento 'H818 - OTROS TRASTORNOS DE LA "
            "FUNCION VESTIBULAR', admisión '890374 - CONSULTA DE CONTROL'."), [])

    def test_procedimiento_cups_distinto_si_es_error(self):
        from controlfacturacion.views_auditoria import errores_resultado
        cat = lambda d: [c for c, _, _ in errores_resultado(d)]
        self.assertEqual(cat("Procedimiento realizado no corresponde al de la admisión: documento '883101 - RESONANCIA "
                             "DE CEREBRO', admisión '883210 - RESONANCIA DE COLUMNA'."), ['ESTUDIO'])
        self.assertEqual(cat("Procedimiento realizado no corresponde: documento 'RX DE TORAX', admisión 'RX DE "
                             "FEMUR'."), ['ESTUDIO'])

    def test_categorias(self):
        from controlfacturacion.views_auditoria import errores_resultado
        cat = lambda d: [c for c, _, _ in errores_resultado(d)]
        self.assertEqual(cat("Nombre del usuario incorrecto: documento 'ANA PRUEBA', admisión 'ANA PRUEVA'."), ['NOMBRE'])
        self.assertEqual(cat('Resultado de RX de fémur derecho, se esperaba RX de fémur izquierdo según admisión.'),
                         ['LATERALIDAD'])
        self.assertEqual(cat('El resultado indica TAC DE CUELLO, pero la admisión es TOMOGRAFÍA DE TÓRAX.'), ['ESTUDIO'])
        self.assertEqual(cat('El documento presenta un error en la edad del paciente.'), ['DATOS'])
        self.assertEqual(cat("Nombre del usuario incorrecto: documento 'A', admisión 'B'. | Ausencia del reporte"),
                         ['NOMBRE'])

    def test_medico_del_estudio(self):
        from controlfacturacion.views_auditoria import medicos_del_error
        lineas = [{'cod_medico_zeus': 3, 'cod_servicio': '883101', 'descripcion': 'RESONANCIA CEREBRAL'},
                  {'cod_medico_zeus': 11, 'cod_servicio': '873420', 'descripcion': 'RADIOGRAFIA DE CADERA'}]
        self.assertEqual(medicos_del_error('Resultado de RX CADERA no corresponde', lineas), {11})
        self.assertEqual(medicos_del_error('Nombre del usuario incorrecto', lineas), {3, 11})
        self.assertEqual(medicos_del_error('x', lineas[:1]), {3})


class ImagenFueraDeEspecialidadTests(SimpleTestCase):
    def test_rx_a_fisiatra_se_descarta(self):
        self.assertTrue(h.imagen_fuera_de_especialidad('873210', 'RADIOGRAFIA DE MANO',
                                                       'MEDICINA FISICA Y REHABILITACION'))

    def test_por_descripcion(self):
        self.assertTrue(h.imagen_fuera_de_especialidad('1005927-3', 'RADIOGRAFIA DE CADERA COMPARATIVA', 'NEUROLOGIA'))

    def test_especialidades_que_leen_imagenes(self):
        self.assertFalse(h.imagen_fuera_de_especialidad('873210', 'RADIOGRAFIA DE MANO',
                                                        'RADIOLOGIA E IMÁGENES DIAGNOSTICAS'))
        self.assertFalse(h.imagen_fuera_de_especialidad('881302', 'ECOGRAFIA DE ABDOMEN', 'GINECOLOGIA Y OBSTETRICIA'))
        self.assertFalse(h.imagen_fuera_de_especialidad('921401', 'PET-TC', 'MEDICINA NUCLEAR'))

    def test_procedimiento_propio_y_sin_especialidad(self):
        self.assertFalse(h.imagen_fuera_de_especialidad('954626', 'POTENCIALES EVOCADOS',
                                                        'MEDICINA FISICA Y REHABILITACION'))
        self.assertFalse(h.imagen_fuera_de_especialidad('873210', 'RADIOGRAFIA DE MANO', ''))


class SedacionFueraDeEspecialidadTests(SimpleTestCase):
    def test_sedacion_a_radiologo_se_descarta(self):
        self.assertTrue(h.sedacion_fuera_de_especialidad('998702', 'SOPORTE DE SEDACION',
                                                         'RADIOLOGIA E IMÁGENES DIAGNOSTICAS'))

    def test_sedacion_del_anestesiologo_y_sin_especialidad(self):
        self.assertFalse(h.sedacion_fuera_de_especialidad('998702', 'SOPORTE DE SEDACION', 'ANESTESIOLOGIA'))
        self.assertFalse(h.sedacion_fuera_de_especialidad('998702', 'SOPORTE DE SEDACION', ''))

    def test_otro_cups_no_aplica(self):
        self.assertFalse(h.sedacion_fuera_de_especialidad('883101', 'RESONANCIA DE CEREBRO',
                                                          'RADIOLOGIA E IMÁGENES DIAGNOSTICAS'))


class EstadoResultadoTests(SimpleTestCase):
    MEDICOS = {7: {'nombre': 'MEDICO SIETE'}, 8: {'nombre': 'MEDICO OCHO'}}

    def _linea(self, **kw):
        l = {'sis_deta_id': 1, 'tipo': 'SERVICIO', 'cod_medico': 7, 'cod_servicio': '891402',
             'descripcion': 'ELECTROENCEFALOGRAMA COMPUTARIZADO'}
        l.update(kw)
        return l

    def _estado(self, l, mr, resoluciones=None):
        from controlfacturacion.views_auditoria import _estado_resultado
        return _estado_resultado(l, mr, self.MEDICOS, resoluciones or {})['estado']

    def test_estados(self):
        leido = lambda cods, sin_leer=0: {'cods': set(cods), 'nombres': [], 'archivos': 1, 'sin_leer': sin_leer}
        self.assertEqual(self._estado(self._linea(), None), 'PENDIENTE')
        self.assertEqual(self._estado(self._linea(), leido([], 1)), 'SIN_LEER')
        self.assertEqual(self._estado(self._linea(), leido([7])), 'OK')
        self.assertEqual(self._estado(self._linea(), leido([8])), 'OTRO')
        self.assertEqual(self._estado(self._linea(), leido([])), 'SIN_MEDICO')

    def test_no_aplica(self):
        self.assertEqual(self._estado(self._linea(cod_servicio='998702', descripcion='SEDACION'), None), 'NO_APLICA')
        self.assertEqual(self._estado(self._linea(tipo='AGENDA'), None), 'NO_APLICA')
        # Imágenes: se paga al radiólogo de Lumier, no se valida con el resultado (caso 37985)
        self.assertEqual(self._estado(self._linea(cod_servicio='879520', descripcion='TOMOGRAFIA'), None), 'NO_APLICA')
        self.assertEqual(self._estado(self._linea(cod_servicio='883101', descripcion='RESONANCIA'), None), 'NO_APLICA')


class MedicoResultadoTests(SimpleTestCase):
    MEDICOS = [
        {'codigo': 1, 'nombre': 'ANDRES FELIPE PRUEBA URIBE', 'especialidad': 'NEUROLOGIA'},
        {'codigo': 2, 'nombre': 'CARLOS EJEMPLO MORA', 'especialidad': 'RADIOLOGIA E IMAGENES DIAGNOSTICAS'},
        {'codigo': 3, 'nombre': 'LAURA FICTICIA RUIZ', 'especialidad': 'MEDICINA FISICA Y REHABILITACION'},
        {'codigo': 4, 'nombre': 'DIANA SOPORTE PEREZ', 'especialidad': 'ENFERMERIA'},
    ]

    def test_firma_al_final(self):
        from controlfacturacion.services.medico_resultado import medicos_en_texto
        texto = "INFORME\nHallazgos normales\nDr. Carlos Ejemplo Mora\nMédico Radiólogo RM 12345"
        self.assertEqual(medicos_en_texto(texto, self.MEDICOS), {2})

    def test_no_cuenta_remitente_ni_impreso(self):
        from controlfacturacion.services.medico_resultado import medicos_en_texto
        texto = ("Médico remitente: ANDRES PRUEBA URIBE\nImpreso por: LAURA FICTICIA RUIZ\nCONCLUSION normal\n"
                 "CARLOS EJEMPLO MORA")
        self.assertEqual(medicos_en_texto(texto, self.MEDICOS), {2})

    def test_solo_nombre_de_pila_no_basta(self):
        from controlfacturacion.services.medico_resultado import medicos_en_texto
        self.assertEqual(medicos_en_texto("ANDRES FELIPE vino a control", self.MEDICOS), set())

    def test_enfermeria_no_es_medico(self):
        from controlfacturacion.services.medico_resultado import medicos_en_texto
        self.assertEqual(medicos_en_texto("DIANA SOPORTE PEREZ", self.MEDICOS), set())

    def test_indices_firma_primera_y_ultimas(self):
        from controlfacturacion.services.medico_resultado import indices_firma
        self.assertEqual(indices_firma(0), [])
        self.assertEqual(indices_firma(1), [0])
        self.assertEqual(indices_firma(2), [0, 1])
        self.assertEqual(indices_firma(3), [0, 1, 2])
        self.assertEqual(indices_firma(8), [0, 6, 7])

    def _pdf_escaneado(self, carpeta, paginas=5):
        import os
        from PIL import Image
        hojas = [Image.new('RGB', (200, 260), (255, 255, 255)) for _ in range(paginas)]
        ruta = os.path.join(carpeta, 'resultado.pdf')
        hojas[0].save(ruta, save_all=True, append_images=hojas[1:])
        return ruta

    def test_escaneado_largo_envia_la_ultima_pagina(self):
        # PDF escaneado de 5 páginas: van la 1, la 4 y la 5 + la zona de la firma (antes solo la 1 y la 2)
        import tempfile
        from unittest import mock
        from controlfacturacion.services import medico_resultado as mr
        with tempfile.TemporaryDirectory() as carpeta:
            ruta = self._pdf_escaneado(carpeta)
            with mock.patch.object(mr, '_nombres_por_ia', return_value=[]) as ia:
                r = mr.leer_medico(ruta, self.MEDICOS)
        # 1ª consulta: solo la página 1 (+ su firma ampliada); 2ª: la 2 (polisomnografía) y la 4 y 5 (+ firma de la 5)
        self.assertEqual([len(c.args[0]) for c in ia.call_args_list], [2, 4])
        self.assertEqual(r['cod_medicos'], set())
        self.assertEqual(r['modo'], 'imagen')

    def test_polisomnografia_nombre_en_la_segunda_pagina(self):
        # Informe de 5 páginas con la firma y el nombre en texto en la página 2: se encuentra sin IA
        import os
        import tempfile
        import unittest
        from unittest import mock
        from controlfacturacion.services import medico_resultado as mr
        try:
            from reportlab.pdfgen import canvas
        except ImportError:
            raise unittest.SkipTest('reportlab no instalado')
        with tempfile.TemporaryDirectory() as carpeta:
            ruta = os.path.join(carpeta, 'psg.pdf')
            c = canvas.Canvas(ruta)
            for pagina in range(1, 6):
                c.drawString(50, 800, f'POLISOMNOGRAFIA BASAL - HOJA {pagina} - INDICE DE APNEA HIPOPNEA Y SATURACION')
                if pagina == 2:
                    c.drawString(50, 200, 'Atentamente,')
                    c.drawString(50, 180, 'Dra. Laura Ficticia Ruiz')
                    c.drawString(50, 160, 'MEDICO FISIATRA')
                c.showPage()
            c.save()
            with mock.patch.object(mr, '_nombres_por_ia') as ia:
                r = mr.leer_medico(ruta, self.MEDICOS)
        ia.assert_not_called()
        self.assertEqual(r['cod_medicos'], {3})
        self.assertEqual(r['modo'], 'texto')

    def test_eeg_firma_en_la_primera_pagina_no_lee_los_trazos(self):
        # EEG: la firma va en la página 1 y las demás son trazos (caso 36673): si la página 1 trae al médico, no
        # se renderizan ni se envían las demás
        import tempfile
        from unittest import mock
        from controlfacturacion.services import medico_resultado as mr
        with tempfile.TemporaryDirectory() as carpeta:
            ruta = self._pdf_escaneado(carpeta, paginas=6)
            with mock.patch.object(mr, '_nombres_por_ia', return_value=['Dr. Andres Prueba']) as ia, \
                    mock.patch.object(mr, '_imagenes_paginas', wraps=mr._imagenes_paginas) as render:
                r = mr.leer_medico(ruta, self.MEDICOS)
        self.assertEqual(ia.call_count, 1)
        self.assertEqual([c.args[1] for c in render.call_args_list], [[0]])
        self.assertEqual(r['cod_medicos'], {1})

    def test_nombre_con_palabras_pegadas(self):
        # PDF del equipo con el texto sin espacios (caso 34827)
        from controlfacturacion.services.medico_resultado import medicos_en_texto
        self.assertEqual(medicos_en_texto("CONCLUSION normal\nDR.LAURAFICTICIA R.\nMEDICO FISIATRA", self.MEDICOS), {3})
        # Solo el nombre de pila pegado a otra palabra no basta
        self.assertEqual(medicos_en_texto("ANDRESFELIPE vino", self.MEDICOS), set())

    def test_texto_sin_nombre_va_a_la_ia_con_la_firma(self):
        # PDF con texto (informe del equipo) y la firma pegada como imagen: el nombre no está en el texto
        import tempfile
        from unittest import mock
        from controlfacturacion.services import medico_resultado as mr
        texto_largo = 'ELECTROENCEFALOGRAMA DE VIGILIA Y SUEÑO NORMAL. ' * 5
        with tempfile.TemporaryDirectory() as carpeta:
            ruta = self._pdf_escaneado(carpeta, paginas=1)
            with mock.patch.object(mr, '_texto_paginas', return_value=texto_largo), \
                    mock.patch.object(mr, '_nombres_por_ia', return_value=['Dr. Carlos Ejemplo R.M. 123-45']) as ia:
                r = mr.leer_medico(ruta, self.MEDICOS)
        self.assertEqual(len(ia.call_args.args[0]), 2)   # la página + la zona de la firma ampliada
        # La IA recibe la lista de médicos (sin enfermería) para asociar firmas borrosas
        self.assertIn('CARLOS EJEMPLO MORA', ia.call_args.args[1])
        self.assertNotIn('DIANA SOPORTE PEREZ', ia.call_args.args[1])
        self.assertEqual(r['cod_medicos'], {2})
        self.assertEqual(r['modo'], 'imagen')

    def test_nombre_en_el_texto_no_llama_a_la_ia(self):
        import tempfile
        from unittest import mock
        from controlfacturacion.services import medico_resultado as mr
        with tempfile.TemporaryDirectory() as carpeta:
            ruta = self._pdf_escaneado(carpeta, paginas=1)
            texto = 'INFORME DE ELECTROMIOGRAFIA NORMAL EN TODOS LOS SEGMENTOS\nDR. LAURA FICTICIA RUIZ\nMEDICO FISIATRA'
            with mock.patch.object(mr, '_texto_paginas', return_value=texto), \
                    mock.patch.object(mr, '_nombres_por_ia') as ia:
                r = mr.leer_medico(ruta, self.MEDICOS)
        ia.assert_not_called()
        self.assertEqual(r, {'cod_medicos': {3}, 'nombres': 'LAURA FICTICIA RUIZ', 'modo': 'texto'})

    def test_sedacion_no_se_valida(self):
        self.assertFalse(h.valida_medico_resultado('998702', 'SEDACION'))
        self.assertFalse(h.valida_medico_resultado('123456', 'ANESTESIA GENERAL'))
        self.assertTrue(h.valida_medico_resultado('890374', 'CONSULTA DE CONTROL NEUROLOGIA'))

    def test_enfermeria_no_se_valida(self):
        # Infusión a nombre de la jefe de enfermería: no hay médico que comparar con el resultado
        self.assertFalse(h.valida_medico_resultado('992990', 'INYECCION O INFUSION', 'ENFERMERIA EN SALUD FAMILIAR'))
        self.assertTrue(h.valida_medico_resultado('992990', 'INYECCION O INFUSION', 'NEUROLOGIA'))


class CantidadResultadoTests(SimpleTestCase):
    def test_respuesta_y_texto(self):
        from controlfacturacion.services import cantidad_resultado as cres
        c = cres.de_respuesta({'neuroconduccion_nervios': 3, 'emg_extremidades': '2', 'reflejo_h_nervios': None})
        self.assertEqual(c, {'891509': 3, '930860': 2, '891515': 0, '891514': 0})
        self.assertEqual(cres.de_texto(cres.a_texto(c)), c)

    def test_faltante(self):
        from controlfacturacion.services import cantidad_resultado as cres
        leidas = {'891509': 3, '930860': 4}
        self.assertEqual(cres.faltante('891509-4', 4, leidas), 3)      # 4 facturadas, el resultado trae 3
        self.assertIsNone(cres.faltante('930860', 4, leidas))          # completo
        self.assertIsNone(cres.faltante('891509', 4, None))            # sin leer
        self.assertIsNone(cres.faltante('883101', 1, leidas))          # no es electrodiagnóstico


class CantidadDocumentosTests(SimpleTestCase):
    """Cantidad facturada frente a la ORDEN / AUTORIZACION (veredicto de la revisión IA de GE)."""

    def _doc(self, tipo='OK', pendiente=False, resolucion='', descripcion='', cantidades=''):
        from controlfacturacion.services import cantidad_documentos as cd
        return {'archivo': 1, 'revisado': True, 'tipo_hallazgo': tipo, 'pendiente': pendiente,
                'resolucion': resolucion, 'descripcion': descripcion, 'cantidades': cd._parsear(cantidades)}

    def _estado(self, docs, cups='891509-8', cantidad=8, exigido=True):
        from controlfacturacion.services import cantidad_documentos as cd
        return cd.estado_linea('AUTORIZACION', docs, cups, cantidad, exigido)

    def test_revision_ok_soporta_aunque_quede_la_tabla(self):
        # La anotación "CANTIDAD 8" prevaleció en la revisión; en Cantidades quedó el 1 de la tabla
        e = self._estado([self._doc(cantidades='891509:1')])
        self.assertEqual(e['estado'], 'OK')
        self.assertIsNone(e['cantidad'])

    def test_hallazgo_de_cantidad_excede(self):
        e = self._estado([self._doc('AUTORIZACION', True, descripcion=(
            'Cantidad autorizada en el documento es 4, se esperaba 8 para el procedimiento 891509.'),
            cantidades='891509:4')])
        self.assertEqual((e['estado'], e['cantidad']), ('EXCEDE', 4))

    def test_orden_con_mas_cantidad_no_es_error(self):
        e = self._estado([self._doc('SOPORTES', True, descripcion='Cantidad en la orden excede la admisión',
                                    cantidades='891509:16')])
        self.assertEqual(e['estado'], 'OK')

    def test_paciente_no_corresponde_queda_por_revisar(self):
        e = self._estado([self._doc('INFORMACION', True, descripcion=(
            "Paciente no corresponde: documento 'A', admisión 'B'. No coincide con la cantidad."),
            cantidades='891509:1')])
        self.assertEqual(e['estado'], 'REVISAR')

    def test_la_nota_trae_la_anotacion(self):
        e = self._estado([self._doc('AUTORIZACION', True, descripcion=(
            'Cantidad autorizada para NEUROCONDUCCIÓN es 1, pero se indica CANTIDAD #8 en el documento.'),
            cantidades='891509:1')])
        self.assertEqual(e['estado'], 'OK')

    def test_hallazgo_de_otro_cups_no_afecta(self):
        e = self._estado([self._doc('AUTORIZACION', True, descripcion=(
            'Cantidad autorizada en el documento es 1, se esperaba 2 para el procedimiento 930860.'),
            cantidades='891509:8; 930860:1')])
        self.assertEqual(e['estado'], 'OK')

    def test_descartado_y_varios_archivos(self):
        malo = self._doc('AUTORIZACION', True, descripcion='Cantidad autorizada es 1, se esperaba 8 891509',
                         cantidades='891509:1')
        self.assertEqual(self._estado([malo, self._doc()])['estado'], 'OK')
        self.assertEqual(self._estado([dict(malo, resolucion='DESCARTADO', pendiente=False)])['estado'], 'OK')

    def test_sin_documento(self):
        self.assertEqual(self._estado(None)['estado'], 'SIN_DOCUMENTO')
        self.assertEqual(self._estado(None, exigido=False)['estado'], 'NO_EXIGIDO')

    def test_alerta(self):
        from controlfacturacion.services import cantidad_documentos as cd
        self.assertEqual(cd.alerta('AUTORIZACION', {'estado': 'EXCEDE', 'cantidad': 4}, 8),
                         'Se factura 8 y la autorización soporta 4')
        self.assertIsNone(cd.alerta('ORDEN', {'estado': 'OK'}, 8))


class PagaPorCantidadTests(SimpleTestCase):
    def _t(self, **kw):
        from types import SimpleNamespace
        base = dict(tipo='FIJO', por_unidad=False, valor=1, descripcion='', grupo='ENTIDADES', cups='')
        base.update(kw)
        return SimpleNamespace(**base)

    def test_reglas(self):
        self.assertTrue(h.paga_por_cantidad(self._t(por_unidad=True), 'NEUROCONDUCCION (CADA NERVIO)'))
        self.assertTrue(h.paga_por_cantidad(self._t(tipo='POR_PUNTO'), 'BLOQUEO'))
        self.assertTrue(h.paga_por_cantidad(self._t(), 'MONITORIZACION ELECTROENCEFALOGRAFICA 12 HORAS'))
        self.assertFalse(h.paga_por_cantidad(self._t(grupo='PARTICULAR'), 'POTENCIALES EVOCADOS'))
        self.assertFalse(h.paga_por_cantidad(self._t(), 'RADIOGRAFIA DE RODILLA'))
        self.assertFalse(h.paga_por_cantidad(self._t(tipo='PORCENTAJE'), 'RESONANCIA'))


class NeuroPorExtremidadTests(SimpleTestCase):
    def test_chona_por_extremidad(self):
        self.assertEqual(h.cantidad_a_pagar(19, '891509-8', 8), 2)
        self.assertEqual(h.cantidad_a_pagar(19, '891509-16', 16), 4)
        self.assertEqual(h.cantidad_a_pagar(19, '891509-4', 4), 1)
        self.assertEqual(h.cantidad_a_pagar(19, '891509', 6), 2)
        self.assertEqual(h.cantidad_a_pagar(19, '891509-8', 1), 1)
        self.assertEqual(h.cantidad_a_pagar(19, '930860', 2), 2)

    def test_otros_medicos_por_nervio(self):
        self.assertEqual(h.cantidad_a_pagar(10, '891509-8', 8), 8)


class ReclamoSuenoTests(SimpleTestCase):
    """Control de pagos de estudios del sueño: qué auditoría ya tomó la línea."""

    def _d(self, periodo, estado='OK', final=119185, cod=58):
        from types import SimpleNamespace
        return SimpleNamespace(periodo=periodo, estado=estado, honorario_final=final, cod_medico=cod)

    def _r(self, d, cierres=()):
        from controlfacturacion.views_auditoria import _reclamo_sueno
        return _reclamo_sueno(d, '2026-11', set(cierres))

    def test_sin_decision_libre(self):
        self.assertIsNone(self._r(None))

    def test_mismo_mes_libre(self):
        self.assertIsNone(self._r(self._d('2026-11')))

    def test_pagado_en_cierre_de_otro_mes(self):
        self.assertEqual(self._r(self._d('2026-10'), [('2026-10', 58)]), '2026-10')

    def test_glosado_en_cero_en_cierre_queda_libre(self):
        self.assertIsNone(self._r(self._d('2026-10', 'GLOSA', 0), [('2026-10', 58)]))

    def test_marcado_en_otro_mes_abierto(self):
        self.assertEqual(self._r(self._d('2026-10')), '2026-10')

    def test_pendiente_en_otro_mes_abierto_libre(self):
        self.assertIsNone(self._r(self._d('2026-10', 'PENDIENTE', None)))


class MedicoNoEsPacienteTests(SimpleTestCase):
    def test_nombre_del_paciente_no_es_el_medico(self):
        from controlfacturacion.services import medico_resultado as mres
        medicos = [{'codigo': 70, 'nombre': 'WILSON EBERTO GUZMAN CASTRO', 'especialidad': 'NEUROLOGIA'},
                   {'codigo': 45, 'nombre': 'IVAN AUGUSTO GAONA BARBOSA', 'especialidad': 'NEUROLOGIA'}]
        texto = ('Identificación: 17357956 Paciente: WILSON CASTRO JAIME\nMédico: GAONA\n'
                 'CONCLUSION\nDr. IVAN AUGUSTO GAONA\nNeurólogo - Epileptólogo')
        self.assertEqual(mres.medicos_en_texto(texto, medicos), {70, 45})   # sin saber el paciente
        self.assertEqual(mres.medicos_en_texto(texto, medicos, 'WILSON CASTRO JAIME'), {45})
        # Si el médico firma con una palabra que no es del paciente, sí cuenta
        self.assertEqual(mres.medicos_en_texto('Dr. WILSON GUZMAN CASTRO', medicos, 'WILSON CASTRO JAIME'), {70})


class MesDeLecturaTests(SimpleTestCase):
    """Regla 2026-12-16: atendido en noviembre, admisionado y leído en diciembre -> se paga en diciembre."""

    def _correr(self, lineas, carga, pagadas=(), cierres=()):
        from datetime import datetime
        from unittest import mock
        from types import SimpleNamespace
        from controlfacturacion import views_auditoria as v

        class QS(list):
            def filter(self, **k): return self
            def values(self, *a): return self
            def annotate(self, **k): return self
            def values_list(self, *a, **k): return QS(self[:]) if a != ('periodo', 'cod_medico') else QS(cierres)
        archivos = QS([(e, datetime.fromisoformat(f)) for e, f in carga.items()])
        decisiones = QS([SimpleNamespace(sis_deta_id=s, periodo=p, cod_medico=1, usuario=u) for s, p, u in pagadas])
        with mock.patch('gedocumental.models.ArchivoFacturacion.objects', archivos), \
                mock.patch.object(v.AuditoriaCierre, 'objects', QS(cierres)), \
                mock.patch.object(v.AuditoriaLinea, 'objects', decisiones):
            return v._por_mes_de_lectura(lineas)

    def _l(self, sid, estudio, fecha, siesa):
        from datetime import date
        return {'sis_deta_id': sid, 'estudio': estudio, 'fecha': date.fromisoformat(fecha),
                'fecha_siesa': date.fromisoformat(siesa) if siesa else None}

    def test_reglas(self):
        from datetime import date
        lineas = [self._l(1, 10, '2026-11-25', '2026-12-07'),    # leído en diciembre -> diciembre
                  self._l(2, 20, '2026-11-25', '2026-12-07'),    # resultado cargado en noviembre -> noviembre
                  self._l(3, 30, '2026-11-25', '2026-12-07'),    # sin resultado -> noviembre
                  self._l(4, 40, '2026-11-25', '2026-12-07'),    # ya pagado en la nómina de noviembre -> noviembre
                  self._l(5, 50, '2026-11-25', None)]
        r = {l['sis_deta_id']: l for l in self._correr(
            lineas, {10: '2026-12-09 10:00', 20: '2026-11-28 10:00', 40: '2026-12-09 10:00'},
            pagadas=[(4, '2026-11', 'registrar_pagos')])}
        self.assertEqual(r[1]['fecha'], date(2026, 12, 7))
        self.assertEqual(r[1]['fecha_atencion'], date(2026, 11, 25))
        for sid in (2, 3, 4, 5):
            self.assertEqual(r[sid]['fecha'], date(2026, 11, 25), sid)


class RxComparativaInternaTests(SimpleTestCase):
    def test_codigo_interno_se_cruza_con_lumier(self):
        from datetime import date
        from types import SimpleNamespace
        self.assertTrue(h.es_imagen('1005927-3'))
        self.assertEqual(h.cups_lumier('1005927-3'), '873412')
        linea = {'sis_deta_id': 1, 'documento': '1006688792', 'cod_servicio': '1005927-3', 'fecha': date(2026, 10, 15),
                 'cantidad': 1}
        e = SimpleNamespace(pk=9, documento='1006688792', cups='873412', fecha=date(2026, 10, 15))
        pareja, otro, sin = h.cruzar_lumier([linea], [e])
        self.assertEqual(list(pareja), [1])
        self.assertFalse(otro)


class ConsultaRepetidaSiesaTests(SimpleTestCase):
    def test_consulta_cargada_dos_veces_se_paga_una(self):
        from controlfacturacion.views_auditoria import _sin_consultas_duplicadas, _texto_zeus
        base = {'estudio': 39449, 'cod_servicio': '890374', 'descripcion': 'CONSULTA CONTROL NEUROLOGIA'}
        lineas = [dict(base, sis_deta_id=61917), dict(base, sis_deta_id=61884),
                  dict(base, sis_deta_id=61900, cod_servicio='883101', descripcion='RESONANCIA'),
                  dict(base, sis_deta_id=61901, estudio=39450)]
        salida = _sin_consultas_duplicadas(lineas)
        self.assertEqual([l['sis_deta_id'] for l in salida], [61884, 61900, 61901])   # queda la de admisiones
        self.assertEqual(salida[0]['repetida_siesa'], 2)
        self.assertEqual(_texto_zeus('NEUROLOG&amp;amp;amp;Iacute;A'), 'NEUROLOGÍA')


class RxColumnaTotalTests(SimpleTestCase):
    def test_871070_cantidad_3_se_paga_una_tarifa(self):
        from types import SimpleNamespace as NS
        t = NS(tipo='FIJO', valor=Decimal('19500'), por_unidad=False, cups='871070', grupo='TODOS',
               descripcion='RADIOGRAFÍA DINÁMICA DE COLUMNA VERTEBRAL (3)', max_puntos=None, escalas='', porcentaje=0)
        valor, alertas = h.calcular_honorario(t, 3, 135000, descripcion='RADIOGRAFÍA DINÁMICA DE COLUMNA VERTEBRAL')
        self.assertEqual(valor, Decimal('19500'))
        self.assertEqual(alertas, [])
        self.assertFalse(h.paga_por_cantidad(t, 'RADIOGRAFÍA DINÁMICA DE COLUMNA VERTEBRAL'))


class MedicoResultadoSuenoTests(SimpleTestCase):
    def test_physician_del_encabezado_no_es_quien_firma(self):
        from controlfacturacion.services.medico_resultado import medicos_en_texto
        medicos = [{'codigo': 25, 'nombre': 'EDNA ROCIO GONZALEZ SALINAS', 'especialidad': 'NEUROLOGIA'},
                   {'codigo': 68, 'nombre': 'KAREN HELENA RIZCALA', 'especialidad': 'NEUROLOGIA'}]
        texto = ("Patient: BETANCOURT RIVEROS, MARIA NELLY Study Type: Diagnostic PSG\n"
                 "Physician: SALINAS EDNA Ref. Physician:\nTechnician: BOBADILLA NEDY\nSLEEP STAGING REPORT")
        self.assertEqual(medicos_en_texto(texto, medicos), set())          # el sello lo lee la IA
        self.assertEqual(medicos_en_texto(texto + "\nDra. Karen Rizcala Garcia", medicos), {68})
