// Cross-platform large file seek
#ifdef _WIN32
  #define fseek64 _fseeki64
#else
  #define fseek64 fseeko64
#endif

#include "snap_tree.h"
#include "haversine.h"

#include <algorithm>
#include <cassert>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <limits>
#include <queue>
#include <stdexcept>
#include <vector>
#include <iostream>
#include <chrono>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

// Internal helpers

// Entry dùng khi build: đại diện cho 1 cạnh
struct EdgeEntry {
    double   min_lat, min_lon, max_lat, max_lon; // BBox của đoạn u→v
    double   cx, cy;   // centroid để STR sort
    uint32_t u, v;
};

static double clamp(double val, double lo, double hi) {
    return val < lo ? lo : (val > hi ? hi : val);
}

// Lower-bound squared distance (m²) từ điểm Q tới BBox của node (dùng để prune an toàn).
// Quy đổi sang mét với cos(max_abs_lat) và hệ số an toàn 0.995 để luôn <= haversine thực tế,
// tránh lỗi prune nhầm tại vĩ độ cao (VD: Washington 47.6°N).
static double minDistSqMeters(double qlat, double qlon, const STRNode& n) {
    double clat = clamp(qlat, n.min_lat, n.max_lat);
    double clon = clamp(qlon, n.min_lon, n.max_lon);
    double dlat = clat - qlat;
    double dlon = clon - qlon;
    double max_abs_lat = std::max({std::fabs(qlat), std::fabs(n.min_lat), std::fabs(n.max_lat)});
    double cos_lb = std::cos(std::min(89.9, max_abs_lat) * (M_PI / 180.0));
    static constexpr double DEG_TO_M_LB = 111000.0 * 0.995;
    double dy = dlat * DEG_TO_M_LB;
    double dx = dlon * DEG_TO_M_LB * cos_lb;
    return dx * dx + dy * dy;
}

// Chiếu điểm Q lên đoạn (U, V), trả về t ∈ [0,1] và tọa độ điểm chiếu
// Dùng hệ tọa độ phẳng cục bộ (equirectangular) với hiệu chỉnh cos(lat)
// để dot product có đơn vị nhất quán (mét).
// lat_ref = trung bình vĩ độ của đoạn → cos(lat_ref) hiệu chỉnh kinh độ → mét.
static void projectPointOnSegment(
    double qlat, double qlon,
    double ulat, double ulon,
    double vlat, double vlon,
    double& t_out, double& proj_lat, double& proj_lon)
{
    // Vĩ độ tham chiếu: trung bình đoạn (tránh sai số lớn khi đoạn dài)
    static constexpr double DEG_TO_M_LAT = 111000.0; // 1 degree lat ≈ 111 km
    double lat_ref = (ulat + vlat) * 0.5;
    double cos_lat = std::cos(lat_ref * (M_PI / 180.0));

    // Chuyển sang đơn vị mét (equirectangular xấp xỉ cục bộ)
    double qy = qlat * DEG_TO_M_LAT;
    double qx = qlon * DEG_TO_M_LAT * cos_lat;
    double uy = ulat * DEG_TO_M_LAT;
    double ux = ulon * DEG_TO_M_LAT * cos_lat;
    double vy = vlat * DEG_TO_M_LAT;
    double vx = vlon * DEG_TO_M_LAT * cos_lat;

    double dx = vx - ux;
    double dy = vy - uy;
    double len2 = dx * dx + dy * dy;

    if (len2 < 1e-6) {
        // Cạnh suy biến (u == v sau khi quy đổi mét)
        t_out = 0.0;
        proj_lat = ulat;
        proj_lon = ulon;
        return;
    }

    double t = ((qx - ux) * dx + (qy - uy) * dy) / len2;
    t = clamp(t, 0.0, 1.0);

    // Điểm chiếu trả về theo lat/lon gốc (nội suy tuyến tính)
    proj_lat = ulat + t * (vlat - ulat);
    proj_lon = ulon + t * (vlon - ulon);
    t_out    = t;
}


