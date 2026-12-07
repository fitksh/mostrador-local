# Mostral

<img src="mostrador/logo.png" alt="Mostral" width="340">

Buscador instalable para Windows. Consulta una copia local del catálogo de Dulce y Salado por nombre, presentación, PLU o código de barras. La búsqueda y las miniaturas guardadas funcionan sin red y con la Aura desconectada.

Este piloto corresponde a [MOST-2](https://lific.dulceysalado.ar/MOST/issues/MOST-2). La instalación en la netbook y la carga del catálogo completo se verifican en ese puesto.

## Uso

1. Instalá Mostral desde el instalador de Windows x64 y abrilo desde Inicio. La ventana se abre maximizada, con los botones de Windows para minimizar, restaurar y cerrar.
2. La aplicación abre la última copia válida y busca actualizaciones en segundo plano al iniciar y cada 10 minutos. También podés usar **Importar catálogo** con un JSON del mismo perfil. La barra inferior muestra la revisión activa y el estado de la sincronización.
3. Buscá por nombre, presentación, PLU o código de barras. La primera columna muestra la foto local junto a los datos de cada resultado. Usá `Ctrl+F` para volver a buscar y la flecha abajo para ir a los resultados. `Esc` limpia la consulta. Las fichas inactivas se identifican al buscarlas.
   Hacé clic en una foto para abrirla. Usá **Acercar**, **Alejar** o la rueda del mouse para cambiar el zoom y **Ajustar** para volver a ver la foto completa. La vista usa la foto guardada en el catálogo local y funciona sin conexión.
4. Usá **Guardar respaldo** y elegí un archivo nuevo. Para restaurarlo, cerrá la aplicación, guardá una copia del archivo vigente y colocá el respaldo como `%LOCALAPPDATA%\Mostral\datos\catalogo.sqlite3`. Volvé a abrir la app y comprobá la fecha y revisión.

Usá la misma cuenta de Windows al actualizar. Los puestos que ya tenían Mostrador Local conservan sus datos, canal y credenciales en el perfil existente. En esos puestos, usá `%LOCALAPPDATA%\Mostrador Local` para las rutas de datos de esta guía.

## Actualizar los productos y precios de la Aura

1. Guardá el cambio en Dulce y Salado. Si la ficha nueva se vende en la balanza, asociá su PLU en **Administración → Asociaciones de PLU**, perfil `aura-local`. La misma asociación sirve para las dos Aura.
2. En cada netbook, con la balanza libre, seleccioná `DATOS` por RS-232 y volvé a la pantalla de pesaje. Abrí **Balanza Aura…** en Mostral. Confirmá el puerto del adaptador y el número protocolar de equipo. En los puestos verificados se usaron COM4 y COM5, ambos con equipo 01. Mostral usa el Java y JDataGate de la instalación local de iTegra.
3. Elegí **Buscar diferencias**. Mostral consulta el catálogo vigente en la red local y lee la memoria completa de esa Aura. Compará los importes y los nombres de la vista previa. En **Para revisar** figuran fichas sin PLU o con datos incompatibles. El precio de un producto pesable vendido por 100 g se convierte a precio por kg.
4. Elegí las filas y pulsá **Aplicar cambios seleccionados**. Mostral vuelve a leer la Aura y conserva ese respaldo antes de enviar los cambios. Verificá el resultado de la relectura. Si se corta la conexión, volvé a **Buscar diferencias** para retomar las filas que faltan. Finalmente, volvé al modo de venta habitual y comprobá un PLU en el visor.

Mostral conserva las abreviaturas que encuentra en la primera lectura y programa el nombre cuando cambia en el catálogo. Los retiros de fichas que el programa ya reconoció se pueden seleccionar para revisión y aplicación. Si aparece un PLU sin correspondencia en la primera lectura, cotejalo con el responsable antes de retirarlo. Las lecturas, los respaldos y el registro de cambios están en `datos\balanzas` del perfil de Windows, junto al catálogo. Cada puesto verifica su propia balanza.

## Sincronizar el reloj de la balanza

Usá **Sincronizar fecha y hora de la balanza** si falla la tarea de inicio de Windows. Confirmá que la Aura esté libre y fuera de una venta, en la pantalla de pesaje y en modo `DATOS` por RS-232. Mostral ejecuta el comando local de Kretz una vez y muestra si la balanza confirmó el cambio.

En cada netbook, guardá `balanza-reloj.json` en la carpeta `datos` del perfil de Mostral, junto a `catalogo.sqlite3`. Indicá la ruta absoluta del proyecto Kretz con su `.venv`, el número de equipo del visor y el identificador de adaptador de ese puesto. Por ejemplo, para el equipo `01`:

```json
{
  "kretz_root": "C:/ruta/al/kretz-integration-poc",
  "device": 1,
  "adapter_id": "<identificador de 64 caracteres>"
}
```

Podés copiar el identificador del perfil registrado o consultarlo con `adapter-id --port` como indica el README de Kretz. El script detecta el COM actual del adaptador al sincronizar. Si Mostral informa un fallo, revisá el registro `logs/sync-clock-startup-private.log` en el proyecto Kretz y comprobá la hora de la balanza antes de volver a pulsar el botón.

## Preparar la sincronización en el puesto

1. Con la cuenta de Windows del mostrador, copiá la CA pública entregada por el administrador como `%LOCALAPPDATA%\Mostral\datos\mostrador-ca.crt`. Si la carpeta todavía no existe, abrí Mostral una vez para crearla. La aplicación comprueba la huella SHA-256 DER publicada en [MOST-DOC-4](https://lific.dulceysalado.ar/MOST/pages/15) y usa esa CA para validar el certificado del servidor LAN.
2. Abrí **Administrador de credenciales → Credenciales de Windows → Agregar una credencial genérica**. En **Dirección** poné `Dulce y Salado/Mostral/aura-local`, en **Usuario** el identificador del puesto (por ejemplo, `netbook-01`) y en **Contraseña** el token entregado por el canal privado, sin el prefijo `Bearer`.
3. Abrí Mostral conectado a la LAN del local. Comprobá que la barra inferior muestre **Catálogo sincronizado**. Si hay una copia `aura-local`, seguirá disponible durante la descarga o ante fallos. Para ensayar sin red, cerrá la aplicación, desconectá la LAN, volvé a abrir y verificá una búsqueda y una foto. Al reconectar, la siguiente consulta se hará en el intervalo habitual o al volver a abrir la aplicación.

### Pasar de la base de prueba a `aura-local`

1. Con el perfil `aura-dulce-y-salado` y acceso a la LAN, elegí **Preparar cambio a aura-local** y confirmá. Elegí un archivo de respaldo nuevo fuera de la carpeta de datos. Mostral verifica la integridad, la revisión y la cola del respaldo, y descarga el catálogo en un SQLite nuevo dentro de la carpeta de datos.
2. Copiá la ruta del archivo preparado que muestra el aviso. Cerrá todas las ventanas de Mostral. En la carpeta de datos, renombrá `catalogo.sqlite3` como `catalogo-prueba-archivado.sqlite3` (elegí otro nombre si existe). Renombrá el archivo preparado como `catalogo.sqlite3`.
3. Abrí Mostral y verificá la revisión, una búsqueda por código de barras y una foto. Probá también sin red. La base nueva inicia su propia cola. Para revertir el cambio, cerrá Mostral, archivá la base `aura-local` con otro nombre y copiá el respaldo verificado como `catalogo.sqlite3`.

## Etiquetas de góndola

Marcá la casilla de la última columna para incluir un producto en el lote. Con **Marcar resultados** podés incluir todos los productos activos con precio de la búsqueda actual. **Desmarcar resultados** excluye los marcados de esa búsqueda. Usá la barra espaciadora para cambiar la casilla de la fila seleccionada. Las marcas se conservan al cambiar de búsqueda.

En **Etiquetas**, **Buscar productos** consulta el catálogo por nombre, presentación, PLU o código de barras y permite agregar copias al lote. **Por imprimir** lista solo los productos con copias guardadas. Ahí podés ajustar cantidades o quitar un producto del lote. La primera importación queda como base y las siguientes agregan altas y cambios de nombre, unidad, precio o PLU, con las cantidades ya elegidas.

La vista previa, la impresión y los PNG usan la misma plantilla a 203 dpi. Elegí el ancho y el alto según el rollo, guardá las cantidades y elegí la conexión de la B3S_P en **Etiquetas**.

- **USB** requiere un cable de datos y el controlador de impresión de Windows. Mostral envía cada copia como un trabajo separado a la cola de Windows y muestra los números de trabajo.
- **Bluetooth** requiere emparejar antes una NIIMBOT B3S_P en Windows. Desconectá el cable y la sesión del celular. Con un rollo con huecos, Mostral envía y confirma una copia a la vez directamente con la impresora.

Usá **Imprimir etiquetas** para ambas conexiones. Comprobá la salida en papel antes de reenviar o desmarcar productos. El lote sigue disponible en Mostral después de imprimir.

**Exportar ZIP** guarda un PNG por ficha y un `lote.csv` con las copias y la revisión. Las pruebas físicas se registran en [MOST-4](https://lific.dulceysalado.ar/MOST/issues/MOST-4).

Al abrir una base de la versión 0.1.0 se crea `catalogo-antes-etiquetas.sqlite3` junto a la base antes de agregar la cola. Ese respaldo permite volver a abrir el catálogo en la versión anterior.

## Desarrollo y paquete Windows

Desde la raíz, con Python x64 que incluya Tk.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m mostrador
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Para generar el instalador se requiere [NSIS](https://nsis.sourceforge.io/Main_Page). PyInstaller se usa solo al empaquetar.

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller==6.22.3
.\packaging\build.ps1 -Python (Resolve-Path .\.venv\Scripts\python.exe).Path -MakeNsis (Get-Command makensis.exe).Source
```

El script deja el instalador y el ejecutable en `dist`. Para una actualización, pasá el nuevo número con `-Version`.

### Preparar un lanzamiento Windows

Para distribuir una versión, partí de un commit revisado con todo el código y creá una etiqueta estable `vMAJOR.MINOR.PATCH` sobre ese commit. Usá un checkout limpio de la etiqueta, Python 3.14.6 x64 y NSIS. Por ejemplo, para una versión futura `v0.6.0`:

```powershell
.\.venv\Scripts\python.exe -m pip install -r packaging/requirements.txt
.\.venv\Scripts\python.exe packaging/release.py --tag v0.6.0 --makensis (Get-Command makensis.exe).Source
```

La opción **validar** del flujo **Publicar Mostral** ejecuta el mismo paso en GitHub Actions. Se prueban y empaquetan los archivos del commit elegido y se entregan dos archivos en `dist/releases/v0.6.0/` y en el artefacto de la ejecución:

- El instalador Windows x64.
- `manifest.json` con versión, etiqueta, commit, plataforma, herramientas, tamaño y SHA-256 del instalador.

Antes de adjuntar ambos archivos a un borrador de GitHub Releases, cotejá el commit del manifiesto con la etiqueta, verificá la huella con `Get-FileHash -Algorithm SHA256` y probá el instalador en un perfil Windows de ensayo. El workflow deja los archivos listos para esa revisión. La huella permite detectar diferencias de contenido. La distribución automática requiere además autenticar el paquete mediante firma.

El instalador histórico [0.4.0](https://github.com/fitksh/mostrador-local/releases/tag/instalador-0.4.0) incluye sincronización de catálogo y acceso a credenciales de Windows. Su etiqueta `instalador-0.4.0` apunta a `a08db6d`, que carece de esos módulos. Para la compilación con manifiesto usá una etiqueta nueva sobre el código completo probado.

### Canal de actualización del programa

Desde la 0.5.8, Mostral trae el canal y su clave pública incorporados. Busca actualizaciones en segundo plano al abrir y vuelve a consultar durante la sesión. **Buscar actualización** consulta de inmediato. **Ver actualización** muestra la versión y las notas. **Más tarde** aplaza esa versión en el puesto. **Descargar** verifica el instalador antes de habilitar **Instalar y reiniciar**. Para incorporar un puesto anterior, instalá una vez la versión vigente desde GitHub Releases con la misma cuenta de Windows. Desde entonces recibe las próximas versiones dentro de Mostral.

Al confirmar, Mostral vuelve a verificar el instalador y guarda una copia comprobada del SQLite en `actualizaciones\respaldos`. El instalador espera el cierre y toma una copia del catálogo cerrado antes de que la versión nueva pueda migrarlo. Conserva el programa anterior en `app-anterior` y le da 30 segundos al nuevo para abrir el catálogo e iniciar el buscador. Si el arranque falla o agota la espera, el instalador repone el programa y el catálogo anteriores y vuelve a abrir Mostral. El resultado queda en `actualizacion.log`, junto a `app`. El piloto en las netbooks se sigue en [MOST-6](https://lific.dulceysalado.ar/MOST/issues/MOST-6).

#### Recuperar una instalación

Si la versión nueva abre con errores o el proceso se interrumpe, cerrá Mostral y verificá que el instalador haya terminado. Consultá `actualizacion.log` en la carpeta de instalación, por defecto `%LOCALAPPDATA%\Programs\Mostral`. Si hay una `app-anterior`, archivá `app` cuando exista y renombrá `app-anterior` a `app`. También podés reinstalar el instalador aprobado anterior. Abrí Mostral y verificá su versión, la búsqueda, las fotos y la cola.

Si la versión nueva cambió el esquema y la anterior no puede leerlo, con Mostral cerrado aplicá el procedimiento de restauración de **Uso** con el respaldo de `actualizaciones\respaldos` guardado antes del cambio. Conservá el archivo activo para recuperar movimientos posteriores al respaldo.

Se usa NSIS para mantener la instalación por usuario. El [canal de producción](https://fitksh.github.io/mostrador-local/estable/latest.json) sirve el instalador y su índice firmado por HTTPS. La aplicación usa la clave pública Ed25519 incorporada y verifica la firma, la versión estable, Windows x64, el tamaño y SHA-256. El [canal anterior](https://fitksh.github.io/mostrador-local/latest.json) ofrece la 0.5.7 a los puestos que todavía usan esa configuración.

### Publicar desde GitHub Actions

1. Integrá los cambios a `main`. Abrí [Publicar Mostral](https://github.com/fitksh/mostrador-local/actions/workflows/publicar-mostral.yml) y elegí **Run workflow** en `main`. Ingresá la versión con el formato `v0.5.8` y las notas. **validar** genera o verifica el paquete para revisarlo. **publicar** también lo distribuye a las netbooks.
2. Para **publicar**, un revisor del entorno `mostral-produccion` aprueba el paquete en la ejecución. GitHub fija la etiqueta al commit utilizado para compilar. Si esa versión ya está publicada, se verifica y reutiliza su instalador. El flujo firma con `MOSTRAL_SIGNING_KEY`, actualiza `canal-actualizaciones` y comprueba que el índice y el EXE estén disponibles en GitHub Pages.
3. En Mostral, abrí **Buscar actualización → Ver actualización → Descargar → Instalar y reiniciar**. Registrá el resultado del piloto en [MOST-6](https://lific.dulceysalado.ar/MOST/issues/MOST-6).

El entorno `mostral-produccion` admite solo `main`. `MOSTRAL_SIGNING_KEY` guarda la clave privada Ed25519 en el entorno protegido de GitHub. El trabajo de firma comprueba que corresponda a la clave pública incorporada. **redesplegar** vuelve a servir la copia de la rama del canal cuando coincide con el índice público.

### Probar un canal independiente

#### Preparar un ensayo o un lanzamiento aprobado

1. Para un ensayo independiente, generá una clave privada protegida y guardala fuera del repositorio en una carpeta con acceso restringido.

   ```powershell
   python -m mostrador.release_signing keygen --key 'C:\Publicacion\mostrador-ed25519.pem'
   ```

2. Por cada lanzamiento aprobado, probá el instalador generado desde la etiqueta y firmá el manifiesto junto con una nota breve en UTF-8.

   ```powershell
   python -m mostrador.release_signing sign --key 'C:\Publicacion\mostrador-ed25519.pem' --manifest .\dist\releases\v0.6.0\manifest.json --notes 'C:\Publicacion\notas.txt'
   ```

3. En el servidor HTTPS de ensayo, colocá `latest.json` en la raíz del canal y el EXE en la carpeta de su etiqueta. Usá el nombre exacto del instalador declarado en el manifiesto firmado.
4. En un perfil Windows de ensayo, creá `%LOCALAPPDATA%\Mostral\actualizaciones\canal.json`. Usá la URL del directorio de distribución y la clave pública hexadecimal que devolvió el comando `keygen`.

   ```json
   {
     "url": "https://actualizaciones.ejemplo.test/mostral/",
     "public_key": "<clave pública hexadecimal de 64 caracteres>"
   }
   ```

   Si el servidor usa una CA privada, colocá su certificado público confiable en `actualizaciones\canal-ca.crt`. En ausencia de ese archivo se usan las CA del sistema. Conservá la verificación TLS y entregá la clave pública y la CA por un medio de confianza del administrador. Mantené independientes los archivos y las credenciales de sincronización del catálogo.
5. Abrí una versión inferior en el perfil de ensayo y probá disponibilidad, aplazamiento, búsqueda manual, descarga y búsqueda de catálogo sin red. El último índice válido se vuelve a verificar al leerlo del disco y puede reutilizarse durante una hora. La búsqueda manual consulta el servidor. Los instaladores verificados quedan en `actualizaciones\preparadas`, fuera de la carpeta `datos`.

## Archivo de intercambio

El exportador debe producir una instantánea completa y revisada para un perfil. `make_snapshot(profile, generated_at, products)` en `mostrador/catalog.py` calcula la revisión SHA-256 sobre esquema, perfil y fichas, ordenadas por ID. La fecha lleva zona horaria. Las fichas incluyen `id` de Django, `name`, `presentation`, `sale_unit`, `price_ars`, `barcode`, `plu`, `active` y `category_active`. Un `null` en `price_ars` indica precio pendiente. `plu` puede ser `null` y debe ser único dentro del perfil si está asignado. `thumbnail_png` es opcional y acepta un PNG base64 de hasta 320 × 320 píxeles y 96 KiB.

El importador valida recuento, huella y fichas antes de guardar. Una revisión idéntica conserva la copia actual. Para actualizarla se requiere una revisión posterior del mismo perfil. Si la importación se interrumpe, SQLite conserva la última revisión válida. Guardá catálogos y datos operativos fuera del repositorio.
