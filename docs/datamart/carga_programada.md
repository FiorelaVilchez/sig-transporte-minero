# Carga del Data Mart

El Data Mart vive en el esquema `datamart` de la misma base PostgreSQL del sistema y se llena con la ETL de `etl_datamart.sql`. Cada carga reconstruye las tablas con los servicios cerrados (Completado o Con incidencia) y queda registrada en `datamart.registro_carga`.

## Formas de carga

| Origen | Cómo se ejecuta |
|---|---|
| comando | `python manage.py cargar_datamart` (también se ejecuta en cada despliegue, ver `build.sh`) |
| manual | Botón **Actualizar Data Mart** en *Indicadores (Data Mart)*, roles Administrador de operaciones y Gerencia |
| automática | Al abrir *Indicadores (Data Mart)*, si la última carga tiene más horas que `DATAMART_HORAS_VIGENCIA` (24 por defecto, se cambia en el `.env`) |

## Programar la carga diaria

En Windows, con el Programador de tareas, crear una tarea diaria a las 23:00 con esta acción:

```
Programa:   C:\ruta\al\proyecto\venv\Scripts\python.exe
Argumentos: manage.py cargar_datamart
Iniciar en: C:\ruta\al\proyecto
```

En un servidor Linux, con cron:

```
0 23 * * * cd /ruta/al/proyecto && venv/bin/python manage.py cargar_datamart >> logs/datamart.log 2>&1
```

## Consultar las cargas

```sql
SELECT id_carga, fecha, origen, servicios
FROM datamart.registro_carga
ORDER BY id_carga DESC;
```

## Datos de demostración al día

Si la base de demostración quedó con fechas pasadas (el Centro de control aparece vacío), se pone al día con:

```
python manage.py actualizar_operacion
python manage.py cargar_datamart
```

`actualizar_operacion` cierra los servicios atrasados, registra la operación desde el último día con datos hasta ayer, programa los próximos 6 días y saca a ruta los servicios de hoy. Solo completa los días que faltan, así que se puede ejecutar cada vez que se vaya a usar el sistema.