// tạo cây STR-TREE với đệ quy từ dưới lên


// Xây một nhóm entries thành 1 leaf STRNode
static STRNode makeLeaf(const EdgeEntry& e) {
    STRNode n;
    n.min_lat     = e.min_lat;
    n.min_lon     = e.min_lon;
    n.max_lat     = e.max_lat;
    n.max_lon     = e.max_lon;
    n.child_start = 0;
    n.child_end   = LEAF_FLAG;   // is_leaf=true, childEnd=0
    n.edge_u      = e.u;
    n.edge_v      = e.v;
    return n;
}

// Xây internal node bao phủ [begin, end) trong nodes[]
static STRNode makeInternal(const std::vector<STRNode>& nodes,
                            uint32_t begin, uint32_t end) {
    STRNode n;
    n.min_lat = std::numeric_limits<double>::max();
    n.min_lon = std::numeric_limits<double>::max();
    n.max_lat = std::numeric_limits<double>::lowest();
    n.max_lon = std::numeric_limits<double>::lowest();

    for (uint32_t i = begin; i < end; ++i) {
        n.min_lat = std::min(n.min_lat, nodes[i].min_lat);
        n.min_lon = std::min(n.min_lon, nodes[i].min_lon);
        n.max_lat = std::max(n.max_lat, nodes[i].max_lat);
        n.max_lon = std::max(n.max_lon, nodes[i].max_lon);
    }
    n.child_start = begin;
    n.child_end   = end;   // bit31 = 0 → internal
    n.edge_u      = 0;
    n.edge_v      = 0;
    return n;
}

// Hàm sort 1 mảng các STRNode theo thuật toán Sort-Tile-Recursive (STR)
static void strSortNodes(std::vector<STRNode>& nodes, int lo, int hi, int leaf_cap) {
    int count = hi - lo;
    if (count <= leaf_cap) return;

    int num_chunks = (count + leaf_cap - 1) / leaf_cap;
    int grid_dim = static_cast<int>(std::ceil(std::sqrt(static_cast<double>(num_chunks))));

    // Tính số chunk mỗi dải (strip) để strip_size luôn là bội số của leaf_cap
    // Đảm bảo rằng việc gom leaf_cap phần tử không bị cắt ngang dải (strip)
    int chunks_per_strip = (num_chunks + grid_dim - 1) / grid_dim;
    int strip_size = chunks_per_strip * leaf_cap;

    // Sort theo trục X (vĩ độ)
    std::sort(nodes.begin() + lo, nodes.begin() + hi,
              [](const STRNode& a, const STRNode& b) {
                  return (a.min_lat + a.max_lat) < (b.min_lat + b.max_lat);
              });

    for (int s = lo; s < hi; s += strip_size) {
        int s_end = std::min(s + strip_size, hi);
        // Sort theo trục Y (kinh độ)
        std::sort(nodes.begin() + s, nodes.begin() + s_end,
                  [](const STRNode& a, const STRNode& b) {
                      return (a.min_lon + a.max_lon) < (b.min_lon + b.max_lon);
                  });
    }
}

