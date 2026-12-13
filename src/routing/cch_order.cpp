#include "routing/cch_order.h"
#include <algorithm>
#include <cmath>
#include <numeric>
#include <queue>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

namespace {

struct UndirectedCSR {
    uint32_t n = 0;
    std::vector<uint32_t> offsets;
    std::vector<uint32_t> neighbors;
};

static UndirectedCSR buildUndirectedCSR(
    uint32_t n,
    const std::vector<std::pair<uint32_t, uint32_t>>& raw_edges)
{
    UndirectedCSR g;
    g.n = n;
    if (n == 0) {
        g.offsets.assign(1, 0);
        return g;
    }

    std::vector<std::pair<uint32_t, uint32_t>> sym;
    sym.reserve(raw_edges.size() * 2);
    for (const auto& e : raw_edges) {
        uint32_t u = e.first;
        uint32_t v = e.second;
        if (u < n && v < n && u != v) {
            sym.emplace_back(u, v);
            sym.emplace_back(v, u);
        }
    }

    std::sort(sym.begin(), sym.end());
    sym.erase(std::unique(sym.begin(), sym.end()), sym.end());

    g.offsets.assign(n + 1, 0);
    for (const auto& e : sym) {
        g.offsets[e.first + 1]++;
    }
    for (uint32_t i = 1; i <= n; ++i) {
        g.offsets[i] += g.offsets[i - 1];
    }
    g.neighbors.resize(sym.size());
    std::vector<uint32_t> cur = g.offsets;
    for (const auto& e : sym) {
        g.neighbors[cur[e.first]++] = e.second;
    }
    return g;
}

// Đan xen bit 32-bit -> 64-bit phục vụ mã không gian Z-order (Morton 2D)
static inline uint64_t part1By1_32(uint32_t x) noexcept {
    uint64_t n = x;
    n = (n | (n << 16)) & 0x0000FFFF0000FFFFULL;
    n = (n | (n << 8))  & 0x00FF00FF00FF00FFULL;
    n = (n | (n << 4))  & 0x0F0F0F0F0F0F0F0FULL;
    n = (n | (n << 2))  & 0x3333333333333333ULL;
    n = (n | (n << 1))  & 0x5555555555555555ULL;
    return n;
}

static inline uint64_t encodeMorton2D(uint32_t qx, uint32_t qy) noexcept {
    return (part1By1_32(qy) << 1) | part1By1_32(qx);
}

// Trạng thái dùng chung cho đệ quy Nested Dissection để tránh cấp phát lặp lại
struct NDContext {
    const UndirectedCSR& g;
    std::vector<double> x; // tọa độ mét theo kinh độ (đã nhân cos(lat_mean))
    std::vector<double> y; // tọa độ mét theo vĩ độ
    std::vector<uint64_t> morton; // mã không gian Z-order 64-bit gom cụm địa lý cho các lá cùng bậc

    // Mảng đánh dấu tái sử dụng theo thế hệ (generation stamp)
    std::vector<uint32_t> in_sub;
    std::vector<uint32_t> side; // gen_left hoặc gen_right
    std::vector<uint32_t> comp_vis;
    uint32_t gen = 1;

    std::vector<uint32_t> order_out; // điền dần các old_id theo rank tăng dần

    NDContext(const UndirectedCSR& graph,
              const std::vector<double>& lat,
              const std::vector<double>& lon)
        : g(graph),
          x(graph.n, 0.0),
          y(graph.n, 0.0),
          morton(graph.n, 0ULL),
          in_sub(graph.n, 0),
          side(graph.n, 0),
          comp_vis(graph.n, 0)
    {
        order_out.reserve(graph.n);

        double mean_lat = 0.0;
        if (graph.n > 0 && lat.size() == graph.n) {
            for (uint32_t i = 0; i < graph.n; ++i) mean_lat += lat[i];
            mean_lat /= static_cast<double>(graph.n);
        }
        double cos_lat = std::cos(mean_lat * (M_PI / 180.0));
        double min_x = 1e300, max_x = -1e300;
        double min_y = 1e300, max_y = -1e300;
        for (uint32_t i = 0; i < graph.n; ++i) {
            if (i < lat.size() && i < lon.size()) {
                y[i] = lat[i];
                x[i] = lon[i] * cos_lat;
            } else {
                x[i] = static_cast<double>(i);
                y[i] = 0.0;
            }
            if (x[i] < min_x) min_x = x[i];
            if (x[i] > max_x) max_x = x[i];
            if (y[i] < min_y) min_y = y[i];
            if (y[i] > max_y) max_y = y[i];
        }

        double span_x = std::max(1e-12, max_x - min_x);
        double span_y = std::max(1e-12, max_y - min_y);
        for (uint32_t i = 0; i < graph.n; ++i) {
            double nx = std::min(1.0, std::max(0.0, (x[i] - min_x) / span_x));
            double ny = std::min(1.0, std::max(0.0, (y[i] - min_y) / span_y));
            uint32_t qx = static_cast<uint32_t>(nx * 4294967295.0);
            uint32_t qy = static_cast<uint32_t>(ny * 4294967295.0);
            morton[i] = encodeMorton2D(qx, qy);
        }
    }

