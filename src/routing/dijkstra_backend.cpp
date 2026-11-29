#include "routing/dijkstra_backend.h"
#include <algorithm>
#include <queue>
#include <tuple>
#include <utility>

void DijkstraBackend::build(
    uint32_t num_nodes,
    const std::vector<std::tuple<uint32_t, uint32_t, uint32_t, uint8_t>>& raw_edges)
{
    num_nodes_ = num_nodes;
    offsets_.assign(num_nodes_ + 1, 0);
    edges_.clear();

    for (const auto& e : raw_edges) {
        uint32_t u = std::get<0>(e);
        if (u < num_nodes_) {
            offsets_[u + 1]++;
        }
    }

    for (uint32_t i = 1; i <= num_nodes_; ++i) {
        offsets_[i] += offsets_[i - 1];
    }

    edges_.resize(offsets_[num_nodes_]);
    std::vector<uint32_t> cursor = offsets_;

    for (const auto& e : raw_edges) {
        uint32_t u = std::get<0>(e);
        uint32_t v = std::get<1>(e);
        uint32_t w = std::get<2>(e);
        uint8_t mode = std::get<3>(e);
        if (u < num_nodes_ && v < num_nodes_) {
            edges_[cursor[u]++] = {v, w, mode};
        }
    }
}

void DijkstraBackend::buildFromCHGraph(const CHGraph& graph) {
    std::vector<std::tuple<uint32_t, uint32_t, uint32_t, uint8_t>> raw_edges;
    raw_edges.reserve(graph.fwd_edges.size());

    for (uint32_t u = 0; u < graph.num_nodes; ++u) {
        for (uint32_t e = graph.first_fwd[u]; e != NO_EDGE; e = graph.fwd_edges[e].next) {
            const auto& edge = graph.fwd_edges[e];
            if (!edge.isShortcut()) {
                raw_edges.emplace_back(u, edge.target, edge.weight_ds, edge.transport_mode);
            }
        }
    }
    build(graph.num_nodes, raw_edges);
}

void DijkstraBackend::buildFromCHGraphQuery(const CHGraphQuery& graph) {
    std::vector<std::tuple<uint32_t, uint32_t, uint32_t, uint8_t>> raw_edges;
    raw_edges.reserve(graph.fwd_hot.size());

    for (uint32_t u = 0; u < graph.num_nodes; ++u) {
        uint32_t start = graph.fwd_offset[u];
        uint32_t end   = graph.fwd_offset[u + 1];
        for (uint32_t e = start; e < end; ++e) {
            if (graph.fwd_cold[e].mid_node == NO_SHORTCUT) {
                raw_edges.emplace_back(u,
                                       graph.fwd_hot[e].target,
                                       graph.fwd_hot[e].weight_ds,
                                       graph.fwd_hot[e].transport_mode);
            }
        }
    }
    build(graph.num_nodes, raw_edges);
}

void DijkstraBackend::setEdgeWeight(uint32_t edge_id, uint32_t weight_ds) {
    if (edge_id < edges_.size()) {
        edges_[edge_id].weight_ds = weight_ds;
    }
}

uint32_t DijkstraBackend::dist_nodes(uint32_t source, uint32_t target, uint8_t mode) {
    return route_nodes(source, target, mode).dist_ds;
}

BackendRouteResult DijkstraBackend::route_nodes(uint32_t source, uint32_t target, uint8_t mode) {
    BackendRouteResult res;
    if (source >= num_nodes_ || target >= num_nodes_) {
        return res;
    }
    if (source == target) {
        res.valid = true;
        res.dist_ds = 0;
        res.path_nodes = {source};
        return res;
    }

    std::vector<uint32_t> dist(num_nodes_, W_INF);
    std::vector<uint32_t> parent(num_nodes_, NO_EDGE);

    using PQItem = std::pair<uint32_t, uint32_t>; // (dist_ds, node)
    std::priority_queue<PQItem, std::vector<PQItem>, std::greater<PQItem>> pq;

    dist[source] = 0;
    pq.push({0, source});

    while (!pq.empty()) {
        auto [d, u] = pq.top();
        pq.pop();

        if (d > dist[u]) continue;
        if (u == target) break; // Stopping criterion (tất cả trọng số >= 0)

        uint32_t start = offsets_[u];
        uint32_t end   = offsets_[u + 1];
        for (uint32_t e = start; e < end; ++e) {
            const auto& edge = edges_[e];
            if (!(edge.mode & mode)) continue;
            if (edge.weight_ds >= W_INF) continue;

            uint32_t nd = sat_add(d, edge.weight_ds);
            if (nd < dist[edge.to]) {
                dist[edge.to] = nd;
                parent[edge.to] = u;
                pq.push({nd, edge.to});
            }
        }
    }

    if (dist[target] >= W_INF) {
        return res;
    }

    res.valid = true;
    res.dist_ds = dist[target];

    // Truy vết ngược từ target về source
    std::vector<uint32_t> rev_path;
    uint32_t cur = target;
    while (cur != NO_EDGE) {
        rev_path.push_back(cur);
        if (cur == source) break;
        cur = parent[cur];
    }
    std::reverse(rev_path.begin(), rev_path.end());
    res.path_nodes = std::move(rev_path);
    return res;
}