static void buildBottomUpSTR(const std::vector<EdgeEntry>& entries,
                             int leaf_cap,
                             std::vector<STRNode>& out_nodes)
{
    if (entries.empty()) return;

    std::vector<STRNode> current_level;
    current_level.reserve(entries.size());
    for (const auto& e : entries) {
        current_level.push_back(makeLeaf(e));
    }

    out_nodes.reserve(entries.size() + entries.size() / leaf_cap * 2);

    while (current_level.size() > 1) {
        strSortNodes(current_level, 0, static_cast<int>(current_level.size()), leaf_cap);

        uint32_t level_start = static_cast<uint32_t>(out_nodes.size());
        out_nodes.insert(out_nodes.end(), current_level.begin(), current_level.end());
        uint32_t level_end = static_cast<uint32_t>(out_nodes.size());

        int num_parents = (static_cast<int>(current_level.size()) + leaf_cap - 1) / leaf_cap;
        std::vector<STRNode> next_level;
        next_level.reserve(num_parents);

        for (uint32_t i = level_start; i < level_end; i += leaf_cap) {
            uint32_t end_i = std::min(i + static_cast<uint32_t>(leaf_cap), level_end);
            next_level.push_back(makeInternal(out_nodes, i, end_i));
        }
        current_level = std::move(next_level);
    }

    if (!current_level.empty()) {
        out_nodes.push_back(current_level[0]);
    }

    // Lật ngược mảng để root nằm ở index 0
    std::reverse(out_nodes.begin(), out_nodes.end());

    // Cập nhật lại child_start/child_end vì index đã bị đảo
    uint32_t sz = static_cast<uint32_t>(out_nodes.size());
    for (auto& n : out_nodes) {
        if (!isLeaf(n)) {
            uint32_t old_start = n.child_start;
            uint32_t old_end   = n.child_end & ~LEAF_FLAG; // An toàn cắt LEAF_FLAG
            n.child_start = sz - old_end;
            n.child_end   = sz - old_start;
        }
    }
}

SnapTree buildSnapTreeQuery(const CHGraphQuery& graph, int leaf_capacity) {
    // ... [giữ nguyên code cũ vì vẫn dùng trong một số trường hợp] ...
    // Note: To save space in prompt, I will keep the function above intact
    // and just append buildSnapTreeFromFile right after it.
    auto t0 = std::chrono::steady_clock::now();
    std::cout << "=== Building SnapTree from Online Graph ===\n";

    if (graph.num_nodes == 0) return {};

    std::vector<EdgeEntry> entries;
    entries.reserve(graph.fwd_hot.size());

    for (uint32_t u = 0; u < graph.num_nodes; ++u) {
        double ulat = graph.lat[u];
        double ulon = graph.lon[u];

        uint32_t fwd_start = graph.fwd_offset[u];
        uint32_t fwd_end   = graph.fwd_offset[u + 1];

        for (uint32_t i = fwd_start; i < fwd_end; i++) {
            uint32_t v = graph.fwd_hot[i].target;
            
            // Skip shortcuts!
            if (graph.fwd_cold[i].mid_node != (uint32_t)-1) continue;

            if (v < graph.num_nodes) {
                double vlat = graph.lat[v];
                double vlon = graph.lon[v];

                EdgeEntry ee;
                ee.min_lat = std::min(ulat, vlat);
                ee.min_lon = std::min(ulon, vlon);
                ee.max_lat = std::max(ulat, vlat);
                ee.max_lon = std::max(ulon, vlon);
                ee.cx = (ulat + vlat) * 0.5;
                ee.cy = (ulon + vlon) * 0.5;
                ee.u  = u;
                ee.v  = v;
                entries.push_back(ee);
            }
        }
    }

    std::cout << "  Filtering left " << entries.size() << " actual road segments (non-shortcuts)\n";

    SnapTree tree;
    if (entries.empty()) return tree;

    std::vector<STRNode> flat_nodes;
    buildBottomUpSTR(entries, leaf_capacity, flat_nodes);
    tree.nodes = std::move(flat_nodes);
    tree.num_graph_nodes = graph.num_nodes;
    tree.num_graph_edges = static_cast<uint32_t>(entries.size());
    
    auto t1 = std::chrono::steady_clock::now();
    double total_sec = std::chrono::duration<double>(t1 - t0).count();
    std::cout << "=== SnapTree built in " << total_sec << " seconds, " 
              << tree.nodes.size() << " nodes created ===\n\n";

    return tree;
}

