# Circuito de Mostral POS en TechPaez

El ensayo abre el punto de entrada de Mostral con dos perfiles Windows separados, Cristi y Kirchner. Cada perfil importa su propia caché de catálogo y usa su propia base SQLite operativa. El puerto serie queda bloqueado y Cristi usa el simulador de Aura. Chrome abre un perfil temporal con emulación móvil de 390 × 844. Mercado Pago y el servicio fiscal usan los simuladores de ARCA.

## Entorno

Se requieren Python 3.14 con Tk y las dependencias de `requirements.txt`, Docker Compose, Node.js con WebSocket y Chrome. Las imágenes locales usadas son `arca-dys-arca61-full-test:latest`, `dysmostqa-web:latest`, `postgres:17.8-alpine` y `postgres:16-alpine`.

ARCA escucha en `127.0.0.1:18826` y Dulce y Salado en `127.0.0.1:18827`. Verificá que esos puertos y la subred de prueba `10.231.226.0/24` estén libres. PostgreSQL se abre sólo dentro de la red de Compose. Los proxies de los puestos usan TLS y puertos efímeros de loopback. Los cortes se aplican a cada proxy de puesto, con el otro puesto todavía conectado a ARCA.

Usá copias desechables de ARCA-61 `0c79c3be129b2d6db28cf4fd7f9579725033e7c5` y DYS-35 `b552a43dd343f026c146c12e6e8c1da9c79c7f2c`. Para prepararlas desde la raíz de Mostral, ajustá las dos rutas de repositorio.

```powershell
$arca = 'C:/Users/LaMaquina/Documents/GitHub/arca_dys'
$dys = 'C:/Users/LaMaquina/Documents/GitHub/Dulce-Salado'
$arcaArchive = Join-Path $PWD '.local/arca-0c79c3b.tar'
$dysArchive = Join-Path $PWD '.local/dys-b552a43.tar'
git -C $arca archive --format=tar --output=$arcaArchive 0c79c3be129b2d6db28cf4fd7f9579725033e7c5 app contracts migrations
git -C $dys archive --format=tar --output=$dysArchive b552a43dd343f026c146c12e6e8c1da9c79c7f2c
New-Item -ItemType Directory .local/arca-most25-source, .local/dys-most25-source
tar -xf $arcaArchive -C .local/arca-most25-source
tar -xf $dysArchive -C .local/dys-most25-source
```

## Repetición y limpieza

```powershell
& tests/techpaez_pos/run.ps1 -Python python -Runs 2
```

El lanzador crea cada vez el proyecto Compose `mostral-pos26-qa` con bases en memoria y fuentes montadas en modo de sólo lectura. Comprueba que ARCA esté en entorno `test` e integraciones `mock`. Las semánticas de pago y comprobante se prueban con los servicios de esa instancia. Al finalizar o fallar retira sólo el proyecto Compose del ensayo. Python elimina los perfiles temporales. Los registros quedan en `.local/most-26/corrida-1.log` y `.local/most-26/corrida-2.log` con los identificadores ficticios de conciliación.

El recorrido comprueba el peso de 300 g, lector de código, venta libre, pedido pausado, reparto, Fiados, abonos, recuperación de respuestas perdidas, PDF, devolución, arqueo y turno nuevo. Los dos cobros concurrentes se dirigen al mismo saldo desde dos sesiones de puesto autenticadas. Las ventanas de Mostral verifican la compra fiada, el abono posterior y la recuperación. El visor confirma el saldo web en el tamaño móvil indicado.

## Precios confirmados y etiquetas de góndola

Usá el mismo procedimiento de extracción en directorios distintos, con ARCA `d892e7e8e4760e284adcc86458f413d003fcbe69` y DYS `d5338088fbb9439e375e708eabd02f36d2d98f2d`. Asegurate de que el circuito anterior haya terminado antes de usar los mismos puertos.

```powershell
$env:MOST26_ARCA_IMAGE = 'arca-dys-arca65-final-test:latest'
& tests/techpaez_pos/run.ps1 -Prices -Runs 2 -ArcaSource .local/most-27/arca -DysSource .local/most-27/dys
Remove-Item Env:MOST26_ARCA_IMAGE
```

