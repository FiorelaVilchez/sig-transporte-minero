import json
import os
import datetime
import io
import zipfile

from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.http import HttpResponse, Http404
from django.conf import settings
from django.db import connection

from alerts.services import escanear_documentos_y_generar_alertas
from core.decorators import role_required
from documents.services import recalcular_estados_documentales

from . import datamart
from .exports import exportar_todos_los_csv_a_disco
from .forms import ReporteGerencialForm
from .models import CapturaReporte, ReporteGerencial
from .services import get_dashboard_kpis

def _formatear_ultima_actualizacion(valor_iso):
    if not valor_iso:
        return None
    dt = parse_datetime(valor_iso)
    if dt is None:
        return valor_iso
    return timezone.localtime(dt).strftime('%d/%m/%Y %H:%M')

@role_required('Administrador de operaciones', 'Supervisor', 'Gerencia')
def dashboard_operativo(request):
    kpis = get_dashboard_kpis()
    ultima_actualizacion = _formatear_ultima_actualizacion(
        request.session.get('dashboard_ultima_actualizacion')
    )
    puede_actualizar = request.user.perfilusuario.rol in (
        'Administrador de operaciones',
        'Gerencia',
    )

    from dashboard.services import get_kpis_ejecucion, get_series_dashboard
    context = {
        'kpis': kpis,
        'kpis2': get_kpis_ejecucion(),
        'series': get_series_dashboard(),
        'ultima_actualizacion': ultima_actualizacion,
        'puede_actualizar': puede_actualizar,
        'solicitudes_labels': json.dumps(list(kpis['solicitudes_por_estado'].keys())),
        'solicitudes_values': json.dumps(list(kpis['solicitudes_por_estado'].values())),
        'conductores_labels': json.dumps(
            [item['conductor'] for item in kpis['asignaciones_por_conductor']]
        ),
        'conductores_values': json.dumps(
            [item['total'] for item in kpis['asignaciones_por_conductor']]
        ),
        'vehiculos_labels': json.dumps(
            [item['vehiculo'] for item in kpis['asignaciones_por_vehiculo']]
        ),
        'vehiculos_values': json.dumps(
            [item['total'] for item in kpis['asignaciones_por_vehiculo']]
        ),
    }
    return render(request, 'dashboard/dashboard_operativo.html', context)

@role_required('Administrador de operaciones', 'Gerencia')
def dashboard_actualizar(request):
    if request.method == 'POST':
        recalcular_estados_documentales()
        resumen = escanear_documentos_y_generar_alertas()
        ahora = timezone.localtime(timezone.now())
        request.session['dashboard_ultima_actualizacion'] = ahora.isoformat()
        mensaje = (
            f"Indicadores actualizados correctamente. "
            f"Documentos: Vencidos={resumen['documentos_vencidos']}, "
            f"Por vencer={resumen['documentos_por_vencer']}. "
            f"Alertas: Nuevas Altas={resumen['alertas_nuevas_altas']}, "
            f"Nuevas Medias={resumen['alertas_nuevas_medias']}, "
            f"Resueltas={resumen['alertas_resueltas']}."
        )
        messages.success(request, mensaje)
    return redirect('dashboard:operativo')

def _obtener_metadatos_archivo(filename, description):
    filepath = os.path.join(settings.BASE_DIR, 'exports', filename)
    if os.path.exists(filepath):
        mtime = os.path.getmtime(filepath)
        dt = datetime.datetime.fromtimestamp(mtime)
        dt_aware = timezone.make_aware(dt, timezone.get_current_timezone())
        dt_str = timezone.localtime(dt_aware).strftime('%d/%m/%Y %H:%M:%S')
        
        try:
            with open(filepath, 'r', encoding='utf-8-sig') as f:
                rows = max(0, sum(1 for _ in f) - 1)
        except Exception:
            rows = 0
        return {
            'filename': filename,
            'description': description,
            'exists': True,
            'rows': rows,
            'fecha_generacion': dt_str
        }
    return {
        'filename': filename,
        'description': description,
        'exists': False,
        'rows': 0,
        'fecha_generacion': 'No generado'
    }