// ---------------------------------------------------------
// buildSnapTree
// ---------------------------------------------------------
SnapTree buildSnapTree(const CHGraph& graph, int leaf_capacity) {
    if (graph.num_nodes == 0) return {};

    // Thu thập tất cả forward edges
    std::vector<EdgeEntry> entries;
    entries.reserve(graph.fwd_edges.size());

    for (uint32_t u = 0; u < graph.num_nodes; ++u) {
        double ulat = graph.lat[u];
        double ulon = graph.lon[u];

        // Duyệt linked list forward edges của u
        uint32_t eidx = graph.first_fwd[u];
        while (eidx != NO_EDGE) {
            const CHEdge& e = graph.fwd_edges[eidx];
            uint32_t v = e.target;

            if (v < graph.num_nodes) {
                double vlat = graph.lat[v];
                double vlon = graph.lon[v];

                EdgeEntry ee;
                ee.min_lat = std::min(ulat, vlat);
                ee.min_lon = std::min(ulon, vlon);
                ee.max_lat = std::max(ulat, vlat);
                ee.max_lon = std::max(ulon, vlon);
                ee.cx = (ulat + vlat) * 0.5;
                ee.cy = (ulon + vlon) * 0.5;
                ee.u  = u;
                ee.v  = v;
                entries.push_back(ee);
            }

            eidx = e.next;
        }
    }

    if (entries.empty()) return {};

    uint32_t total_edges = static_cast<uint32_t>(entries.size());

    // Ước tính số STRNode: ~1.3 × (N / leaf_capacity) cho cây cân bằng
    std::vector<STRNode> flat_nodes;
    
    buildBottomUpSTR(entries, leaf_capacity, flat_nodes);

    SnapTree tree;
    tree.nodes           = std::move(flat_nodes);
    tree.num_graph_nodes = graph.num_nodes;
    tree.num_graph_edges = total_edges;
    return tree;
}


// snapNearest — Best-First Search với pruning
//thuật toán Best First Search với Priority queue và cắt tỉa nếu >d_best

template <typename GraphT>
static inline void extractGraphCoord(const GraphT& g, uint32_t u, double& out_lat, double& out_lon) noexcept {
    out_lat = g.lat[u];
    out_lon = g.lon[u];
}

struct InterleavedCoordsView {
    uint32_t num_nodes;
    const LatLonPair* coords;
};

static inline void extractGraphCoord(const InterleavedCoordsView& g, uint32_t u, double& out_lat, double& out_lon) noexcept {
    out_lat = g.coords[u].lat;
    out_lon = g.coords[u].lon;
}

template <typename GraphT, typename FilterFn>
static SnapResult snapNearestImpl(const SnapTree& tree,
                                  const GraphT&  graph,
                                  double qlat, double qlon,
                                  FilterFn&& edge_filter)
{
    SnapResult best;
    best.dist_m = std::numeric_limits<double>::max();

    if (tree.nodes.empty()) return best;

    // Priority queue: {min_dist_sq_m, node_idx}
    using PQItem = std::pair<double, uint32_t>;
    std::priority_queue<PQItem, std::vector<PQItem>, std::greater<PQItem>> pq;

    // Push root (index 0)
    double root_dist = minDistSqMeters(qlat, qlon, tree.nodes[0]);
    pq.push({root_dist, 0});

    while (!pq.empty()) {
        auto [dist_sq_m, idx] = pq.top();
        pq.pop();

        // Pruning: nếu lower-bound dist_m² tới bbox >= best.dist_m², bỏ toàn bộ subtree
        if (best.valid && dist_sq_m >= best.dist_m * best.dist_m) continue;

        const STRNode& node = tree.nodes[idx];

        if (isLeaf(node)) {
            // Tính khoảng cách thực đến cạnh (edge_u → edge_v)
            uint32_t u = node.edge_u;
            uint32_t v = node.edge_v;

            if (u >= graph.num_nodes || v >= graph.num_nodes) continue;
            if (!edge_filter(u, v)) continue;

            double ulat = 0.0, ulon = 0.0, vlat = 0.0, vlon = 0.0;
            extractGraphCoord(graph, u, ulat, ulon);
            extractGraphCoord(graph, v, vlat, vlon);

            double t, proj_lat, proj_lon;
            projectPointOnSegment(qlat, qlon, ulat, ulon, vlat, vlon,
                                  t, proj_lat, proj_lon);

            double dist = haversine(qlat, qlon, proj_lat, proj_lon);

            if (dist < best.dist_m) {
                best.dist_m  = dist;
                best.edge_u  = u;
                best.edge_v  = v;
                best.t       = t;
                best.proj_lat = proj_lat;
                best.proj_lon = proj_lon;
                best.valid   = true;
            }
        } else {
            // Internal node: push tất cả children
            for (uint32_t c = childStart(node); c < childEnd(node); ++c) {
                double cd = minDistSqMeters(qlat, qlon, tree.nodes[c]);
                if (!best.valid || cd < best.dist_m * best.dist_m) {
                    pq.push({cd, c});
                }
            }
        }
    }

    return best;
}

