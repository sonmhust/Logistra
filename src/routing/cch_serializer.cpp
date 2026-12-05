#include "routing/cch_serializer.h"
#include "osm_parser.h"
#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace {

static constexpr char CCH_TOPO_MAGIC[4] = {'C', 'C', 'H', 'T'};
static constexpr uint32_t CCH_TOPO_VERSION = 1;

static constexpr char CCH_METRIC_MAGIC[4] = {'C', 'C', 'H', 'M'};
static constexpr uint32_t CCH_METRIC_VERSION = 1;

static constexpr char CCH_ARC_CLASS_MAGIC[4] = {'C', 'C', 'A', 'C'};
static constexpr uint32_t CCH_ARC_CLASS_VERSION = 1;
static constexpr char CCH_ARC_RESTR_MAGIC[4] = {'C', 'C', 'A', 'R'};
static constexpr uint32_t CCH_ARC_RESTR_VERSION = 1;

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

struct CCHArcClassHeader {
    char     magic[4];
    uint32_t version;
    uint32_t num_nodes;
    uint32_t num_arcs;
    uint64_t topo_checksum;
};

struct CCHArcRestrHeader {
    char     magic[4];
    uint32_t version;
    uint32_t num_nodes;
    uint32_t num_arcs;
    uint32_t num_entries;
    uint32_t reserved;
    uint64_t topo_checksum;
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

inline uint64_t fnv1aUpdateBytes(uint64_t h, const void* data, size_t len) {
    const auto* p = static_cast<const uint8_t*>(data);
    for (size_t i = 0; i < len; ++i) {
        h ^= static_cast<uint64_t>(p[i]);
        h *= 1099511628211ULL;
    }
    return h;
}

template <typename T>
inline uint64_t fnv1aUpdateVec(uint64_t h, const std::vector<T>& v) {
    uint64_t sz = static_cast<uint64_t>(v.size());
    h = fnv1aUpdateBytes(h, &sz, sizeof(sz));
    if (!v.empty()) {
        h = fnv1aUpdateBytes(h, v.data(), v.size() * sizeof(T));
    }
    return h;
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

uint64_t computeCCHTopologyChecksum(const CCHTopology& topo) {
    uint64_t h = 14695981039346656037ULL;
    h = fnv1aUpdateBytes(h, &topo.num_nodes, sizeof(topo.num_nodes));
    h = fnv1aUpdateBytes(h, &topo.num_arcs, sizeof(topo.num_arcs));
    h = fnv1aUpdateVec(h, topo.order);
    h = fnv1aUpdateVec(h, topo.up_offsets);
    h = fnv1aUpdateVec(h, topo.up_tail);
    h = fnv1aUpdateVec(h, topo.up_head);
    return h;
}

void buildCCHArcClasses(
    const CCHTopology& topo,
    const std::vector<OrigToCCHArc>& edge_map,
    const std::vector<uint32_t>& weights_ds,
    const std::vector<uint8_t>& road_classes,
    const CCHMetric& customized_metric,
    std::vector<uint8_t>& out_class_u,
    std::vector<uint8_t>& out_class_d)
{
    uint32_t m = topo.num_arcs;
    out_class_u.assign(m, CCH_ARC_CLASS_NONE);
    out_class_d.assign(m, CCH_ARC_CLASS_NONE);

    std::vector<uint32_t> best_u(m, W_INF);
    std::vector<uint32_t> best_d(m, W_INF);

    size_t m_orig = std::min(edge_map.size(), std::min(weights_ds.size(), road_classes.size()));
    for (size_t i = 0; i < m_orig; ++i) {
        const auto& em = edge_map[i];
        if (em.arc_id == CCH_NO_ARC || em.arc_id >= m) continue;
        uint32_t w = weights_ds[i];
        if (w >= W_INF) continue;
        uint8_t rc = (road_classes[i] < 4u) ? road_classes[i] : 3u;

        if (em.is_upward) {
            if (w < best_u[em.arc_id]) {
                best_u[em.arc_id] = w;
                out_class_u[em.arc_id] = rc;
            }
        } else {
            if (w < best_d[em.arc_id]) {
                best_d[em.arc_id] = w;
                out_class_d[em.arc_id] = rc;
            }
        }
    }

    if (customized_metric.mid_u.size() == m && customized_metric.mu.size() == m) {
        for (uint32_t a = 0; a < m; ++a) {
            if (customized_metric.mid_u[a] != CCH_NO_NODE || customized_metric.mu[a] >= W_INF) {
                out_class_u[a] = CCH_ARC_CLASS_NONE;
            }
        }
    }
    if (customized_metric.mid_d.size() == m && customized_metric.md.size() == m) {
        for (uint32_t a = 0; a < m; ++a) {
            if (customized_metric.mid_d[a] != CCH_NO_NODE || customized_metric.md[a] >= W_INF) {
                out_class_d[a] = CCH_ARC_CLASS_NONE;
            }
        }
    }
}

bool saveCCHArcClasses(
    const CCHTopology& topo,
    const std::vector<uint8_t>& class_u,
    const std::vector<uint8_t>& class_d,
    const std::string& filepath)
{
    if (class_u.size() != topo.num_arcs || class_d.size() != topo.num_arcs) {
        return false;
    }
    FILE* f = std::fopen(filepath.c_str(), "wb");
    if (!f) return false;

    CCHArcClassHeader hdr{};
    std::memcpy(hdr.magic, CCH_ARC_CLASS_MAGIC, 4);
    hdr.version       = CCH_ARC_CLASS_VERSION;
    hdr.num_nodes     = topo.num_nodes;
    hdr.num_arcs      = topo.num_arcs;
    hdr.topo_checksum = computeCCHTopologyChecksum(topo);

    bool ok = (std::fwrite(&hdr, sizeof(hdr), 1, f) == 1)
        && writeVec(f, class_u)
        && writeVec(f, class_d);

    std::fclose(f);
    return ok;
}

bool loadCCHArcClasses(
    const CCHTopology& topo,
    std::vector<uint8_t>& out_class_u,
    std::vector<uint8_t>& out_class_d,
    const std::string& filepath,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };

    FILE* f = std::fopen(filepath.c_str(), "rb");
    if (!f) {
        return fail("cannot open arc class file: " + filepath);
    }

    CCHArcClassHeader hdr{};
    if (std::fread(&hdr, sizeof(hdr), 1, f) != 1) {
        std::fclose(f);
        return fail("truncated header in arc class file: " + filepath);
    }
    if (std::memcmp(hdr.magic, CCH_ARC_CLASS_MAGIC, 4) != 0) {
        std::fclose(f);
        return fail("invalid magic in arc class file: " + filepath);
    }
    if (hdr.version != CCH_ARC_CLASS_VERSION) {
        std::fclose(f);
        return fail("unsupported version in arc class file: " + std::to_string(hdr.version));
    }
    if (hdr.num_nodes != topo.num_nodes || hdr.num_arcs != topo.num_arcs) {
        std::fclose(f);
        return fail("arc class count mismatch: file=(" + std::to_string(hdr.num_nodes) + ","
                    + std::to_string(hdr.num_arcs) + ") vs topo=("
                    + std::to_string(topo.num_nodes) + "," + std::to_string(topo.num_arcs) + ")");
    }
    uint64_t expected_ck = computeCCHTopologyChecksum(topo);
    if (hdr.topo_checksum != expected_ck) {
        std::fclose(f);
        return fail("topology checksum mismatch in arc class file");
    }

    std::vector<uint8_t> cu, cd;
    bool ok = readVec(f, cu, hdr.num_arcs) && readVec(f, cd, hdr.num_arcs);
    int extra = std::fgetc(f);
    std::fclose(f);

    if (!ok) {
        return fail("truncated body in arc class file: " + filepath);
    }
    if (extra != EOF) {
        return fail("unexpected trailing bytes in arc class file: " + filepath);
    }

    for (uint32_t a = 0; a < hdr.num_arcs; ++a) {
        uint8_t u = cu[a];
        uint8_t d = cd[a];
        if ((u >= 4u && u != CCH_ARC_CLASS_NONE) || (d >= 4u && d != CCH_ARC_CLASS_NONE)) {
            return fail("invalid road_class code at arc " + std::to_string(a));
        }
    }

    out_class_u = std::move(cu);
    out_class_d = std::move(cd);
    if (out_error) out_error->clear();
    return true;
}

void buildCCHArcRestrictions(
    const CCHTopology& topo,
    const std::vector<OrigToCCHArc>& edge_map,
    const std::vector<uint32_t>& weights_ds,
    const std::vector<EdgeRestrictionMeta>& metas,
    const CCHMetric& customized_metric,
    CCHArcRestrictions& out_restr)
{
    uint32_t m = topo.num_arcs;
    out_restr.clear();
    out_restr.num_arcs = m;
    out_restr.has_attr_bitset.assign((m + 63u) / 64u, 0ULL);

    std::vector<uint32_t> best_u(m, W_INF);
    std::vector<uint32_t> best_d(m, W_INF);
    std::vector<EdgeRestrictionMeta> meta_u(m);
    std::vector<EdgeRestrictionMeta> meta_d(m);

    size_t m_orig = std::min(edge_map.size(), std::min(weights_ds.size(), metas.size()));
    for (size_t i = 0; i < m_orig; ++i) {
        const auto& em = edge_map[i];
        if (em.arc_id == CCH_NO_ARC || em.arc_id >= m) continue;
        uint32_t w = weights_ds[i];
        if (w >= W_INF) continue;

        if (em.is_upward) {
            if (w < best_u[em.arc_id]) {
                best_u[em.arc_id] = w;
                meta_u[em.arc_id] = metas[i];
            }
        } else {
            if (w < best_d[em.arc_id]) {
                best_d[em.arc_id] = w;
                meta_d[em.arc_id] = metas[i];
            }
        }
    }

    auto pushEntry = [&](uint32_t a, bool up, const EdgeRestrictionMeta& em) {
        if (em.empty()) return;
        ArcRestrictionEntry rec;
        rec.arc_id = a;
        rec.max_height_cm = em.max_height_cm;
        rec.max_weight_100kg = em.max_weight_100kg;
        rec.max_length_cm = em.max_length_cm;
        rec.flags = em.flags;
        rec.gantry_id = em.gantry_id;
        rec.is_upward = up ? 1 : 0;
        out_restr.entries.push_back(rec);
        out_restr.has_attr_bitset[a >> 6] |= (1ULL << (a & 63u));
    };

    bool has_metric_u = (customized_metric.mid_u.size() == m && customized_metric.mu.size() == m);
    bool has_metric_d = (customized_metric.mid_d.size() == m && customized_metric.md.size() == m);

    for (uint32_t a = 0; a < m; ++a) {
        if (best_d[a] < W_INF && (!has_metric_d || (customized_metric.mid_d[a] == CCH_NO_NODE && customized_metric.md[a] < W_INF))) {
            pushEntry(a, false, meta_d[a]);
        }
        if (best_u[a] < W_INF && (!has_metric_u || (customized_metric.mid_u[a] == CCH_NO_NODE && customized_metric.mu[a] < W_INF))) {
            pushEntry(a, true, meta_u[a]);
        }
    }
}

bool saveCCHArcRestrictions(
    const CCHTopology& topo,
    const CCHArcRestrictions& restr,
    const std::string& filepath)
{
    if (restr.num_arcs != topo.num_arcs) return false;
    FILE* f = std::fopen(filepath.c_str(), "wb");
    if (!f) return false;

    CCHArcRestrHeader hdr{};
    std::memcpy(hdr.magic, CCH_ARC_RESTR_MAGIC, 4);
    hdr.version       = CCH_ARC_RESTR_VERSION;
    hdr.num_nodes     = topo.num_nodes;
    hdr.num_arcs      = topo.num_arcs;
    hdr.num_entries   = static_cast<uint32_t>(restr.entries.size());
    hdr.reserved      = 0;
    hdr.topo_checksum = computeCCHTopologyChecksum(topo);

    bool ok = (std::fwrite(&hdr, sizeof(hdr), 1, f) == 1)
        && writeVec(f, restr.has_attr_bitset)
        && writeVec(f, restr.entries);

    std::fclose(f);
    return ok;
}

bool loadCCHArcRestrictions(
    const CCHTopology& topo,
    CCHArcRestrictions& out_restr,
    const std::string& filepath,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };

