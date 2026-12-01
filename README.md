# Mostrador Local

Buscador instalable para Windows. Consulta una copia local del catálogo de Dulce y Salado por nombre, presentación, PLU o código de barras. La búsqueda y las miniaturas guardadas funcionan sin red y con la Aura desconectada.

Este piloto corresponde a [MOST-2](https://lific.dulceysalado.ar/MOST/issues/MOST-2). La instalación en la netbook y la carga del catálogo completo se verifican en ese puesto.

## Uso

1. Instalá Mostrador Local desde el instalador de Windows x64 y abrilo desde Inicio.
2. Elegí **Importar catálogo** y seleccioná el JSON preparado para el puesto. La barra inferior muestra la fecha y la revisión activa.
3. Buscá por nombre, presentación, PLU o código de barras. Usá `Ctrl+F` para volver a buscar, la flecha abajo para ir a los resultados y `Esc` para limpiar la consulta. Las fichas inactivas se identifican al buscarlas.
4. Usá **Guardar respaldo** y elegí un archivo nuevo. Para restaurarlo, cerrá la aplicación, guardá una copia del archivo vigente y colocá el respaldo como `%LOCALAPPDATA%\Mostrador Local\datos\catalogo.sqlite3`. Volvé a abrir la app y comprobá la fecha y revisión.

Al actualizar el programa se conservan los datos en `%LOCALAPPDATA%\Mostrador Local\datos`. Usá la misma cuenta de Windows para acceder a la misma copia de catálogo.

## Etiquetas de góndola

La primera importación queda como base. Desde la búsqueda podés agregar un producto a **Etiquetas**. Las importaciones siguientes agregan las altas y los cambios de nombre, presentación, unidad, precio o PLU. En la cola se conserva la cantidad elegida al recibir una revisión nueva. Una cantidad de 0 excluye la ficha del lote de prueba.

La vista previa y los PNG de prueba usan la misma plantilla a 203 dpi. Elegí ancho y alto en milímetros y revisá el ajuste de la presentación. **Generar archivos de prueba** guarda un ZIP con un PNG por ficha y un `lote.csv` con las copias y la revisión. La cola conserva los pendientes al exportar. La conexión física y la compatibilidad con la aplicación NIIMBOT se validan en [MOST-4](https://lific.dulceysalado.ar/MOST/issues/MOST-4).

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

## Archivo de intercambio

El exportador debe producir una instantánea completa y revisada para un perfil. `make_snapshot(profile, generated_at, products)` en `mostrador/catalog.py` calcula la revisión SHA-256 sobre esquema, perfil y fichas, ordenadas por ID. La fecha lleva zona horaria. Las fichas incluyen `id` de Django, `name`, `presentation`, `sale_unit`, `price_ars`, `barcode`, `plu`, `active` y `category_active`. Un `null` en `price_ars` indica precio pendiente. `plu` puede ser `null` y debe ser único dentro del perfil si está asignado. `thumbnail_png` es opcional y acepta un PNG base64 de hasta 320 × 320 píxeles y 96 KiB.

El importador valida recuento, huella y fichas antes de guardar. Una revisión idéntica conserva la copia actual. Para actualizarla se requiere una revisión posterior del mismo perfil. Si la importación se interrumpe, SQLite conserva la última revisión válida. Guardá catálogos y datos operativos fuera del repositorio.
