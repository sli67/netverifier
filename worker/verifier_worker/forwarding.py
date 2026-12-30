"""Per-prefix forwarding graphs, and the properties they decide.

A probe packet answers whether one address is delivered. An engineer often asks
about a prefix instead: does a device forward towards it, through whom, over how
many next hops. Those properties follow from the graph of forwarding decisions
all devices make for exactly that prefix, in the sense of Config2Spec (NSDI '20):

    reachability     some path from the device ends at a device that accepts the prefix
    isolation        the device takes part in forwarding for the prefix, but no path is accepted
    waypointing      every accepted path from the device passes through the waypoint
    load_balancing   the device can reach the prefix over exactly this many next-hop devices

A device with no part in the graph has none of these properties. A transit link's
subnet is delivered to the link, not accepted by a device, so devices that route
to it are isolated from it in this sense, and devices without a route are not.

The graph comes from Batfish alone, so no model is involved. A server that offers
forwardingBehaviorTable resolves every next hop itself. On a standard server the
same graph is derived from the main routing tables, which can differ where a
recursive next hop has several resolutions.
"""

import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from ipaddress import ip_address, ip_network
from typing import Any

PROPERTIES = ("reachability", "isolation", "waypointing", "load_balancing")
MAX_RESOLUTION = 8
LOOPBACK = re.compile(r"^(lo|loopback)", re.I)


@dataclass
class Graph:
    """Forwarding decisions for one prefix."""

    next_hops: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    accepts: set[str] = field(default_factory=set)
    # Devices that deliver to the attached subnet, or hold a route they cannot use.
    stops: dict[str, str] = field(default_factory=dict)

    @property
    def members(self) -> set[str]:
        linked = {n for n, hops in self.next_hops.items() if hops}
        return linked | self.accepts | {h for hops in self.next_hops.values() for h in hops}

    def reaching(self, without: str | None = None) -> set[str]:
        """Devices with an accepted path, optionally with one device taken out."""
        before = defaultdict(set)
        for node, hops in self.next_hops.items():
            for hop in hops:
                before[hop].add(node)
        seen, stack = set(), [n for n in self.accepts if n != without]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(n for n in before[node] if n != without)
        return seen


class Forwarding:
    """All devices' forwarding in one snapshot."""

    def __init__(self, bf: Any, snapshot: str):
        self.owners: dict[str, set[str]] = defaultdict(set)
        for _, r in bf.q.ipOwners().answer(snapshot=snapshot).frame().iterrows():
            self.owners[str(r["IP"])].add(str(r["Node"]))
        self.graphs: dict[str, Graph] = defaultdict(Graph)
        if hasattr(bf.q, "forwardingBehaviorTable"):
            self._from_table(bf, snapshot)
        else:
            self._from_routes(bf, snapshot)

    def _from_table(self, bf: Any, snapshot: str) -> None:
        links: dict[tuple[str, str], set[str]] = defaultdict(set)
        for _, r in bf.q.layer1Edges().answer(snapshot=snapshot).frame().iterrows():
            a, b = r["Interface"], r["Remote_Interface"]
            links[a.hostname, a.interface].add(b.hostname)
            links[b.hostname, b.interface].add(a.hostname)
        blocked: set[tuple[str, str]] = set()
        for _, r in bf.q.forwardingBehaviorTable().answer(snapshot=snapshot).frame().iterrows():
            node, prefix, action = str(r["Node"]), str(r["Prefix"]), str(r["Action"]).lower()
            interface, address = _text(r["Next_Hop_Interface"]), _text(r["Next_Hop_IP"])
            graph = self.graphs[prefix]
            if action == "forwarded":
                hops = links.get((node, interface)) or self.owners.get(address or "", set())
                graph.next_hops[node] |= hops
                if not hops:
                    graph.stops[node] = f"next hop {address or interface} is not a device in this snapshot"
            elif action == "accepted":
                graph.accepts.add(node)
            elif action == "delivered_to_subnet":
                graph.stops[node] = f"delivered to the subnet on {interface}"
            else:
                blocked.add((node, prefix))
                detail = _text(r["Resolution"]) if "filter" in action else f"next hop {address}"
                graph.stops[node] = f"{action.replace('_', ' ')} ({detail})"
        for node, prefix in blocked:
            self.graphs[prefix].next_hops.pop(node, None)

    def _from_routes(self, bf: Any, snapshot: str) -> None:
        blocked = _blocked_interfaces(bf, snapshot)
        # (node, vrf) -> prefix -> rows
        tables: dict[tuple[str, str], dict[Any, list[dict]]] = defaultdict(lambda: defaultdict(list))
        for _, r in bf.q.routes().answer(snapshot=snapshot).frame().iterrows():
            tables[str(r["Node"]), str(r["VRF"])][ip_network(str(r["Network"]))].append(r)
        for (node, _), table in tables.items():
            resolver = _Resolver(table)
            for prefix, rows in table.items():
                graph = self.graphs[str(prefix)]
                for r in rows:
                    self._add(graph, node, r, resolver, blocked)

    def _add(self, graph: Graph, node: str, row: Any, resolver: "_Resolver", blocked: set[tuple[str, str]]) -> None:
        interface = str(row["Next_Hop_Interface"])
        if row["Protocol"] in ("connected", "local"):
            if (node, interface) in blocked:
                graph.stops[node] = f"blocked by the outgoing filter on {interface}"
            elif row["Protocol"] == "local" or LOOPBACK.match(interface):
                graph.accepts.add(node)
            else:
                graph.stops[node] = f"delivered to the subnet on {interface}"
            return
        if interface.lower().startswith("null"):
            graph.stops[node] = "discarded"
            return
        hops = resolver.resolve(str(row["Next_Hop_IP"]))
        if not hops:
            graph.stops[node] = f"next hop {row['Next_Hop_IP']} cannot be resolved"
        for address in hops:
            owners = self.owners.get(address, set()) - {node}
            graph.next_hops[node] |= owners
            if not owners:
                graph.stops[node] = f"next hop {address} is not a device in this snapshot"

    def holds(self, kind: str, node: str, prefix: str, waypoint: str | None = None, count: int | None = None) -> bool:
        graph = self.graphs.get(prefix)
        if graph is None or node not in graph.members:
            return False
        reaches = node in graph.reaching()
        if kind == "isolation":
            return not reaches
        if not reaches or kind == "reachability":
            return reaches
        if kind == "waypointing":
            return node != waypoint and node not in graph.reaching(without=waypoint)
        # A device that accepts the prefix itself has no next hops to balance over.
        hops = len(graph.next_hops.get(node, ()))
        return hops == count if count and count > 1 else hops > 1

    def describe(self, node: str, prefix: str) -> str:
        """What the device does with the prefix now, in one line."""
        graph = self.graphs.get(prefix)
        if graph is None:
            return f"no device has a route for {prefix}"
        parts = []
        if node in graph.accepts:
            parts.append("accepts it")
        if hops := sorted(graph.next_hops.get(node, ())):
            parts.append(f"forwards to {', '.join(hops)}")
        if node in graph.stops:
            parts.append(graph.stops[node])
        if not parts:
            return f"{node} has no route for {prefix}"
        path = "a path is accepted" if node in graph.reaching() else "no path is accepted"
        return f"{node} {' and '.join(parts)}; {path}"

    def table(self, prefix: str) -> str:
        """What every device does with one prefix, devices with the same decision together."""
        graph = self.graphs.get(prefix)
        if graph is None:
            return f"No device has a route for exactly {prefix}."
        groups: dict[str, list[str]] = defaultdict(list)
        for node in graph.members | graph.stops.keys():
            groups[self.describe(node, prefix).removeprefix(f"{node} ")].append(node)
        lines = [f"- {what}: {', '.join(sorted(nodes))}" for what, nodes in sorted(groups.items(), key=lambda g: -len(g[1]))]
        return "\n".join(lines) + "\nDevices not listed have no route for exactly this prefix."

    def reachable_pairs(self) -> set[tuple[str, str]]:
        return {(node, prefix) for prefix, graph in self.graphs.items() for node in graph.reaching()}