El ensayo hace una publicación ficticia de $700 a $850 en DYS con Cristi conectado a ambos servicios y Kirchner aislado de DYS. Usa Mostral para registrar una venta de $700, mantener un renglón abierto y otro pausado, recuperar una confirmación de ARCA cuya respuesta se pierde, y enviar un único lote a una NIIMBOT simulada. Las pruebas comprueban la convergencia en ARCA, el `304` de DYS y la cola vacía al reiniciar. Los registros quedan en `.local/most-27`.

## Instalador piloto de Windows

Compilá con `packaging/build.ps1 -Pilot -Version 0.99.1`, con las rutas a Python x64 y `makensis.exe` del comando habitual. El instalador sale en `dist/piloto`. Requiere `MOSTRAL_PILOT_ROOT`, un marcador `mostral-piloto.txt` dentro de esa carpeta, `LOCALAPPDATA` apuntando a su subcarpeta `local` y `/D=` apuntando a su subcarpeta `instalacion`. El paquete de ensayo omite las escrituras de registro y accesos directos.

Desde la raíz del repositorio, ejecutá `python -m tests.techpaez_pos.installer` con `--installer` apuntando al paquete de `dist/piloto` y `--legacy` al directorio `app` extraído del instalador Mostrador Local 0.5.3. Para `--previous`, usá el `dist/Mostral` compilado desde una revisión anterior que pueda abrir el esquema vigente del catálogo y de la base operativa. El ensayo comprueba que esa revisión puede recuperar el puesto con los datos posteriores a la actualización. Indicá también `--version` con la versión del paquete, `--commit` con el SHA completo del candidato y `--work` con una carpeta local existente para las copias descartables.

El ensayo requiere una cuenta de Windows sin credenciales de ARCA. Los perfiles desechables carecen del certificado de DYS y el canal apunta a loopback. El ensayo prepara una firma Ed25519 efímera, entrega el manifiesto y la descarga desde memoria, ejecuta NSIS y Tk y compara los datos antes y después. El corte termina el proceso de NSIS después del reemplazo y antes de lanzar el candidato. La pausa para provocar el corte sólo se compila con `-Pilot`.

## Restauración aislada y conciliación por operación (RPI-23)

```powershell
$env:RPI23_ARCA_SOURCE = 'C:/Users/LaMaquina/Documents/GitHub/arca_dys-raspi2'
$env:RPI23_DYS_SOURCE = (Resolve-Path .local/dys-most25-source).Path
python -X utf8 -m tests.techpaez_pos.restore
```

El ensayo arma el proyecto Compose `mostral-rpi23-qa`:
- **Componentes:** ARCA con la migración 0038 (ARCA-71), PostgreSQL 17 y 16, DYS y tres netbooks simuladas con la base SQLite real de Mostral.
- **Netbooks:** Cristi y Kirchner comparten el cajón 1; Netbook2 usa el cajón 2.

Recorrido:
1. **Antes de la copia:** un turno, ventas en efectivo, una venta fiada y un abono.
2. **Copia:** `pg_dump -Fc` de ARCA y de DYS.
3. **Después de la copia:**
   - más ventas, otra fiada y otro abono;
   - un turno nuevo en el cajón 2;
   - un cambio de precio en DYS;
   - dos ventas que quedan pendientes por corte de red.
4. **Pérdida:** se borra el servidor con sus volúmenes.
5. **Restauración:** ambas copias en bases nuevas.
6. **Perfiles nuevos:** cada netbook recibe su base local en un perfil nuevo.
7. **Conciliación** con sesiones nuevas:
   - se comprueba que el reenvío por la API rechaza lo que ARCA no puede aceptar con esas sesiones;
   - cada netbook exporta su plan con `export_plan` y una persona lo importa en la consola de ARCA con `import-recovery`, declarando el fondo del turno que falta;
   - la cola normal recibe el recibo importado de las pendientes;
   - repetir la importación y el reenvío no agrega nada.

