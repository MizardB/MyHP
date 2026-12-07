#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_SRC="${REPO_DIR}/plugins/myhp"
PLUGIN_DEST_DIR="${HOME}/.gemini/config/plugins"
PLUGIN_DEST="${PLUGIN_DEST_DIR}/myhp"
LOCAL_BIN="${HOME}/.local/bin/myhp"
VENV_ROOT="${HOME}/.local/share/myhp"
VENV_DIR="${VENV_ROOT}/venv"

NO_PDF=false
CLI_ONLY=false
SKILL_ONLY=false
SETUP_UDEV=false
UNINSTALL=false

usage() {
  cat <<'EOF'
Instalador híbrido de myhp (CLI + plugin global de agy)

Uso:
  ./install.sh [opciones]

Opciones:
  --no-pdf       Instala la variante ligera sin pypdfium2 ni pillow
                 (#minimal en Nix; sin extra [pdf] fuera de Nix)
  --cli-only     Instala/desinstala únicamente el CLI myhp
  --skill-only   Instala/desinstala únicamente el plugin global de agy
  --udev         Configura reglas udev para HP Prime (VID 03f0; PIDs 0141, 0441, 1541, 2441).
                 En NixOS solo imprime el snippet declarativo sin usar sudo.
  --uninstall    Desinstala myhp y el enlace global del plugin en agy
  -h, --help     Muestra esta ayuda
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-pdf)
      NO_PDF=true
      shift
      ;;
    --cli-only)
      CLI_ONLY=true
      shift
      ;;
    --skill-only)
      SKILL_ONLY=true
      shift
      ;;
    --udev)
      SETUP_UDEV=true
      shift
      ;;
    --uninstall)
      UNINSTALL=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: opción desconocida '$1'" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ "$CLI_ONLY" == true && "$SKILL_ONLY" == true ]]; then
  echo "Error: --cli-only y --skill-only son mutuamente excluyentes." >&2
  exit 1
fi

log() {
  printf '[myhp] %s\n' "$*"
}

warn() {
  printf '[myhp] AVISO: %s\n' "$*" >&2
}

find_nix_myhp_entries() {
  if command -v python3 >/dev/null 2>&1; then
    nix profile list --json 2>/dev/null | python3 -c '
import json
import sys

repo_dir = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)

elements = data.get("elements", {})
if not isinstance(elements, dict):
    sys.exit(0)

for name, meta in elements.items():
    if not isinstance(meta, dict):
        continue
    attr = str(meta.get("attrPath") or "")
    orig_url = str(meta.get("originalUrl") or "")
    url = str(meta.get("url") or "")
    store_paths = [str(p) for p in (meta.get("storePaths") or [])]

    matches_name = name.lower() in ("myhp", "myhp-minimal")
    matches_store = any("-myhp-" in p or p.endswith("-myhp") for p in store_paths)
    matches_repo = (repo_dir in orig_url or repo_dir in url) and (
        attr.endswith(".default") or attr.endswith(".minimal") or attr.endswith(".myhp")
    )

    if matches_name or matches_store or matches_repo:
        print(name)
' "$REPO_DIR" || true
  else
    nix profile list 2>/dev/null | awk -v repo="$REPO_DIR" '
      /^Name:/ {
        name = $2
        matched = (name == "myhp" || name == "myhp-minimal")
        from_repo = 0
        next
      }
      /^Original flake URL:/ {
        if (index($0, repo) > 0) from_repo = 1
      }
      /^Flake attribute:/ {
        if (from_repo && ($2 ~ /\.(default|minimal|myhp)$/)) matched = 1
      }
      /^Store paths:/ {
        if ($0 ~ /-myhp(-|[[:space:]]|$)/) matched = 1
      }
      /^[[:space:]]*$/ {
        if (matched && name != "") print name
        name = ""; matched = 0; from_repo = 0
      }
      END {
        if (matched && name != "") print name
      }
    ' || true
  fi
}