def _obtener_reportes_gerenciales_context(user):
    reportes = ReporteGerencial.objects.select_related('subido_por').prefetch_related('capturas')
    reporte_reciente = reportes.first()
    historial = reportes[1:20] if reportes.count() > 1 else reportes.none()
    puede_subir = user.perfilusuario.rol in ('Administrador de operaciones', 'Gerencia')
    return {
        'reporte_reciente': reporte_reciente,
        'historial_reportes': historial,
        'puede_subir': puede_subir,
    }


@role_required('Administrador de operaciones', 'Supervisor', 'Gerencia')
def reportes_gerenciales(request):
    filenames = [
        ('driver_documents.csv', 'Documentos de conductores: licencias, homologaciones, exámenes médicos y autorizaciones'),
        ('truck_documents.csv', 'Documentos de vehículos: revisión técnica, seguro, homologación y permisos'),
        ('service_requests.csv', 'Solicitudes de transporte con fecha, origen, destino, prioridad y tipo de vehículo requerido'),
        ('assignments.csv', 'Asignaciones de conductor y vehículo a una solicitud, con estado y observación'),
        ('alerts.csv', 'Alertas generadas por documentos vencidos o próximos a vencer'),
        ('powerbi_asignaciones_completas.csv', 'Archivo consolidado para dashboard de asignaciones'),
        ('powerbi_drivers_con_documentos.csv', 'Archivo consolidado para análisis documental de conductores'),
        ('powerbi_trucks_con_documentos.csv', 'Archivo consolidado para análisis documental de vehículos'),
        ('powerbi_ejecucion_servicios.csv', 'Ejecución de servicios: checklist, kilometraje, incidencias y gastos'),
        ('powerbi_valorizaciones.csv', 'Valorizaciones y ciclo de cobro por cliente'),
    ]

    archivos_info = [_obtener_metadatos_archivo(fn, desc) for fn, desc in filenames]
    puede_regenerar = request.user.perfilusuario.rol in ('Administrador de operaciones', 'Gerencia')

    context = {
        'archivos_info': archivos_info,
        'puede_regenerar': puede_regenerar,
        **_obtener_reportes_gerenciales_context(request.user),
    }
    return render(request, 'dashboard/reportes_gerenciales.html', context)


@role_required('Administrador de operaciones', 'Gerencia')
def reportes_subir(request):
    if request.method != 'POST':
        return redirect('dashboard:reportes')

    form = ReporteGerencialForm(request.POST, request.FILES)
    if form.is_valid():
        reporte = form.save(commit=False)
        reporte.subido_por = request.user
        reporte.save()

        for orden, imagen in enumerate(request.FILES.getlist('capturas')):
            CapturaReporte.objects.create(
                reporte=reporte,
                imagen=imagen,
                orden=orden,
            )

        messages.success(request, 'Reporte gerencial subido correctamente.')
    else:
        for error in form.non_field_errors():
            messages.error(request, error)
        for field, errors in form.errors.items():
            if field != '__all__':
                for error in errors:
                    messages.error(request, f'{field}: {error}')

    return redirect('dashboard:reportes')

@role_required('Administrador de operaciones', 'Gerencia')
def reportes_generar_csv(request):
    if request.method == 'POST':
        resumen = exportar_todos_los_csv_a_disco()
        detalles = ", ".join([f"{k}: {v} filas" for k, v in resumen.items()])
        messages.success(request, f"Archivos CSV generados correctamente para Power BI: {detalles}")
    return redirect('dashboard:reportes')

