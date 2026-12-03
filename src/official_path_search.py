"""Snapshot graph, optimistic capacity certificate and equal-budget routing probes."""
from collections import defaultdict, deque
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count
from math import sqrt, inf

def threshold_graph(edges, demand, eps):
    adj = defaultdict(list)
    for key, (a, b, cap) in edges.items():
        if cap + eps >= demand:
            adj[a].append((b, key))
            adj[b].append((a, key))
    for links in adj.values():
        links.sort()
    return adj

def reachable(adj, source):
    seen = {source}
    queue = deque([source])
    while queue:
        for node, _ in adj.get(queue.popleft(), ()):
            if node not in seen:
                seen.add(node)
                queue.append(node)
    return seen

def minimum_cut(edges, src, dst):
    # One undirected capacity per physical link; opposite arcs model net flow.
    residual = defaultdict(dict)
    for a, b, cap in edges.values():
        if cap > 0 and a != b:
            residual[a][b] = residual[a].get(b, 0) + cap
            residual[b][a] = residual[b].get(a, 0) + cap
    total = 0
    while True:
        parent = {src: None}
        queue = deque([src])
        while queue and dst not in parent:
            cur = queue.popleft()
            for nxt, cap in residual[cur].items():
                if cap > 0 and nxt not in parent:
                    parent[nxt] = cur
                    queue.append(nxt)
        if dst not in parent:
            break
        assert src != dst
        amount, child = inf, dst
        while child != src:
            prev = parent[child]
            amount = min(amount, residual[prev][child])
            child = prev
        child = dst
        while child != src:
            prev = parent[child]
            residual[prev][child] -= amount
            residual[child][prev] += amount
            child = prev
        total += amount
    boundary = sorted(key for key,(a,b,cap) in edges.items()
                      if (a in parent) != (b in parent))
    capacity = sum(edges[key][2] for key in boundary)
    assert abs(capacity - total) <= 1e-6 * max(1,abs(total))
    return capacity, boundary

def diagnose(edges, request, eps):
    a, b = request["srcNodeId"], request["dstNodeId"]
    demand = request["requirement"]["bandwidthBps"]
    assert demand > 0 and a != b
    if b in reachable(threshold_graph(edges, demand, eps), a):
        return {"class":"has_single_bandwidth_path"}
    cap, cut = minimum_cut(edges, a, b)
    # Use an outward rounding tolerance for comparing a cut with the wire demand.
    tol = max(eps, 1e-9 * max(cap, demand))
    category = "cut_below_demand" if cap + tol < demand else "split_only"
    return {"class":category, "cut_bps":cap, "demand_bps":demand, "cut_edges":cut}

@dataclass(eq=False)
class Label:
    path: tuple
    ids: tuple
    metrics: tuple
    vector: tuple
    visited: frozenset

def dominates(first, second):
    # Two partial simple paths may have different nodes available for extension.
    return (first.visited <= second.visited and
            all(a <= b for a,b in zip(first.vector, second.vector)))

def search(adj, params, request, *, mode, width, budget, hops, max_paths, formula, accept):
    src, dst = request["srcNodeId"], request["dstNodeId"]
    limits = request["requirement"]
    qos_keys = ("delayMs","jitterMs","ber","packetLossRate")
    def rank(label):
        if mode == "delay":
            return (label.vector[0], label.ids)
        ratios = (value / limits[key] if limits[key] > 0 else (0 if value == 0 else inf)
                  for key,value in zip(qos_keys,label.vector))
        return (max(ratios), label.vector[0], len(label.ids), label.ids)
    root = Label((src,), (), (0,0,0,1), (0,0,0,0), frozenset([src]))
    seq = count()
    heap = [(rank(root),next(seq),root)]
    active = defaultdict(list)
    active[src].append(root)
    expanded = arrived = 0
    while heap and expanded < budget and arrived < max_paths:
        _,_,lab = heappop(heap)
        end = lab.path[-1]
        if mode != "delay" and lab not in active[end]:
            continue
        expanded += 1
        if end == dst:
            arrived += 1
            path = {"nodes":list(lab.path), "linkIds":list(lab.ids),
                    "allocatedBps":limits["bandwidthBps"]}
            if accept(path):
                return path, expanded
            continue
        if len(lab.ids) >= hops:
            continue
        for node,lid in adj.get(end, ()):
            if node in lab.visited:
                continue
            metrics = formula.extend_path(*lab.metrics,params[lid])
            if formula.exceeds_qos(metrics,limits,formula.EPS):
                continue
            v = (metrics[0],sqrt(metrics[1]),metrics[2],1.0-metrics[3])
            nxt = Label(lab.path+(node,),lab.ids+(lid,),metrics,v,lab.visited|{node})
            if mode != "delay":
                labels = active[node]
                if any(dominates(old,nxt) for old in labels):
                    continue
                labels[:] = [old for old in labels if not dominates(nxt,old)]
                labels.append(nxt)
                labels.sort(key=rank)
                del labels[width:]
                if nxt not in labels:
                    continue
            heappush(heap,(rank(nxt),next(seq),nxt))
    return None, expanded


def least_peak_then_delay(graph, source, destination, budget):
    """先求能达到的最小最大超订，再在该界限内求最短时延；两次搜索共用节点扩展预算。"""
    if source == destination or budget <= 0:
        return None, None, 0, "no_search"
    remaining = budget
    ceiling = None
    for measure_peak in (True, False):
        queue = [(0, source)]
        best = {source: 0}
        parent = {}
        while queue and remaining:
            value, here = heappop(queue)
            if value != best[here]:
                continue
            remaining -= 1
            if here == destination:
                break
            for neighbour, lid, excess, delay in graph.get(here, ()):
                if not measure_peak and excess > ceiling:
                    continue
                updated = max(value, excess) if measure_peak else value + delay
                if updated < best.get(neighbour, inf):
                    best[neighbour] = updated
                    parent[neighbour] = (here, lid)
                    heappush(queue, (updated, neighbour))
        else:
            reason = "budget_exhausted" if not remaining and queue else "no_lower_peak_route"
            return None, ceiling, budget - remaining, reason
        if measure_peak:
            ceiling = value
            continue
        nodes, links = [destination], []
        while nodes[-1] != source:
            previous, link = parent[nodes[-1]]
            nodes.append(previous)
            links.append(link)
        return (list(reversed(nodes)), list(reversed(links)), value), ceiling, budget - remaining, "candidate"