remove_nix_myhp_entries() {
  local entry
  local removed=false
  while IFS= read -r entry; do
    [[ -n "$entry" ]] || continue
    log "Eliminando entrada previa del perfil Nix: ${entry}"
    nix profile remove "$entry"
    removed=true
  done < <(find_nix_myhp_entries)

  if [[ "$removed" == false ]]; then
    return 1
  fi
  return 0
}

cleanup_legacy_local_bin() {
  if [[ ! -e "$LOCAL_BIN" && ! -L "$LOCAL_BIN" ]]; then
    return 0
  fi

  if [[ -L "$LOCAL_BIN" ]]; then
    local target
    target="$(readlink -f "$LOCAL_BIN" 2>/dev/null || readlink "$LOCAL_BIN" 2>/dev/null || true)"
    if [[ "$target" == "${VENV_ROOT}/"* ]]; then
      rm -f "$LOCAL_BIN"
      log "Eliminado symlink previo ${LOCAL_BIN} -> ${target} (evita shadowing en PATH)."
      return 0
    fi
  elif [[ -f "$LOCAL_BIN" ]]; then
    local size_bytes
    size_bytes="$(wc -c < "$LOCAL_BIN")"
    if [[ "$size_bytes" -le 2048 ]] && grep -q "myhp\.cli" "$LOCAL_BIN" 2>/dev/null; then
      rm -f "$LOCAL_BIN"
      log "Eliminado wrapper manual antiguo ${LOCAL_BIN} (evita shadowing sobre ~/.nix-profile/bin/myhp)."
      return 0
    fi
  fi

  warn "Existe ${LOCAL_BIN} y no se reconoce como wrapper de MyHP; no se elimina."
  warn "Si tapa a ~/.nix-profile/bin/myhp en tu \$PATH, revísalo manualmente."
}

install_cli_nix() {
  local attr="default"
  if [[ "$NO_PDF" == true ]]; then
    attr="minimal"
  fi
  local target="path:${REPO_DIR}#${attr}"

  remove_nix_myhp_entries || true

  local profile_cmd="install"
  if nix profile add --help >/dev/null 2>&1; then
    profile_cmd="add"
  fi

  log "Instalando CLI vía Nix (${profile_cmd}): ${target}"
  nix profile "$profile_cmd" "$target"

  cleanup_legacy_local_bin
}

install_cli_non_nix() {
  local pkg_spec="${REPO_DIR}[pdf]"
  if [[ "$NO_PDF" == true ]]; then
    pkg_spec="${REPO_DIR}"
  fi

  if command -v uv >/dev/null 2>&1; then
    log "Instalando CLI con uv tool: ${pkg_spec}"
    uv tool install --force "$pkg_spec"
  elif command -v pipx >/dev/null 2>&1; then
    log "Instalando CLI con pipx: ${pkg_spec}"
    pipx install --force "$pkg_spec"
  elif command -v python3 >/dev/null 2>&1; then
    log "Instalando CLI en venv local: ${VENV_DIR}"
    mkdir -p "$VENV_ROOT" "${HOME}/.local/bin"
    python3 -m venv "$VENV_DIR"
    "${VENV_DIR}/bin/pip" install --upgrade "$pkg_spec"
    ln -sfn "${VENV_DIR}/bin/myhp" "$LOCAL_BIN"
    log "Enlazado ${LOCAL_BIN} -> ${VENV_DIR}/bin/myhp"
  else
    echo "Error: no se encontró nix, uv, pipx ni python3 para instalar myhp." >&2
    exit 1
  fi
}

install_cli() {
  if command -v nix >/dev/null 2>&1; then
    install_cli_nix
  else
    install_cli_non_nix
  fi
}

install_plugin() {
  mkdir -p "$PLUGIN_DEST_DIR"
  ln -sfn "$PLUGIN_SRC" "$PLUGIN_DEST"
  log "Plugin global enlazado: ${PLUGIN_DEST} -> ${PLUGIN_SRC}"

  if command -v agy >/dev/null 2>&1; then
    log "Validando plugin con agy plugin validate --strict..."
    agy plugin validate --strict "$PLUGIN_SRC"
  else
    warn "No se encontró 'agy' en PATH; se omitió la validación estricta."
  fi
}

