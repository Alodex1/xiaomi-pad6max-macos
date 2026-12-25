#!/usr/bin/env python3
"""Parse, inspect, and cleanly patch Apple Device Tree (ADT) binaries for yudi.

Unlike naive byte-level patching, this tool parses the full ADT node/property tree
and re-serializes it with strict 4-byte alignment so properties can be cleanly
removed or resized without corrupting the tree.
"""
from __future__ import annotations

import argparse
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

NOTCH_PROPERTIES = (
    "partially-occluded-display",
    "has-round-cornered-mac-display",
)

MACOS27_TEXT_FIXUPS = (
    b"dyld_shared_cache_arm64e.03,5de1134,08060037,1f2003d5\x00"
    b"dyld_shared_cache_arm64e.03,5dfde50,c332082a,e303162a\x00"
    b"appstoreagent,6d3388,412a009021801f91,c12a009021803391\x00"
    b"dyld_shared_cache_arm64e.11,7389ac4,cbce2794,7bd32294\x00"
    b"MenuBarAgent,cf9698,04b00094,20008052\x00"
    b"MenuBarAgent,cff278,0c990094,20008052\x00"
    b"MenuBarAgent,57e134,55b40094,20008052\x00"
    b"MenuBarAgent,583d94,3d9d0094,20008052\x00"
)


@dataclass
class AdtNode:
    properties: List[Tuple[str, int, bytes]] = field(default_factory=list)
    children: List["AdtNode"] = field(default_factory=list)

    @property
    def name(self) -> str:
        for k, _, v in self.properties:
            if k == "name":
                return v.split(b"\x00", 1)[0].decode("latin1")
        return ""

    def find(self, path: str) -> "AdtNode | None":
        parts = [p for p in path.strip("/").split("/") if p]
        cur = self
        for part in parts:
            nxt = next((c for c in cur.children if c.name == part), None)
            if nxt is None:
                return None
            cur = nxt
        return cur

    def delete_property(self, prop_name: str) -> bool:
        before = len(self.properties)
        self.properties = [p for p in self.properties if p[0] != prop_name]
        return len(self.properties) != before

    def set_property(self, prop_name: str, value: bytes, flags: int = 0) -> None:
        for idx, (k, fl, _) in enumerate(self.properties):
            if k == prop_name:
                self.properties[idx] = (k, fl, value)
                return
        self.properties.append((prop_name, flags, value))


def parse_adt(data: bytes) -> AdtNode:
    def read_node(offset: int) -> Tuple[AdtNode, int]:
        n_props, n_children = struct.unpack_from("<II", data, offset)
        offset += 8
        props: List[Tuple[str, int, bytes]] = []
        for _ in range(n_props):
            raw_name = data[offset : offset + 32]
            name = raw_name.split(b"\x00", 1)[0].decode("latin1")
            offset += 32
            raw_size = struct.unpack_from("<I", data, offset)[0]
            offset += 4
            flags = raw_size & 0x80000000
            size = raw_size & 0x7FFFFFFF
            val = data[offset : offset + size]
            offset += (size + 3) & ~3
            props.append((name, flags, val))
        children: List[AdtNode] = []
        for _ in range(n_children):
            child, offset = read_node(offset)
            children.append(child)
        return AdtNode(props, children), offset

    root, end = read_node(0)
    if end != len(data):
        raise ValueError(f"ADT trailing bytes: parsed {end} of {len(data)}")
    return root


