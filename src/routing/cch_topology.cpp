#include "routing/cch_topology.h"
#include <algorithm>
#include <numeric>

namespace {

// Union-Find dùng cho Contraction Graph (Section 5.1, 1402.0402v5)
struct DisjointSet {
    std::vector<uint32_t> rep;

    explicit DisjointSet(uint32_t n) : rep(n) {
        std::iota(rep.begin(), rep.end(), 0);
    }

    uint32_t find(uint32_t x) {
        uint32_t root = x;
        while (rep[root] != root) {
            root = rep[root];
        }
        while (rep[x] != root) {
            uint32_t nxt = rep[x];
            rep[x] = root;
            x = nxt;
        }
        return root;
    }

    // Luôn giữ x làm đại diện khi gộp super vertex y vào x (Section 5.1)
    void uniteInto(uint32_t x, uint32_t y) {
        uint32_t rx = find(x);
        uint32_t ry = find(y);
        if (rx != ry) {
            rep[ry] = rx;
        }
    }
};

// Block-based linked adjacency list (Section 5.4: Adjacency Array hybrid với linked list)
struct BlockPool {
    static constexpr uint32_t BLOCK_CAP = 8;
    struct Block {
        uint32_t data[BLOCK_CAP];
        uint32_t count = 0;
        uint32_t next = CCH_NO_ARC;
    };
    std::vector<Block> blocks;
    std::vector<uint32_t> head;

    explicit BlockPool(uint32_t n) : head(n, CCH_NO_ARC) {
        blocks.reserve(n * 2);
    }

    void appendNeighbor(uint32_t u, uint32_t v) {
        uint32_t h = head[u];
        if (h != CCH_NO_ARC && blocks[h].count < BLOCK_CAP) {
            blocks[h].data[blocks[h].count++] = v;
        } else {
            uint32_t nb = static_cast<uint32_t>(blocks.size());
            blocks.emplace_back();
            blocks[nb].data[0] = v;
            blocks[nb].count = 1;
            blocks[nb].next = h;
            head[u] = nb;
        }
    }

    // Nối danh sách block của y vào x (O(1) nếu lưu tail hoặc duyệt ngắn)
    void spliceInto(uint32_t x, uint32_t y) {
        uint32_t hy = head[y];
        if (hy == CCH_NO_ARC) return;
        // Tìm block cuối của y
        uint32_t tail_y = hy;
        while (blocks[tail_y].next != CCH_NO_ARC) {
            tail_y = blocks[tail_y].next;
        }
        blocks[tail_y].next = head[x];
        head[x] = hy;
        head[y] = CCH_NO_ARC;
    }
};

} // namespace

uint32_t CCHTopology::findArc(uint32_t x, uint32_t y) const {
    if (x >= y || y >= num_nodes) return CCH_NO_ARC;
    uint32_t s = up_offsets[x];
    uint32_t e = up_offsets[x + 1];
    auto it = std::lower_bound(up_head.begin() + s, up_head.begin() + e, y);
    if (it != up_head.begin() + e && *it == y) {
        return static_cast<uint32_t>(it - up_head.begin());
    }
    return CCH_NO_ARC;
}