configure_udev() {
  if [[ -f /etc/NIXOS ]]; then
    cat <<'EOF'

[myhp] En NixOS las reglas udev se declaran en configuration.nix (no se ejecuta sudo).
Añade este bloque a tu configuración del sistema y reconstruye con nixos-rebuild:

  services.udev.extraRules = ''
    # HP Prime G1 / G2 (USB HID)
    SUBSYSTEM=="hidraw", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="0141", MODE="0666"
    SUBSYSTEM=="hidraw", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="0441", MODE="0666"
    SUBSYSTEM=="hidraw", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="1541", MODE="0666"
    SUBSYSTEM=="hidraw", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="2441", MODE="0666"
  '';
EOF
  else
    log "Instalando reglas udev en /etc/udev/rules.d/99-hp-prime.rules (requiere sudo)..."
    sudo tee /etc/udev/rules.d/99-hp-prime.rules >/dev/null <<'EOF'
# HP Prime G1 / G2 (USB HID)
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="0141", MODE="0666"
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="0441", MODE="0666"
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="1541", MODE="0666"
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="03f0", ATTRS{idProduct}=="2441", MODE="0666"
EOF
    sudo udevadm control --reload-rules
    sudo udevadm trigger
    log "Reglas udev aplicadas correctamente."
  fi
}

uninstall_plugin() {
  if [[ -L "$PLUGIN_DEST" ]]; then
    local resolved_dest resolved_src
    resolved_dest="$(readlink -f "$PLUGIN_DEST" 2>/dev/null || true)"
    resolved_src="$(readlink -f "$PLUGIN_SRC" 2>/dev/null || true)"
    if [[ "$resolved_dest" == "$resolved_src" ]] || grep -q '"name"[[:space:]]*:[[:space:]]*"myhp"' "${PLUGIN_DEST}/plugin.json" 2>/dev/null; then
      rm -f "$PLUGIN_DEST"
      log "Symlink de plugin eliminado: ${PLUGIN_DEST}"
    else
      warn "${PLUGIN_DEST} apunta a ${resolved_dest}, no al plugin myhp; se conserva."
    fi
  elif [[ -e "$PLUGIN_DEST" ]]; then
    warn "${PLUGIN_DEST} no es un symlink; no se elimina automáticamente."
  else
    log "El plugin global ${PLUGIN_DEST} no estaba instalado."
  fi
}

uninstall_cli() {
  if command -v nix >/dev/null 2>&1; then
    remove_nix_myhp_entries || log "No había entradas de myhp en nix profile."
  fi

  if command -v uv >/dev/null 2>&1; then
    if uv tool list 2>/dev/null | grep -qE '^myhp([[:space:]]|$)'; then
      uv tool uninstall myhp
      log "Desinstalado myhp de uv tool."
    fi
  fi

  if command -v pipx >/dev/null 2>&1; then
    if pipx list --short 2>/dev/null | grep -qE '^myhp([[:space:]]|$)'; then
      pipx uninstall myhp
      log "Desinstalado myhp de pipx."
    fi
  fi

  if [[ -d "$VENV_ROOT" ]]; then
    rm -rf "$VENV_ROOT"
    log "Eliminado entorno virtual local: ${VENV_ROOT}"
  fi

  cleanup_legacy_local_bin
}

if [[ "$UNINSTALL" == true ]]; then
  if [[ "$SKILL_ONLY" != true ]]; then
    uninstall_cli
  fi
  if [[ "$CLI_ONLY" != true ]]; then
    uninstall_plugin
  fi
  log "Desinstalación completada."
  exit 0
fi

if [[ "$SKILL_ONLY" != true ]]; then
  install_cli
fi

if [[ "$CLI_ONLY" != true ]]; then
  install_plugin
fi

if [[ "$SETUP_UDEV" == true ]]; then
  configure_udev
fi

log "Instalación completada."
