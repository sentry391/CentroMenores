# Plan de mejora de Gestión del Centro

Objetivo: facilitar el trabajo diario de los educadores y el acceso a la información sin depender del archivo físico. Mantener Python, PySide6, SQLite, SQLAlchemy y Alembic; Windows portable, local y sin servicios externos. Solo datos ficticios hasta autorización institucional.

## Hoja de ruta

1. Integridad y recuperación: copia previa a migraciones, recuperación de restauraciones interrumpidas, compatibilidad de copias antiguas, copias periódicas, sincronización externa y diagnóstico documental.
2. Seguridad: autenticación, permisos efectivos, documentos permitidos, almacenamiento y copias protegidos, auditoría.
3. Expedientes: ficha única, coherencia sanitaria y estancias, medicación y rectificaciones.
4. Parte diario: cierre coherente, anotación rápida, continuidad entre turnos y filtros.
5. Archivo digital: clasificación, visualización, caducidades, versionado y OCR local opcional.
6. Buscador global: expedientes, anotaciones y documentos; evaluar FTS5 y respetar permisos.
7. Usabilidad: navegación, tablas, tipografía, formularios y resoluciones.
8. Mantenibilidad: refactorización incremental, validaciones compartidas y consultas eficientes.
9. Pruebas y compilación (transversal): regresión, análisis estático, dependencias, compilación portable y prueba Windows.
10. Versión estable: validación funcional, recuperación, seguridad y aprobación institucional.

## Fase 1 — seguimiento

- [ ] MIG-01: copia previa verificada antes de modificar un esquema existente. Implementación inicial y pruebas de regresión incorporadas; ejecución y validación Windows pendientes.
- [ ] BKP-01: recuperación persistente de restauraciones interrumpidas. Implementación inicial y pruebas incorporadas; validación pendiente.
- [ ] BKP-02: restauración compatible con versiones anteriores. Migración en carpeta temporal y pruebas incorporadas; validación pendiente.
- [ ] BKP-04: validación de nombres ZIP en Windows. Rechazo de nombres reservados, caracteres prohibidos y colisiones entre archivos y directorios; pruebas incorporadas, validación pendiente.
- [ ] BKP-05/06: periodicidad y conservación de copias pendientes. Comprobación cada 15 minutos durante sesión visible, una copia válida por día UTC y protección de pendientes frente a purga. Pruebas incorporadas; validación pendiente.
- [ ] BKP-07: temporales en almacenamiento del centro y limpieza tras recuperación; validación pendiente. El cifrado del volumen sigue siendo requisito.
- [ ] DIA-04: reconciliación de documentos físicos y base de datos mediante conteos sin nombres ni contenido; validación pendiente.

No marcar una tarea como completada hasta comprobar sus pruebas. No utilizar expedientes reales durante esta fase. Mantener las migraciones históricas.