SnapResult snapNearest(const SnapTree& tree, const CHGraph& graph, double qlat, double qlon) {
    return snapNearestImpl(tree, graph, qlat, qlon, [](uint32_t, uint32_t) { return true; });
}

SnapResult snapNearestQuery(const SnapTree& tree, const CHGraphQuery& graph, double qlat, double qlon) {
    return snapNearestImpl(tree, graph, qlat, qlon, [](uint32_t, uint32_t) { return true; });
}

struct CoordsView {
    uint32_t num_nodes;
    const std::vector<double>& lat;
    const std::vector<double>& lon;
};

SnapResult snapNearestCoords(const SnapTree& tree,
                             const std::vector<double>& lat,
                             const std::vector<double>& lon,
                             double qlat, double qlon) {
    CoordsView view{static_cast<uint32_t>(lat.size()), lat, lon};
    return snapNearestImpl(tree, view, qlat, qlon, [](uint32_t, uint32_t) { return true; });
}

SnapResult snapNearestCoordsFiltered(const SnapTree& tree,
                                     const std::vector<double>& lat,
                                     const std::vector<double>& lon,
                                     double qlat, double qlon,
                                     const std::function<bool(uint32_t, uint32_t)>& edge_filter) {
    CoordsView view{static_cast<uint32_t>(std::min(lat.size(), lon.size())), lat, lon};
    return snapNearestImpl(tree, view, qlat, qlon, edge_filter);
}

SnapResult snapNearestLatLon(const SnapTree& tree,
                             const LatLonPair* coords,
                             uint32_t num_nodes,
                             double qlat, double qlon) {
    if (!coords || num_nodes == 0) return {};
    InterleavedCoordsView view{num_nodes, coords};
    return snapNearestImpl(tree, view, qlat, qlon, [](uint32_t, uint32_t) { return true; });
}

SnapResult snapNearestLatLonFiltered(const SnapTree& tree,
                                     const LatLonPair* coords,
                                     uint32_t num_nodes,
                                     double qlat, double qlon,
                                     const std::function<bool(uint32_t, uint32_t)>& edge_filter) {
    if (!coords || num_nodes == 0) return {};
    InterleavedCoordsView view{num_nodes, coords};
    return snapNearestImpl(tree, view, qlat, qlon, edge_filter);
}

// Lưu / Load cây dưới dạng (.bin) , với cấu trúc CSR để khởi động nhanh hơn

static const char SNAP_MAGIC[4] = {'S', 'N', 'A', 'P'};
static const uint32_t SNAP_VERSION = 1;
static constexpr size_t SNAP_HEADER_BYTES = 24;

bool saveSnapTree(const SnapTree& tree, const std::string& filepath) {
    FILE* f = fopen(filepath.c_str(), "wb");
    if (!f) return false;

    // Header (24 bytes, chia hết cho 8 -> STRNode[] luôn aligned 8-byte)
    uint32_t ver      = SNAP_VERSION;
    uint32_t ng_nodes = tree.num_graph_nodes;
    uint32_t ng_edges = tree.num_graph_edges;
    uint64_t n_str    = static_cast<uint64_t>(tree.nodes.size());

    bool ok = (fwrite(SNAP_MAGIC, 1, 4, f) == 4)
        && (fwrite(&ver,      4, 1, f) == 1)
        && (fwrite(&ng_nodes, 4, 1, f) == 1)
        && (fwrite(&ng_edges, 4, 1, f) == 1)
        && (fwrite(&n_str,    8, 1, f) == 1);

    if (ok && !tree.nodes.empty()) {
        ok = (fwrite(tree.nodes.data(), sizeof(STRNode), tree.nodes.size(), f) == tree.nodes.size());
    }

    fclose(f);
    return ok;
}

