"""
Consultas del Data Mart (esquema datamart) para la vista de indicadores de gerencia.
Las tablas las llena la ETL de core/management/commands/cargar_datamart.py.
"""
import datetime

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from core.management.commands.cargar_datamart import cargar_datamart

BLOQUEO_CARGA = 20261115


def disponible():
    if connection.vendor != 'postgresql':
        return False
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('datamart.fact_servicio') IS NOT NULL")
        return cursor.fetchone()[0]


def _crear_registro(cursor):
    cursor.execute("""
        CREATE SCHEMA IF NOT EXISTS datamart;
        CREATE TABLE IF NOT EXISTS datamart.registro_carga (
            id_carga    integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            fecha       timestamptz NOT NULL DEFAULT now(),
            origen      varchar(20) NOT NULL,
            servicios   integer NOT NULL
        )
    """)


def ultima_carga():
    if connection.vendor != 'postgresql':
        return None
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('datamart.registro_carga') IS NOT NULL")
        if not cursor.fetchone()[0]:
            return None
        cursor.execute(
            'SELECT fecha, origen, servicios FROM datamart.registro_carga ORDER BY id_carga DESC LIMIT 1'
        )
        fila = cursor.fetchone()
    if not fila:
        return None
    return {'fecha': fila[0], 'origen': fila[1], 'servicios': fila[2]}


def cargar(origen):
    """Ejecuta la ETL y deja constancia de la carga. Devuelve las filas de cada tabla."""
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [BLOQUEO_CARGA])
            _crear_registro(cursor)
        filas = cargar_datamart()
        with connection.cursor() as cursor:
            cursor.execute(
                'INSERT INTO datamart.registro_carga (origen, servicios) VALUES (%s, %s)',
                [origen, filas['fact_servicio']],
            )
    return filas


def cargar_si_esta_desactualizado():
    """
    Recarga el Data Mart si nunca se cargó o si la última carga tiene más horas
    que DATAMART_HORAS_VIGENCIA. Devuelve True si hizo una carga.
    """
    if connection.vendor != 'postgresql':
        return False
    horas = getattr(settings, 'DATAMART_HORAS_VIGENCIA', 24)
    ultima = ultima_carga()
    if disponible() and ultima and timezone.now() - ultima['fecha'] < datetime.timedelta(hours=horas):
        return False
    cargar('automática')
    return True


def _consultar(sql, params):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        columnas = [c.name for c in cursor.description]
        return [dict(zip(columnas, fila)) for fila in cursor.fetchall()]


def opciones_filtro():
    return {
        'meses': _consultar("""
            SELECT DISTINCT t.anio, t.mes, t.nombre_mes
            FROM datamart.fact_servicio f
            JOIN datamart.dim_tiempo t ON t.sk_tiempo = f.sk_tiempo
            ORDER BY t.anio, t.mes
        """, []),
        'clientes': _consultar(
            'SELECT sk_cliente, razon_social FROM datamart.dim_cliente ORDER BY razon_social', []
        ),
        'rutas': _consultar(
            'SELECT sk_ruta, nombre_ruta FROM datamart.dim_ruta ORDER BY nombre_ruta', []
        ),
    }


def _where(filtros):
    condiciones, params = [], []
    if filtros.get('desde'):
        anio, mes = filtros['desde']
        condiciones.append('t.sk_tiempo >= %s')
        params.append(anio * 10000 + mes * 100 + 1)
    if filtros.get('hasta'):
        anio, mes = filtros['hasta']
        condiciones.append('t.sk_tiempo <= %s')
        params.append(anio * 10000 + mes * 100 + 31)
    if filtros.get('cliente'):
        condiciones.append('f.sk_cliente = %s')
        params.append(filtros['cliente'])
    if filtros.get('ruta'):
        condiciones.append('f.sk_ruta = %s')
        params.append(filtros['ruta'])
    where = ('WHERE ' + ' AND '.join(condiciones)) if condiciones else ''
    return where, params


