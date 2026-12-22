#!/usr/bin/env python3
"""
Builds compact Overpass-compatible OpenStreetMap speed camera snapshots for
Spain (ES) and Portugal (PT) directly from daily .osm.pbf extracts, plus an
aggregated GeoJSON of official Spanish municipal Foto-Rojo (red-light) feeds.

Uses a fast 2-pass osmium-tool pipeline:
  Pass 1: osmium tags-filter --omit-referenced -> camera/enforcement nodes + enforcement relations
  Pass 2: osmium getid -> direct node members of enforcement relations (no road ways!)

Zero external Python dependencies (Python 3 stdlib only).
"""

import argparse
import csv
import datetime
import io
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

COUNTRIES = {
    "es": {
        "name": "Spain",
        "pbf_urls": [
            "https://download.openstreetmap.fr/extracts/europe/spain-latest.osm.pbf",
            "https://download.geofabrik.de/europe/spain/spain-latest.osm.pbf",
        ],
        "output_file": "es_osm.json",
    },
    "pt": {
        "name": "Portugal",
        "pbf_urls": [
            "https://download.openstreetmap.fr/extracts/europe/portugal-latest.osm.pbf",
            "https://download.geofabrik.de/europe/portugal/portugal-latest.osm.pbf",
        ],
        "output_file": "pt_osm.json",
    },
}

USER_AGENT = "RadarMon-Databases/1.1 (+https://github.com/Rulob/RadarMon-Databases)"

TRAFFIC_SURVEILLANCE_KEYWORDS = (
    "radar",
    "foto-rojo",
    "fotorrojo",
    "foto rojo",
    "semáforo",
    "semaforo",
    "red_light",
    "red light",
    "stop",
    "speed",
    "velocidad",
    "tráfico",
    "trafico",
    "cinemómetro",
    "cinemometro",
)


def download_pbf(urls: list[str], dest: Path) -> None:
    last_err = None
    for url in urls:
        try:
            dest.unlink(missing_ok=True)
            print(f"Downloading {url} ...", flush=True)
            run(
                [
                    "curl",
                    "-4",
                    "-fsSL",
                    "-H",
                    f"User-Agent: {USER_AGENT}",
                    "--connect-timeout",
                    "20",
                    "--speed-limit",
                    "200000",
                    "--speed-time",
                    "25",
                    "--max-time",
                    "300",
                    "-w",
                    "Downloaded %{size_download} bytes in %{time_total}s (%{speed_download} B/s)\n",
                    "-o",
                    str(dest),
                    url,
                ]
            )
            if dest.exists() and dest.stat().st_size > 1_000_000:
                return
        except Exception as e:
            print(f"Mirror failed ({url}): {e}", flush=True)
            last_err = e
    raise RuntimeError(f"All PBF mirrors failed: {last_err}")


