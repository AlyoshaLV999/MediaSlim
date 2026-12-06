from __future__ import annotations

from .imaging import hamming64


class BKTree:
    def __init__(self):
        self.root = None

    def add(self, value: int, index: int) -> None:
        if self.root is None:
            self.root = [value, [index], {}]
            return

        node = self.root
        while True:
            distance = hamming64(value, node[0])

            if distance == 0:
                node[1].append(index)
                return

            child = node[2].get(distance)
            if child is None:
                node[2][distance] = [value, [index], {}]
                return
            node = child

    def query(
        self,
        value: int,
        max_distance: int,
    ) -> list[int]:
        if self.root is None:
            return []

        out: list[int] = []
        stack = [self.root]

        while stack:
            node = stack.pop()
            distance = hamming64(value, node[0])

            if distance <= max_distance:
                out.extend(node[1])

            lo = distance - max_distance
            hi = distance + max_distance

            for edge_distance, child in node[2].items():
                if lo <= edge_distance <= hi:
                    stack.append(child)

        return out