    FILE* f = std::fopen(filepath.c_str(), "rb");
    if (!f) return fail("cannot open arc restrictions file: " + filepath);

    CCHArcRestrHeader hdr{};
    if (std::fread(&hdr, sizeof(hdr), 1, f) != 1) {
        std::fclose(f);
        return fail("truncated header in arc restrictions file: " + filepath);
    }
    if (std::memcmp(hdr.magic, CCH_ARC_RESTR_MAGIC, 4) != 0) {
        std::fclose(f);
        return fail("invalid magic in arc restrictions file: " + filepath);
    }
    if (hdr.version != CCH_ARC_RESTR_VERSION) {
        std::fclose(f);
        return fail("unsupported version in arc restrictions file: " + std::to_string(hdr.version));
    }
    if (hdr.num_nodes != topo.num_nodes || hdr.num_arcs != topo.num_arcs) {
        std::fclose(f);
        return fail("arc restrictions count mismatch");
    }
    if (hdr.topo_checksum != computeCCHTopologyChecksum(topo)) {
        std::fclose(f);
        return fail("topology checksum mismatch in arc restrictions file");
    }

    size_t expected_bits_words = (static_cast<size_t>(hdr.num_arcs) + 63u) / 64u;
    CCHArcRestrictions tmp;
    tmp.num_arcs = hdr.num_arcs;
    bool ok = readVec(f, tmp.has_attr_bitset, expected_bits_words)
        && readVec(f, tmp.entries, hdr.num_entries);
    int extra = std::fgetc(f);
    std::fclose(f);

