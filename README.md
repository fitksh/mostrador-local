# Mostral

<img src="mostrador/logo.png" alt="Mostral" width="340">

Punto de venta instalable para Windows. Muestra el catálogo de Dulce y Salado con foto, rubros y precio, arma el pedido con lector, balanza o un clic, y cobra en efectivo, electrónico o fiado contra ARCA DyS. La búsqueda y las fotos guardadas funcionan sin red.

Este piloto corresponde a [MOST-2](https://lific.dulceysalado.ar/MOST/issues/MOST-2). La instalación en la netbook y la carga del catálogo completo se verifican en ese puesto.

## Uso

1. Instalá Mostral desde el instalador de Windows x64 y abrilo desde Inicio. La ventana se abre maximizada, con los botones de Windows para minimizar, restaurar y cerrar.
2. Mostral abre la última copia válida y consulta el catálogo de venta al iniciar, cada 10 minutos y al pulsar **Actualizar catálogo**. Para trabajar sin red también podés usar **Importar catálogo** con un JSON completo. La barra inferior muestra el esquema, la revisión y la fecha del catálogo. Advierte si falla la consulta o han pasado 24 horas desde la última validación o actualización.
3. Buscá por nombre, presentación, código interno o código de barras. Los códigos de barras conservan los ceros iniciales. El PLU de la balanza ya no se usa para buscar ni se muestra. La búsqueda muestra las fichas inactivas con su estado. **Precio pendiente** indica que la ficha carece de un precio apto para venta automática. Usá `Ctrl+F` para volver a buscar y la flecha abajo para ir a los resultados. `Esc` limpia la consulta.
   Hacé clic en una foto para abrirla. Usá **Acercar**, **Alejar** o la rueda del mouse para cambiar el zoom y **Ajustar** para volver a ver la foto completa. La vista usa la foto guardada en el catálogo local y funciona sin conexión.
4. Usá **Guardar respaldo** y elegí un archivo nuevo. Para recuperar las fichas, los precios y las fotos, elegí **Restaurar catálogo** y seleccioná un respaldo de una revisión compatible. Mostral actualiza las tablas del catálogo y conserva la cola de etiquetas y los datos operativos actuales. Comprobá la fecha y revisión en la barra inferior.

Usá la misma cuenta de Windows al actualizar. Los puestos que ya tenían Mostrador Local conservan sus datos, canal y credenciales en el perfil existente. En esos puestos, usá `%LOCALAPPDATA%\Mostrador Local` para las rutas de datos de esta guía.

Los precios sincronizados se usan en la pantalla de venta y en las etiquetas. Las etiquetas ya no imprimen el PLU. Mostral retiró la programación de la Aura. Si un puesto conserva volcados o registros de la prueba anterior, archivá `datos\balanzas` como evidencia. [Historial de la prueba con la Aura](https://lific.dulceysalado.ar/MOST/issues/MOST-3)

## Copias operativas y recuperación

Mostral guarda una copia de la base operativa del puesto en ArcaDyS cuando
hay cambios y pasaron cinco minutos desde la última copia, y al salir si
hay cambios. Mirá la hora en la barra de avisos. Si pasan más de 30 minutos
con cambios sin copiar, revisá la red y la configuración del puesto.
Si ArcaDyS no admite copias, actualizalo. La venta habitual sigue disponible.

1. En ArcaDyS, con cuenta administradora, abrí **Caja Mostral → Estado de los puestos → Copias operativas**.
   Descargá la copia más reciente de ese puesto. Protegé el archivo `.mostral` porque contiene datos personales.
2. En Mostral elegí **Más → Restaurar copia operativa** y volvé a abrir el programa.
   Si falta la base o está dañada, el asistente aparece al iniciar. Conservá el marcador
   `datos/operativa.existe`. Empezar de nuevo deja fuera de uso los pedidos locales anteriores.
3. Seleccioná la copia. Mostral verifica integridad, esquema y puesto antes del reemplazo.
   Conserva los archivos anteriores en una carpeta `operativa-anterior-…` dentro de datos.
4. Conectate a ArcaDyS actualizado e ingresá con el operador original para verificar
   la numeración del turno y consultar pendientes. Revisá los pedidos, el historial
   central y los cobros posteriores a la copia antes de continuar. No vuelvas a
   cobrar, facturar ni cargar una venta para resolver una diferencia. Los cambios
   que nunca salieron de la netbook sólo pueden recuperarse desde el archivo local.

## Preparar la sincronización del catálogo en el puesto

1. Con la cuenta de Windows del mostrador, copiá la CA pública entregada por el administrador como `%LOCALAPPDATA%\Mostral\datos\mostrador-ca.crt`. Si la carpeta todavía no existe, abrí Mostral una vez para crearla. La aplicación comprueba la huella SHA-256 DER publicada en [MOST-DOC-4](https://lific.dulceysalado.ar/MOST/pages/15) y usa esa CA para validar el certificado del servidor LAN.
2. Abrí **Administrador de credenciales → Credenciales de Windows → Agregar una credencial genérica**. En **Dirección** poné `Dulce y Salado/Mostral/aura-local`, en **Usuario** el identificador del puesto (por ejemplo, `netbook-01`) y en **Contraseña** el token entregado por el canal privado, sin el prefijo `Bearer`.
3. Abrí Mostral conectado a la LAN del local. Comprobá que la barra inferior muestre **Catálogo de venta v2** y la hora de confirmación. Los perfiles `aura-local` pasan a v2 al recibir una instantánea válida. La migración guarda `datos\catalogo-antes-catalogo-venta.sqlite3` antes de modificar la base y conserva la cola del puesto. Si la red falla, Mostral sigue mostrando la última copia válida con sus fotos. Al volver la conexión podés pulsar **Actualizar catálogo**.

### Pasar de la base de prueba al catálogo de venta

Con el perfil `aura-dulce-y-salado`, elegí **Pasar a catálogo de venta** y guardá un respaldo nuevo. Mostral guarda el catálogo de prueba junto con su cola en el respaldo verificado y activa el catálogo de venta en el mismo puesto. El catálogo de venta inicia su propia cola. Para consultar el respaldo de prueba, usá un perfil de Windows aislado.

## Conectar un puesto a ARCA DyS

1. El administrador de ARCA DyS da de alta el puesto, aprovisiona a los operadores y asigna el cajón. Pedile el nombre, la dirección HTTPS privada y el token del puesto. Si usan una CA privada fuera del almacén de confianza de Windows, copiá su certificado público como %LOCALAPPDATA%\Mostral\arca-dys-ca.crt en la carpeta del perfil activo.
2. Desde la cuenta de Windows del puesto, abrí **Sesión ARCA… → Configurar puesto…** e ingresá esos datos. Mostral guarda el token y la dirección juntos en **Administrador de credenciales → Credenciales de Windows** bajo Dulce y Salado/Mostral/arca-dys/puesto, separado de la credencial DYS.
3. Elegí **Ingresar operador…** y usá el usuario y la contraseña asignados en ARCA DyS. Si el cajón del puesto tiene un turno abierto, la sesión lo usa sola, tanto si se abrió en este puesto como en otro que comparte el cajón. La contraseña y el token de la sesión se usan en memoria. Al abrir Mostral de nuevo, ingresá el operador. **Cerrar sesión** pide a ARCA revocar la sesión.
4. Las filas **DYS** y **ARCA DyS** muestran por separado el resultado y la hora de revisión de cada servicio privado. Podés buscar en la última copia del catálogo durante una caída. Mostral revisa ARCA cada 30 segundos. Para revisar de inmediato, usá **Revisar ARCA**. Si la sesión vence o ARCA rechaza la credencial, ingresá otra vez con un operador habilitado. Para renovar el token del puesto, volvé a **Configurar puesto…**.

El origen privado de ARCA debe servir /health y /api/mostral/pos/v1/session. Mostral usa el turno abierto que ARCA devuelve para el cajón asignado; al abrir uno en **Caja → Abrir turno** queda en uso sin otro paso. Para abrir caja seguí la operatoria vigente. [Contrato de acceso de ARCA DyS](https://github.com/paezagustin/arca_dys/blob/20fd5ade9c097c2ba9d01c032e9d818bec74246b/docs/MOSTRAL_POS_ACCESO.md)

## Consultar Fiados

Con una sesión vigente y permiso de consulta, **Fiados…** y **Elegir cuenta…** muestran las cuentas ordenadas por nombre. Escribí parte del nombre, alias o celular para filtrar. Verificá la identidad si hay homónimos. Abrí la cuenta para ver el saldo provisorio. El historial requiere conexión.

Mostral actualiza la copia del puesto cada tres minutos y al abrir la lista. La hora indica la antigüedad de los saldos copiados. El saldo provisorio suma la parte fiada de las compras pendientes y descuenta los abonos locales. No incluye operaciones de otros puestos pendientes de sincronizar. Si se pierde un recibo, se conserva la base anterior de esa cuenta hasta confirmar el resultado.

Sin conexión, **Nueva persona…** guarda el alta con un UUID. Podés elegir la cuenta en el momento. Cuando vuelve la conexión, el puesto envía primero el alta y usa el número asignado por ARCA en los movimientos. Un celular repetido se señala en la web para revisar.

**Nueva persona…** requiere permiso de alta. En línea, si ARCA encuentra una coincidencia, revisá la identidad en Fiados web. Para un alta sin respuesta, **Reintentar alta** reenvía el mismo comando mientras siga abierta la aplicación y vuelvas a usar el mismo puesto y operador. Si ya la cerraste, buscá a la persona antes de iniciar un alta.

## Pantalla de venta

Mostral abre directamente la pantalla de venta, en tres columnas:

- **Rubros** a la izquierda: un clic filtra la grilla. **Todos los productos** la vuelve a mostrar completa.
- **Productos** en el centro: tarjetas con foto, nombre, precio y unidad. Un clic agrega el producto al pedido. El ícono ⤢ abre la foto ampliada y el clic derecho ofrece ver foto, asignar una tecla favorita o avisar un faltante. Las fichas por peso llevan la marca **Por peso**.
- **Pedido** a la derecha: cada línea muestra la foto chica, el precio unitario, los botones − y + para la cantidad y el tacho para quitarla. Debajo están el total, **Cobrar · F4**, **Pausar pedido** y **Cancelar pedido…**. **Pausados** y **↶ Deshacer** quedan en el encabezado del pedido.

Con el foco en el buscador, escaneá un código de barras con un lector configurado como teclado y sufijo Enter. También podés escribir el código interno y pulsar Enter. Si la búsqueda deja un solo producto, Enter lo agrega. La flecha abajo pasa a la grilla, las flechas recorren las tarjetas y Enter agrega la elegida. Cualquier letra que escribas en la grilla vuelve al buscador. `F2` o `Ctrl+F` devuelven el foco al buscador y `Esc` lo limpia.

Cada alta toma una copia de la ficha, el rubro, el precio, la base y la revisión del catálogo. Si volvés a cargar la misma ficha vendida por unidad de la misma revisión, suma una unidad. Con una línea elegida, `+` y `-` cambian la cantidad, un clic en el número permite escribirla y Supr la quita. `Ctrl+Z` deshace el último cambio.

La barra superior muestra el estado del catálogo, la conexión con ARCA y las ventas sin enviar. Un clic en cada indicador abre su detalle. **Fiados**, **Historial** y **Caja** están a la derecha y el resto de las funciones en **☰ Más**: venta rápida, pedidos pausados, pagos y facturas, envío de ventas, sesión de ARCA, altas y faltantes, etiquetas y catálogo (actualizar, importar, respaldar y restaurar).

Con clic derecho sobre un producto, asignalo a una tecla entre `F5` y `F8`. **★ Favoritos** lista las asignaciones y permite quitarlas. Mostral conserva las asignaciones en el perfil de Windows y revisa la ficha vigente al usar el atajo.

Con `F3` se abre **Venta rápida** en el panel del pedido. Elegí un rubro activo, ingresá un importe mayor que cero y, si hace falta, una descripción. Podés usar coma o punto decimal y hasta dos decimales, sin separador de miles. Mostral agrega el importe al carrito sin crear una ficha de catálogo. Cada renglón se redondea al peso entero, mitad hacia arriba, y el total suma esos importes. Las pesadas también se cobran al peso más cercano. Mostral muestra todos los importes en pesos enteros, sin ",00", y rechaza una pesada que no llega a $1.

### Pausar y recuperar pedidos

**Pausar** guarda el pedido actual y deja el carrito listo para otro cliente. En **Pedidos pausados** podés identificar cada pedido por su número, primer renglón, hora e importe. Si ya hay otro pedido con renglones, **Pausar actual y recuperar** guarda ese pedido y recupera el seleccionado en una sola operación.

Mostral guarda cada cambio de renglones al momento y recupera el pedido en curso al volver a abrir el carrito, incluso después de un cierre inesperado. Conserva el número, las cantidades, los pesos y los precios acordados aunque se actualice o se reponga el catálogo. `Ctrl+Z` permite deshacer cambios del pedido abierto hasta que lo pauses, cambies de pedido o cierres Mostral. **Cancelar pedido** pide confirmación y descarta el borrador activo o el seleccionado en la lista. Los borradores no generan ventas ni movimientos de caja.

Los pedidos del puesto se guardan en `datos\operativa.sqlite3`, junto a `datos\catalogo.sqlite3` dentro del perfil de Windows de Mostral. **Guardar respaldo** y **Restaurar catálogo** operan sobre el catálogo. Para copiar la base de pedidos, cerrá Mostral y respaldá también `operativa.sqlite3`.

### Cobrar y guardar una venta local

Con un operador habilitado para vender y un turno abierto en el cajón del puesto, abrí **Cobrar · F4** desde el carrito. Para efectivo, escribí lo que te entregaron. Mostral muestra el saldo y el vuelto y habilita **Guardar venta** cuando el total está cubierto.

Para transferencia, débito, crédito o Mercado Pago, elegí el medio, ingresá el importe y pulsá **Registrar intento**. Comprobá la acreditación en el medio de pago y copiá la referencia completa para confirmarla en el puesto. Podés combinar pagos electrónicos acreditados y efectivo. Si comprobaste que el pago no se acreditó, usá **Descartar intento**. Un intento pendiente se conserva al reabrir Mostral y bloquea el guardado de la venta hasta su resolución. Podés pausar el pedido y volver al cobro en el mismo turno. Mientras el pedido conserve pagos electrónicos, sus renglones y su cancelación quedan protegidos.

Si el puesto tiene QR habilitado, elegí **Mercado Pago**. Para combinarlo con efectivo, cargá primero lo que te entregaron. Dejá el monto del QR en blanco para cobrar lo que falta o escribí un importe menor. Pulsá **Cobrar con QR** y pedile al cliente que escanee el QR del mostrador. Cuando se confirme el pago, revisá el saldo y pulsá **Guardar venta**.

Si el cliente cambia de medio, pulsá **Cancelar QR** y esperá el resultado. El pago puede acreditarse mientras cancelás. Si se corta la conexión o cerrás la ventana, volvé a **Cobrar** en el mismo pedido. Mostral retoma el QR. Si figura en revisión o sin conexión, podés anotar el número de operación para revisarlo. El pedido sigue pendiente hasta que ArcaDyS confirme el resultado. No vuelvas a cobrarlo.

Al cobrar con efectivo o medios electrónicos, **Guardar venta** registra el importe, los renglones, los pagos, el turno y el envío pendiente en `operativa.sqlite3`. El pedido se retira en esa misma transacción y su número se conserva en la venta.

### Comprar fiado y cobrar deuda

- En **Cobrar**, usá **Fiado → Elegir cuenta**. Verificá el número de cuenta y, si hay homónimos, el alias o el celular. Ingresá la parte fiada en pesos enteros. Podés combinarla con efectivo y pagos electrónicos acreditados. Antes de confirmar, Mostral muestra el saldo consultado y el proyectado. Si la cuenta cambia durante la confirmación, revisá el nuevo saldo y confirmá otra vez.
- Para cobrar una deuda, abrí la cuenta desde **Fiados** y elegí **Cobrar deuda**. Podés cobrar un abono parcial o todo el saldo, en efectivo, por medio electrónico acreditado o con ambos. ARCA refresca el saldo y registra el ingreso como cobranza.
- Ambas operaciones requieren una sesión vigente, permisos y un turno abierto. Las ventas sin conexión requieren además la autorización local vigente y catálogo de venta. Los fiados y abonos iniciados sin red se envían automáticamente al reconectar con el mismo operador y puesto. Consultá **Envío de ventas** para ver sus IDs. Si se corta la conexión al enviar, el puesto guarda el UUID y bloquea volver a cobrar esa operación desde cero. Al reconectar, ingresá con el puesto y operador de origen y usá **Consultar resultado** en el carrito o **Consultar abono pendiente** en Fiados. Mostral busca el recibo central. Si aún falta, respeta la espera de reintento y conserva el comando y el UUID originales. Si ARCA rechaza el comando porque quedó fuera de la sesión original, revisá el aviso y el saldo antes de confirmar nuevamente.

### Pagar a proveedores y corregir pagos

- En **Caja → Pago a proveedor** registrás el pago con el turno abierto. Para un gasto sin proveedor, marcá **Gasto del local (sin proveedor)**.
- **Pagos: corregir o anular…** muestra los pagos de todos los turnos y puestos, del más nuevo al más viejo. Cualquier operador puede corregir o anular cualquiera, sin límite de tiempo y aunque no haya un turno abierto. **Ver más antiguos** trae los anteriores.
- Si la caja de ese pago ya cerró, cambia el egreso en Gestión y el arqueo queda como se confirmó.
- Sin conexión se ven sólo los pagos del turno. Las correcciones quedan guardadas y se envían al reconectar con el mismo puesto y operador. El efectivo esperado se actualiza cuando ArcaDyS las confirma.

### Enviar ventas y trabajar sin conexión

- **Envío de ventas** muestra la cola del puesto, la última confirmación de ARCA y las operaciones para revisar. Mostral envía automáticamente al ingresar con el mismo puesto y operador que realizó la venta. Si se pierde una respuesta, consulta ese ID y verifica el contenido guardado por ARCA. Si hace falta reenviar, conserva el mismo ID, mensaje y cobro. Una venta para revisar conserva su ID y su detalle local para conciliarla.
- Si falla la LAN durante una sesión, podés guardar efectivo con un turno elegido y la autorización de efectivo vigente que ARCA entregó. El puesto usa su último catálogo de venta válido. Registrar o resolver pagos electrónicos requiere una comprobación de sesión por red y la referencia de una acreditación comprobada. ARCA valida el cobro electrónico al recibir la venta. Sin conexión podés combinar un fiado con efectivo y cobrar abonos en efectivo.
- Después de reiniciar, ingresá con el mismo operador para reanudar el envío. Las ventas en efectivo con autorización de origen requieren el soporte de MOST-20 en ARCA. Se conservan el turno, la hora y la revisión de la venta. Si ARCA informa un conflicto, un turno cerrado o una autorización inválida, revisá la operación por su ID antes de hacer otro cobro.
- Para incluir la cola en el respaldo, cerrá Mostral y copiá también `datos\operativa.sqlite3`. Para comprobar ese respaldo, abrilo en un perfil aislado. El respaldo del catálogo se guarda por separado.

### Vender por peso con Aura

En el perfil del puesto, guardá `balanza.json` junto a `catalogo.sqlite3`, en `%LOCALAPPDATA%\Mostral\datos` o en el perfil anterior que indica esta guía. Escribí `{"puerto":"COM5"}` con el puerto de ese puesto y reiniciá Mostral. En la Aura seleccioná **P_PESO** por RS-232 con la pantalla normal. Hacé la tara en la balanza. Mostral consulta el peso neto a 9600 baudios, 8N2, con el comando de lectura `P`. [KRETZ-DOC-2](https://lific.dulceysalado.ar/KRETZ/pages/5)

Si el puerto indicado no existe, la tarjeta **Balanza** muestra los puertos COM que detecta Windows con su descripción; poné en `balanza.json` el que corresponde al adaptador de la Aura y reiniciá Mostral. Si la balanza deja de contestar, Mostral reabre el puerto solo después de cinco lecturas fallidas seguidas, sin desenchufar el cable.

Buscá o escaneá la ficha a granel. **Balanza** muestra el peso, el precio por kg o por 100 g, el importe y el estado de la lectura. Con **Buscar** vacío, pulsá Enter cuando indique **Peso estable**. Mostral exige tres lecturas iguales consecutivas y una última lectura de hasta 750 ms. Retirá el producto y esperá **Plato en cero** para habilitar otra pesada, incluso del mismo peso. Para corregir una pesada, quitá el renglón, descargá la balanza y volvé a pesar. Escape cancela la selección para pesar. Los paquetes cerrados configurados por unidad se agregan con el escaneo habitual.

En un perfil de prueba de TechPaez, usá `{"modo":"simulador"}` en `balanza.json`. Elegí el escenario en **Balanza · simulador** y volvé a **Buscar** con `Ctrl+F` para capturar con Enter. El simulador ofrece cero, 300 g, 2 kg, movimiento, trama incompleta, falta de respuesta y desconexión.

### Imprimir un ticket térmico (opcional)

Cada puesto puede tener su propia impresora térmica ESC/POS de 58 u 80 mm. El ticket es un detalle comercial, no una factura, y sólo se imprime cuando se pide: en **Historial**, buscá la venta por su número, abrila y elegí **Ticket…**. La ventana muestra la vista previa con el ancho real. Las copias siguientes salen marcadas como reimpresión. El detalle para WhatsApp sigue disponible igual que antes. El ticket no usa la NIIMBOT ni la Aura.

En el perfil del puesto, guardá `ticket.json` junto a `balanza.json`, en `%LOCALAPPDATA%\Mostral\datos`:

```json
{"activo": true, "impresora": "POS-58", "ancho": 32, "codigo": "cp858", "corte": true}
```

- **`impresora`:** el nombre de la cola de Windows. Tiene que aceptar datos RAW: controlador del fabricante o "Generic / Text Only".
- **`ancho`:** 32 caracteres para 58 mm, 48 para 80 mm, o 42 si la impresora usa la fuente chica.
- **`codigo`:** la tabla de caracteres de la impresora (`cp858`, `cp850` o `cp437`). Lo que la tabla no tenga sale sin acento.
- **`corte`:** `false` si la impresora no tiene cortador.

Sin el archivo, o con `"activo": false`, Mostral cobra igual y el botón queda sin impresora.

**Errores.** Mostral revisa el estado de la cola antes de enviar. Si el trabajo se traba, solicita retirarlo. Si Windows aún tiene un trabajo pendiente de esa venta, Mostral evita enviarlo de nuevo y muestra un aviso. Podés seguir cobrando mientras se imprime o mientras revisás la cola.

Para ensayar en TechPaez sin impresora, usá `"impresora": "archivo:C:/ruta/tickets"`. Cada ticket queda como un archivo `.bin` con los bytes ESC/POS. Para simular que falta papel, creá un archivo `SIN-PAPEL` en esa carpeta.

## Etiquetas de góndola

Para el catálogo de venta, elegí un solo puesto de góndola por local. En ese perfil guardá `{"encargado":true}` en `etiquetas.json`, junto a la carpeta `datos` de `%LOCALAPPDATA%\Mostral` (o `%LOCALAPPDATA%\Mostrador Local` si usa el perfil anterior). Reiniciá Mostral. Los puestos sin ese archivo válido actualizan y usan los mismos precios. La preparación y el envío de etiquetas quedan en el puesto elegido. Si cambiás de encargado, resolvé el lote del puesto anterior y quitá su archivo antes de habilitar el nuevo.

El catálogo de venta se verifica al abrir Mostral, cada diez minutos y con **Actualizar catálogo**. La revisión confirmada cambia el precio de los renglones que se agregan desde entonces. Las ventas cerradas y los renglones guardados en pedidos abiertos o pausados conservan el precio acordado. Con una sesión de venta en ARCA, Mostral informa la revisión instalada y los pendientes de ventas y etiquetas. Si falla DYS, Mostral mantiene la copia local y muestra el estado de la conexión.

Marcá la casilla de la última columna para incluir un producto en el lote. Con **Marcar resultados** podés incluir todos los productos activos con precio de la búsqueda actual. **Desmarcar resultados** excluye los marcados de esa búsqueda. Usá la barra espaciadora para cambiar la casilla de la fila seleccionada. Las marcas se conservan al cambiar de búsqueda.

En **Etiquetas**, **Buscar productos** consulta el catálogo por nombre, presentación o código de barras y permite agregar copias al lote. **Por imprimir** lista solo los productos con copias guardadas. Ahí podés ajustar cantidades o quitar un producto del lote. La primera importación queda como base y las siguientes agregan altas y cambios de nombre, unidad, precio o PLU, con las cantidades ya elegidas.

La vista previa, la impresión y los PNG usan la misma plantilla a 203 dpi. Elegí el ancho y el alto según el rollo, guardá las cantidades y elegí la conexión de la B3S_P en **Etiquetas**.

- **USB** requiere un cable de datos y el controlador de impresión de Windows. Mostral envía cada copia como un trabajo separado a la cola de Windows y muestra los números de trabajo.
- **Bluetooth** requiere emparejar antes una NIIMBOT B3S_P en Windows. Desconectá el cable y la sesión del celular. Con un rollo con huecos, Mostral envía y confirma una copia a la vez directamente con la impresora.

Usá **Imprimir etiquetas** para ambas conexiones. Mostral descuenta cada copia apenas Windows despacha el trabajo por USB o la impresora la confirma por Bluetooth, y las fichas completas salen de **Por imprimir**. Si la impresora devuelve un error, sólo el producto que se estaba enviando queda marcado **Revisar** con las copias sin confirmar, y los productos siguientes vuelven al lote con sus cantidades. Si Mostral se cierra durante el envío, los productos sin terminar quedan en **Revisar** con las copias que faltaban. Seleccioná cada uno y comprobá en el rollo qué salió antes de habilitar las copias faltantes. Para una reimpresión intencional, agregá la ficha al lote otra vez.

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

Al confirmar, Mostral vuelve a verificar el instalador y guarda una copia comprobada del catálogo en `actualizaciones\respaldos`. El instalador espera a que cierre Mostral. Antes de actualizar una instalación existente, guarda el catálogo y la base operativa cerrados en `actualizacion-pendiente` y conserva ahí la carpeta anterior del programa. La versión nueva tiene 30 segundos para abrir ambas bases y preparar el buscador. El instalador confirma el cambio antes de que se habiliten la atención y las tareas en segundo plano. Si el arranque falla, repone el programa y las bases y vuelve a abrir la versión anterior. Consultá `actualizacion.log`, junto a `app`.

La instalación usa el perfil de la misma cuenta de Windows. Si `%LOCALAPPDATA%\Mostrador Local\datos` contiene `catalogo.sqlite3` u `operativa.sqlite3`, el puesto sigue usando `%LOCALAPPDATA%\Mostrador Local`. Los demás usan `%LOCALAPPDATA%\Mostral`. En ese perfil se conservan la configuración del puesto, las ventas pendientes y los pedidos en `operativa.sqlite3`, y el catálogo y las etiquetas en `catalogo.sqlite3`. Mostral conserva el PLU en la base sólo como dato histórico. La conexión con la Aura se limita a leer el peso neto en P_PESO.

#### Recuperar una instalación

Si el proceso se interrumpe, cerrá Mostral y verificá que el instalador haya terminado. Buscá la carpeta de instalación con las propiedades del acceso directo. Por defecto está en `%LOCALAPPDATA%\Programs\Mostral`. Si existe `actualizacion-pendiente`, ejecutá con la misma cuenta el mismo instalador verificado, con `/MOSTRADOR-RECOVER` y la ruta de instalación al final. En PowerShell, reemplazá las dos rutas del ejemplo por las de tu puesto.

```powershell
Start-Process -FilePath 'C:\descargas\Mostral-version-windows-x64.exe' `
  -ArgumentList '/MOSTRADOR-RECOVER /D=C:\ruta a la instalación' -Wait -PassThru
```

El comando repone el programa y las bases guardadas y puede repetirse si se interrumpe. Revisá `actualizacion.log` y abrí Mostral. Comprobá la versión, la búsqueda, la cola de ventas y las etiquetas. Si sigue existiendo `actualizacion-pendiente`, conservá esa carpeta y las bases activas para continuar la recuperación.

Una actualización confirmada conserva el binario anterior en `actualizacion-confirmada\anterior`. Instaladores previos podían guardarlo en `app-anterior`. Para volver después de usar la versión nueva, cerrá Mostral y copiá el perfil completo y ambos binarios. Comprobá en una copia aislada que la versión anterior abre las dos bases vigentes y sus pendientes. Si es compatible, archivá la carpeta `app` del puesto y copiá el binario anterior completo como `app`, conservando ambas bases vigentes. Si el esquema es incompatible, conservá las bases vigentes y coordiná la conciliación antes de restaurar cualquier copia previa. Un respaldo anterior al cambio carece de las ventas y etiquetas ingresadas después.
Si falla la consulta, la descarga o el instalador no llega a tomar el control, consultá `actualizaciones\actualizacion.log` en el perfil de datos, por defecto `%LOCALAPPDATA%\Mostral` o `%LOCALAPPDATA%\Mostrador Local` en instalaciones con el perfil anterior. Cada consulta al canal deja una línea con la versión instalada y el resultado: al día, versión disponible o el motivo del fallo. Las consultas que reutilizan el índice guardado de la última hora no se registran.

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

Mostral lee `/api/internal/mostrador/v2/catalog/` con la CA y la credencial del puesto. La revisión SHA-256 del contrato de DYS cubre el esquema y las fichas ordenadas por ID. Cada ficha incluye un ID estable, código interno, estado, visibilidad web, modalidad, unidad base del precio y referencias opcionales de PLU. Un `null` en `price_ars` indica precio pendiente. Para las etiquetas con varios PLU, Mostral toma la primera referencia en orden numérico.

El importador valida recuento, huella y fichas antes de escribir. En la sincronización valida también el ETag. Los siguientes cambios se aplican en una transacción SQLite. Las importaciones manuales v1 siguen disponibles para las copias antiguas del mismo perfil. Guardá catálogos y datos operativos fuera del repositorio.

## Revisar bajas del catálogo de venta

Mostral conserva la copia vigente si el total de productos activos o de activos con precio
cae más del 20 % y se pierden al menos 10, o si queda menos de la mitad.
El mínimo evita alertas por ajustes chicos y la segunda regla cubre casos como pasar de 3 a 1.
Se compara la caída neta. La lista identifica por ID las fichas anteriores que faltan,
quedaron inactivas o perdieron el precio. Sin productos activos se rechaza el archivo.

La actualización automática deja un indicador **Revisar … bajas** sin abrir ventanas.
Hacé clic para revisar la lista. Si tenés dudas, elegí **Conservar catálogo** y consultá
con el comercio. Si autorizó el cambio, elegí **Aceptar baja autorizada**.
Mostral vuelve a descargar y comprueba ambas revisiones completas. Si cambió el contenido,
la autorización ya no sirve. Cada puesto revisa por separado. Al importar un JSON de venta
la misma revisión se abre directamente y se vuelve a leer el archivo antes de aplicarlo.

### Si ArcaDyS volvió a una copia anterior

Mantené los dos puestos sin sincronizar y conservá ambas bases. Con Mostral
cerrado, desde el código del puesto ejecutá el exportador con la ruta real de
la base operativa y la hora de inicio de la copia central. Por ejemplo

```powershell
python -m mostrador.recovery "datos\operativa.sqlite3" "2026-12-24T03:00:00-03:00" "puesto1.json"
```

Usá un archivo nuevo por puesto. El comando lee la base original y trabaja sobre
una copia temporal. El JSON contiene datos personales. Entregalo en privado a
quien administra ArcaDyS para ensayar `import-recovery` (0058) y revisar las
decisiones antes de aplicar. Si el servidor anterior no informaba el UUID de
alta, la cuenta puede necesitar verificación manual. Una copia comprimida del
puesto se restaura primero con el recuperador de Mostral. El plan no contiene
operaciones posteriores a esa copia que ya no estén en ningún puesto.
