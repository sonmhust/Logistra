#include "routing/cch_serializer.h"
#include <cstdio>
#include <cstring>

namespace {

static constexpr char CCH_TOPO_MAGIC[4] = {'C', 'C', 'H', 'T'};
static constexpr uint32_t CCH_TOPO_VERSION = 1;

static constexpr char CCH_METRIC_MAGIC[4] = {'C', 'C', 'H', 'M'};
static constexpr uint32_t CCH_METRIC_VERSION = 1;

struct CCHTopoHeader {
    char     magic[4];
    uint32_t version;
    uint32_t num_nodes;
    uint32_t num_arcs;
    uint32_t level_threshold;
    uint32_t max_level;
    uint64_t num_pre_triangles;
};

struct CCHMetricHeader {
    char     magic[4];
    uint32_t version;
    uint64_t metric_version;
    uint32_t num_arcs;
    uint32_t pruned;
};

template <typename T>
static bool writeVec(FILE* f, const std::vector<T>& v) {
    if (v.empty()) return true;
    return std::fwrite(v.data(), sizeof(T), v.size(), f) == v.size();
}

template <typename T>
static bool readVec(FILE* f, std::vector<T>& v, size_t count) {
    v.resize(count);
    if (count == 0) return true;
    return std::fread(v.data(), sizeof(T), count, f) == count;
}

} // namespace

bool saveCCHTopology(
    const CCHTopology& topo,
    const std::vector<double>& lat_by_old_id,
    const std::vector<double>& lon_by_old_id,
    const std::string& filepath)
{
    FILE* f = std::fopen(filepath.c_str(), "wb");
    if (!f) return false;

    CCHTopoHeader hdr{};
    std::memcpy(hdr.magic, CCH_TOPO_MAGIC, 4);
    hdr.version           = CCH_TOPO_VERSION;
    hdr.num_nodes         = topo.num_nodes;
    hdr.num_arcs          = topo.num_arcs;
    hdr.level_threshold   = topo.level_threshold;
    hdr.max_level         = topo.max_level;
    hdr.num_pre_triangles = static_cast<uint64_t>(topo.pre_triangles.size());

    std::vector<double> lat_r(topo.num_nodes, 0.0);
    std::vector<double> lon_r(topo.num_nodes, 0.0);
    for (uint32_t r = 0; r < topo.num_nodes; ++r) {
        uint32_t old_id = topo.order[r];
        if (old_id < lat_by_old_id.size()) lat_r[r] = lat_by_old_id[old_id];
        if (old_id < lon_by_old_id.size()) lon_r[r] = lon_by_old_id[old_id];
    }

    bool ok = (std::fwrite(&hdr, sizeof(hdr), 1, f) == 1)
        && writeVec(f, lat_r)
        && writeVec(f, lon_r)
        && writeVec(f, topo.order)
        && writeVec(f, topo.rank)
        && writeVec(f, topo.up_offsets)
        && writeVec(f, topo.up_tail)
        && writeVec(f, topo.up_head)
        && writeVec(f, topo.down_offsets)
        && writeVec(f, topo.down_entries)
        && writeVec(f, topo.parent)
        && writeVec(f, topo.level)
        && writeVec(f, topo.pre_tri_offsets)
        && writeVec(f, topo.pre_triangles);

    std::fclose(f);
    return ok;
}

bool loadCCHTopology(
    CCHTopology& topo,
    std::vector<double>& lat_by_rank,
    std::vector<double>& lon_by_rank,
    const std::string& filepath)
{
    FILE* f = std::fopen(filepath.c_str(), "rb");
    if (!f) return false;

    CCHTopoHeader hdr{};
    if (std::fread(&hdr, sizeof(hdr), 1, f) != 1) {
        std::fclose(f);
        return false;
    }
    if (std::memcmp(hdr.magic, CCH_TOPO_MAGIC, 4) != 0 || hdr.version != CCH_TOPO_VERSION) {
        std::fclose(f);
        return false;
    }

    topo.num_nodes       = hdr.num_nodes;
    topo.num_arcs        = hdr.num_arcs;
    topo.level_threshold = hdr.level_threshold;
    topo.max_level       = hdr.max_level;

    uint32_t n = hdr.num_nodes;
    uint32_t m = hdr.num_arcs;
    size_t nt  = static_cast<size_t>(hdr.num_pre_triangles);

    bool ok = readVec(f, lat_by_rank, n)
        && readVec(f, lon_by_rank, n)
        && readVec(f, topo.order, n)
        && readVec(f, topo.rank, n)
        && readVec(f, topo.up_offsets, n + 1)
        && readVec(f, topo.up_tail, m)
        && readVec(f, topo.up_head, m)
        && readVec(f, topo.down_offsets, n + 1)
        && readVec(f, topo.down_entries, m)
        && readVec(f, topo.parent, n)
        && readVec(f, topo.level, n)
        && readVec(f, topo.pre_tri_offsets, m + 1)
        && readVec(f, topo.pre_triangles, nt);

    std::fclose(f);
    return ok;
}

bool saveCCHMetric(const CCHMetric& metric, const std::string& filepath) {
    FILE* f = std::fopen(filepath.c_str(), "wb");
    if (!f) return false;

    CCHMetricHeader hdr{};
    std::memcpy(hdr.magic, CCH_METRIC_MAGIC, 4);
    hdr.version        = CCH_METRIC_VERSION;
    hdr.metric_version = metric.version;
    hdr.num_arcs       = metric.num_arcs;
    hdr.pruned         = metric.pruned ? 1u : 0u;

    bool ok = (std::fwrite(&hdr, sizeof(hdr), 1, f) == 1)
        && writeVec(f, metric.mu)
        && writeVec(f, metric.md)
        && writeVec(f, metric.mid_u)
        && writeVec(f, metric.mid_d);

    if (ok && metric.pruned) {
        ok = writeVec(f, metric.keep_u) && writeVec(f, metric.keep_d);
    }

    std::fclose(f);
    return ok;
}

bool loadCCHMetric(CCHMetric& metric, const std::string& filepath) {
    FILE* f = std::fopen(filepath.c_str(), "rb");
    if (!f) return false;

    CCHMetricHeader hdr{};
    if (std::fread(&hdr, sizeof(hdr), 1, f) != 1) {
        std::fclose(f);
        return false;
    }
    if (std::memcmp(hdr.magic, CCH_METRIC_MAGIC, 4) != 0 || hdr.version != CCH_METRIC_VERSION) {
        std::fclose(f);
        return false;
    }

    metric.version  = hdr.metric_version;
    metric.num_arcs = hdr.num_arcs;
    metric.pruned   = (hdr.pruned != 0);

    uint32_t m = hdr.num_arcs;
    bool ok = readVec(f, metric.mu, m)
        && readVec(f, metric.md, m)
        && readVec(f, metric.mid_u, m)
        && readVec(f, metric.mid_d, m);

    if (ok) {
        if (metric.pruned) {
            ok = readVec(f, metric.keep_u, m) && readVec(f, metric.keep_d, m);
        } else {
            metric.keep_u.assign(m, 1);
            metric.keep_d.assign(m, 1);
        }
    }

    std::fclose(f);
    return ok;
}
