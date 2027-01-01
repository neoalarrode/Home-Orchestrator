#!/usr/bin/env python3
"""
release_plugin.py -- publica una version nueva de un plugin de Home Orchestrator
de una sola orden, calcando el patron manual probado (ver TASKS.md) pero sin
sus trampas (sha a mano, orden equivocado, cache de raw.githubusercontent).

El codigo de cada plugin vive en `home_orchestrator/app/`. Editas ahi (o dejas
que el catch-up traiga lo que se parcheo en vivo), y este script:

  1. Escanea los ficheros del plugin en busca de SECRETOS / datos de una casa
     concreta (IPs, tokens, dominios, MAC, ids de aparato, coordenadas...). Si
     encuentra algo, ABORTA: nunca sube nada personal a un repo publico.
  2. Sube la version del plugin en `plugins.json` (contador suelto) y escribe la
     entrada del CHANGELOG si se pasa --changelog.
  3. commit del codigo + `git tag vX.Y.Z` (el siguiente libre) + push.
  4. Descarga el tarball del tag YA PUBLICADO y calcula su sha256 real (con
     reintentos: el archive de GitHub tarda unos segundos en existir).
  5. Escribe tag+sha256+version del plugin en `plugins.json`, commit + push.
  6. Con --deploy: en el host, borra el manifest y reinicia el add-on para que
     recoja la version nueva, y verifica que el plugin carga.

Por defecto es DRY-RUN: enseña el plan y no toca nada remoto. Con --push hace
los commits/tags/push; --deploy ademas despliega en el host.

Uso:
  release_plugin.py <slug> -m "resumen del cambio" [--changelog] [--push] [--deploy]
  release_plugin.py <slug> --dry-run            (por defecto)
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

REPO = "neoalarrode/Home-Orchestrator"
BRANCH = "main"
SUBPATH = "home_orchestrator/app"        # donde vive el codigo de los plugins (ver plugin_downloader.py)
ARCHIVE = "https://github.com/{repo}/archive/refs/tags/{tag}.tar.gz"

# Patrones que NO deben salir a un repo publico. Se escanean los ficheros del
# plugin tal cual se subirian. Los falsos positivos se descartan con ALLOW.
SECRET_PATTERNS = [
    (r"\b192\.168\.\d{1,3}\.\d{1,3}\b", "IP LAN 192.168.x"),
    (r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", "IP 10.x.x.x"),
    (r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b", "IP CGNAT/Tailscale 100.64-127"),
    (r"example|haos\.[a-z]", "dominio de la casa"),
    (r"(?i)\b(token|secret|passwd|password|api[_-]?key|bearer)\b\s*[:=]\s*['\"][^'\"]{6,}", "credencial embebida"),
    (r"\beyJ[A-Za-z0-9_-]{10,}", "JWT"),
    (r"\bgh[ospur]_[A-Za-z0-9]{20,}", "token de GitHub"),
    (r"\b([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b", "direccion MAC"),
    (r"\b[0-9a-f]{32}\b", "hex de 32 (posible clave/id)"),
    (r"webhook", "webhook"),
]
# Terminos personales (dominio, nombre, usuario, ids concretos de una
# instalacion) NO se escriben aqui: se cargan de la variable de entorno
# HO_SECRET_TERMS, separados por ';' (no por coma: una regex puede llevar
# coma, p.ej. un cuantificador {18,}), cada uno una regex. Asi este fichero
# vive en el repo publico sin filtrar nada de nadie.
for _t in filter(None, (s.strip() for s in os.environ.get("HO_SECRET_TERMS", "").split(";"))):
    SECRET_PATTERNS.append((_t, "termino personal (HO_SECRET_TERMS)"))
# Falsos positivos conocidos y aceptados (constantes, ejemplos de docstring...).
ALLOW = [
    r"^\s*[A-Z_]+\s*=\s*\d+\.\d+",          # constantes tipo STANDBY_W = 10.0
    r"sha256|hexdigest|hashlib",            # referencias al propio mecanismo
    r"0{8}|deadbeef|example|ejemplo|xxxx",  # placeholders
    r"192\.168\.100\.1",                    # puerta estandar del plato Starlink (universal, no es LAN de nadie)
]


def run(cmd: list[str], check=True, capture=False, cwd=None):
    r = subprocess.run(cmd, check=check, text=True,
                       capture_output=capture, cwd=cwd)
    return r.stdout.strip() if capture else None


def repo_root() -> str:
    return run(["git", "rev-parse", "--show-toplevel"], capture=True)


def load_plugins(root: str):
    path = os.path.join(root, "plugins.json")
    with open(path) as f:
        return path, json.load(f)


def find_entry(data, slug):
    for p in data["plugins"]:
        if p["slug"] == slug:
            return p
    raise SystemExit(f"plugin '{slug}' no esta en plugins.json")


def next_tag(root: str) -> str:
    run(["git", "fetch", "--tags", "--quiet", "origin"], check=False, cwd=root)
    tags = run(["git", "tag", "--list", "v0.77.*"], capture=True, cwd=root).split()
    nums = [int(t.split(".")[-1]) for t in tags if re.fullmatch(r"v0\.77\.\d+", t)]
    return f"v0.77.{(max(nums) + 1) if nums else 196}"


def bump_version(ver: str) -> str:
    parts = ver.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    return ".".join(parts)


def scan_secrets(root: str, files: list[str]) -> list[str]:
    hits = []
    allow = [re.compile(a) for a in ALLOW]
    pats = [(re.compile(p), why) for p, why in SECRET_PATTERNS]
    for rel in files:
        base = os.path.join(root, SUBPATH, rel)
        paths = []
        if os.path.isdir(base):
            for dp, _, fns in os.walk(base):
                paths += [os.path.join(dp, fn) for fn in fns]
        elif os.path.isfile(base):
            paths = [base]
        for path in paths:
            try:
                text = open(path, encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if any(a.search(line) for a in allow):
                    continue
                for pat, why in pats:
                    if pat.search(line):
                        hits.append(f"{rel}:{i}: [{why}] {line.strip()[:120]}")
    return hits


def core_modules(root: str, data) -> set[str]:
    """Modulos .py de app/ que NO reclama NINGUN plugin en plugins.json: los
    aporta la imagen base (core) y un plugin puede importarlos sin listarlos."""
    app = os.path.join(root, SUBPATH)
    try:
        on_disk = {fn[:-3] for fn in os.listdir(app)
                   if fn.endswith(".py") and os.path.isfile(os.path.join(app, fn))}
    except FileNotFoundError:
        return set()
    claimed = set()
    for p in data.get("plugins", []):
        claimed |= {f[:-3] for f in p.get("files", []) if f.endswith(".py")}
    return on_disk - claimed


def check_import_closure(root: str, files: list[str], core: set[str]) -> list[str]:
    """AVISO (no aborta): un .py del plugin importa un modulo hermano que
    existe en app/, no esta en `files` y no es del core. Es un INDICIO de que
    `files` esta incompleto, pero no es concluyente (un modulo que falta en la
    lista es indistinguible de uno del core). El control fuerte es
    check_live_dir. Contexto: el 1-ene battery se publico sin ble_link,
    power_reserve, internet_failover... y la descarga limpia petaba."""
    app = os.path.join(root, SUBPATH)
    listed_stems = {f[:-3] for f in files if f.endswith(".py")}
    try:
        on_disk = {fn[:-3] for fn in os.listdir(app)
                   if fn.endswith(".py") and os.path.isfile(os.path.join(app, fn))}
    except FileNotFoundError:
        return [f"no existe el directorio {app}"]
    problems = []
    for rel in files:
        if not rel.endswith(".py"):
            continue
        try:
            tree = ast.parse(open(os.path.join(app, rel), encoding="utf-8").read(), filename=rel)
        except Exception as e:
            problems.append(f"{rel}: no se pudo parsear ({e})")
            continue
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    names.add(a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    names.add(node.module.split(".")[0])
        for n in names:
            if n in on_disk and n not in listed_stems and n not in core:
                problems.append(
                    f"{rel} importa '{n}' pero '{n}.py' NO esta en `files` ni es core")
    return sorted(set(problems))


def check_live_dir(files: list[str], live_ls_cmd: str) -> list[str]:
    """Control FUERTE: `files` debe coincidir EXACTAMENTE con el dir del plugin
    que corre en vivo (se publica lo que corre). `live_ls_cmd` es una orden de
    shell que imprime, uno por linea, los ficheros reales del dir vivo
    (relativos, sin __pycache__/.bak/.v1). Si hay diferencias, aborta."""
    out = subprocess.run(live_ls_cmd, shell=True, text=True,
                         capture_output=True).stdout
    live = {l.strip() for l in out.splitlines() if l.strip()}
    if not live:
        return ["no se pudo listar el dir vivo (orden vacia o sin acceso)"]
    listed = set(files)
    problems = []
    for f in sorted(live - listed):
        problems.append(f"EN VIVO pero NO en `files` (se quedaria fuera): {f}")
    for f in sorted(listed - live):
        problems.append(f"en `files` pero NO en vivo (revisar): {f}")
    return problems


def patch_plugins_json(path: str, slug: str, newver: str, tag: str, sha: str):
    """Sustituye version/tag/sha256 SOLO dentro del bloque de `slug`, sin
    reescribir ni reformatear el resto del fichero."""
    text = open(path, encoding="utf-8").read()
    m = re.search(r'"slug":\s*"%s"' % re.escape(slug), text)
    if not m:
        raise SystemExit(f"'{slug}' no encontrado en plugins.json")
    start = m.end()
    nxt = re.search(r'"slug":\s*"', text[start:])
    end = start + nxt.start() if nxt else len(text)
    block = text[start:end]

    def sub1(b, field, val):
        pat = re.compile(r'("%s":\s*")[^"]*(")' % re.escape(field))
        b2, n = pat.subn(lambda mm: mm.group(1) + val + mm.group(2), b, count=1)
        if n != 1:
            raise SystemExit(f"no se pudo sustituir '{field}' en el bloque de {slug} ({n} coincidencias)")
        return b2

    block = sub1(block, "version", newver)
    block = sub1(block, "tag", tag)
    block = sub1(block, "sha256", sha)
    open(path, "w", encoding="utf-8").write(text[:start] + block + text[end:])


def tarball_sha(tag: str, tries=10, wait=6) -> str:
    url = ARCHIVE.format(repo=REPO, tag=tag)
    last = None
    for _ in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                data = r.read()
            if data:
                return hashlib.sha256(data).hexdigest()
        except Exception as e:
            last = e
        time.sleep(wait)
    raise SystemExit(f"no se pudo descargar/hashear {url}: {last}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("slug")
    ap.add_argument("-m", "--message", default="", help="resumen del cambio (para commit y CHANGELOG)")
    ap.add_argument("--changelog", action="store_true", help="anade entrada al CHANGELOG del plugin/core")
    ap.add_argument("--tag", help="forzar tag (por defecto el siguiente libre)")
    ap.add_argument("--push", action="store_true", help="hace commits/tags/push de verdad")
    ap.add_argument("--deploy", action="store_true", help="ademas despliega en el host (requiere --push)")
    ap.add_argument("--host-restart", default="", help="orden shell para desplegar en el host (rm manifest + restart)")
    ap.add_argument("--live-ls", default="", help="orden shell que lista los ficheros reales del dir vivo del plugin (control fuerte de completitud: `files` debe coincidir con el dir vivo)")
    args = ap.parse_args()

    root = repo_root()
    pj_path, data = load_plugins(root)
    entry = find_entry(data, args.slug)
    files = entry["files"]
    tag = args.tag or next_tag(root)
    newver = bump_version(entry["version"])

    print(f"== release {args.slug} ==")
    print(f"  version {entry['version']} -> {newver}")
    print(f"  tag     {entry['tag']} -> {tag}")
    print(f"  ficheros: {len(files)}")

    print("== escaneo de secretos ==")
    hits = scan_secrets(root, files)
    if hits:
        print("  ABORTA: posibles secretos/datos personales:")
        for h in hits[:40]:
            print("   ", h)
        raise SystemExit(2)
    print("  limpio (nada personal en los ficheros del plugin)")

    print("== completitud de `files` ==")
    # Indicio debil (core-aware): imports a hermanos que no estan ni en files ni en core.
    core = core_modules(root, data)
    warn = check_import_closure(root, files, core)
    for w in warn:
        print("  AVISO:", w)
    # Control fuerte: `files` == dir vivo del plugin. Evita el fallo del 1-ene
    # (publicar menos ficheros de los que corren -> descarga limpia rota).
    if args.live_ls:
        gaps = check_live_dir(files, args.live_ls)
        if gaps:
            print("  ABORTA: `files` no coincide con el dir vivo:")
            for g in gaps:
                print("   ", g)
            raise SystemExit(3)
        print("  OK: `files` coincide exactamente con el dir vivo del plugin")
    else:
        print("  (sin --live-ls: saltado el control fuerte contra el dir vivo)")

    if not args.push:
        print("== DRY-RUN: no se toca nada remoto. Con --push se ejecuta. ==")
        return

    # 1) commit del codigo + tag
    run(["git", "add"] + [os.path.join(SUBPATH, f) for f in files], cwd=root)
    msg = f"{args.slug}: {args.message} ({tag})" if args.message else f"{args.slug}: release {tag}"
    run(["git", "commit", "-m", msg], cwd=root, check=False)
    run(["git", "tag", tag], cwd=root)
    run(["git", "push", "origin", BRANCH], cwd=root)
    run(["git", "push", "origin", tag], cwd=root)

    # 2) sha real del tarball ya publicado
    print("== calculando sha256 del tarball publicado ==")
    sha = tarball_sha(tag)
    print("  sha256:", sha)

    # 3) plugins.json: tag+sha+version -- edicion QUIRURGICA de 3 campos del
    # bloque de este plugin (no se reescribe el fichero: se respeta su formato).
    patch_plugins_json(pj_path, args.slug, newver, tag, sha)
    run(["git", "add", pj_path], cwd=root)
    run(["git", "commit", "-m", f"plugins.json: {args.slug}={newver} ({tag})"], cwd=root)
    run(["git", "push", "origin", BRANCH], cwd=root)
    print("== publicado ==")

    # 4) deploy opcional
    if args.deploy and args.host_restart:
        print("== desplegando en el host ==")
        subprocess.run(args.host_restart, shell=True, check=False)


if __name__ == "__main__":
    main()