def run(cmd: list[str]) -> None:
    print(f"+ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, check=True)


def is_relevant_camera_node(tags: dict[str, str]) -> bool:
    """Keep real speed/red-light/stop enforcement nodes while filtering out generic CCTV."""
    if not tags:
        return True  # Pass 2 coordinate-only member nodes have empty tags
    hw = tags.get("highway", "").lower()
    if hw in ("speed_camera", "red_light_camera"):
        return True
    if "enforcement" in tags or "speed_camera" in tags:
        return True
    if tags.get("red_light_camera", "").lower() == "yes":
        return True
    if tags.get("surveillance", "").lower() == "red_light":
        return True
    # For man_made=surveillance or traffic surveillance nodes, require explicit enforcement cue
    if tags.get("surveillance", "").lower() == "traffic" or tags.get("surveillance:zone", "").lower() == "traffic":
        blob = " ".join(
            [
                tags.get("camera:type", ""),
                tags.get("description", ""),
                tags.get("name", ""),
                tags.get("note", ""),
                tags.get("operator", ""),
            ]
        ).lower()
        return any(kw in blob for kw in TRAFFIC_SURVEILLANCE_KEYWORDS)
    return True


def parse_osm_xml(xml_path: Path, filter_surveillance: bool = False) -> tuple[dict[int, dict], list[dict]]:
    """Streams an OSM XML file into (nodes_by_id, relations_list) in Overpass JSON schema."""
    nodes: dict[int, dict] = {}
    relations: list[dict] = []

    for _event, elem in ET.iterparse(xml_path, events=("end",)):
        tag = elem.tag
        if tag == "node":
            node_id = int(elem.attrib["id"])
            lat = float(elem.attrib["lat"])
            lon = float(elem.attrib["lon"])
            tags = {t.attrib["k"]: t.attrib["v"] for t in elem.findall("tag")}
            if not filter_surveillance or is_relevant_camera_node(tags):
                node_obj: dict = {
                    "type": "node",
                    "id": node_id,
                    "lat": round(lat, 7),
                    "lon": round(lon, 7),
                }
                if tags:
                    node_obj["tags"] = tags
                nodes[node_id] = node_obj
            elem.clear()
        elif tag == "relation":
            rel_id = int(elem.attrib["id"])
            tags = {t.attrib["k"]: t.attrib["v"] for t in elem.findall("tag")}
            members = []
            for m in elem.findall("member"):
                # Only keep direct node members (device, force, from, to) — skip highway ways
                if m.attrib.get("type") == "node":
                    members.append(
                        {
                            "type": "node",
                            "ref": int(m.attrib["ref"]),
                            "role": m.attrib.get("role", ""),
                        }
                    )
            if members:
                rel_obj: dict = {
                    "type": "relation",
                    "id": rel_id,
                    "members": members,
                }
                if tags:
                    rel_obj["tags"] = tags
                relations.append(rel_obj)
            elem.clear()

    return nodes, relations


def build_country(code: str, cfg: dict, out_dir: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"radarmon_{code}_") as tmp:
        tmp_path = Path(tmp)
        pbf_file = tmp_path / f"{code}.osm.pbf"
        filtered_xml = tmp_path / f"{code}_filtered.osm"
        ids_file = tmp_path / f"{code}_rel_node_ids.txt"
        rel_nodes_xml = tmp_path / f"{code}_rel_nodes.osm"

        print(f"\n=== Processing {cfg['name']} ({code.upper()}) ===", flush=True)
        download_pbf(cfg["pbf_urls"], pbf_file)

        # Pass 1: expanded C++ tag filter capturing speed, red-light, stop & traffic enforcement cameras
        run(
            [
                "osmium",
                "tags-filter",
                "--omit-referenced",
                "--overwrite",
                str(pbf_file),
                "n/highway=speed_camera",
                "n/highway=red_light_camera",
                "n/red_light_camera=yes",
                "n/enforcement",
                "n/surveillance=red_light",
                "n/surveillance=traffic",
                "n/surveillance:zone=traffic",
                "r/type=enforcement",
                "-o",
                str(filtered_xml),
            ]
        )

        nodes, relations = parse_osm_xml(filtered_xml, filter_surveillance=True)

        # Find direct node members referenced by enforcement relations that weren't in Pass 1
        needed_ids = sorted(
            {
                m["ref"]
                for rel in relations
                for m in rel["members"]
                if m["ref"] not in nodes
            }
        )

        if needed_ids:
            ids_file.write_text("\n".join(f"n{nid}" for nid in needed_ids) + "\n", encoding="utf-8")
            # Pass 2: fetch coordinates for direct relation member nodes only.
            # osmium getid returns exit code 1 when some cross-border IDs aren't in the country PBF,
            # while still writing all found nodes cleanly; exit code >= 2 is a real error.
            cmd = [
                "osmium",
                "getid",
                "--overwrite",
                str(pbf_file),
                "-i",
                str(ids_file),
                "-o",
                str(rel_nodes_xml),
            ]
            print(f"+ {' '.join(cmd)}", flush=True)
            proc = subprocess.run(cmd)
            if proc.returncode not in (0, 1) or not rel_nodes_xml.exists():
                raise RuntimeError(f"osmium getid failed with exit code {proc.returncode}")
            extra_nodes, _ = parse_osm_xml(rel_nodes_xml, filter_surveillance=False)
            for nid, nobj in extra_nodes.items():
                nodes.setdefault(nid, nobj)

        generated_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        elements = list(nodes.values()) + relations

        payload = {
            "version": 0.6,
            "generator": "RadarMon-Databases (OSM expanded + osmium-tool)",
            "generated": generated_iso,
            "country": code.upper(),
            "elements": elements,
        }

        out_file = out_dir / cfg["output_file"]
        out_file.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
        size_kb = out_file.stat().st_size / 1024.0
        print(
            f"Wrote {out_file.name}: {len(nodes)} nodes + {len(relations)} relations ({size_kb:.1f} KB)",
            flush=True,
        )

        return {
            "country": code.upper(),
            "file": cfg["output_file"],
            "nodes": len(nodes),
            "relations": len(relations),
            "size_bytes": out_file.stat().st_size,
            "generated": generated_iso,
        }


def fetch_url_text(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        for enc in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")


def parse_float_coord(val) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", ".")
    if not s:
        return None
    try:
        v = float(s)
        return v
    except ValueError:
        return None


def fetch_madrid_fotorojo() -> list[dict]:
    """Fetches Ayuntamiento de Madrid official Foto-Rojo red-light cameras."""
    urls = [
        "https://datos.madrid.es/dataset/205193-0-semaforos-foto-rojo/resource/205193-1-semaforos-foto-rojo-csv/download/205193-1-semaforos-foto-rojo-csv.csv",
        "https://datos.madrid.es/egob/catalogo/205193-1-semaforos-foto-rojo.csv",
    ]
    text = None
    for url in urls:
        try:
            text = fetch_url_text(url)
            if text and len(text) > 100:
                break
        except Exception as e:
            print(f"Madrid Foto-Rojo mirror skipped ({url}): {e}", flush=True)
    if not text:
        return []

    first_line = text.splitlines()[0] if text.splitlines() else ""
    delim = ";" if first_line.count(";") >= first_line.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    features = []
    for idx, row in enumerate(reader):
        norm = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        lat = parse_float_coord(
            norm.get("latitud") or norm.get("lat") or norm.get("wgs84_lat") or norm.get("y_wgs84")
        )
        lon = parse_float_coord(
            norm.get("longitud") or norm.get("lon") or norm.get("lng") or norm.get("wgs84_lon") or norm.get("x_wgs84")
        )
        if lat is None or lon is None or not (39.5 <= lat <= 41.5 and -4.8 <= lon <= -3.0):
            continue
        name = (
            norm.get("nombre")
            or norm.get("ubicacion")
            or norm.get("ubicación")
            or norm.get("direccion")
            or norm.get("dirección")
            or norm.get("calle")
            or "Foto-Rojo Madrid"
        )
        features.append(
            {
                "type": "Feature",
                "id": f"madrid_fotorojo_{idx}",
                "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
                "properties": {
                    "name": f"Foto-Rojo · {name}",
                    "kind": "red_light",
                    "source": "madrid_opendata",
                    "active": True,
                },
            }
        )
    print(f"Madrid Foto-Rojo: {len(features)} cameras", flush=True)
    return features


def fetch_malaga_fotorojo() -> list[dict]:
    """Fetches Ayuntamiento de Málaga official Foto-Rojo GeoJSON."""
    url = "https://datosabiertos.malaga.eu/recursos/transporte/trafico/da_transporteFotoRojo-4326.geojson"
    text = fetch_url_text(url)
    data = json.loads(text)
    features = []
    for idx, feat in enumerate(data.get("features", [])):
        geom = feat.get("geometry") or {}
        if geom.get("type") != "Point":
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        if not (36.0 <= lat <= 37.5 and -5.5 <= lon <= -3.5):
            continue
        props = feat.get("properties") or {}
        label = (
            props.get("NOMBRE")
            or props.get("nombre")
            or props.get("DESCRIPCION")
            or props.get("descripcion")
            or props.get("DIRECCION")
            or props.get("direccion")
            or "Foto-Rojo Málaga"
        )
        features.append(
            {
                "type": "Feature",
                "id": f"malaga_fotorojo_{idx}",
                "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
                "properties": {
                    "name": f"Foto-Rojo · {str(label).strip()}",
                    "kind": "red_light",
                    "source": "malaga_opendata",
                    "active": True,
                },
            }
        )
    print(f"Málaga Foto-Rojo: {len(features)} cameras", flush=True)
    return features


def fetch_tenerife_fotorojo() -> list[dict]:
    """Fetches Ayuntamiento de Santa Cruz de Tenerife official Foto-Rojo open data."""
    pkg_url = "https://www.santacruzdetenerife.es/opendata/api/3/action/package_show?id=foto-rojo"
    pkg = json.loads(fetch_url_text(pkg_url))
    resources = (pkg.get("result") or {}).get("resources") or []
    geojson_url = next(
        (r.get("url") for r in resources if "geojson" in (r.get("format") or "").lower() or (r.get("url") or "").lower().endswith(".geojson")),
        None,
    )
    if not geojson_url:
        return []
    data = json.loads(fetch_url_text(geojson_url))
    features = []
    for idx, feat in enumerate(data.get("features", [])):
        geom = feat.get("geometry") or {}
        if geom.get("type") != "Point":
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        if not (27.5 <= lat <= 29.0 and -17.0 <= lon <= -15.5):
            continue
        props = feat.get("properties") or {}
        label = (
            props.get("NOMBRE")
            or props.get("nombre")
            or props.get("UBICACION")
            or props.get("ubicacion")
            or props.get("DIRECCION")
            or "Foto-Rojo S/C Tenerife"
        )
        features.append(
            {
                "type": "Feature",
                "id": f"tenerife_fotorojo_{idx}",
                "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
                "properties": {
                    "name": f"Foto-Rojo · {str(label).strip()}",
                    "kind": "red_light",
                    "source": "tenerife_opendata",
                    "active": True,
                },
            }
        )
    print(f"Santa Cruz de Tenerife Foto-Rojo: {len(features)} cameras", flush=True)
    return features


def build_es_municipal_extras(out_dir: Path) -> dict:
    """Aggregates official Spanish municipal Foto-Rojo open-data portals into one compact GeoJSON."""
    print("\n=== Processing Official Spanish Municipal Foto-Rojo Feeds ===", flush=True)
    all_features: list[dict] = []
    sources_ok: list[str] = []

    for label, fn in (
        ("madrid_opendata", fetch_madrid_fotorojo),
        ("malaga_opendata", fetch_malaga_fotorojo),
        ("tenerife_opendata", fetch_tenerife_fotorojo),
    ):
        try:
            feats = fn()
            if feats:
                all_features.extend(feats)
                sources_ok.append(label)
        except Exception as e:
            print(f"Warning: {label} fetch failed (continuing): {e}", flush=True)

    generated_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out_file = out_dir / "es_municipal.geojson"

    # Keep previous snapshot if all municipal portals transiently failed
    if not all_features and out_file.exists():
        print("All municipal portals unavailable; keeping previous es_municipal.geojson", flush=True)
        return {
            "country": "ES",
            "file": "es_municipal.geojson",
            "features": -1,
            "sources": [],
            "size_bytes": out_file.stat().st_size,
            "generated": generated_iso,
        }

    payload = {
        "type": "FeatureCollection",
        "generated": generated_iso,
        "sources": sources_ok,
        "features": all_features,
    }
    out_file.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {out_file.name}: {len(all_features)} features from {sources_ok}", flush=True)
    return {
        "country": "ES",
        "file": "es_municipal.geojson",
        "features": len(all_features),
        "sources": sources_ok,
        "size_bytes": out_file.stat().st_size,
        "generated": generated_iso,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build RadarMon OSM & official municipal camera snapshots")
    parser.add_argument("--out-dir", default="data", help="Output directory for JSON snapshots")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = []
    for code, cfg in COUNTRIES.items():
        summary.append(build_country(code, cfg, out_dir))
    summary.append(build_es_municipal_extras(out_dir))

    meta = {
        "updated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": "OSM Data © OpenStreetMap contributors (ODbL 1.0); Municipal Foto-Rojo feeds © respective Spanish Ayuntamientos (CC BY 4.0)",
        "datasets": summary,
    }
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print("\nDone! Summary:", json.dumps(meta, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
