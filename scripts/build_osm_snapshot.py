#!/usr/bin/env python3
"""
Builds compact Overpass-compatible OpenStreetMap speed camera snapshots for
Spain (ES) and Portugal (PT) directly from Geofabrik daily .osm.pbf extracts.

Uses a fast 2-pass osmium-tool pipeline:
  Pass 1: osmium tags-filter --omit-referenced -> camera nodes + enforcement relations
  Pass 2: osmium getid -> direct node members of enforcement relations (no road ways!)

Zero external Python dependencies (Python 3 stdlib only).
"""

import argparse
import datetime
import json
import subprocess
import sys
import tempfile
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
                    "User-Agent: RadarMon-Databases/1.0 (+https://github.com/Rulob/RadarMon-Databases)",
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


def parse_osm_xml(xml_path: Path) -> tuple[dict[int, dict], list[dict]]:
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

        # Pass 1: fast multithreaded C++ tag filter without pulling road way geometries
        run(
            [
                "osmium",
                "tags-filter",
                "--omit-referenced",
                "--overwrite",
                str(pbf_file),
                "n/highway=speed_camera",
                "n/enforcement",
                "r/type=enforcement",
                "-o",
                str(filtered_xml),
            ]
        )

        nodes, relations = parse_osm_xml(filtered_xml)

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
            extra_nodes, _ = parse_osm_xml(rel_nodes_xml)
            for nid, nobj in extra_nodes.items():
                nodes.setdefault(nid, nobj)

        generated_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        elements = list(nodes.values()) + relations

        payload = {
            "version": 0.6,
            "generator": "RadarMon-Databases (Geofabrik + osmium-tool)",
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Build RadarMon OSM speed camera snapshots")
    parser.add_argument("--out-dir", default="data", help="Output directory for JSON snapshots")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = []
    for code, cfg in COUNTRIES.items():
        summary.append(build_country(code, cfg, out_dir))

    meta = {
        "updated_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": "Data © OpenStreetMap contributors (ODbL 1.0), extracts via Geofabrik GmbH",
        "datasets": summary,
    }
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print("\nDone! Summary:", json.dumps(meta, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