    if (!ok) return fail("truncated body in arc restrictions file: " + filepath);
    if (extra != EOF) return fail("unexpected trailing bytes in arc restrictions file: " + filepath);

    out_restr = std::move(tmp);
    if (out_error) out_error->clear();
    return true;
}

namespace {

std::string trimLowerOsm(const char* val) {
    if (!val) return {};
    std::string s(val);
    for (char& c : s) {
        if (c == ',') c = '.';
        else c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    }
    size_t l = 0;
    while (l < s.size() && std::isspace(static_cast<unsigned char>(s[l]))) ++l;
    size_t r = s.size();
    while (r > l && std::isspace(static_cast<unsigned char>(s[r - 1]))) --r;
    return s.substr(l, r - l);
}

bool isIgnoredOsmLimit(const std::string& s) {
    return s.empty() || s == "none" || s == "default" || s == "unsigned" ||
           s == "below_default" || s == "physical" || s == "no" || s == "unknown";
}

double parseOsmLenMeters(const char* val) {
    std::string s = trimLowerOsm(val);
    if (isIgnoredOsmLimit(s)) return 0.0;
    size_t apos = s.find('\'');
    if (apos != std::string::npos) {
        char* end_ft = nullptr;
        double ft = std::strtod(s.c_str(), &end_ft);
        if (end_ft == s.c_str() || ft < 0.0) return 0.0;
        double inches = 0.0;
        std::string rest = s.substr(apos + 1);
        if (!rest.empty()) {
            char* end_in = nullptr;
            double v_in = std::strtod(rest.c_str(), &end_in);
            if (end_in != rest.c_str() && v_in >= 0.0) inches = v_in;
        }
        return ft * 0.3048 + inches * 0.0254;
    }
    char* end1 = nullptr;
    double v1 = std::strtod(s.c_str(), &end1);
    if (end1 == s.c_str() || v1 <= 0.0) return 0.0;
    std::string u1 = trimLowerOsm(end1);
    if (u1.rfind("ft", 0) == 0 || u1.rfind("feet", 0) == 0 || u1.rfind("foot", 0) == 0) {
        double meters = v1 * 0.3048;
        size_t pos = 0;
        while (pos < u1.size() && !std::isdigit(static_cast<unsigned char>(u1[pos]))) ++pos;
        if (pos < u1.size()) {
            char* end2 = nullptr;
            double v2 = std::strtod(u1.c_str() + pos, &end2);
            if (end2 != u1.c_str() + pos && v2 >= 0.0) meters += v2 * 0.0254;
        }
        return meters;
    }
    if (u1.rfind("in", 0) == 0 || u1 == "\"") return v1 * 0.0254;
    if (u1.rfind("cm", 0) == 0) return v1 * 0.01;
    if (u1.empty() || u1 == "m" || u1.rfind("meter", 0) == 0 || u1.rfind("metre", 0) == 0) return v1;
    return 0.0;
}

} // namespace