    // Gán trực tiếp đồ thị nhỏ theo bậc tăng dần (minimum degree heuristic ở lá, tie-break bằng Z-order địa lý)
    void assignBase(std::vector<uint32_t>& verts, uint32_t out_start) {
        std::sort(verts.begin(), verts.end(), [&](uint32_t a, uint32_t b) {
            uint32_t da = g.offsets[a + 1] - g.offsets[a];
            uint32_t db = g.offsets[b + 1] - g.offsets[b];
            if (da != db) return da < db;
            if (morton[a] != morton[b]) return morton[a] < morton[b];
            return a < b;
        });
        for (size_t i = 0; i < verts.size(); ++i) {
            order_out[out_start + i] = verts[i];
        }
    }

    // Đệ quy Nested Dissection trên tập đỉnh verts, ghi kết quả vào order_out[out_start .. out_start + verts.size())
    void solve(std::vector<uint32_t> verts, uint32_t out_start, uint32_t base_threshold) {
        uint32_t k = static_cast<uint32_t>(verts.size());
        if (k == 0) return;
        if (k <= base_threshold) {
            assignBase(verts, out_start);
            return;
        }

        // Đánh dấu tập đỉnh thuộc subgraph hiện tại
        uint32_t sub_gen = ++gen;
        for (uint32_t v : verts) in_sub[v] = sub_gen;

        // 1. Tách thành phần liên thông trong subgraph (nếu đồ thị rời rạc thì không cần separator!)
        std::vector<std::vector<uint32_t>> comps;
        uint32_t vis_gen = ++gen;
        std::vector<uint32_t> q;
        for (uint32_t root : verts) {
            if (comp_vis[root] == vis_gen) continue;
            std::vector<uint32_t> comp;
            q.clear();
            q.push_back(root);
            comp_vis[root] = vis_gen;
            for (size_t head = 0; head < q.size(); ++head) {
                uint32_t u = q[head];
                comp.push_back(u);
                for (uint32_t e = g.offsets[u]; e < g.offsets[u + 1]; ++e) {
                    uint32_t w = g.neighbors[e];
                    if (in_sub[w] == sub_gen && comp_vis[w] != vis_gen) {
                        comp_vis[w] = vis_gen;
                        q.push_back(w);
                    }
                }
            }
            comps.push_back(std::move(comp));
        }

        if (comps.size() > 1) {
            uint32_t cursor = out_start;
            for (auto& comp : comps) {
                uint32_t sz = static_cast<uint32_t>(comp.size());
                solve(std::move(comp), cursor, base_threshold);
                cursor += sz;
            }
            return;
        }

        // 2. Thành phần liên thông duy nhất: thử 4 hướng chiếu (0°, 45°, 90°, 135°)
        // và chọn đường cắt (Inertial bisection) tạo separator nhỏ nhất.
        static constexpr double DIRS[4][2] = {
            {1.0, 0.0},
            {0.7071067811865475, 0.7071067811865475},
            {0.0, 1.0},
            {-0.7071067811865475, 0.7071067811865475}
        };

        std::vector<uint32_t> best_A, best_B, best_S;
        size_t best_sep_size = k + 1;

        std::vector<std::pair<double, uint32_t>> proj(k);
        for (int d = 0; d < 4; ++d) {
            double dx = DIRS[d][0];
            double dy = DIRS[d][1];
            for (uint32_t i = 0; i < k; ++i) {
                uint32_t v = verts[i];
                proj[i] = {x[v] * dx + y[v] * dy, v};
            }
            uint32_t mid = k / 2;
            std::nth_element(proj.begin(), proj.begin() + mid, proj.end());

            uint32_t left_gen  = ++gen;
            uint32_t right_gen = ++gen;
            for (uint32_t i = 0; i < mid; ++i) side[proj[i].second] = left_gen;
            for (uint32_t i = mid; i < k; ++i) side[proj[i].second] = right_gen;

            // Tìm tập đỉnh biên giữa L và R (chọn phía có ít đỉnh biên hơn làm separator S)
            std::vector<uint32_t> cand_L, cand_R;
            for (uint32_t i = 0; i < mid; ++i) {
                uint32_t u = proj[i].second;
                for (uint32_t e = g.offsets[u]; e < g.offsets[u + 1]; ++e) {
                    uint32_t w = g.neighbors[e];
                    if (in_sub[w] == sub_gen && side[w] == right_gen) {
                        cand_L.push_back(u);
                        break;
                    }
                }
            }
            for (uint32_t i = mid; i < k; ++i) {
                uint32_t u = proj[i].second;
                for (uint32_t e = g.offsets[u]; e < g.offsets[u + 1]; ++e) {
                    uint32_t w = g.neighbors[e];
                    if (in_sub[w] == sub_gen && side[w] == left_gen) {
                        cand_R.push_back(u);
                        break;
                    }
                }
            }

            const auto& S_cand = (cand_L.size() <= cand_R.size()) ? cand_L : cand_R;
            if (S_cand.size() < best_sep_size) {
                best_sep_size = S_cand.size();
                uint32_t sep_gen = ++gen;
                for (uint32_t s : S_cand) side[s] = sep_gen;

                best_S = S_cand;
                best_A.clear();
                best_B.clear();
                for (uint32_t i = 0; i < mid; ++i) {
                    uint32_t u = proj[i].second;
                    if (side[u] != sep_gen) best_A.push_back(u);
                }
                for (uint32_t i = mid; i < k; ++i) {
                    uint32_t u = proj[i].second;
                    if (side[u] != sep_gen) best_B.push_back(u);
                }
            }
        }

        // Trường hợp suy biến (VD: đồ thị đầy đủ clique mà S chiếm toàn bộ): fallback base
        if (best_A.empty() && best_B.empty()) {
            assignBase(verts, out_start);
            return;
        }

        // Gán separator S vào cuối dải rank của subproblem [out_start + |A| + |B|, out_start + k)
        uint32_t nA = static_cast<uint32_t>(best_A.size());
        uint32_t nB = static_cast<uint32_t>(best_B.size());
        uint32_t sep_offset = out_start + nA + nB;
        assignBase(best_S, sep_offset);

        // Đệ quy cho 2 nửa A và B
        solve(std::move(best_A), out_start, base_threshold);
        solve(std::move(best_B), out_start + nA, base_threshold);
    }
};

} // namespace