def _text(value: Any) -> str | None:
    return None if value is None or value != value else str(value)


class _Resolver:
    """Follow a next hop through one routing table to the addresses on attached links."""

    def __init__(self, table: dict[Any, list[dict]]):
        self.table = table
        self.lengths = sorted({p.prefixlen for p in table}, reverse=True)
        self.known: dict[str, set[str]] = {}

    def resolve(self, address: str, depth: int = 0) -> set[str]:
        if address in self.known:
            return self.known[address]
        out: set[str] = set()
        try:
            target = ip_address(address)
        except ValueError:
            return out
        for length in self.lengths:
            rows = self.table.get(ip_network((target, length), strict=False))
            if not rows:
                continue
            for r in rows:
                if r["Protocol"] in ("connected", "local"):
                    out.add(address)
                elif depth < MAX_RESOLUTION:
                    out |= self.resolve(str(r["Next_Hop_IP"]), depth + 1)
            break
        if depth == 0:
            self.known[address] = out
        return out


def _blocked_interfaces(bf: Any, snapshot: str) -> set[tuple[str, str]]:
    """Interfaces whose outgoing filter permits nothing at all."""
    frame = bf.q.interfaceProperties(properties="Outgoing_Filter_Name").answer(snapshot=snapshot).frame()
    named = [(r["Interface"].hostname, r["Interface"].interface, r["Outgoing_Filter_Name"])
             for _, r in frame.iterrows() if r["Outgoing_Filter_Name"]]
    if not named:
        return set()
    from . import specifiers

    out = set()
    for node, interface, name in named:
        permits = bf.q.searchFilters(nodes=specifiers.node(node), filters=name, action="permit").answer(snapshot=snapshot).frame()
        if permits.empty:
            out.add((node, interface))
    return out


def parse_table(text: str) -> list[dict[str, Any]]:
    """Forwarding properties a request lists as CSV with a desired,type,node,prefix,... header.

    A formal list is taken as written: a model restating hundreds of rows can only lose some.
    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if {"desired", "type", "node", "prefix"} <= {c.strip().lower() for c in line.split(",")}), None)
    if start is None:
        return []
    rows = []
    for raw in csv.DictReader(io.StringIO("\n".join(lines[start:]))):
        row = {str(k).strip().lower(): (v or "").strip() for k, v in raw.items() if k and not isinstance(v, list)}
        if row.get("type") not in PROPERTIES or row.get("desired") not in ("present", "absent"):
            continue
        try:
            prefix = str(ip_network(row["prefix"], strict=False))
        except ValueError:
            continue
        rows.append({
            "property": row["type"], "node": row["node"].lower(), "prefix": prefix, "expect": row["desired"],
            "waypoint": row.get("waypoint", "").lower() or None,
            "count": int(row["num_routes"]) if row.get("num_routes", "").isdigit() else None,
        })
    return rows