Todo se retira al final.

### Política

- **Respaldo central.** El respaldo de ARCA y DYS es `pg_dump -Fc`, el mismo que toma Duplicati. El dump de ARCA tardó 0,7 s.
- **No vaciar la cola local.** No borrar `mostral.sqlite3` ni sus colas. Las ventas y los abonos confirmados conservan su comando exacto y la hora de confirmación, y son la fuente para reconstruir lo posterior a la copia. Para respaldar la netbook, copiar el archivo con Mostral cerrado. Nunca restaurar una base de netbook más vieja sobre una más nueva.
- **Credenciales.**
  - El token de puesto sigue sirviendo si se emitió antes de la copia. Si se renovó después, hay que volver a emitirlo con `renew-station`.
  - Las sesiones de operador abiertas después de la copia quedan inválidas (HTTP 401) y hay que volver a iniciar sesión.
- **Conciliación.** Después de restaurar, en cada netbook (con Mostral cerrado):
  1. `export_plan(drafts, hora_de_la_copia)` arma un archivo `mostral-recovery/1` con lo que ARCA confirmó después de la copia y lo que nunca se llegó a enviar.
  2. En el servidor, una persona autorizada lo importa:
     ```sh
     docker compose exec -T arca python -m app.manage_mostral_pos import-recovery /dev/stdin        --by "Nombre de quien autoriza" --note "Copia del 9/12 03:00" --opening-cash TURNO=IMPORTE < plan.json
     ```
     El comando ensaya por defecto. Agregá `--apply` para guardar y revisá el
     JSON incluso si devuelve código 2. Repetí ambos planes para conciliar
     dependencias. Declarar el fondo sólo es necesario si tampoco queda el
     comando de apertura. Las ventas en revisión y las cuentas sin identidad
     comprobable se informan para decisión. No reconectes esas colas todavía.
  3. ARCA aplica cada operación con la identidad y la hora originales, sin exigir una sesión que la cubra, y guarda en `pos_recovery_imports` quién la importó, cuándo, el motivo y la hora de la copia.
  4. Una vez conciliadas todas las decisiones, la netbook vuelve a sincronizar con su sesión nueva: recibe el recibo importado de cada pendiente.

  Repetir la importación no duplica nada, y una operación con el mismo ID y otros datos se rechaza (comprobado).
  `build_plan` es el listado histórico de ventas y abonos confirmados. Usá `export_plan` para la recuperación completa.
- **Operaciones de caja.** Apertura, movimientos, arqueos y cierre no quedan guardados en la netbook después de confirmarse. Un turno abierto después de la copia se reabre con su mismo ID, una hora que cubre su primera venta y el fondo que declare la persona responsable. Los movimientos, arqueos y el cierre se vuelven a registrar a mano.

### Resultado medido

- **Recuperación completa** cuando el turno y la sesión del operador son anteriores a la copia:
  - 3 ventas y 1 abono recuperados, más 2 pendientes reenviados;
  - totales, abonos, saldo de Fiados y cantidad de operaciones iguales al origen;
  - 0 duplicados.
- **Tiempo:** servidor nuevo con ambas copias en 13,8 s; conciliación completa a los 16,5 s de la pérdida (réplica con pocos datos).
- **Con la importación de ARCA-71 (9/12/26):**
  - también se recuperan las 2 ventas ($1750) del turno abierto después de la copia y todo lo que se reenvía con sesiones nuevas;
  - quedan 10 ventas por $8150, 2 abonos por $1500, el saldo de Fiados, los 2 turnos y 14 operaciones sin duplicar, iguales al origen más las pendientes;
  - conciliación completa a los 22,4 s de la pérdida, contando tres importaciones por consola.
- **Antes de ARCA-71** el reenvío por la API dejaba fuera esas operaciones: exige que la hora de cada una sea posterior al inicio de la sesión, y ARCA registraba la apertura reconstruida con la hora en que la recibía.
- **DYS:** se pierden los cambios de catálogo posteriores a la copia.
