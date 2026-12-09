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

Desde la raíz del repositorio, ejecutá `python -m tests.techpaez_pos.installer` con `--installer` apuntando al paquete de `dist/piloto`, `--legacy` al directorio `app` extraído del instalador Mostrador Local 0.5.3 y `--previous` al `dist/Mostral` compilado con `-Version 0.99.0` desde `3fe0fc5`. Indicá también `--commit` con el SHA completo que contiene el código del candidato y `--work` con una carpeta local existente para las copias descartables.

El ensayo requiere una cuenta de Windows sin credenciales de ARCA. Los perfiles desechables carecen del certificado de DYS y el canal apunta a loopback. El ensayo prepara una firma Ed25519 efímera, entrega el manifiesto y la descarga desde memoria, ejecuta NSIS y Tk y compara los datos antes y después. El corte termina el proceso de NSIS después del reemplazo y antes de lanzar el candidato. La pausa para provocar el corte sólo se compila con `-Pilot`.
