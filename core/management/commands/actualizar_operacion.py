"""
Pone al día la operación de demostración hasta la fecha de hoy.

1. Cierra los servicios de días pasados que quedaron pendientes, programados o en ruta.
2. Registra la operación diaria desde el último día con servicios hasta ayer.
3. Programa los servicios de los próximos días con la asignación automática.
4. Saca a ruta los servicios de hoy.

Usa las mismas funciones del sistema que generar_historico y se puede ejecutar
cualquier día: solo completa los días que faltan.

Uso:  python manage.py actualizar_operacion
      python manage.py actualizar_operacion --dias-adelante 10
"""
import datetime
import random

from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from assignments.models import Asignacion
from assignments.services import asignacion_vigente, asignar_automaticamente, completar_servicio
from drivers.models import Conductor
from service_requests.models import SolicitudServicio
from trucks.models import Vehiculo

from .generar_historico import RUTAS, Command as GenerarHistorico

ABIERTAS = ['Pendiente', 'Asignada', 'Reprogramada']


class Command(GenerarHistorico):
    help = 'Completa la operación de demostración hasta hoy y programa los próximos días.'

    def add_arguments(self, parser):
        parser.add_argument('--dias-adelante', type=int, default=6, help='Días futuros con servicios programados.')
        parser.add_argument('--semilla', type=int, default=None)

    def handle(self, *args, **opts):
        if not Conductor.objects.exists() or not Vehiculo.objects.exists():
            raise CommandError('Primero ejecute python manage.py seed_data.')
        hoy = datetime.date.today()
        self.azar = random.Random(opts['semilla'] if opts['semilla'] is not None else hoy.toordinal())
        self.hoy = hoy
        self.inicio_ejecucion = timezone.now()
        self.clientes = self._clientes()
        self.odometro = dict(
            Asignacion.objects.filter(km_final__isnull=False)
            .values('vehiculo_id').annotate(km=Max('km_final')).values_list('vehiculo_id', 'km')
        )
        self.en_taller = {}
        self.en_descanso = {}
        Conductor.objects.filter(estado='Ocupado').update(estado='Disponible')
        Vehiculo.objects.filter(estado='En servicio').update(estado='Disponible')

        cerradas = self._cerrar_atrasadas()
        self.stdout.write(f'Servicios atrasados cerrados: {cerradas}')

        ultimo = (SolicitudServicio.objects.filter(fecha_servicio__lt=hoy)
                  .aggregate(m=Max('fecha_servicio'))['m'])
        fecha = ultimo + datetime.timedelta(days=1) if ultimo else hoy - datetime.timedelta(days=30)
        totales = {'solicitudes': 0, 'completados': 0, 'con_incidencia': 0, 'canceladas': 0}
        desde = fecha
        while fecha < hoy:
            with transaction.atomic():
                self._devolver_de_taller(fecha)
                for clave, n in self._dia(fecha).items():
                    totales[clave] += n
            fecha += datetime.timedelta(days=1)
        if desde < hoy:
            self.stdout.write(
                f"Operación del {desde:%d/%m/%Y} al {hoy - datetime.timedelta(days=1):%d/%m/%Y}: "
                f"{totales['solicitudes']} solicitudes, {totales['completados']} completados, "
                f"{totales['con_incidencia']} con incidencia grave y {totales['canceladas']} canceladas."
            )

        self._devolver_de_taller(hoy)
        programados = pendientes = 0
        for i in range(1, opts['dias_adelante'] + 1):
            dia = hoy + datetime.timedelta(days=i)
            if SolicitudServicio.objects.filter(fecha_servicio=dia).exists():
                continue
            with transaction.atomic():
                p, q = self._programar(dia)
            programados += p
            pendientes += q
        self.stdout.write(f'Próximos {opts["dias_adelante"]} días: {programados} servicios programados '
                          f'y {pendientes} solicitudes pendientes de asignar.')
        en_ruta = self._hoy()
        self.stdout.write(f'Servicios en ruta hoy: {en_ruta}')
        for a in Asignacion.objects.filter(estado_operativo='En ruta'):
            Conductor.objects.filter(pk=a.conductor_id).update(estado='Ocupado')
            Vehiculo.objects.filter(pk=a.vehiculo_id).update(estado='En servicio')
        self.stdout.write(self.style.SUCCESS(
            'Operación al día. Ejecute python manage.py cargar_datamart para llevarla al Data Mart.'
        ))

    def _ruta(self, s):
        for ruta in RUTAS:
            if ruta[0] == s.origen and ruta[1] == s.destino:
                return ruta
        return (s.origen, s.destino, s.km_estimados or 380, 10, 0.05)

    def _cerrar_atrasadas(self):
        atrasadas = (SolicitudServicio.objects.filter(fecha_servicio__lt=self.hoy, estado_solicitud__in=ABIERTAS)
                     .order_by('fecha_servicio', 'hora_servicio'))
        for s in atrasadas:
            with transaction.atomic():
                self._devolver_de_taller(s.fecha_servicio)
                a = asignacion_vigente(s)
                if a and a.estado_operativo == 'En ruta':
                    ruta = self._ruta(s)
                    recorrido = max(ruta[2] - 15, round(self.azar.gauss(ruta[2] + ruta[3], 12)))
                    self._gastos(a, recorrido)
                    valorizacion = completar_servicio(a, km_final=(a.km_inicial or 0) + recorrido)
                    self.odometro[a.vehiculo_id] = (a.km_inicial or 0) + recorrido
                    self._cobrar(valorizacion, s.fecha_servicio)
                elif a and a.estado_operativo in ('Programado', 'Listo para salir'):
                    self._ejecutar(s, a, self._ruta(s))
                else:
                    resultado = asignar_automaticamente(s)
                    if resultado['exito']:
                        self._ejecutar(s, resultado['asignacion'], self._ruta(s))
                    else:
                        self._cancelar(s, 'No se contó con conductor o unidad disponible para la fecha.')
                        continue
                self._fechar(s)
        return len(atrasadas)

    def _hoy(self):
        """Los servicios de hoy salen de madrugada: a esta hora ya están en ruta."""
        with transaction.atomic():
            if not SolicitudServicio.objects.filter(fecha_servicio=self.hoy).exists():
                for _ in range(self.azar.randint(2, 3)):
                    self._nueva_solicitud(self.hoy)
            for s in SolicitudServicio.objects.filter(fecha_servicio=self.hoy, estado_solicitud__in=ABIERTAS):
                a = asignacion_vigente(s)
                if not a or a.estado_operativo == 'Con incidencia':
                    resultado = asignar_automaticamente(s)
                    a = resultado['asignacion'] if resultado['exito'] else None
                if a and a.estado_operativo in ('Programado', 'Listo para salir'):
                    self._salir(a)
        return Asignacion.objects.filter(solicitud__fecha_servicio=self.hoy, estado_operativo='En ruta').count()

    def _programar(self, dia):
        media = 2.0 * (0.6 if dia.weekday() == 6 else 1)
        programados = pendientes = 0
        for _ in range(max(1, round(self.azar.gauss(media, 0.7)))):
            s, _ = self._nueva_solicitud(dia)
            if self.azar.random() < 0.12:
                pendientes += 1
                continue
            if asignar_automaticamente(s)['exito']:
                programados += 1
            else:
                pendientes += 1
        return programados, pendientes