bool loadSnapTree(SnapTree& tree, const std::string& filepath) {
    if (isRoutingMmapEnabled()) {
        auto mf = MappedFile::openReadOnly(filepath);
        if (!mf || mf->size() < SNAP_HEADER_BYTES) return false;

        const uint8_t* p = mf->data();
        if (std::memcmp(p, SNAP_MAGIC, 4) != 0) return false;

        uint32_t ver = 0, ng_nodes = 0, ng_edges = 0;
        uint64_t n_str = 0;
        std::memcpy(&ver,      p + 4,  4);
        std::memcpy(&ng_nodes, p + 8,  4);
        std::memcpy(&ng_edges, p + 12, 4);
        std::memcpy(&n_str,    p + 16, 8);

        if (ver != SNAP_VERSION) return false;
        const uint64_t max_nodes = (static_cast<uint64_t>(SIZE_MAX) - SNAP_HEADER_BYTES) / sizeof(STRNode);
        if (n_str > max_nodes) return false;
        const size_t body_bytes = static_cast<size_t>(n_str) * sizeof(STRNode);
        if (mf->size() != SNAP_HEADER_BYTES + body_bytes) return false;

        SnapTree loaded;
        loaded.num_graph_nodes = ng_nodes;
        loaded.num_graph_edges = ng_edges;
        loaded.mapped_file = mf;
        if (!loaded.nodes.bindMapped(mf, p + SNAP_HEADER_BYTES, static_cast<size_t>(n_str))) {
            return false;
        }

        // Nạp nóng 32 MB đầu tệp (chứa root và các tầng nút cha internal sau bước std::reverse)
        static constexpr size_t SNAP_PREFETCH_BYTES = 32ULL * 1024ULL * 1024ULL;
        mf->adviseWillNeed(0, std::min<size_t>(mf->size(), SNAP_PREFETCH_BYTES));

        tree = std::move(loaded);
        return true;
    }

    FILE* f = fopen(filepath.c_str(), "rb");
    if (!f) return false;

    char magic[4];
    uint32_t ver = 0, ng_nodes = 0, ng_edges = 0;
    uint64_t n_str = 0;
    bool hdr_ok = (fread(magic, 1, 4, f) == 4)
        && (fread(&ver,      4, 1, f) == 1)
        && (fread(&ng_nodes, 4, 1, f) == 1)
        && (fread(&ng_edges, 4, 1, f) == 1)
        && (fread(&n_str,    8, 1, f) == 1);
    if (!hdr_ok || memcmp(magic, SNAP_MAGIC, 4) != 0 || ver != SNAP_VERSION) {
        fclose(f);
        return false;
    }

    const uint64_t max_nodes = (static_cast<uint64_t>(SIZE_MAX) - SNAP_HEADER_BYTES) / sizeof(STRNode);
    if (n_str > max_nodes) {
        fclose(f);
        return false;
    }

    std::vector<STRNode> buf(static_cast<size_t>(n_str));
    if (n_str > 0) {
        if (fread(buf.data(), sizeof(STRNode), static_cast<size_t>(n_str), f) != static_cast<size_t>(n_str)) {
            fclose(f);
            return false;
        }
    }
    int extra = fgetc(f);
    fclose(f);
    if (extra != EOF) return false;

    tree.mapped_file.reset();
    tree.num_graph_nodes = ng_nodes;
    tree.num_graph_edges = ng_edges;
    tree.nodes = std::move(buf);
    return true;
}