@role_required('Administrador de operaciones', 'Supervisor', 'Gerencia')
def reportes_descargar_csv(request, filename):
    valid_filenames = [
        'driver_documents.csv',
        'truck_documents.csv',
        'service_requests.csv',
        'assignments.csv',
        'alerts.csv',
        'powerbi_asignaciones_completas.csv',
        'powerbi_drivers_con_documentos.csv',
        'powerbi_trucks_con_documentos.csv',
        'powerbi_ejecucion_servicios.csv',
        'powerbi_valorizaciones.csv',
    ]
    if filename not in valid_filenames:
        raise Http404("Archivo no encontrado")
        
    filepath = os.path.join(settings.BASE_DIR, 'exports', filename)
    if not os.path.exists(filepath):
        # Intentar generar
        exportar_todos_los_csv_a_disco()
        if not os.path.exists(filepath):
            messages.error(request, f"El archivo {filename} no existe y no pudo ser generado.")
            return redirect('dashboard:reportes')
            
    with open(filepath, 'rb') as f:
        response = HttpResponse(f.read(), content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

@role_required('Administrador de operaciones', 'Supervisor', 'Gerencia')
def reportes_descargar_zip(request):
    exportar_todos_los_csv_a_disco()
    
    valid_filenames = [
        'driver_documents.csv',
        'truck_documents.csv',
        'service_requests.csv',
        'assignments.csv',
        'alerts.csv',
        'powerbi_asignaciones_completas.csv',
        'powerbi_drivers_con_documentos.csv',
        'powerbi_trucks_con_documentos.csv',
    ]
    
    exports_dir = os.path.join(settings.BASE_DIR, 'exports')
    
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
        for filename in valid_filenames:
            filepath = os.path.join(exports_dir, filename)
            if os.path.exists(filepath):
                zip_file.write(filepath, filename)
                
    zip_buffer.seek(0)
    response = HttpResponse(zip_buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = 'attachment; filename="reportes_powerbi.zip"'
    return response


def _filtros_indicadores(params, opciones):
    meses = {f"{m['anio']}-{m['mes']:02d}": (m['anio'], m['mes']) for m in opciones['meses']}
    clientes = {str(c['sk_cliente']) for c in opciones['clientes']}
    rutas = {str(r['sk_ruta']) for r in opciones['rutas']}
    seleccion = {
        'desde': params.get('desde', '') if params.get('desde') in meses else '',
        'hasta': params.get('hasta', '') if params.get('hasta') in meses else '',
        'cliente': params.get('cliente', '') if params.get('cliente') in clientes else '',
        'ruta': params.get('ruta', '') if params.get('ruta') in rutas else '',
    }
    filtros = {
        'desde': meses.get(seleccion['desde']),
        'hasta': meses.get(seleccion['hasta']),
        'cliente': int(seleccion['cliente']) if seleccion['cliente'] else None,
        'ruta': int(seleccion['ruta']) if seleccion['ruta'] else None,
    }
    return filtros, seleccion


@role_required('Administrador de operaciones', 'Supervisor', 'Gerencia')
def datamart_indicadores(request):
    puede_cargar = request.user.perfilusuario.rol in ('Administrador de operaciones', 'Gerencia')
    if connection.vendor != 'postgresql':
        return render(request, 'dashboard/datamart_indicadores.html', {'sin_postgresql': True})

    if datamart.cargar_si_esta_desactualizado():
        messages.info(request, 'El Data Mart estaba desactualizado y se volvió a cargar con los datos del sistema.')

    opciones = datamart.opciones_filtro()
    filtros, seleccion = _filtros_indicadores(request.GET, opciones)
    for m in opciones['meses']:
        m['valor'] = f"{m['anio']}-{m['mes']:02d}"
    context = {
        'datos': datamart.indicadores(filtros),
        'opciones': opciones,
        'seleccion': seleccion,
        'filtrado': any(seleccion.values()),
        'ultima_carga': datamart.ultima_carga(),
        'puede_cargar': puede_cargar,
    }
    return render(request, 'dashboard/datamart_indicadores.html', context)


@role_required('Administrador de operaciones', 'Gerencia')
def datamart_cargar(request):
    if request.method == 'POST' and connection.vendor == 'postgresql':
        filas = datamart.cargar('manual')
        messages.success(
            request,
            f"Data Mart actualizado: {filas['fact_servicio']} servicios cerrados cargados, "
            f"{filas['dim_cliente']} clientes, {filas['dim_ruta']} rutas, "
            f"{filas['dim_conductor']} conductores y {filas['dim_vehiculo']} unidades.",
        )
    return redirect('dashboard:datamart')
