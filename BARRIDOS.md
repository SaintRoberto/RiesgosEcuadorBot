# SitBot · Barridos en segundo plano

## Antes de intervenir

Si ya lanzaste un barrido con la versión previa, no lo repitas. Evita reiniciar, cambiar el webhook, vaciar la cola o actualizar el directorio que atiende el puerto 8001. La versión anterior registra la interacción antes del saludo. Solo confirma al administrador al terminar el bucle. El conteo de contactos vinculados puede cambiar si otra campaña reutiliza la interacción. No equivale a entrega, lectura ni a una lista histórica.

El script de estado también funciona con el esquema previo. Desde la carpeta del bot, si tienes el script en /tmp, ejecuta lo siguiente dos veces con unos 30 segundos de diferencia.

```bash
cd /root/opt/apps/RiesgosEcuadorBot
PYTHONPATH=. .venv/bin/python /tmp/estado_sitbot.py
```

Comprueba que el mismo ID avance. Si aparecen varios IDs del mismo tipo en pocos minutos, comprueba quién lanzó cada uno antes de seguir. Si el conteo no cambia, revisa el servicio y los errores. No se puede deducir que terminó a partir de dos mediciones iguales. No publiques registros de usuarios ni tokens.

## Alcance

La base del cambio es 141ff6028cbb0d45fbc388bd6b299edcfd9f7df5. La opción BARRIDOS_ASYNC está desactivada por defecto. En ambos modos se usa HTTPX para los POST, se registran errores sin URLs y se evita reasignar una cuenta vinculada. Volver al código anterior requiere volver a su entorno virtual.

Al activar la opción, el webhook guarda cada update_id una vez y devuelve ENCOLADO o DUPLICADO. Conserva el endpoint. La respuesta HTTP del modo nuevo ya no indica el paso del formulario. Un worker procesa las entradas por usuario en orden de update_id entre las disponibles. No puede anticipar actualizaciones que todavía no llegaron. La entrada, los cambios de negocio y las salidas pendientes se coordinan mediante una transacción y savepoints. El registro telefónico temporal se guarda en PostgreSQL. Al cambiar de modo, las personas que habían comenzado /registrar pueden tener que repetir ese comando.

El administrador recibe el ID y el total en cola. /progreso muestra el último barrido asíncrono. Se bloquea un segundo lanzamiento mientras existan salidas masivas pendientes o en curso. El endpoint de solicitudes por teléfonos devuelve registros pendientes BARRIDO_COLA que pasan a BARRIDO_GAD al confirmar la encuesta. Rechaza el lote si algún contacto no tiene Telegram vinculado. Se omiten contactos inactivos, con cambios de identidad, sin opciones válidas o con un formulario en curso. Validar estos criterios con operaciones antes de activar. Las ubicaciones se completan en segundo plano y pueden aparecer temporalmente vacías.

El saludo y la encuesta son dos envíos. Con 20 solicitudes masivas por segundo, 60.000 contactos requieren al menos 100 minutos sin contar respuestas, reintentos ni pausas. Hay prioridad para preguntas interactivas y se reservan tres posiciones de envío adicionales. Los callbacks se confirman desde la API. Un 429 pausa la salida según retry_after. Ante un rechazo 400 de encuesta, se intenta el texto numerado. No se reintenta automáticamente una entrega incierta. Telegram no proporciona una transacción atómica con PostgreSQL.

## Prueba aislada en CentOS Stream 9

Usa una copia de trabajo nueva, nunca el directorio que ejecuta producción. Si la rama ya existe en GitHub, puedes abrirla sin cambiar la rama activa.

```bash
cd /root/opt/apps/RiesgosEcuadorBot
git fetch origin feature/optimizar-barridos
git worktree add --detach ../SitBot-pruebas FETCH_HEAD
cd ../SitBot-pruebas
```

