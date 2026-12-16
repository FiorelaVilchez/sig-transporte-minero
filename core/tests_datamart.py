import datetime
from decimal import Decimal
from io import StringIO
from unittest import skipUnless

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from assignments.models import Asignacion
from billing.models import Valorizacion
from core.models import PerfilUsuario
from dashboard import datamart
from drivers.models import Conductor
from service_requests.models import CambioSolicitud, SolicitudServicio
from trucks.models import Vehiculo


class HistoricoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_data', stdout=StringIO())

    def generar(self, *args):
        call_command('generar_historico', '--desde', '2026-06-01', '--hasta', '2026-06-14', *args, stdout=StringIO())

    def test_cada_servicio_completado_tiene_su_valorizacion(self):
        estados_conductor = dict(Conductor.objects.values_list('pk', 'estado'))
        estados_vehiculo = dict(Vehiculo.objects.values_list('pk', 'estado'))
        self.generar()
        historicas = SolicitudServicio.objects.filter(fecha_servicio__range=('2026-06-01', '2026-06-14'))
        self.assertGreater(historicas.count(), 10)
        completadas = historicas.filter(estado_solicitud='Completada')
        self.assertEqual(Valorizacion.objects.filter(solicitud__in=completadas).count(), completadas.count())
        self.assertFalse(historicas.filter(estado_solicitud__in=['Pendiente', 'Asignada', 'Reprogramada']).exists())
        cerradas = Asignacion.objects.filter(solicitud__in=historicas, estado_operativo='Completado')
        self.assertFalse(cerradas.filter(fin_real__date__gt=datetime.date(2026, 6, 15)).exists())
        self.assertEqual(dict(Conductor.objects.values_list('pk', 'estado')), estados_conductor)
        self.assertEqual(dict(Vehiculo.objects.values_list('pk', 'estado')), estados_vehiculo)

    def test_no_duplica_el_historial_y_se_puede_reiniciar(self):
        self.generar()
        total = SolicitudServicio.objects.count()
        with self.assertRaises(CommandError):
            self.generar()
        self.generar('--reiniciar')
        self.assertEqual(SolicitudServicio.objects.count(), total)
        self.assertTrue(CambioSolicitud.objects.filter(motivo__contains='historial').exists())


@skipUnless(connection.vendor == 'postgresql', 'El Data Mart solo se carga en PostgreSQL')
class DataMartTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_data', stdout=StringIO())
        call_command('generar_historico', '--desde', '2026-07-01', '--hasta', '2026-07-21', stdout=StringIO())
        call_command('cargar_datamart', stdout=StringIO())

    def uno(self, sql):
        with connection.cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchone()

    def test_una_fila_por_servicio_cerrado(self):
        cerrados = Asignacion.objects.filter(estado_operativo__in=['Completado', 'Con incidencia']).count()
        self.assertEqual(self.uno('SELECT count(*) FROM datamart.fact_servicio')[0], cerrados)

    def test_el_ingreso_cuadra_con_las_valorizaciones(self):
        total = sum(v.total for v in Valorizacion.objects.all())
        self.assertEqual(self.uno('SELECT sum(monto_total) FROM datamart.fact_servicio')[0], total)

    def test_cumplimiento_y_dimensiones(self):
        cumplidos, cerrados = self.uno('SELECT sum(servicio_cumplido), count(*) FROM datamart.fact_servicio')
        completados = Asignacion.objects.filter(estado_operativo='Completado').count()
        self.assertEqual(cumplidos, completados)
        self.assertLessEqual(cumplidos, cerrados)
        dias = self.uno('SELECT count(*) FROM datamart.dim_tiempo WHERE sk_tiempo = 20260715')[0]
        self.assertEqual(dias, 1)
        sin_ruta = self.uno('SELECT count(*) FROM datamart.fact_servicio f '
                            'LEFT JOIN datamart.dim_ruta r USING (sk_ruta) WHERE r.sk_ruta IS NULL')[0]
        self.assertEqual(sin_ruta, 0)

    def test_se_puede_volver_a_cargar(self):
        antes = self.uno('SELECT count(*) FROM datamart.fact_servicio')[0]
        call_command('cargar_datamart', stdout=StringIO())
        self.assertEqual(self.uno('SELECT count(*) FROM datamart.fact_servicio')[0], antes)
        self.assertGreater(self.uno('SELECT sum(km_recorridos) FROM datamart.fact_servicio')[0], 0)
        self.assertGreaterEqual(self.uno('SELECT min(monto_total) FROM datamart.fact_servicio')[0], Decimal('0'))