def _con_porcentaje(filas, campo):
    maximo = max((f[campo] or 0 for f in filas), default=0)
    for f in filas:
        f['pct'] = round(float(f[campo] or 0) * 100 / float(maximo), 1) if maximo else 0
    return filas


def indicadores(filtros):
    where, params = _where(filtros)
    base = f"""
        FROM datamart.fact_servicio f
        JOIN datamart.dim_tiempo t ON t.sk_tiempo = f.sk_tiempo
        {{joins}}
        {where}
    """

    resumen = _consultar(f"""
        SELECT count(*) AS servicios,
               COALESCE(sum(f.monto_total), 0) AS ingreso,
               COALESCE(round(avg(f.monto_total), 2), 0) AS ingreso_promedio,
               COALESCE(sum(f.servicio_cumplido), 0) AS cumplidos,
               round(100.0 * sum(f.servicio_cumplido) / NULLIF(count(*), 0), 1) AS cumplimiento,
               COALESCE(sum(f.km_recorridos), 0) AS km
        {base.format(joins='')}
    """, params)[0]

    por_cliente = _consultar(f"""
        SELECT c.razon_social AS nombre, count(*) AS servicios,
               sum(f.monto_total) AS ingreso,
               round(100.0 * sum(f.monto_total) / NULLIF(sum(sum(f.monto_total)) OVER (), 0), 1) AS participacion
        {base.format(joins='JOIN datamart.dim_cliente c ON c.sk_cliente = f.sk_cliente')}
        GROUP BY c.razon_social
        ORDER BY ingreso DESC
    """, params)

    por_mes = _consultar(f"""
        SELECT t.anio, t.mes, t.nombre_mes, count(*) AS servicios, sum(f.monto_total) AS ingreso
        {base.format(joins='')}
        GROUP BY t.anio, t.mes, t.nombre_mes
        ORDER BY t.anio, t.mes
    """, params)

    por_ruta = _consultar(f"""
        SELECT r.nombre_ruta AS nombre, count(*) AS servicios,
               sum(f.servicio_cumplido) AS cumplidos,
               round(100.0 * sum(f.servicio_cumplido) / count(*), 1) AS cumplimiento
        {base.format(joins='JOIN datamart.dim_ruta r ON r.sk_ruta = f.sk_ruta')}
        GROUP BY r.nombre_ruta
        ORDER BY cumplimiento, servicios DESC
    """, params)

    por_conductor = _consultar(f"""
        SELECT co.nombre_completo AS nombre, count(*) AS servicios,
               sum(f.km_recorridos) AS km, sum(f.monto_total) AS ingreso
        {base.format(joins='JOIN datamart.dim_conductor co ON co.sk_conductor = f.sk_conductor')}
        GROUP BY co.nombre_completo
        ORDER BY servicios DESC, nombre
    """, params)

    por_vehiculo = _consultar(f"""
        SELECT v.placa AS nombre, v.tipo_unidad, count(*) AS servicios,
               sum(f.km_recorridos) AS km, sum(f.monto_total) AS ingreso
        {base.format(joins='JOIN datamart.dim_vehiculo v ON v.sk_vehiculo = f.sk_vehiculo')}
        GROUP BY v.placa, v.tipo_unidad
        ORDER BY servicios DESC, nombre
    """, params)

    for r in por_ruta:
        cumplimiento = float(r['cumplimiento'])
        r['semaforo'] = 'ok' if cumplimiento >= 90 else 'atencion' if cumplimiento >= 75 else 'critico'

    return {
        'resumen': resumen,
        'por_cliente': _con_porcentaje(por_cliente, 'ingreso'),
        'por_mes': _con_porcentaje(por_mes, 'ingreso'),
        'por_ruta': por_ruta,
        'por_conductor': _con_porcentaje(por_conductor, 'servicios'),
        'por_vehiculo': _con_porcentaje(por_vehiculo, 'servicios'),
    }