Si recibiste el parche en ZIP, usa los pasos de LEEME.txt en su lugar. En ambos casos, desde la copia aislada, con Python 3.11, PostgreSQL local de pruebas y el cliente createdb disponibles, prepara una base nueva en un clúster de laboratorio. No reutilices .env, tokens, usuarios ni bases de producción. Los tests ejecutan DDL. Los comandos siguientes suponen autenticación local de PostgreSQL ya configurada.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
export PYTHONPATH=.
export DATABASE_URL='postgresql+psycopg://127.0.0.1:5432/sitbot_test'
export TELEGRAM_BOT_TOKEN='' BARRIDOS_ASYNC=false SITBOT_TEST_DB=1 SITBOT_CARGA=1
createdb -h 127.0.0.1 -p 5432 sitbot_test &&
python tests/preparar_sitbot.py &&
python -m alembic stamp 20260903_0013 &&
python -m alembic upgrade 20261222_0014 &&
python -m pytest -qs
```

El stamp solo corresponde al esquema sintético creado por este script. La cadena histórica desde cero depende de tablas externas, entre ellas alerta_encuesta. No ejecutar stamp en producción. La simulación carga 60.000 filas y comprueba 100 preguntas mientras el worker envía una muestra de saludos y encuestas. No simula el envío completo de la campaña. El tiempo de 565 ms por llamada es artificial.

## Piloto y operación

1. Validar en una base aislada con un bot de laboratorio y contactos de prueba autorizados. El comando /barridos selecciona todos los elegibles de la base conectada. Empezar con 5 contactos y luego pasar a 50 y 500. Confirmar los formularios y las métricas en cada paso.
2. Antes de cambiar producción, comprobar que no hay envíos antiguos ni reintentos del lanzamiento anterior, hacer respaldo recuperable, registrar la revisión activa y revisar la configuración de acceso al webhook. La rama no añade autenticación al endpoint. Mantener las restricciones del proxy y limitar el acceso a la base. No exponer el puerto local.
3. En la copia de despliegue crear un entorno virtual independiente e instalar requirements.txt. Provisionar .env privado. Revisar alembic current y heads. Detenerse si la revisión actual no es exactamente 20260903_0013, si hay varias cabezas o si faltan tablas. Ejecutar solo la actualización nueva tras verificar el respaldo.
4. Dejar el código y el entorno antiguos disponibles. Ensayar primero en el puerto libre 18001, sin conectar el webhook público hasta completar la verificación. No usar 8002 si lo atiende Sismos. El worker y la API deben utilizar la misma base, el mismo bot y las mismas opciones. Para operar, supervisar ambos procesos con el gestor de servicios del servidor y una sola instancia del worker.

```bash
.venv/bin/python -m alembic current
.venv/bin/python -m alembic heads
# Tras la comprobación de versión
.venv/bin/python -m alembic upgrade 20261222_0014
```

Configuración inicial del piloto en el .env aislado.

```dotenv
BARRIDOS_ASYNC=true
BARRIDOS_POR_SEGUNDO=20
BARRIDOS_CONCURRENCIA=15
BARRIDOS_MAX_REINTENTOS=5
DB_POOL_SIZE=5
DB_MAX_OVERFLOW=10
```

Iniciar el worker y la API en terminales separadas. Con dos procesos web y un worker se permiten hasta 45 conexiones en total. Comprobar el margen de PostgreSQL y los demás servicios antes de aumentar procesos.

```bash
.venv/bin/python -m app.worker
```

```bash
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 18001 --workers 2
```

```bash
curl -fsS http://127.0.0.1:18001/health
.venv/bin/python -m scripts.estado_sitbot
```

La salud HTTP solo verifica la base. Validar también que el worker procese una pregunta y que /progreso funcione. Medir p50, p95 y p99 desde la recepción hasta la aceptación por la API de Telegram. No incluyen la espera anterior en Telegram ni el tiempo de visualización en el móvil. Si el p95 supera 2 segundos, crece la cola o aparecen errores, detener nuevos lanzamientos, investigar y reducir el ritmo. Cambiar el upstream del proxy únicamente en una ventana controlada tras validar su configuración. No hace falta cambiar la URL pública del webhook.

## Recuperación

- pendiente queda en la cola. enviado indica aceptación por la API de Telegram de la encuesta o alternativa. omitido indica que se descartó por validación. fallido corresponde a un rechazo o al agotamiento de reintentos. incierto exige revisión manual, también tras interrumpirse un POST. No reenviar a ciegas.
- Si el worker cae, la API puede seguir encolando. Reiniciar el mismo worker y vigilar el progreso. Verificar las entradas en revision y los trabajos geográficos con cinco intentos. Su contenido puede incluir información personal. Limitar acceso, acordar retención y depuración con el responsable de datos. Los mensajes exitosos se vacían y se mantienen los metadatos de deduplicación.
- Para revertir, impedir nuevos lanzamientos, controlar la entrada desde el proxy durante la ventana y drenar entradas y salidas. Comprobar la cola geográfica y los registros activos. Resolver los casos inciertos y en revisión. Detener el worker con SIGTERM. Volver al upstream, código, entorno virtual y configuración previos. No dejar la API en modo asíncrono sin worker ni mezclar dos versiones consumiendo la misma cola.
- Mantener las tablas nuevas para conservar el historial. Solo en laboratorio o después de archivar los datos y aprobar su retirada, usar `.venv/bin/python -m alembic downgrade 20260903_0013`. La reversión elimina únicamente las tablas nuevas y se bloquea si encuentra trabajo sin resolver.

## Piloto individual en el servidor

Usar una copia independiente con .env privado y entorno virtual propio. Antes de arrancar, configurar BARRIDOS_PILOTO=true y BARRIDOS_ASYNC=true en la API y en el worker. Verificar que no se sobrescriban con variables exportadas. No activar este modo si la base ya tiene trabajos masivos en curso.

Desde esa copia, ejecutar `.venv/bin/python -m scripts.preparar_piloto --respaldar-y-migrar /root/respaldos-sitbot` una sola vez sobre la revisión 20260903_0013. Se requiere pg_dump y pg_restore compatibles y acceso de lectura a la base completa. El script genera un archivo privado, comprueba su lectura y aplica la revisión 0014. Esta comprobación no sustituye una prueba de restauración. Vigilar la carga del servidor durante el respaldo y proteger los archivos que contienen datos personales.

Con ambos indicadores activos, /barridos muestra «Solo para mí» en cada opción. Solo un administrador registrado desde su propio chat privado puede iniciar una encuesta dirigida a sí mismo. Los botones masivos previos y el endpoint de solicitudes por lotes quedan bloqueados. El modo afecta a los lanzamientos de barridos, no a las respuestas de los demás usuarios. Se crea una cabecera real con código PILOTO, que puede aparecer en informes y consultas del último barrido. Evitar datos ficticios en reportes operativos. Si ya hay un formulario en curso, el worker puede omitir el envío. Antes de reactivar los envíos masivos, comprobar con /progreso y el script de estado que no haya pendientes, revisar los registros del piloto y coordinar el cambio de configuración en ambos procesos. No ejecutar dos workers sobre la misma base.

## Relevo del worker del piloto

Desde la versión 4d3fede con piloto activo, actualizar solo la copia SitBot-v2 a la revisión del parche y ejecutar `.venv/bin/python -m scripts.relevo_worker`. Se requiere Linux con pidfd, Python 3.11, screen y el worker iniciado mediante el mismo entorno virtual, con `python -m app.worker`. El comando identifica el proceso por ejecutable, argumentos y directorio, solicita la salida normal y comprueba que el reemplazo tome el candado en PostgreSQL. No reinicia la API ni elimina la cola. Si no arranca y no hay otro worker, revisar los logs y levantarlo con `screen -dmS SitBot-Worker .venv/bin/python -m app.worker`. La versión previa admite las filas nuevas y puede recuperarse volviendo al commit anterior y reiniciando solo el worker.

Las preguntas creadas por el worker actualizado tienen preferencia sobre los menús. Los envíos antiguos conservan su turno general y se respeta la secuencia por chat. Dos de cada diez turnos atienden primero la cola general, uno da paso a un envío de campaña que cumpla el límite y los demás priorizan el formulario. Se aprovechan los turnos libres. La separación entre comienzos de envíos limita el despachador a 29 solicitudes por segundo, sin contar las confirmaciones directas de callbacks de la API. Un 429 mantiene su pausa. Con carga constante, medir el avance de la campaña en /progreso. No extrapolar una hora de finalización a partir del techo configurado.

## Un barrido general desde Telegram durante el piloto

Con BARRIDOS_ASYNC y BARRIDOS_PILOTO activos, el operador puede habilitar una campaña en el worker. Desde SitBot-v2 ejecutar `SITBOT_GENERAL=20261222-01 .venv/bin/python -m scripts.relevo_worker` para el 22 de diciembre de 2026. El formato es AAAAMMDD-NN en hora de Ecuador continental. La variable se hereda en el proceso del worker. Si el worker se reinicia durante el envío hay que pasar la misma variable con la misma clave para reanudarlo. No cambiar de clave hasta terminar. La fecha limita nuevos lanzamientos, las tareas ya autorizadas pueden terminar pasada la medianoche.

El relevo no crea ningún barrido. En el chat privado del bot, un administrador que haya recibido la encuesta piloto del mismo tipo en las últimas 24 horas puede usar /barridos y elegir General junto a la emergencia. Revisar el tipo en la pregunta. Solo «Sí, enviar a todos» crea la cola. Cancelar, cambiar de selección general, reiniciar el worker o dejar pasar cinco minutos invalida la confirmación. Una clave permite un solo lote entre todos los administradores y tipos de emergencia, incluso después de finalizar. Una clave nueva permite otro envío, incluso a personas que recibieron uno anterior. Los botones masivos antiguos siguen bloqueados mientras esté activo el piloto.

Consultar /progreso para ver el avance. El total inicial cuenta contactos elegibles en cola. El worker puede omitir contactos desvinculados o con formularios en curso y registrar fallos de entrega.

## Menú general permanente para administradores

En SitBot-v2 con BARRIDOS_ASYNC=true y BARRIDOS_PILOTO=true, ejecutar una sola vez
`.venv/bin/python -m scripts.relevo_worker --general-permanente`. El comando guarda
BARRIDOS_GENERAL_PERMANENTE=true en el .env local y reinicia el worker. Si hay un
lote de la modalidad diaria pendiente, esperar a que termine antes de cambiar.
No se necesita SITBOT_GENERAL para los nuevos lotes. El cambio no crea un barrido.

Abrir /barridos en el chat privado. «Solo para mí» es opcional. «General» muestra
la emergencia y pide confirmación. Cada confirmación dura cinco minutos y se usa
una sola vez. El envío a los contactos elegibles se inicia al elegir «Sí, enviar a
todos». Consultar /progreso. Al finalizar la cola de envíos, se puede seleccionar
otra vez la misma emergencia u otra distinta y confirmar un nuevo envío. Si otro
administrador inició un barrido desde la selección, volver a abrir el menú.
No hay que renovar la autorización al cambiar de día ni al reiniciar el worker.

Para volver al piloto individual esperar a que termine la cola, quitar
BARRIDOS_GENERAL_PERMANENTE y SITBOT_GENERAL del entorno y del .env y ejecutar
`.venv/bin/python -m scripts.relevo_worker` sin opciones.