CCHTopology buildCCHTopology(
    uint32_t num_nodes,
    const std::vector<std::pair<uint32_t, uint32_t>>& undirected_edges,
    const CCHOrder& ord,
    uint32_t level_threshold)
{
    CCHTopology topo;
    topo.num_nodes = num_nodes;
    topo.order = ord.order;
    topo.rank  = ord.rank;
    topo.level_threshold = level_threshold;

    if (num_nodes == 0) {
        topo.up_offsets.assign(1, 0);
        topo.down_offsets.assign(1, 0);
        topo.pre_tri_offsets.assign(1, 0);
        return topo;
    }

    // 1. Khởi tạo Contraction Graph H (Section 5) theo ID mới (rank)
    BlockPool pool(num_nodes);
    {
        std::vector<std::pair<uint32_t, uint32_t>> sym;
        sym.reserve(undirected_edges.size() * 2);
        for (const auto& e : undirected_edges) {
            if (e.first >= num_nodes || e.second >= num_nodes) continue;
            uint32_t ru = ord.rank[e.first];
            uint32_t rv = ord.rank[e.second];
            if (ru != rv) {
                sym.emplace_back(ru, rv);
                sym.emplace_back(rv, ru);
            }
        }
        std::sort(sym.begin(), sym.end());
        sym.erase(std::unique(sym.begin(), sym.end()), sym.end());
        for (const auto& e : sym) {
            pool.appendNeighbor(e.first, e.second);
        }
    }

    DisjointSet uf(num_nodes);
    std::vector<uint8_t> is_super(num_nodes, 0);
    std::vector<uint32_t> marker(num_nodes, 0);
    uint32_t mark_gen = 0;

    std::vector<uint32_t> up_offsets_vec(num_nodes + 1, 0);
    std::vector<uint32_t> up_head_vec;
    std::vector<uint32_t> up_tail_vec;
    up_head_vec.reserve(undirected_edges.size() * 2);
    up_tail_vec.reserve(undirected_edges.size() * 2);

    std::vector<uint32_t> super_neighbors;
    std::vector<uint32_t> up_neighbors;

    // Compact và liệt kê láng giềng của x trong H (Section 5.2: Enumerating Neighbors)
    auto enumerateAndCompact = [&](uint32_t x, std::vector<uint32_t>& out_neighbors) {
        out_neighbors.clear();
        ++mark_gen;
        uint32_t prev_b = CCH_NO_ARC;
        uint32_t b = pool.head[x];
        while (b != CCH_NO_ARC) {
            auto& blk = pool.blocks[b];
            uint32_t write_idx = 0;
            for (uint32_t i = 0; i < blk.count; ++i) {
                uint32_t rep = uf.find(blk.data[i]);
                if (rep != x && marker[rep] != mark_gen) {
                    marker[rep] = mark_gen;
                    blk.data[write_idx++] = rep;
                    out_neighbors.push_back(rep);
                }
            }
            blk.count = write_idx;
            uint32_t nxt = blk.next;
            if (blk.count == 0) {
                // Xóa block rỗng khỏi danh sách liên kết
                if (prev_b == CCH_NO_ARC) {
                    pool.head[x] = nxt;
                } else {
                    pool.blocks[prev_b].next = nxt;
                }
            } else {
                prev_b = b;
            }
            b = nxt;
        }
    };

    // 2. Co lần lượt x = 0 .. num_nodes - 1 (Section 5.1 & 5.2)
    for (uint32_t x = 0; x < num_nodes; ++x) {
        up_offsets_vec[x] = static_cast<uint32_t>(up_head_vec.size());

        // Chuyển x thành super vertex trước, sau đó kiểm tra láng giềng super vertex
        is_super[x] = 1;
        enumerateAndCompact(x, super_neighbors);

        bool merged_any = false;
        for (uint32_t y : super_neighbors) {
            if (is_super[y]) {
                uf.uniteInto(x, y);
                pool.spliceInto(x, y);
                merged_any = true;
            }
        }

        if (merged_any) {
            enumerateAndCompact(x, up_neighbors);
        } else {
            up_neighbors.swap(super_neighbors);
        }

        // Lọc các láng giềng chưa co (tất cả đều có rank > x vì independent set property)
        up_neighbors.erase(
            std::remove_if(up_neighbors.begin(), up_neighbors.end(),
                           [&](uint32_t w) { return w <= x; }),
            up_neighbors.end());
        std::sort(up_neighbors.begin(), up_neighbors.end());

        for (uint32_t y : up_neighbors) {
            up_tail_vec.push_back(x);
            up_head_vec.push_back(y);
        }
    }
    topo.num_arcs = static_cast<uint32_t>(up_head_vec.size());
    up_offsets_vec[num_nodes] = topo.num_arcs;

    // 3. Xây Elimination Tree (parent[x] = láng giềng hướng lên rank nhỏ nhất)
    std::vector<uint32_t> parent_vec(num_nodes, CCH_NO_NODE);
    for (uint32_t x = 0; x < num_nodes; ++x) {
        if (up_offsets_vec[x] < up_offsets_vec[x + 1]) {
            parent_vec[x] = up_head_vec[up_offsets_vec[x]];
        }
    }

    // 4. Xây mảng kề hướng xuống N_d(y) (sắp tăng dần theo tail z < y)
    std::vector<uint32_t> down_offsets_vec(num_nodes + 1, 0);
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        down_offsets_vec[up_head_vec[a] + 1]++;
    }
    for (uint32_t i = 1; i <= num_nodes; ++i) {
        down_offsets_vec[i] += down_offsets_vec[i - 1];
    }
    std::vector<DownEntry> down_entries_vec(topo.num_arcs);
    std::vector<uint32_t> dcur = down_offsets_vec;
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        // Vì a duyệt theo x tăng dần, down_entries[y] tự động tăng dần theo tail x!
        down_entries_vec[dcur[up_head_vec[a]]++] = {up_tail_vec[a], a};
    }

    // 5. Tính DAG level l(x) theo thứ tự topo x = 0 .. num_nodes - 1 (Section 2 & 6)
    std::vector<uint32_t> level_vec(num_nodes, 0);
    topo.max_level = 0;
    for (uint32_t y = 0; y < num_nodes; ++y) {
        uint32_t lv = 0;
        for (uint32_t d = down_offsets_vec[y]; d < down_offsets_vec[y + 1]; ++d) {
            uint32_t z = down_entries_vec[d].tail;
            if (level_vec[z] + 1 > lv) {
                lv = level_vec[z] + 1;
            }
        }
        level_vec[y] = lv;
        if (lv > topo.max_level) topo.max_level = lv;
    }

    // 6. Cơ chế Hybrid Lower-Triangle Storage (Section 6: precompute khi level[x] < level_threshold)
    std::vector<uint32_t> pre_tri_offsets_vec(topo.num_arcs + 1, 0);
    std::vector<LowerTriangle> pre_triangles_vec;
    if (level_threshold > 0) {
        for (uint32_t a = 0; a < topo.num_arcs; ++a) {
            pre_tri_offsets_vec[a] = static_cast<uint32_t>(pre_triangles_vec.size());
            uint32_t x = up_tail_vec[a];
            if (level_vec[x] >= level_threshold) continue;

            uint32_t y = up_head_vec[a];
            uint32_t ix = down_offsets_vec[x], ex = down_offsets_vec[x + 1];
            uint32_t iy = down_offsets_vec[y], ey = down_offsets_vec[y + 1];

            while (ix < ex && iy < ey) {
                uint32_t zx = down_entries_vec[ix].tail;
                uint32_t zy = down_entries_vec[iy].tail;
                if (zx == zy) {
                    pre_triangles_vec.push_back({
                        down_entries_vec[ix].arc_id,
                        down_entries_vec[iy].arc_id
                    });
                    ++ix;
                    ++iy;
                } else if (zx < zy) {
                    ++ix;
                } else {
                    ++iy;
                }
            }
        }
    }
    pre_tri_offsets_vec[topo.num_arcs] = static_cast<uint32_t>(pre_triangles_vec.size());

    topo.up_offsets      = std::move(up_offsets_vec);
    topo.up_head         = std::move(up_head_vec);
    topo.up_tail         = std::move(up_tail_vec);
    topo.parent          = std::move(parent_vec);
    topo.down_offsets    = std::move(down_offsets_vec);
    topo.down_entries    = std::move(down_entries_vec);
    topo.level           = std::move(level_vec);
    topo.pre_tri_offsets = std::move(pre_tri_offsets_vec);
    topo.pre_triangles   = std::move(pre_triangles_vec);

    return topo;
}