CCHOrder computeNestedDissectionOrder(
    uint32_t num_nodes,
    const std::vector<std::pair<uint32_t, uint32_t>>& undirected_edges,
    const std::vector<double>& lat,
    const std::vector<double>& lon,
    uint32_t base_threshold)
{
    CCHOrder res;
    res.num_nodes = num_nodes;
    res.order.resize(num_nodes);
    res.rank.resize(num_nodes);
    if (num_nodes == 0) return res;

    UndirectedCSR g = buildUndirectedCSR(num_nodes, undirected_edges);
    NDContext ctx(g, lat, lon);
    ctx.order_out.resize(num_nodes);

    std::vector<uint32_t> all_verts(num_nodes);
    std::iota(all_verts.begin(), all_verts.end(), 0);
    ctx.solve(std::move(all_verts), 0, base_threshold);

    res.order = std::move(ctx.order_out);
    for (uint32_t r = 0; r < num_nodes; ++r) {
        res.rank[res.order[r]] = r;
    }
    return res;
}

bool validateCCHOrder(const CCHOrder& ord) {
    if (ord.order.size() != ord.num_nodes || ord.rank.size() != ord.num_nodes) return false;
    std::vector<uint8_t> seen(ord.num_nodes, 0);
    for (uint32_t r = 0; r < ord.num_nodes; ++r) {
        uint32_t old_id = ord.order[r];
        if (old_id >= ord.num_nodes || seen[old_id]) return false;
        if (ord.rank[old_id] != r) return false;
        seen[old_id] = 1;
    }
    return true;
}