@skipUnless(connection.vendor == 'postgresql', 'El Data Mart solo se carga en PostgreSQL')
class IndicadoresDataMartTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_data', stdout=StringIO())
        call_command('generar_historico', '--desde', '2026-07-01', '--hasta', '2026-07-21', stdout=StringIO())
        call_command('cargar_datamart', stdout=StringIO())
        cls.usuarios = {}
        for rol in ('Gerencia', 'Supervisor', 'Finanzas'):
            usuario = User.objects.create_user(f'prueba_{rol.lower()}', password='x')
            PerfilUsuario.objects.update_or_create(usuario=usuario, defaults={'rol': rol})
            cls.usuarios[rol] = usuario

    def entrar(self, rol):
        self.client.force_login(self.usuarios[rol])

    def test_los_indicadores_coinciden_con_el_sistema(self):
        self.entrar('Gerencia')
        respuesta = self.client.get(reverse('dashboard:datamart'))
        self.assertEqual(respuesta.status_code, 200)
        resumen = respuesta.context['datos']['resumen']
        cerrados = Asignacion.objects.filter(estado_operativo__in=['Completado', 'Con incidencia']).count()
        completados = Asignacion.objects.filter(estado_operativo='Completado').count()
        self.assertEqual(resumen['servicios'], cerrados)
        self.assertEqual(resumen['cumplidos'], completados)
        self.assertEqual(resumen['ingreso'], sum(v.total for v in Valorizacion.objects.all()))
        por_cliente = respuesta.context['datos']['por_cliente']
        self.assertEqual(sum(c['servicios'] for c in por_cliente), cerrados)

    def test_filtros_por_ruta_y_valores_invalidos(self):
        self.entrar('Gerencia')
        opciones = datamart.opciones_filtro()
        ruta = opciones['rutas'][0]
        respuesta_ruta = self.client.get(reverse('dashboard:datamart'), {'ruta': ruta['sk_ruta']})
        self.assertEqual([r['nombre'] for r in respuesta_ruta.context['datos']['por_ruta']], [ruta['nombre_ruta']])
        respuesta = self.client.get(reverse('dashboard:datamart'), {'ruta': '9999', 'desde': 'x; DROP'})
        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(respuesta.context['filtrado'])

    def test_actualizar_registra_la_carga_y_solo_para_roles_permitidos(self):
        self.entrar('Supervisor')
        self.assertEqual(self.client.get(reverse('dashboard:datamart')).status_code, 200)
        self.client.post(reverse('dashboard:datamart_cargar'))
        self.assertEqual(datamart.ultima_carga()['origen'], 'comando')
        self.entrar('Gerencia')
        self.client.post(reverse('dashboard:datamart_cargar'))
        self.assertEqual(datamart.ultima_carga()['origen'], 'manual')
        self.entrar('Finanzas')
        self.assertEqual(self.client.get(reverse('dashboard:datamart')).status_code, 403)

    @override_settings(DATAMART_HORAS_VIGENCIA=0)
    def test_se_recarga_solo_si_esta_desactualizado(self):
        self.assertTrue(datamart.cargar_si_esta_desactualizado())
        self.assertEqual(datamart.ultima_carga()['origen'], 'automática')
        with self.settings(DATAMART_HORAS_VIGENCIA=24):
            self.assertFalse(datamart.cargar_si_esta_desactualizado())


class ActualizarOperacionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_data', stdout=StringIO())

    def test_deja_la_operacion_al_dia_sin_duplicar(self):
        hoy = datetime.date.today()
        call_command('actualizar_operacion', stdout=StringIO())
        atrasadas = SolicitudServicio.objects.filter(
            fecha_servicio__lt=hoy, estado_solicitud__in=['Pendiente', 'Asignada', 'Reprogramada'])
        self.assertFalse(atrasadas.exists())
        self.assertFalse(Asignacion.objects.filter(
            solicitud__fecha_servicio__lt=hoy, estado_operativo__in=['Programado', 'Listo para salir', 'En ruta']).exists())
        self.assertTrue(Asignacion.objects.filter(
            solicitud__fecha_servicio__gt=hoy, estado_operativo='Programado').exists())
        for a in Asignacion.objects.filter(estado_operativo='En ruta'):
            self.assertEqual(a.conductor.estado, 'Ocupado')
        completadas = SolicitudServicio.objects.filter(estado_solicitud='Completada')
        self.assertEqual(Valorizacion.objects.filter(solicitud__in=completadas).count(), completadas.count())

        total = SolicitudServicio.objects.count()
        call_command('actualizar_operacion', stdout=StringIO())
        self.assertEqual(SolicitudServicio.objects.count(), total)

    def test_los_servicios_programados_de_hoy_salen_a_ruta(self):
        call_command('actualizar_operacion', stdout=StringIO())
        programado = Asignacion.objects.filter(estado_operativo='Programado').first()
        SolicitudServicio.objects.filter(pk=programado.solicitud_id).update(fecha_servicio=datetime.date.today())
        call_command('actualizar_operacion', stdout=StringIO())
        programado.refresh_from_db()
        self.assertEqual(programado.estado_operativo, 'En ruta')

    def test_el_administrador_completa_con_kilometraje(self):
        call_command('actualizar_operacion', stdout=StringIO())
        admin = User.objects.create_user('prueba_admin', password='x')
        PerfilUsuario.objects.update_or_create(usuario=admin, defaults={'rol': 'Administrador de operaciones'})
        self.client.force_login(admin)
        a = Asignacion.objects.filter(estado_operativo='En ruta').first()
        url = reverse('assignments:completar_servicio', args=[a.solicitud_id])
        self.assertContains(self.client.get(url), 'Kilometraje final')
        a.refresh_from_db()
        self.assertEqual(a.estado_operativo, 'En ruta')
        respuesta = self.client.post(url, {'km_final': a.km_inicial - 1})
        self.assertContains(respuesta, 'mayor o igual')
        self.client.post(url, {'km_final': a.km_inicial + 400})
        a.refresh_from_db()
        self.assertEqual((a.estado_operativo, a.km_final), ('Completado', a.km_inicial + 400))
        self.assertTrue(Valorizacion.objects.filter(solicitud_id=a.solicitud_id).exists())