std::vector<OrigToCCHArc> mapOriginalEdgesToCCH(
    const CCHTopology& topo,
    const std::vector<std::pair<uint32_t, uint32_t>>& directed_edges)
{
    std::vector<OrigToCCHArc> mapping(directed_edges.size(), {CCH_NO_ARC, true});
    for (size_t i = 0; i < directed_edges.size(); ++i) {
        uint32_t u = directed_edges[i].first;
        uint32_t v = directed_edges[i].second;
        if (u >= topo.num_nodes || v >= topo.num_nodes || u == v) continue;
        uint32_t ru = topo.rank[u];
        uint32_t rv = topo.rank[v];
        if (ru < rv) {
            mapping[i] = {topo.findArc(ru, rv), true};
        } else {
            mapping[i] = {topo.findArc(rv, ru), false};
        }
    }
    return mapping;
}

bool validateEliminationTree(const CCHTopology& topo) {
    // Mọi láng giềng hướng lên w của v phải nằm trên đường đi từ v lên root trên cây khử
    std::vector<uint32_t> mark(topo.num_nodes, 0);
    uint32_t gen = 0;

    for (uint32_t v = 0; v < topo.num_nodes; ++v) {
        ++gen;
        uint32_t cur = topo.parent[v];
        while (cur != CCH_NO_NODE) {
            if (cur <= v) return false; // parent phải có rank cao hơn
            mark[cur] = gen;
            cur = topo.parent[cur];
        }
        for (uint32_t a = topo.up_offsets[v]; a < topo.up_offsets[v + 1]; ++a) {
            uint32_t w = topo.up_head[a];
            if (w <= v || mark[w] != gen) return false;
        }
    }
    return true;
}
