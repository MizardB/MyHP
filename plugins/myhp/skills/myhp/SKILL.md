---
name: myhp
description: >-
  Gestiona calculadoras HP Prime (G1 / G2) en Linux mediante el CLI myhp sobre
  USB hidraw. Activar cuando se pida enviar notas, programas PPL/MicroPython,
  fórmulas, imágenes o documentos PDF a una HP Prime, inspeccionar su catálogo
  o resolver conexión/permisos hidraw.
---

# MyHP — HP Prime CLI (`myhp`)

Usa el CLI `myhp` para comunicar con calculadoras HP Prime (G1 / G2) en Linux vía `/dev/hidraw*`.

## Verificación inicial

Antes de transferir o consultar archivos, verifica la conexión y permisos del dispositivo:

```bash
myhp info
```

Si hay varias calculadoras conectadas o quieres apuntar a un nodo específico, usa la opción global `-d` **antes del subcomando**:

```bash
myhp -d /dev/hidraw1 info
myhp -d /dev/hidraw1 list
```

## Criterio de elección rápida

| Contenido / Necesidad | Subcomando recomendado |
|---|---|
| Apuntes, resúmenes o texto plano | `myhp send note` |
| Código PPL (`.hpprgm` / `.txt`) o MicroPython (`.py`) | `myhp send prgm` |
| Fórmulas, tablas o imágenes (`.png`, `.jpg`, `.jpeg`, `.bmp`) | `myhp send gallery` (app nativa con zoom/pan) |
| Documentos PDF (exámenes, formularios, apuntes) | `myhp send pdf` (renderiza a PNG y empaqueta en Gallery) |
| Gráfico PNG ligero convertido a código PPL | `myhp send image` |
| Empaquetar `.hpappdir` sin calculadora conectada | `send gallery` o `send pdf` con `-o ./build` |

## Referencia de comandos y flags

- **Inspección y catálogo**
  - `myhp info`: modelo, VID:PID, serie, versión de firmware y build.
  - `myhp list [notes|prgms|apps|all]`: lista objetos en memoria (default `all`).
- **Notas (`note`)**
  - `myhp send note <archivo> [-n NOMBRE]`
  - `myhp get note <Nombre> [-o archivo]`
  - `myhp delete note <Nombre>`
- **Programas (`prgm`)**
  - `myhp send prgm <archivo> [-n NOMBRE]` — admite `.hpprgm`, `.py` (MicroPython) o `.txt` (PPL).
- **Galería nativa (`gallery`)**
  - `myhp send gallery <Nombre> <imagenes_o_dirs...> [--max-pixels N] [--no-limit] [--icon icono.png] [-o DIR]`
  - Límite de seguridad por defecto: `1_150_000` píxeles por imagen (`--no-limit` lo desactiva).
- **PDF a Galería (`pdf`)**
  - `myhp send pdf <Nombre> <pdfs...> [--dpi N] [--max-pixels N] [--no-limit] [--color] [--no-trim] [--icon icono.png] [-o DIR] [-d /dev/hidrawX]`
  - Defaults: `--dpi 100`, `--max-pixels 1150000`, escala de grises y recorte automático de márgenes blancos (`--color` mantiene RGB, `--no-trim` conserva márgenes).
- **Visor PPL desde PNG (`image`)**
  - `myhp send image <archivo.png> [-n NOMBRE] [--width 160] [--height 120] [--app] [--output DIR]`
  - Rango válido: `--width` `1–320`, `--height` `1–240`. `--app` empaqueta como aplicación en `Apps`.

## Gotchas y restricciones reales

- **Exclusivo Linux (`hidraw`)**: `myhp` opera directamente sobre `/sys/class/hidraw` y `/dev/hidraw*`. No funciona en Windows ni macOS.
- **`delete note` vacía pero no borra la entrada**: el protocolo HP Prime no expone un opcode `CMD_DELETE`; `delete note` sobrescribe el cuerpo con contenido vacío para liberar memoria, y la entrada huérfana se elimina manualmente en la calculadora.
- **Troubleshooting USB/HID**:
  - Vendor ID HP: `0x03F0`.
  - Product IDs soportados: `0x0141` y `0x0441` (HP Prime G1); `0x1541` y `0x2441` (HP Prime G2).
  - Si `myhp info` no detecta nada: verifica que el cable USB sea de datos (no solo carga) y que la calculadora esté encendida.
  - Si falla con permiso denegado (`exit 2`) sobre `/dev/hidraw*`: faltan reglas `udev` para el VID `03f0` y los cuatro PIDs (`0141`, `0441`, `1541`, `2441`) con `MODE="0666"`.
- **Prohibido actualizar firmware**: nunca intentes flashear o actualizar el firmware de la calculadora desde `myhp`.