def serialize_adt(root: AdtNode) -> bytes:
    out = bytearray()

    def write_node(node: AdtNode) -> None:
        out.extend(struct.pack("<II", len(node.properties), len(node.children)))
        for name, flags, val in node.properties:
            raw_name = name.encode("latin1")
            if len(raw_name) >= 32:
                raise ValueError(f"ADT property name too long: {name!r}")
            out.extend(raw_name + b"\x00" * (32 - len(raw_name)))
            out.extend(struct.pack("<I", flags | len(val)))
            out.extend(val)
            pad = (-len(val)) & 3
            if pad:
                out.extend(b"\x00" * pad)
        for child in node.children:
            write_node(child)

    write_node(root)
    return bytes(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="Inspect and cleanly patch yudi ADT binaries.")
    ap.add_argument("input", type=Path, help="Input .adt file")
    ap.add_argument("-o", "--output", type=Path, default=None, help="Output .adt file")
    ap.add_argument(
        "--remove-notch",
        action="store_true",
        help="Delete partially-occluded-display and has-round-cornered-mac-display from /product",
    )
    ap.add_argument(
        "--no-camera-housing",
        action="store_true",
        help="Remove notch/round-corner keys AND set /product/artwork-device-subtype=0 (keeps Mac17,11 Wi-Fi/identity intact)",
    )
    ap.add_argument(
        "--model",
        type=str,
        default=None,
        help="Override model/sub-product-type/fdr-product-type (e.g. Mac14,7 for non-notched MacBook Pro)",
    )
    ap.add_argument(
        "--soc-name",
        type=str,
        default=None,
        help="Set /product/product-soc-name (e.g. 'Snapdragon 8+ Gen 1') for About This Mac and machdep.cpu.brand_string",
    )
    ap.add_argument(
        "--fairplay-defaults",
        action="store_true",
        help="Ensure /defaults has insecure_hpr=1 and fp-identity-scrambler-version=2 for ACM KE[0] and FairPlay Streaming",
    )
    ap.add_argument(
        "--maxvnodes",
        type=int,
        default=None,
        help="Set /defaults/kern.maxvnodes (e.g. 65536 to double hot VFS vnode cache for faster app launches)",
    )
    ap.add_argument(
        "--macos27-text-fixups",
        action="store_true",
        help="Install all 26C5035r signed-text fixups (QuartzCore BGRA/clone, appstoreagent Data catalog, Launchpad ATX, and zero-cutout MenuBarAgent CenterHUD)",
    )
    ap.add_argument(
        "--verify-roundtrip",
        action="store_true",
        help="Verify lossless parse -> serialize byte identity before patching",
    )
    args = ap.parse_args()

    raw = args.input.read_bytes()
    root = parse_adt(raw)

    if args.verify_roundtrip:
        rebuilt = serialize_adt(root)
        if rebuilt != raw:
            raise SystemExit(f"FAIL: round-trip mismatch ({len(rebuilt)} vs {len(raw)} bytes)")
        print(f"OK: lossless round-trip verified ({len(raw)} bytes)")

    if args.remove_notch or args.no_camera_housing:
        product = root.find("/product")
        if product is None:
            raise SystemExit("ERROR: /product node not found in ADT")
        removed = [p for p in NOTCH_PROPERTIES if product.delete_property(p)]
        print(f"Removed from /product: {removed}")
        if args.no_camera_housing:
            product.set_property("artwork-device-subtype", struct.pack("<I", 0))
            print("Set /product/artwork-device-subtype -> 0")

    if args.model:
        raw_model = args.model.encode("ascii") + b"\x00"
        root.set_property("model", raw_model)
        product = root.find("/product")
        if product is not None:
            product.set_property("sub-product-type", raw_model)
            product.set_property("fdr-product-type", raw_model)
        print(f"Overrode model/sub-product-type/fdr-product-type -> {args.model}")

    if args.soc_name:
        product = root.find("/product")
        if product is None:
            raise SystemExit("ERROR: /product node not found in ADT")
        product.set_property("product-soc-name", args.soc_name.encode("ascii") + b"\x00")
        print(f"Set /product/product-soc-name -> {args.soc_name}")

    if args.fairplay_defaults:
        defaults = root.find("/defaults")
        if defaults is None:
            defaults = AdtNode(properties=[("name", 0, b"defaults\x00")])
            root.children.append(defaults)
        defaults.set_property("insecure_hpr", struct.pack("<I", 1))
        defaults.set_property("fp-identity-scrambler-version", struct.pack("<I", 2))
        print("Set /defaults/insecure_hpr=1 and /defaults/fp-identity-scrambler-version=2")

    if args.maxvnodes is not None:
        if args.maxvnodes < 16384 or args.maxvnodes > 262144:
            raise SystemExit(f"ERROR: --maxvnodes out of safe range [16384..262144]: {args.maxvnodes}")
        defaults = root.find("/defaults")
        if defaults is None:
            defaults = AdtNode(properties=[("name", 0, b"defaults\x00")])
            root.children.append(defaults)
        defaults.set_property("kern.maxvnodes", struct.pack("<I", args.maxvnodes))
        print(f"Set /defaults/kern.maxvnodes={args.maxvnodes}")

    if args.macos27_text_fixups:
        chosen = root.find("/chosen")
        if chosen is None:
            chosen = AdtNode(properties=[("name", 0, b"chosen\x00")])
            root.children.append(chosen)
        chosen.set_property("text-fixups", MACOS27_TEXT_FIXUPS)
        print(f"Set /chosen/text-fixups ({len(MACOS27_TEXT_FIXUPS)} bytes, 8 entries)")

    if args.output is not None:
        out_bytes = serialize_adt(root)
        parse_adt(out_bytes)  # Validate serialized output
        args.output.write_bytes(out_bytes)
        print(f"Wrote {args.output} ({len(out_bytes)} bytes, delta {len(out_bytes) - len(raw):+d} bytes)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
