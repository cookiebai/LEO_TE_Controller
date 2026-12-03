"""Lossless node-SID compression of a physical path using unique hop-shortest subpaths."""

from collections import deque


class SIDCompressor:
    def __init__(self, graph):
        self.graph = graph
        self._next = {}

    def unique_next_hops(self, target):
        """One deterministic next hop only when the shortest path is unique."""
        if target in self._next:
            return self._next[target]
        distance, count, hops = {target: 0}, {target: 1}, {}
        queue = deque([target])
        while queue:
            current = queue.popleft()
            for previous in self.graph.predecessors(current):
                candidate = distance[current] + 1
                if previous not in distance:
                    distance[previous], count[previous] = candidate, count[current]
                    hops[previous] = current
                    queue.append(previous)
                elif distance[previous] == candidate:
                    count[previous] = min(2, count[previous] + count[current])
        result = {node: hop for node, hop in hops.items() if count[node] == 1}
        self._next[target] = result
        return result

    def compress(self, path):
        if len(path) < 2 or len(set(path)) != len(path) or any(not self.graph.has_edge(a,b) for a,b in zip(path,path[1:])):
            raise ValueError('Expected a live, loop-free directed physical path')
        # Dynamic programming over subpaths: a SID can represent a multi-hop
        # interval exactly when its unique hop-shortest route is that interval.
        depth = [0] + [len(path)]*(len(path)-1)
        predecessor = [-1]*len(path)
        for end in range(1,len(path)):
            next_hops = self.unique_next_hops(path[end])
            for start in range(end-1,-1,-1):
                if next_hops.get(path[start]) != path[start+1]:
                    break
                if depth[start]+1 <= depth[end]:
                    depth[end],predecessor[end]=depth[start]+1,start
        segments=[]; end=len(path)-1
        while end>0:
            if predecessor[end] < 0:
                raise ValueError('Physical path cannot be represented by node SIDs')
            segments.append(path[end]);end=predecessor[end]
        return list(reversed(segments))


def forwarding_steps(path, segments):
    """Return (current node, segment destination, physical next hop) triples."""
    if not segments or segments[-1] != path[-1]:
        raise ValueError('Segments must include the destination')
    steps=[]; start=0
    for segment in segments:
        end=path.index(segment,start+1)
        steps.extend((path[i],segment,path[i+1]) for i in range(start,end))
        start=end
    return steps