uint16_t parseOsmHeightCm(const char* val) {
    double m = parseOsmLenMeters(val);
    if (m < 1.0 || m > 15.0) return 0;
    return static_cast<uint16_t>(std::llround(m * 100.0));
}

uint16_t parseOsmLengthCm(const char* val) {
    double m = parseOsmLenMeters(val);
    if (m < 2.0 || m > 60.0) return 0;
    return static_cast<uint16_t>(std::llround(m * 100.0));
}

uint16_t parseOsmWeight100Kg(const char* val) {
    std::string s = trimLowerOsm(val);
    if (isIgnoredOsmLimit(s)) return 0;
    char* endp = nullptr;
    double v = std::strtod(s.c_str(), &endp);
    if (endp == s.c_str() || v <= 0.0) return 0;
    std::string u = trimLowerOsm(endp);
    double kg = 0.0;
    if (u.rfind("lb", 0) == 0) kg = v * 0.45359237;
    else if (u.rfind("st", 0) == 0 || u.find("short") != std::string::npos) kg = v * 907.18474;
    else if (u.rfind("lt", 0) == 0 || u.find("long") != std::string::npos) kg = v * 1016.04691;
    else if (u.rfind("kg", 0) == 0) kg = v;
    else if (u.empty() || u == "t" || u.rfind("ton", 0) == 0 || u.rfind("mg", 0) == 0) kg = v * 1000.0;
    else return 0;
    long units = std::lround(kg / 100.0);
    if (units < 1) units = 1;
    if (units > 65000) units = 65000;
    return static_cast<uint16_t>(units);
}
