#include "routing/cch_serializer.h"
#include "osm_parser.h"
#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <thread>
#ifdef _WIN32
  #ifndef NOMINMAX
    #define NOMINMAX
  #endif
  #include <windows.h>
  #include <process.h>
#else
  #include <fcntl.h>
  #include <unistd.h>
#endif

namespace {

static constexpr char CCH_TOPO_MAGIC[4] = {'C', 'C', 'H', 'T'};
static constexpr uint32_t CCH_TOPO_VERSION_V1 = 1;
static constexpr uint32_t CCH_TOPO_VERSION_V2 = 2;

static constexpr char CCH_METRIC_MAGIC[4] = {'C', 'C', 'H', 'M'};
static constexpr uint32_t CCH_METRIC_VERSION = 1;
static constexpr char CCH_CONG_MAGIC[4] = {'C', 'C', 'N', 'G'};
static constexpr uint32_t CCH_CONG_VERSION = 1;

static constexpr char CCH_ARC_CLASS_MAGIC[4] = {'C', 'C', 'A', 'C'};
static constexpr uint32_t CCH_ARC_CLASS_VERSION = 1;
static constexpr char CCH_ARC_RESTR_MAGIC[4] = {'C', 'C', 'A', 'R'};
static constexpr uint32_t CCH_ARC_RESTR_VERSION = 1;

struct CCHTopoHeaderV1 {
    char     magic[4];
    uint32_t version;
    uint32_t num_nodes;
    uint32_t num_arcs;
    uint32_t level_threshold;
    uint32_t max_level;
    uint64_t num_pre_triangles;
};
static_assert(sizeof(CCHTopoHeaderV1) == 32, "CCHTopoHeaderV1 must be 32 bytes");

enum CCHTopoV2Section : uint32_t {
    TOPO_SEC_COORDS_OLD_ID   = 0,  // Hot: LatLonPair[num_nodes] (theo old_id)
    TOPO_SEC_PARENT          = 1,  // Hot: uint32_t[num_nodes]
    TOPO_SEC_UP_OFFSETS      = 2,  // Hot: uint32_t[num_nodes + 1]
    TOPO_SEC_UP_HEAD         = 3,  // Hot: uint32_t[num_arcs]
    TOPO_SEC_ORDER           = 4,  // Hot: uint32_t[num_nodes]
    TOPO_SEC_RANK            = 5,  // Hot: uint32_t[num_nodes]
    // --- Ranh giới Phân vùng Lạnh (Customize & Witness Unpacking) ---
    TOPO_SEC_LEVEL_OFFSETS   = 6,  // Cold: uint32_t[max_level + 2]
    TOPO_SEC_LEVEL_ARCS      = 7,  // Cold: uint32_t[num_arcs]
    TOPO_SEC_UP_TAIL         = 8,  // Cold: uint32_t[num_arcs]
    TOPO_SEC_LEVEL           = 9,  // Cold: uint32_t[num_nodes]
    TOPO_SEC_DOWN_OFFSETS    = 10, // Cold: uint32_t[num_nodes + 1]
    TOPO_SEC_DOWN_ENTRIES    = 11, // Cold: DownEntry[num_arcs]
    TOPO_SEC_PRE_TRI_OFFSETS = 12, // Cold: uint32_t[num_arcs + 1]
    TOPO_SEC_PRE_TRIANGLES   = 13, // Cold: LowerTriangle[num_pre_triangles]
    TOPO_SEC_COUNT           = 14
};

struct CCHSectionSlice {
    uint64_t offset;
    uint64_t count;
    uint64_t byte_length;
};
static_assert(sizeof(CCHSectionSlice) == 24, "CCHSectionSlice must be 24 bytes");

struct CCHTopoHeaderV2 {
    char     magic[4];
    uint32_t version;
    uint32_t num_nodes;
    uint32_t num_arcs;
    uint32_t level_threshold;
    uint32_t max_level;
    uint64_t num_pre_triangles;
    uint64_t topo_checksum;
    double   center_lat;
    double   center_lon;
    double   min_lat;
    double   max_lat;
    double   min_lon;
    double   max_lon;
    uint64_t hot_region_offset;
    uint64_t hot_region_bytes;
    uint64_t cold_region_offset;
    uint64_t cold_region_bytes;
    uint64_t total_file_bytes;
    CCHSectionSlice sections[TOPO_SEC_COUNT];
};
static_assert(sizeof(CCHTopoHeaderV2) == 464, "CCHTopoHeaderV2 must be 464 bytes");

struct CCHMetricHeader {
    char     magic[4];
    uint32_t version;
    uint64_t metric_version;
    uint32_t num_arcs;
    uint32_t pruned;
};
static_assert(sizeof(CCHMetricHeader) == 24, "CCHMetricHeader must be 24 bytes");

struct CCHCongHeader {
    char     magic[4];
    uint32_t version;
    uint64_t metric_version;
    uint32_t num_arcs;
    uint32_t reserved;
};
static_assert(sizeof(CCHCongHeader) == 24, "CCHCongHeader must be 24 bytes");

struct CCHArcClassHeader {
    char     magic[4];
    uint32_t version;
    uint32_t num_nodes;
    uint32_t num_arcs;
    uint64_t topo_checksum;
};
static_assert(sizeof(CCHArcClassHeader) == 24, "CCHArcClassHeader must be 24 bytes");

struct CCHArcRestrHeader {
    char     magic[4];
    uint32_t version;
    uint32_t num_nodes;
    uint32_t num_arcs;
    uint32_t num_entries;
    uint32_t reserved;
    uint64_t topo_checksum;
};
static_assert(sizeof(CCHArcRestrHeader) == 32, "CCHArcRestrHeader must be 32 bytes");

template <typename VecT>
static bool writeVec(FILE* f, const VecT& v) {
    if (v.empty()) return true;
    using ElemT = typename VecT::value_type;
    return std::fwrite(v.data(), sizeof(ElemT), v.size(), f) == v.size();
}

template <typename T>
static bool readVecStd(FILE* f, std::vector<T>& v, size_t count) {
    v.resize(count);
    if (count == 0) return true;
    return std::fread(v.data(), sizeof(T), count, f) == count;
}

template <typename T>
static bool readVecSpan(FILE* f, VecOrSpan<T>& v, size_t count) {
    std::vector<T> tmp(count);
    if (count > 0 && std::fread(tmp.data(), sizeof(T), count, f) != count) {
        return false;
    }
    v = std::move(tmp);
    return true;
}

inline uint64_t fnv1aUpdateBytes(uint64_t h, const void* data, size_t len) {
    const auto* p = static_cast<const uint8_t*>(data);
    for (size_t i = 0; i < len; ++i) {
        h ^= static_cast<uint64_t>(p[i]);
        h *= 1099511628211ULL;
    }
    return h;
}

template <typename VecT>
inline uint64_t fnv1aUpdateVec(uint64_t h, const VecT& v) {
    using ElemT = typename VecT::value_type;
    uint64_t sz = static_cast<uint64_t>(v.size());
    h = fnv1aUpdateBytes(h, &sz, sizeof(sz));
    if (!v.empty()) {
        h = fnv1aUpdateBytes(h, v.data(), v.size() * sizeof(ElemT));
    }
    return h;
}

static void buildLevelScheduleVectors(
    const CCHTopology& topo,
    std::vector<uint32_t>& out_level_offsets,
    std::vector<uint32_t>& out_level_arcs)
{
    const uint32_t max_lv = topo.max_level;
    out_level_offsets.assign(static_cast<size_t>(max_lv) + 2u, 0u);
    if (topo.num_arcs == 0) {
        out_level_arcs.clear();
        return;
    }
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        uint32_t lv = topo.level[topo.up_tail[a]];
        out_level_offsets[static_cast<size_t>(lv) + 1u]++;
    }
    for (size_t lv = 1; lv <= static_cast<size_t>(max_lv) + 1u; ++lv) {
        out_level_offsets[lv] += out_level_offsets[lv - 1u];
    }
    out_level_arcs.resize(topo.num_arcs);
    std::vector<uint32_t> cur = out_level_offsets;
    for (uint32_t a = 0; a < topo.num_arcs; ++a) {
        uint32_t lv = topo.level[topo.up_tail[a]];
        out_level_arcs[cur[lv]++] = a;
    }
}

static void computeBoundsFromCoords(
    const LatLonPair* coords,
    size_t n,
    double& out_center_lat,
    double& out_center_lon,
    double& out_min_lat,
    double& out_max_lat,
    double& out_min_lon,
    double& out_max_lon)
{
    if (!coords || n == 0) {
        out_center_lat = out_center_lon = 0.0;
        out_min_lat = out_max_lat = out_min_lon = out_max_lon = 0.0;
        return;
    }
    double sum_la = 0.0, sum_lo = 0.0;
    double min_la = 90.0, max_la = -90.0;
    double min_lo = 180.0, max_lo = -180.0;
    for (size_t i = 0; i < n; ++i) {
        double la = coords[i].lat;
        double lo = coords[i].lon;
        sum_la += la;
        sum_lo += lo;
        if (la < min_la) min_la = la;
        if (la > max_la) max_la = la;
        if (lo < min_lo) min_lo = lo;
        if (lo > max_lo) max_lo = lo;
    }
    out_center_lat = sum_la / static_cast<double>(n);
    out_center_lon = sum_lo / static_cast<double>(n);
    out_min_lat = min_la;
    out_max_lat = max_la;
    out_min_lon = min_lo;
    out_max_lon = max_lo;
}

static bool validateArcClassBytes(const uint8_t* cu, const uint8_t* cd, uint32_t num_arcs, std::string* out_error) {
    for (uint32_t a = 0; a < num_arcs; ++a) {
        uint8_t u = cu[a];
        uint8_t d = cd[a];
        if ((u >= 4u && u != CCH_ARC_CLASS_NONE) || (d >= 4u && d != CCH_ARC_CLASS_NONE)) {
            if (out_error) *out_error = "invalid road_class code at arc " + std::to_string(a);
            return false;
        }
    }
    return true;
}

} // namespace

bool saveCCHTopologyV1(
    const CCHTopology& topo,
    const std::vector<double>& lat_by_old_id,
    const std::vector<double>& lon_by_old_id,
    const std::string& filepath)
{
    FILE* f = std::fopen(filepath.c_str(), "wb");
    if (!f) return false;

    CCHTopoHeaderV1 hdr{};
    std::memcpy(hdr.magic, CCH_TOPO_MAGIC, 4);
    hdr.version           = CCH_TOPO_VERSION_V1;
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

bool saveCCHTopology(
    const CCHTopology& topo,
    const std::vector<double>& lat_by_old_id,
    const std::vector<double>& lon_by_old_id,
    const std::string& filepath)
{
    const uint32_t n = topo.num_nodes;
    const uint32_t m = topo.num_arcs;
    const size_t nt = topo.pre_triangles.size();

    if (topo.order.size() != n || topo.rank.size() != n ||
        topo.up_offsets.size() != static_cast<size_t>(n) + 1u ||
        topo.up_tail.size() != m || topo.up_head.size() != m ||
        topo.down_offsets.size() != static_cast<size_t>(n) + 1u ||
        topo.down_entries.size() != m ||
        topo.parent.size() != n || topo.level.size() != n ||
        topo.pre_tri_offsets.size() != static_cast<size_t>(m) + 1u) {
        return false;
    }

    std::vector<LatLonPair> coords_old(n);
    for (uint32_t oid = 0; oid < n; ++oid) {
        coords_old[oid].lat = (oid < lat_by_old_id.size()) ? lat_by_old_id[oid] : 0.0;
        coords_old[oid].lon = (oid < lon_by_old_id.size()) ? lon_by_old_id[oid] : 0.0;
    }

    std::vector<uint32_t> lv_offsets, lv_arcs;
    if (topo.cached_level_arcs.size() == m &&
        topo.cached_level_offsets.size() == static_cast<size_t>(topo.max_level) + 2u) {
        lv_offsets = topo.cached_level_offsets.toVector();
        lv_arcs = topo.cached_level_arcs.toVector();
    } else {
        buildLevelScheduleVectors(topo, lv_offsets, lv_arcs);
    }

    CCHTopoHeaderV2 hdr{};
    std::memcpy(hdr.magic, CCH_TOPO_MAGIC, 4);
    hdr.version           = CCH_TOPO_VERSION_V2;
    hdr.num_nodes         = n;
    hdr.num_arcs          = m;
    hdr.level_threshold   = topo.level_threshold;
    hdr.max_level         = topo.max_level;
    hdr.num_pre_triangles = static_cast<uint64_t>(nt);
    hdr.topo_checksum     = computeCCHTopologyChecksum(topo);

    computeBoundsFromCoords(
        coords_old.data(), n,
        hdr.center_lat, hdr.center_lon,
        hdr.min_lat, hdr.max_lat, hdr.min_lon, hdr.max_lon);

    const uint64_t counts[TOPO_SEC_COUNT] = {
        n,                                           // TOPO_SEC_COORDS_OLD_ID
        n,                                           // TOPO_SEC_PARENT
        static_cast<uint64_t>(n) + 1ULL,             // TOPO_SEC_UP_OFFSETS
        m,                                           // TOPO_SEC_UP_HEAD
        n,                                           // TOPO_SEC_ORDER
        n,                                           // TOPO_SEC_RANK
        static_cast<uint64_t>(lv_offsets.size()),    // TOPO_SEC_LEVEL_OFFSETS
        m,                                           // TOPO_SEC_LEVEL_ARCS
        m,                                           // TOPO_SEC_UP_TAIL
        n,                                           // TOPO_SEC_LEVEL
        static_cast<uint64_t>(n) + 1ULL,             // TOPO_SEC_DOWN_OFFSETS
        m,                                           // TOPO_SEC_DOWN_ENTRIES
        static_cast<uint64_t>(m) + 1ULL,             // TOPO_SEC_PRE_TRI_OFFSETS
        static_cast<uint64_t>(nt)                    // TOPO_SEC_PRE_TRIANGLES
    };
    const uint64_t elem_sizes[TOPO_SEC_COUNT] = {
        sizeof(LatLonPair),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(uint32_t),
        sizeof(DownEntry),
        sizeof(uint32_t),
        sizeof(LowerTriangle)
    };

    uint64_t cur_off = alignUp4096(sizeof(CCHTopoHeaderV2));
    for (uint32_t s = 0; s < TOPO_SEC_COUNT; ++s) {
        cur_off = alignUp4096(cur_off);
        hdr.sections[s].offset = cur_off;
        hdr.sections[s].count = counts[s];
        hdr.sections[s].byte_length = counts[s] * elem_sizes[s];
        cur_off += hdr.sections[s].byte_length;
    }
    const uint64_t final_eof = alignUp4096(cur_off);

    hdr.hot_region_offset  = hdr.sections[TOPO_SEC_COORDS_OLD_ID].offset;
    hdr.cold_region_offset = hdr.sections[TOPO_SEC_LEVEL_OFFSETS].offset;
    hdr.hot_region_bytes   = hdr.cold_region_offset - hdr.hot_region_offset;
    hdr.cold_region_bytes  = final_eof - hdr.cold_region_offset;
    hdr.total_file_bytes   = final_eof;

    FILE* f = std::fopen(filepath.c_str(), "wb");
    if (!f) return false;

    uint64_t written = 0;
    auto writeRawSection = [&](uint32_t sec_id, const void* ptr, size_t byte_len) -> bool {
        uint64_t aligned_off = 0;
        if (!writeZeroPaddingTo4096(f, written, aligned_off)) return false;
        if (aligned_off != hdr.sections[sec_id].offset) return false;
        written = aligned_off;
        if (byte_len > 0) {
            if (std::fwrite(ptr, 1, byte_len, f) != byte_len) return false;
            written += byte_len;
        }
        return true;
    };

    bool ok = (std::fwrite(&hdr, sizeof(hdr), 1, f) == 1);
    written = sizeof(hdr);

    ok = ok && writeRawSection(TOPO_SEC_COORDS_OLD_ID,   coords_old.data(),             coords_old.size() * sizeof(LatLonPair));
    ok = ok && writeRawSection(TOPO_SEC_PARENT,          topo.parent.data(),            topo.parent.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_UP_OFFSETS,      topo.up_offsets.data(),        topo.up_offsets.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_UP_HEAD,         topo.up_head.data(),           topo.up_head.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_ORDER,           topo.order.data(),             topo.order.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_RANK,            topo.rank.data(),              topo.rank.size() * sizeof(uint32_t));

    ok = ok && writeRawSection(TOPO_SEC_LEVEL_OFFSETS,   lv_offsets.data(),             lv_offsets.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_LEVEL_ARCS,      lv_arcs.data(),                lv_arcs.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_UP_TAIL,         topo.up_tail.data(),           topo.up_tail.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_LEVEL,           topo.level.data(),             topo.level.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_DOWN_OFFSETS,    topo.down_offsets.data(),      topo.down_offsets.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_DOWN_ENTRIES,    topo.down_entries.data(),      topo.down_entries.size() * sizeof(DownEntry));
    ok = ok && writeRawSection(TOPO_SEC_PRE_TRI_OFFSETS, topo.pre_tri_offsets.data(),   topo.pre_tri_offsets.size() * sizeof(uint32_t));
    ok = ok && writeRawSection(TOPO_SEC_PRE_TRIANGLES,   topo.pre_triangles.data(),     topo.pre_triangles.size() * sizeof(LowerTriangle));

    uint64_t aligned_eof = 0;
    ok = ok && writeZeroPaddingTo4096(f, written, aligned_eof) && (aligned_eof == final_eof);

    std::fclose(f);
    return ok;
}

static bool loadCCHTopologyV1Fread(
    FILE* f,
    const CCHTopoHeaderV1& hdr,
    CCHTopology& topo,
    VecOrSpan<LatLonPair>* out_coords_old,
    std::vector<double>* out_lat_rank,
    std::vector<double>* out_lon_rank,
    double* out_bounds6,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };

    const uint32_t n = hdr.num_nodes;
    const uint32_t m = hdr.num_arcs;
    const size_t nt  = static_cast<size_t>(hdr.num_pre_triangles);

    CCHTopology loaded;
    loaded.num_nodes       = n;
    loaded.num_arcs        = m;
    loaded.level_threshold = hdr.level_threshold;
    loaded.max_level       = hdr.max_level;

    std::vector<double> lat_r, lon_r;
    bool ok = readVecStd(f, lat_r, n)
        && readVecStd(f, lon_r, n)
        && readVecSpan(f, loaded.order, n)
        && readVecSpan(f, loaded.rank, n)
        && readVecSpan(f, loaded.up_offsets, static_cast<size_t>(n) + 1u)
        && readVecSpan(f, loaded.up_tail, m)
        && readVecSpan(f, loaded.up_head, m)
        && readVecSpan(f, loaded.down_offsets, static_cast<size_t>(n) + 1u)
        && readVecSpan(f, loaded.down_entries, m)
        && readVecSpan(f, loaded.parent, n)
        && readVecSpan(f, loaded.level, n)
        && readVecSpan(f, loaded.pre_tri_offsets, static_cast<size_t>(m) + 1u)
        && readVecSpan(f, loaded.pre_triangles, nt);
    if (!ok) return fail("truncated body in cch_topo.bin v1");

    int extra = std::fgetc(f);
    if (extra != EOF) return fail("unexpected trailing bytes in cch_topo.bin v1");

    if (out_coords_old || out_bounds6) {
        std::vector<LatLonPair> coords_old(n);
        for (uint32_t r = 0; r < n; ++r) {
            uint32_t oid = loaded.order[r];
            if (oid >= n) return fail("invalid order[r] out of range in cch_topo.bin v1");
            coords_old[oid] = LatLonPair{lat_r[r], lon_r[r]};
        }
        if (out_bounds6) {
            computeBoundsFromCoords(
                coords_old.data(), n,
                out_bounds6[0], out_bounds6[1],
                out_bounds6[2], out_bounds6[3], out_bounds6[4], out_bounds6[5]);
        }
        if (out_coords_old) {
            *out_coords_old = std::move(coords_old);
        }
    }

    if (out_lat_rank) *out_lat_rank = std::move(lat_r);
    if (out_lon_rank) *out_lon_rank = std::move(lon_r);
    topo = std::move(loaded);
    if (out_error) out_error->clear();
    return true;
}

static bool validateHeaderV2(const CCHTopoHeaderV2& hdr, size_t actual_file_size, std::string* out_error) {
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };
    if (std::memcmp(hdr.magic, CCH_TOPO_MAGIC, 4) != 0) return fail("invalid magic in cch_topo.bin");
    if (hdr.version != CCH_TOPO_VERSION_V2) return fail("unexpected cch_topo version");
    if (hdr.total_file_bytes != actual_file_size) return fail("cch_topo.bin v2 file size mismatch");

    const uint64_t n = hdr.num_nodes;
    const uint64_t m = hdr.num_arcs;
    const uint64_t nt = hdr.num_pre_triangles;
    const uint64_t expected_counts[TOPO_SEC_COUNT] = {
        n, n, n + 1ULL, m, n, n,
        static_cast<uint64_t>(hdr.max_level) + 2ULL,
        m, m, n, n + 1ULL, m, m + 1ULL, nt
    };
    const uint64_t elem_sizes[TOPO_SEC_COUNT] = {
        sizeof(LatLonPair), sizeof(uint32_t), sizeof(uint32_t), sizeof(uint32_t),
        sizeof(uint32_t), sizeof(uint32_t), sizeof(uint32_t), sizeof(uint32_t),
        sizeof(uint32_t), sizeof(uint32_t), sizeof(uint32_t), sizeof(DownEntry),
        sizeof(uint32_t), sizeof(LowerTriangle)
    };

    for (uint32_t s = 0; s < TOPO_SEC_COUNT; ++s) {
        const auto& sec = hdr.sections[s];
        if ((sec.offset % ROUTING_PAGE_ALIGN) != 0) {
            return fail("unaligned 4KB section offset at section " + std::to_string(s));
        }
        if (sec.count != expected_counts[s]) {
            return fail("section element count mismatch at section " + std::to_string(s));
        }
        if (sec.count > 0 && sec.byte_length / elem_sizes[s] != sec.count) {
            return fail("section byte_length overflow/mismatch at section " + std::to_string(s));
        }
        if (sec.count == 0 && sec.byte_length != 0) {
            return fail("non-zero byte_length for empty section " + std::to_string(s));
        }
        if (sec.offset > actual_file_size || sec.byte_length > actual_file_size - sec.offset) {
            return fail("section out of file bounds at section " + std::to_string(s));
        }
    }
    return true;
}

bool loadCCHTopologyMapped(
    CCHTopology& topo,
    VecOrSpan<LatLonPair>& out_coords_by_old_id,
    double* out_bounds6,
    const std::string& filepath,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };

    // Đọc nhanh 32 bytes đầu để nhận diện v1 hay v2
    FILE* f = std::fopen(filepath.c_str(), "rb");
    if (!f) return fail("cannot open topology file: " + filepath);

    CCHTopoHeaderV1 probe{};
    if (std::fread(&probe, sizeof(probe), 1, f) != 1) {
        std::fclose(f);
        return fail("truncated topology header: " + filepath);
    }
    if (std::memcmp(probe.magic, CCH_TOPO_MAGIC, 4) != 0) {
        std::fclose(f);
        return fail("invalid magic in topology file: " + filepath);
    }

    if (probe.version == CCH_TOPO_VERSION_V1) {
        bool ok = loadCCHTopologyV1Fread(f, probe, topo, &out_coords_by_old_id, nullptr, nullptr, out_bounds6, out_error);
        std::fclose(f);
        return ok;
    }

    if (probe.version != CCH_TOPO_VERSION_V2) {
        std::fclose(f);
        return fail("unsupported topology version: " + std::to_string(probe.version));
    }

    // Nhánh v2: ưu tiên mmap zero-copy nếu ROUTING_USE_MMAP=1
    if (isRoutingMmapEnabled()) {
        std::fclose(f);
        std::string map_err;
        auto mf = MappedFile::openReadOnly(filepath, &map_err);
        if (!mf || mf->size() < sizeof(CCHTopoHeaderV2)) {
            return fail("mmap topology failed: " + map_err);
        }

        CCHTopoHeaderV2 hdr{};
        std::memcpy(&hdr, mf->data(), sizeof(hdr));
        if (!validateHeaderV2(hdr, mf->size(), out_error)) {
            return false;
        }

        const uint8_t* base = mf->data();
        CCHTopology loaded;
        loaded.num_nodes          = hdr.num_nodes;
        loaded.num_arcs           = hdr.num_arcs;
        loaded.level_threshold    = hdr.level_threshold;
        loaded.max_level          = hdr.max_level;
        loaded.mapped_file        = mf;
        loaded.hot_region_offset  = hdr.hot_region_offset;
        loaded.hot_region_bytes   = hdr.hot_region_bytes;
        loaded.cold_region_offset = hdr.cold_region_offset;
        loaded.cold_region_bytes  = hdr.cold_region_bytes;

        VecOrSpan<LatLonPair> mapped_coords;
        auto bindSec = [&](uint32_t sec_id, auto& target_span) -> bool {
            const auto& sec = hdr.sections[sec_id];
            return target_span.bindMapped(mf, base + sec.offset, static_cast<size_t>(sec.count));
        };

        bool bind_ok = bindSec(TOPO_SEC_COORDS_OLD_ID,   mapped_coords)
            && bindSec(TOPO_SEC_PARENT,          loaded.parent)
            && bindSec(TOPO_SEC_UP_OFFSETS,      loaded.up_offsets)
            && bindSec(TOPO_SEC_UP_HEAD,         loaded.up_head)
            && bindSec(TOPO_SEC_ORDER,           loaded.order)
            && bindSec(TOPO_SEC_RANK,            loaded.rank)
            && bindSec(TOPO_SEC_LEVEL_OFFSETS,   loaded.cached_level_offsets)
            && bindSec(TOPO_SEC_LEVEL_ARCS,      loaded.cached_level_arcs)
            && bindSec(TOPO_SEC_UP_TAIL,         loaded.up_tail)
            && bindSec(TOPO_SEC_LEVEL,           loaded.level)
            && bindSec(TOPO_SEC_DOWN_OFFSETS,    loaded.down_offsets)
            && bindSec(TOPO_SEC_DOWN_ENTRIES,    loaded.down_entries)
            && bindSec(TOPO_SEC_PRE_TRI_OFFSETS, loaded.pre_tri_offsets)
            && bindSec(TOPO_SEC_PRE_TRIANGLES,   loaded.pre_triangles);
        if (!bind_ok) {
            return fail("failed alignment check when binding mmap sections");
        }

        if (hdr.topo_checksum == 0) {
            return fail("cch_topo.bin v2 header has zero topo_checksum");
        }
        loaded.cached_topo_checksum = hdr.topo_checksum;

        // Nạp nóng Vùng Nóng truy vấn (không chạm vào Vùng Lạnh lúc khởi động để giữ WorkingSet tối thiểu)
        if (hdr.hot_region_bytes > 0) {
            mf->adviseWillNeed(static_cast<size_t>(hdr.hot_region_offset),
                               static_cast<size_t>(hdr.hot_region_bytes));
        }

        if (out_bounds6) {
            out_bounds6[0] = hdr.center_lat;
            out_bounds6[1] = hdr.center_lon;
            out_bounds6[2] = hdr.min_lat;
            out_bounds6[3] = hdr.max_lat;
            out_bounds6[4] = hdr.min_lon;
            out_bounds6[5] = hdr.max_lon;
        }
        out_coords_by_old_id = std::move(mapped_coords);
        topo = std::move(loaded);
        if (out_error) out_error->clear();
        return true;
    }

    // Nhánh v2 đọc qua fread khi cố tình đặt ROUTING_USE_MMAP=0 để đo kiểm A/B
    if (std::fseek(f, 0, SEEK_END) != 0) {
        std::fclose(f);
        return fail("fseek end failed");
    }
    long fsz_long = std::ftell(f);
    if (fsz_long < static_cast<long>(sizeof(CCHTopoHeaderV2)) || std::fseek(f, 0, SEEK_SET) != 0) {
        std::fclose(f);
        return fail("invalid v2 file size");
    }
    size_t fsz = static_cast<size_t>(fsz_long);

    CCHTopoHeaderV2 hdr{};
    if (std::fread(&hdr, sizeof(hdr), 1, f) != 1 || !validateHeaderV2(hdr, fsz, out_error)) {
        std::fclose(f);
        return false;
    }

    auto readSec = [&](uint32_t sec_id, auto& target_span) -> bool {
        const auto& sec = hdr.sections[sec_id];
        if (std::fseek(f, static_cast<long>(sec.offset), SEEK_SET) != 0) return false;
        return readVecSpan(f, target_span, static_cast<size_t>(sec.count));
    };

    CCHTopology loaded;
    loaded.num_nodes       = hdr.num_nodes;
    loaded.num_arcs        = hdr.num_arcs;
    loaded.level_threshold = hdr.level_threshold;
    loaded.max_level       = hdr.max_level;

    VecOrSpan<LatLonPair> ram_coords;
    bool ok = readSec(TOPO_SEC_COORDS_OLD_ID,   ram_coords)
        && readSec(TOPO_SEC_PARENT,          loaded.parent)
        && readSec(TOPO_SEC_UP_OFFSETS,      loaded.up_offsets)
        && readSec(TOPO_SEC_UP_HEAD,         loaded.up_head)
        && readSec(TOPO_SEC_ORDER,           loaded.order)
        && readSec(TOPO_SEC_RANK,            loaded.rank)
        && readSec(TOPO_SEC_LEVEL_OFFSETS,   loaded.cached_level_offsets)
        && readSec(TOPO_SEC_LEVEL_ARCS,      loaded.cached_level_arcs)
        && readSec(TOPO_SEC_UP_TAIL,         loaded.up_tail)
        && readSec(TOPO_SEC_LEVEL,           loaded.level)
        && readSec(TOPO_SEC_DOWN_OFFSETS,    loaded.down_offsets)
        && readSec(TOPO_SEC_DOWN_ENTRIES,    loaded.down_entries)
        && readSec(TOPO_SEC_PRE_TRI_OFFSETS, loaded.pre_tri_offsets)
        && readSec(TOPO_SEC_PRE_TRIANGLES,   loaded.pre_triangles);
    std::fclose(f);

    if (!ok) return fail("failed reading section in v2 fread mode");
    if (computeCCHTopologyChecksum(loaded) != hdr.topo_checksum) {
        return fail("cch_topo.bin v2 checksum mismatch in fread mode");
    }

    if (out_bounds6) {
        out_bounds6[0] = hdr.center_lat;
        out_bounds6[1] = hdr.center_lon;
        out_bounds6[2] = hdr.min_lat;
        out_bounds6[3] = hdr.max_lat;
        out_bounds6[4] = hdr.min_lon;
        out_bounds6[5] = hdr.max_lon;
    }
    out_coords_by_old_id = std::move(ram_coords);
    topo = std::move(loaded);
    if (out_error) out_error->clear();
    return true;
}

bool loadCCHTopology(
    CCHTopology& topo,
    std::vector<double>& lat_by_rank,
    std::vector<double>& lon_by_rank,
    const std::string& filepath)
{
    VecOrSpan<LatLonPair> coords_old;
    if (!loadCCHTopologyMapped(topo, coords_old, nullptr, filepath, nullptr)) {
        return false;
    }
    const uint32_t n = topo.num_nodes;
    lat_by_rank.assign(n, 0.0);
    lon_by_rank.assign(n, 0.0);
    for (uint32_t r = 0; r < n; ++r) {
        uint32_t oid = topo.order[r];
        if (oid < coords_old.size()) {
            lat_by_rank[r] = coords_old[oid].lat;
            lon_by_rank[r] = coords_old[oid].lon;
        }
    }
    return true;
}

bool repackCCHTopologyV1ToV2(
    const std::string& src_filepath,
    const std::string& dst_filepath,
    std::string* out_error)
{
    CCHTopology topo;
    VecOrSpan<LatLonPair> coords_old;
    if (!loadCCHTopologyMapped(topo, coords_old, nullptr, src_filepath, out_error)) {
        return false;
    }
    const uint32_t n = topo.num_nodes;
    std::vector<double> lat_old(n, 0.0), lon_old(n, 0.0);
    for (uint32_t oid = 0; oid < n && oid < coords_old.size(); ++oid) {
        lat_old[oid] = coords_old[oid].lat;
        lon_old[oid] = coords_old[oid].lon;
    }
    if (!saveCCHTopology(topo, lat_old, lon_old, dst_filepath)) {
        if (out_error) *out_error = "failed writing v2 topology to: " + dst_filepath;
        return false;
    }
    if (out_error) out_error->clear();
    return true;
}

namespace {

std::atomic<uint64_t> g_shared_tmp_seq{0};

std::string makeUniqueTmpSuffix() {
#ifdef _WIN32
    unsigned long pid = static_cast<unsigned long>(::_getpid());
#else
    unsigned long pid = static_cast<unsigned long>(::getpid());
#endif
    uint64_t seq = g_shared_tmp_seq.fetch_add(1, std::memory_order_relaxed) + 1ULL;
    return ".tmp." + std::to_string(pid) + "." + std::to_string(seq);
}

#ifdef _WIN32
std::wstring utf8ToWideLocal(const std::string& s) {
    if (s.empty()) return {};
    int needed = ::MultiByteToWideChar(CP_UTF8, 0, s.data(), static_cast<int>(s.size()), nullptr, 0);
    if (needed <= 0) {
        return std::wstring(s.begin(), s.end());
    }
    std::wstring out(static_cast<size_t>(needed), L'\0');
    ::MultiByteToWideChar(CP_UTF8, 0, s.data(), static_cast<int>(s.size()), &out[0], needed);
    return out;
}
#endif

bool atomicRenameFile(const std::string& src, const std::string& dst, std::string* out_error) {
#ifdef _WIN32
    std::wstring wsrc = utf8ToWideLocal(src);
    std::wstring wdst = utf8ToWideLocal(dst);
    for (int attempt = 0; attempt < 200; ++attempt) {
        if (::MoveFileExW(wsrc.c_str(), wdst.c_str(), MOVEFILE_REPLACE_EXISTING)) {
            return true;
        }
        DWORD err = ::GetLastError();
        if (err != ERROR_SHARING_VIOLATION && err != ERROR_ACCESS_DENIED) {
            if (out_error) {
                *out_error = "MoveFileExW failed (" + std::to_string(err) + ") renaming " + src + " -> " + dst;
            }
            return false;
        }
        ::Sleep(1);
    }
    if (out_error) {
        *out_error = "MoveFileExW sharing violation renaming " + src + " -> " + dst;
    }
    return false;
#else
    if (::rename(src.c_str(), dst.c_str()) != 0) {
        if (out_error) *out_error = "rename failed: " + src + " -> " + dst;
        return false;
    }
    return true;
#endif
}

bool readSmallFileShared(const std::string& path, std::string& out_text, std::string* out_error) {
    out_text.clear();
#ifdef _WIN32
    std::wstring wpath = utf8ToWideLocal(path);
    HANDLE hFile = INVALID_HANDLE_VALUE;
    for (int attempt = 0; attempt < 50; ++attempt) {
        hFile = ::CreateFileW(
            wpath.c_str(),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            nullptr,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            nullptr);
        if (hFile != INVALID_HANDLE_VALUE) break;
        DWORD err = ::GetLastError();
        if (err != ERROR_SHARING_VIOLATION && err != ERROR_ACCESS_DENIED) break;
        ::Sleep(1);
    }
    if (hFile == INVALID_HANDLE_VALUE) {
        if (out_error) *out_error = "pointer file not found: " + path;
        return false;
    }
    LARGE_INTEGER li{};
    if (!::GetFileSizeEx(hFile, &li) || li.QuadPart < 0 || li.QuadPart > 65536) {
        ::CloseHandle(hFile);
        if (out_error) *out_error = "invalid pointer file size: " + path;
        return false;
    }
    size_t sz = static_cast<size_t>(li.QuadPart);
    out_text.resize(sz);
    size_t total_read = 0;
    while (total_read < sz) {
        DWORD chunk = 0;
        if (!::ReadFile(hFile, &out_text[total_read], static_cast<DWORD>(sz - total_read), &chunk, nullptr) || chunk == 0) {
            break;
        }
        total_read += chunk;
    }
    ::CloseHandle(hFile);
    out_text.resize(total_read);
    return total_read == sz;
#else
    int fd = ::open(path.c_str(), O_RDONLY);
    if (fd < 0) {
        if (out_error) *out_error = "pointer file not found: " + path;
        return false;
    }
    char buf[4096];
    while (out_text.size() <= 65536) {
        ssize_t n = ::read(fd, buf, sizeof(buf));
        if (n < 0) {
            ::close(fd);
            if (out_error) *out_error = "read failed on pointer file: " + path;
            return false;
        }
        if (n == 0) break;
        out_text.append(buf, static_cast<size_t>(n));
    }
    ::close(fd);
    return true;
#endif
}

bool writeMetricFileInternal(const CCHMetric& metric,
                             uint64_t version_override,
                             const std::string& filepath,
                             std::string* out_error)
{
    const uint32_t m = metric.num_arcs;
    if (metric.mu.size() != m || metric.md.size() != m ||
        metric.mid_u.size() != m || metric.mid_d.size() != m) {
        if (out_error) *out_error = "metric array size mismatch with num_arcs";
        return false;
    }
    if (metric.pruned && (metric.keep_u.size() != m || metric.keep_d.size() != m)) {
        if (out_error) *out_error = "pruned metric missing keep_u/keep_d";
        return false;
    }

    FILE* f = std::fopen(filepath.c_str(), "wb");
    if (!f) {
        if (out_error) *out_error = "cannot open metric file for write: " + filepath;
        return false;
    }

    CCHMetricHeader hdr{};
    std::memcpy(hdr.magic, CCH_METRIC_MAGIC, 4);
    hdr.version        = CCH_METRIC_VERSION;
    hdr.metric_version = version_override;
    hdr.num_arcs       = m;
    hdr.pruned         = metric.pruned ? 1u : 0u;

    bool ok = (std::fwrite(&hdr, sizeof(hdr), 1, f) == 1)
        && writeVec(f, metric.mu)
        && writeVec(f, metric.md)
        && writeVec(f, metric.mid_u)
        && writeVec(f, metric.mid_d);

    if (ok && metric.pruned) {
        ok = writeVec(f, metric.keep_u) && writeVec(f, metric.keep_d);
    }

    ok = ok && (std::fflush(f) == 0) && (std::ferror(f) == 0);
    if (std::fclose(f) != 0) ok = false;
    if (!ok && out_error) {
        *out_error = "failed writing metric file: " + filepath;
    }
    return ok;
}

bool writeCongFileInternal(const CCHMetric& metric,
                           uint64_t version_override,
                           const std::string& filepath,
                           std::string* out_error)
{
    const uint32_t m = metric.num_arcs;
    if (metric.cong_u.size() != m || metric.cong_d.size() != m) {
        if (out_error) *out_error = "cong array size mismatch";
        return false;
    }
    FILE* f = std::fopen(filepath.c_str(), "wb");
    if (!f) {
        if (out_error) *out_error = "cannot open cong file for write: " + filepath;
        return false;
    }
    CCHCongHeader hdr{};
    std::memcpy(hdr.magic, CCH_CONG_MAGIC, 4);
    hdr.version = CCH_CONG_VERSION;
    hdr.metric_version = version_override;
    hdr.num_arcs = m;
    hdr.reserved = 0;

    bool ok = (std::fwrite(&hdr, sizeof(hdr), 1, f) == 1)
        && writeVec(f, metric.cong_u)
        && writeVec(f, metric.cong_d)
        && (std::fflush(f) == 0)
        && (std::ferror(f) == 0);
    if (std::fclose(f) != 0) ok = false;
    if (!ok && out_error) {
        *out_error = "failed writing cong file: " + filepath;
    }
    return ok;
}

bool isSafeRelativeFilename(const std::string& name) {
    if (name.empty()) return false;
    if (name.find('/') != std::string::npos || name.find('\\') != std::string::npos) return false;
    if (name.find("..") != std::string::npos) return false;
    return true;
}

} // namespace

bool saveCCHMetric(const CCHMetric& metric, const std::string& filepath) {
    return writeMetricFileInternal(metric, metric.version, filepath, nullptr);
}

bool loadCCHMetric(CCHMetric& metric, const std::string& filepath) {
    FILE* f = std::fopen(filepath.c_str(), "rb");
    if (!f) return false;

    if (std::fseek(f, 0, SEEK_END) != 0) {
        std::fclose(f);
        return false;
    }
    long fsz_long = std::ftell(f);
    if (fsz_long < static_cast<long>(sizeof(CCHMetricHeader)) || std::fseek(f, 0, SEEK_SET) != 0) {
        std::fclose(f);
        return false;
    }
    const uint64_t fsz = static_cast<uint64_t>(fsz_long);

    CCHMetricHeader hdr{};
    if (std::fread(&hdr, sizeof(hdr), 1, f) != 1) {
        std::fclose(f);
        return false;
    }
    if (std::memcmp(hdr.magic, CCH_METRIC_MAGIC, 4) != 0 || hdr.version != CCH_METRIC_VERSION) {
        std::fclose(f);
        return false;
    }

    const uint64_t m = hdr.num_arcs;
    const uint64_t expected_size = sizeof(CCHMetricHeader)
        + 4ULL * m * sizeof(uint32_t)
        + (hdr.pruned ? 2ULL * m : 0ULL);
    if (fsz != expected_size) {
        std::fclose(f);
        return false;
    }

    CCHMetric loaded;
    loaded.version  = hdr.metric_version;
    loaded.num_arcs = hdr.num_arcs;
    loaded.pruned   = (hdr.pruned != 0);

    bool ok = readVecSpan(f, loaded.mu, m)
        && readVecSpan(f, loaded.md, m)
        && readVecSpan(f, loaded.mid_u, m)
        && readVecSpan(f, loaded.mid_d, m);

    if (ok) {
        if (loaded.pruned) {
            ok = readVecStd(f, loaded.keep_u, m) && readVecStd(f, loaded.keep_d, m);
        } else {
            loaded.keep_u.assign(m, 1);
            loaded.keep_d.assign(m, 1);
        }
    }

    std::fclose(f);
    if (!ok) return false;
    metric = std::move(loaded);
    return true;
}

bool loadCCHMetricMapped(
    CCHMetric& metric,
    const std::string& filepath,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };

    if (!isRoutingMmapEnabled()) {
        if (!loadCCHMetric(metric, filepath)) {
            return fail("failed loading metric in fread mode: " + filepath);
        }
        if (out_error) out_error->clear();
        return true;
    }

    std::string map_err;
    auto mf = MappedFile::openReadOnly(filepath, &map_err);
    if (!mf) {
        return fail("cannot open metric file: " + filepath + (map_err.empty() ? "" : " (" + map_err + ")"));
    }
    if (mf->size() < sizeof(CCHMetricHeader)) {
        return fail("truncated header in metric file: " + filepath);
    }

    CCHMetricHeader hdr{};
    std::memcpy(&hdr, mf->data(), sizeof(hdr));
    if (std::memcmp(hdr.magic, CCH_METRIC_MAGIC, 4) != 0) {
        return fail("invalid magic in metric file: " + filepath);
    }
    if (hdr.version != CCH_METRIC_VERSION) {
        return fail("unsupported metric version: " + std::to_string(hdr.version));
    }

    const uint64_t m = static_cast<uint64_t>(hdr.num_arcs);
    const uint64_t u32_bytes = m * sizeof(uint32_t);
    const uint64_t expected_size = sizeof(CCHMetricHeader)
        + 4ULL * u32_bytes
        + (hdr.pruned ? 2ULL * m : 0ULL);

    if (mf->size() < expected_size) {
        return fail("truncated body in metric file: " + filepath);
    }
    if (mf->size() > expected_size) {
        return fail("unexpected trailing bytes in metric file: " + filepath);
    }

    const uint8_t* p_mu    = mf->data() + sizeof(CCHMetricHeader);
    const uint8_t* p_md    = p_mu + u32_bytes;
    const uint8_t* p_mid_u = p_md + u32_bytes;
    const uint8_t* p_mid_d = p_mid_u + u32_bytes;

    CCHMetric loaded;
    loaded.version  = hdr.metric_version;
    loaded.num_arcs = hdr.num_arcs;
    loaded.pruned   = (hdr.pruned != 0);
    loaded.mapped_file = mf;
    loaded.pages_evicted = false;

    if (!loaded.mu.bindMapped(mf, p_mu, m) ||
        !loaded.md.bindMapped(mf, p_md, m) ||
        !loaded.mid_u.bindMapped(mf, p_mid_u, m) ||
        !loaded.mid_d.bindMapped(mf, p_mid_d, m)) {
        return fail("alignment failure binding metric mmap: " + filepath);
    }

    if (loaded.pruned && m > 0) {
        const uint8_t* p_ku = p_mid_d + u32_bytes;
        const uint8_t* p_kd = p_ku + m;
        loaded.keep_u.assign(p_ku, p_ku + m);
        loaded.keep_d.assign(p_kd, p_kd + m);
    }

    metric = std::move(loaded);
    if (out_error) out_error->clear();
    return true;
}

bool loadSharedMetricCongestionMapped(
    CCHMetric& metric,
    const std::string& cong_filepath,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };

    if (isRoutingMmapEnabled()) {
        std::string map_err;
        auto mf = MappedFile::openReadOnly(cong_filepath, &map_err);
        if (!mf || mf->size() < sizeof(CCHCongHeader)) {
            return fail("cannot open cong file: " + cong_filepath);
        }
        CCHCongHeader hdr{};
        std::memcpy(&hdr, mf->data(), sizeof(hdr));
        if (std::memcmp(hdr.magic, CCH_CONG_MAGIC, 4) != 0 || hdr.version != CCH_CONG_VERSION) {
            return fail("invalid magic/version in cong file: " + cong_filepath);
        }
        if (hdr.num_arcs != metric.num_arcs) {
            return fail("cong num_arcs mismatch");
        }
        const uint64_t expected_size = sizeof(CCHCongHeader) + 2ULL * static_cast<uint64_t>(hdr.num_arcs);
        if (mf->size() != expected_size) {
            return fail("invalid cong file size: " + cong_filepath);
        }
        const uint8_t* p_cu = mf->data() + sizeof(CCHCongHeader);
        const uint8_t* p_cd = p_cu + hdr.num_arcs;
        VecOrSpan<uint8_t> cu, cd;
        if (!cu.bindMapped(mf, p_cu, hdr.num_arcs) || !cd.bindMapped(mf, p_cd, hdr.num_arcs)) {
            return fail("failed binding cong mmap");
        }
        metric.cong_u = std::move(cu);
        metric.cong_d = std::move(cd);
        metric.cong_mapped_file = std::move(mf);
        if (out_error) out_error->clear();
        return true;
    }

    FILE* f = std::fopen(cong_filepath.c_str(), "rb");
    if (!f) return fail("cannot open cong file: " + cong_filepath);
    CCHCongHeader hdr{};
    if (std::fread(&hdr, sizeof(hdr), 1, f) != 1 ||
        std::memcmp(hdr.magic, CCH_CONG_MAGIC, 4) != 0 ||
        hdr.version != CCH_CONG_VERSION ||
        hdr.num_arcs != metric.num_arcs) {
        std::fclose(f);
        return fail("invalid cong header: " + cong_filepath);
    }
    std::vector<uint8_t> cu, cd;
    bool ok = readVecStd(f, cu, hdr.num_arcs) && readVecStd(f, cd, hdr.num_arcs);
    int extra = std::fgetc(f);
    std::fclose(f);
    if (!ok || extra != EOF) return fail("truncated or trailing bytes in cong file: " + cong_filepath);
    metric.cong_u = std::move(cu);
    metric.cong_d = std::move(cd);
    metric.cong_mapped_file.reset();
    if (out_error) out_error->clear();
    return true;
}

static void cleanupSharedMetricDir(
    const std::filesystem::path& dir_path,
    uint64_t new_version,
    uint64_t keep_ver_extra,
    bool remove_tmp,
    bool keep_prev_ver)
{
    const std::string prefix = "time_metric_v";
    std::error_code it_ec;
    for (const auto& entry : std::filesystem::directory_iterator(dir_path, it_ec)) {
        std::string fname = entry.path().filename().string();
        if (remove_tmp && fname.find(".tmp.") != std::string::npos) {
            std::error_code rm_ec;
            std::filesystem::remove(entry.path(), rm_ec);
            continue;
        }
        if (keep_prev_ver && new_version < 2ULL) continue;
        if (!keep_prev_ver && new_version < 1ULL) continue;
        const uint64_t max_evict_ver = keep_prev_ver ? (new_version - 2ULL) : (new_version - 1ULL);
        if (fname.rfind(prefix, 0) != 0) continue;
        size_t dot_pos = fname.find('.', prefix.size());
        if (dot_pos == std::string::npos || dot_pos == prefix.size()) continue;
        std::string ext = fname.substr(dot_pos);
        if (ext != ".bin" && ext != ".cong") continue;
        std::string ver_str = fname.substr(prefix.size(), dot_pos - prefix.size());
        bool all_digits = !ver_str.empty();
        for (char ch : ver_str) {
            if (!std::isdigit(static_cast<unsigned char>(ch))) {
                all_digits = false;
                break;
            }
        }
        if (!all_digits) continue;
        uint64_t fver = std::strtoull(ver_str.c_str(), nullptr, 10);
        if (fver <= max_evict_ver && fver != keep_ver_extra) {
            std::error_code rm_ec;
            std::filesystem::remove(entry.path(), rm_ec);
        }
    }
}

static bool publishSharedMetricPointerAndCleanup(
    const std::filesystem::path& dir_path,
    uint64_t version,
    const std::string& bin_name,
    const std::string& cong_name,
    const std::string& source,
    const std::string& suffix,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };

    std::string clean_source = source.empty() ? std::string("weather") : source;
    for (char& ch : clean_source) {
        if (ch == '\n' || ch == '\r') ch = ' ';
    }

    std::error_code ec;
    const std::string ptr_path = (dir_path / "current_metric.ptr").string();
    const std::string ptr_tmp  = (dir_path / ("current_metric.ptr" + suffix)).string();
    {
        FILE* pf = std::fopen(ptr_tmp.c_str(), "wb");
        if (!pf) {
            return fail("cannot open pointer tmp file: " + ptr_tmp);
        }
        std::string payload = "version=" + std::to_string(version) + "\n"
                            + "file=" + bin_name + "\n"
                            + "source=" + clean_source + "\n"
                            + "cong=" + cong_name + "\n";
        bool ok = (std::fwrite(payload.data(), 1, payload.size(), pf) == payload.size())
            && (std::fflush(pf) == 0)
            && (std::ferror(pf) == 0);
        if (std::fclose(pf) != 0) ok = false;
        if (!ok) {
            std::filesystem::remove(ptr_tmp, ec);
            return fail("failed writing pointer tmp file: " + ptr_tmp);
        }
    }
    if (!atomicRenameFile(ptr_tmp, ptr_path, out_error)) {
        std::filesystem::remove(ptr_tmp, ec);
        return false;
    }

#ifndef _WIN32
    const std::string link_path = (dir_path / "current_metric.bin").string();
    const std::string link_tmp  = (dir_path / ("current_metric.bin" + suffix)).string();
    if (::symlink(bin_name.c_str(), link_tmp.c_str()) == 0) {
        if (::rename(link_tmp.c_str(), link_path.c_str()) != 0) {
            ::unlink(link_tmp.c_str());
        }
    }
    // Sau khi con tro va symlink da tro sang version moi: unlink ngay ca N-1 tren POSIX
    // (Linux giu inode song cho reader dang mmap do, va thu hoi ngay 916 MiB RAM khi reader doi).
    cleanupSharedMetricDir(dir_path, version, 0ULL, false, false);
#else
    // Tren Windows giu lai N-1 do file dang map chua unlink duoc.
    cleanupSharedMetricDir(dir_path, version, 0ULL, false, true);
#endif

    if (out_error) out_error->clear();
    return true;
}

void SharedMetricStaging::abort() noexcept {
    if (committed) {
        metric.reset();
        return;
    }
    metric.reset();
    std::error_code ec;
    if (!bin_tmp.empty()) std::filesystem::remove(bin_tmp, ec);
    if (!cong_tmp.empty()) std::filesystem::remove(cong_tmp, ec);
    bin_tmp.clear();
    cong_tmp.clear();
    has_cong = false;
    version = 0;
}

bool beginSharedTimeMetricDirectMmap(
    const std::string& shared_dir,
    uint64_t version,
    uint32_t num_arcs,
    bool with_congestion,
    const std::string& source,
    SharedMetricStaging& out_staging,
    std::string* out_error)
{
    out_staging.abort();
    out_staging.committed = false;

    auto fail = [&](const std::string& msg) -> bool {
        out_staging.abort();
        if (out_error) *out_error = msg;
        return false;
    };
    if (shared_dir.empty()) {
        return fail("shared_dir is empty");
    }

    std::error_code ec;
    std::filesystem::path dir_path(shared_dir);
    std::filesystem::create_directories(dir_path, ec);
    if (ec) {
        return fail("failed creating shared_dir: " + shared_dir + " (" + ec.message() + ")");
    }

    SharedMetricPointer cur_ptr;
    uint64_t active_ver = 0ULL;
    if (readSharedMetricPointer(shared_dir, cur_ptr)) {
        active_ver = cur_ptr.version;
    }
    cleanupSharedMetricDir(dir_path, version, active_ver, true, true);

    const std::string suffix = makeUniqueTmpSuffix();
    const std::string bin_name = "time_metric_v" + std::to_string(version) + ".bin";
    const std::string bin_path = (dir_path / bin_name).string();
    const std::string bin_tmp  = (dir_path / (bin_name + suffix)).string();

    const size_t arc_bytes = static_cast<size_t>(num_arcs) * sizeof(uint32_t);
    const size_t bin_bytes = sizeof(CCHMetricHeader) + 4ULL * arc_bytes;
    auto bin_mf = MappedFile::createReadWrite(bin_tmp, bin_bytes, out_error);
    if (!bin_mf || !bin_mf->valid() || !bin_mf->mutableData() || bin_mf->size() != bin_bytes) {
        std::filesystem::remove(bin_tmp, ec);
        if (out_error && out_error->empty()) {
            *out_error = "failed creating writable metric mmap: " + bin_tmp;
        }
        return false;
    }

    uint8_t* bin_raw = bin_mf->mutableData();
    CCHMetricHeader hdr{};
    std::memcpy(hdr.magic, CCH_METRIC_MAGIC, 4);
    hdr.version        = CCH_METRIC_VERSION;
    hdr.metric_version = version;
    hdr.num_arcs       = num_arcs;
    hdr.pruned         = 0u;
    std::memcpy(bin_raw, &hdr, sizeof(hdr));

    auto mptr = std::make_shared<CCHMetric>();
    mptr->version = version;
    mptr->num_arcs = num_arcs;
    mptr->pruned = false;
    mptr->mapped_file = bin_mf;
    mptr->pages_evicted = false;
    mptr->keep_u.clear();
    mptr->keep_d.clear();

    uint8_t* arr_base = bin_raw + sizeof(CCHMetricHeader);
    if (!mptr->mu.bindMappedWritable(bin_mf, arr_base + 0ULL * arc_bytes, num_arcs) ||
        !mptr->md.bindMappedWritable(bin_mf, arr_base + 1ULL * arc_bytes, num_arcs) ||
        !mptr->mid_u.bindMappedWritable(bin_mf, arr_base + 2ULL * arc_bytes, num_arcs) ||
        !mptr->mid_d.bindMappedWritable(bin_mf, arr_base + 3ULL * arc_bytes, num_arcs)) {
        mptr.reset();
        bin_mf.reset();
        std::filesystem::remove(bin_tmp, ec);
        return fail("failed binding writable metric mmap arrays");
    }

    std::string cong_name;
    std::string cong_path;
    std::string cong_tmp;
    const bool want_cong = with_congestion && (num_arcs > 0u);
    if (want_cong) {
        cong_name = "time_metric_v" + std::to_string(version) + ".cong";
        cong_path = (dir_path / cong_name).string();
        cong_tmp  = (dir_path / (cong_name + suffix)).string();
        const size_t cong_bytes = sizeof(CCHCongHeader) + 2ULL * static_cast<size_t>(num_arcs);
        auto cong_mf = MappedFile::createReadWrite(cong_tmp, cong_bytes, out_error);
        if (!cong_mf || !cong_mf->valid() || !cong_mf->mutableData() || cong_mf->size() != cong_bytes) {
            mptr.reset();
            bin_mf.reset();
            std::filesystem::remove(bin_tmp, ec);
            std::filesystem::remove(cong_tmp, ec);
            if (out_error && out_error->empty()) {
                *out_error = "failed creating writable cong mmap: " + cong_tmp;
            }
            return false;
        }
        uint8_t* cong_raw = cong_mf->mutableData();
        CCHCongHeader chdr{};
        std::memcpy(chdr.magic, CCH_CONG_MAGIC, 4);
        chdr.version = CCH_CONG_VERSION;
        chdr.metric_version = version;
        chdr.num_arcs = num_arcs;
        chdr.reserved = 0u;
        std::memcpy(cong_raw, &chdr, sizeof(chdr));

        uint8_t* c_arr = cong_raw + sizeof(CCHCongHeader);
        if (!mptr->cong_u.bindMappedWritable(cong_mf, c_arr, num_arcs) ||
            !mptr->cong_d.bindMappedWritable(cong_mf, c_arr + num_arcs, num_arcs)) {
            mptr.reset();
            cong_mf.reset();
            bin_mf.reset();
            std::filesystem::remove(bin_tmp, ec);
            std::filesystem::remove(cong_tmp, ec);
            return fail("failed binding writable cong mmap arrays");
        }
        mptr->cong_mapped_file = std::move(cong_mf);
    }

    out_staging.shared_dir = shared_dir;
    out_staging.version = version;
    out_staging.source = source;
    out_staging.suffix = suffix;
    out_staging.bin_name = bin_name;
    out_staging.bin_path = bin_path;
    out_staging.bin_tmp = bin_tmp;
    out_staging.cong_name = cong_name;
    out_staging.cong_path = cong_path;
    out_staging.cong_tmp = cong_tmp;
    out_staging.has_cong = want_cong;
    out_staging.committed = false;
    out_staging.metric = std::move(mptr);
    if (out_error) out_error->clear();
    return true;
}

bool commitSharedTimeMetricDirectMmap(
    SharedMetricStaging& staging,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        staging.abort();
        if (out_error) *out_error = msg;
        return false;
    };
    if (!staging.metric || staging.committed || staging.shared_dir.empty()) {
        return fail("invalid shared metric staging state");
    }

    // Unmap ca .bin va .cong truoc khi rename de tuong thich 100% tren ca POSIX lan Windows.
    staging.metric.reset();

    if (!atomicRenameFile(staging.bin_tmp, staging.bin_path, out_error)) {
        staging.abort();
        return false;
    }
    if (staging.has_cong && !staging.cong_tmp.empty()) {
        if (!atomicRenameFile(staging.cong_tmp, staging.cong_path, out_error)) {
            staging.abort();
            return false;
        }
    }

    if (!publishSharedMetricPointerAndCleanup(
            std::filesystem::path(staging.shared_dir),
            staging.version,
            staging.bin_name,
            staging.has_cong ? staging.cong_name : std::string(),
            staging.source,
            staging.suffix,
            out_error)) {
        return false;
    }

    staging.committed = true;
    staging.bin_tmp.clear();
    staging.cong_tmp.clear();
    return true;
}

bool saveSharedTimeMetric(
    const std::string& shared_dir,
    uint64_t version,
    const CCHMetric& metric,
    const std::string& source,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };
    if (shared_dir.empty()) {
        return fail("shared_dir is empty");
    }

    std::error_code ec;
    std::filesystem::path dir_path(shared_dir);
    std::filesystem::create_directories(dir_path, ec);
    if (ec) {
        return fail("failed creating shared_dir: " + shared_dir + " (" + ec.message() + ")");
    }

    // Giu lai ban dang duoc tro toi trong current_metric.ptr (neu co) khi don truoc de tra cho tmpfs,
    // xoa cac ban <= version - 2 va file .tmp.* rac truoc khi ghi ban moi (tranh ENOSPC tren /dev/shm).
    SharedMetricPointer cur_ptr;
    uint64_t active_ver = 0ULL;
    if (readSharedMetricPointer(shared_dir, cur_ptr)) {
        active_ver = cur_ptr.version;
    }
    cleanupSharedMetricDir(dir_path, version, active_ver, true, true);

    const std::string suffix = makeUniqueTmpSuffix();
    const std::string bin_name = "time_metric_v" + std::to_string(version) + ".bin";
    const std::string bin_path = (dir_path / bin_name).string();
    const std::string bin_tmp  = (dir_path / (bin_name + suffix)).string();

    if (!writeMetricFileInternal(metric, version, bin_tmp, out_error)) {
        std::filesystem::remove(bin_tmp, ec);
        return false;
    }
    if (!atomicRenameFile(bin_tmp, bin_path, out_error)) {
        std::filesystem::remove(bin_tmp, ec);
        return false;
    }

    std::string cong_name;
    if (metric.hasCongestionRatios()) {
        cong_name = "time_metric_v" + std::to_string(version) + ".cong";
        const std::string cong_path = (dir_path / cong_name).string();
        const std::string cong_tmp  = (dir_path / (cong_name + suffix)).string();
        if (!writeCongFileInternal(metric, version, cong_tmp, out_error)) {
            std::filesystem::remove(cong_tmp, ec);
            return false;
        }
        if (!atomicRenameFile(cong_tmp, cong_path, out_error)) {
            std::filesystem::remove(cong_tmp, ec);
            return false;
        }
    }

    return publishSharedMetricPointerAndCleanup(
        dir_path, version, bin_name, cong_name, source, suffix, out_error);
}

bool readSharedMetricPointer(
    const std::string& shared_dir,
    SharedMetricPointer& out_ptr,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };
    if (shared_dir.empty()) {
        return fail("shared_dir is empty");
    }

    const std::string ptr_path = (std::filesystem::path(shared_dir) / "current_metric.ptr").string();
    std::string content;
    if (!readSmallFileShared(ptr_path, content, out_error)) {
        return false;
    }

    SharedMetricPointer parsed;
    bool has_ver = false;
    size_t pos = 0;
    while (pos < content.size()) {
        size_t nl = content.find('\n', pos);
        if (nl == std::string::npos) nl = content.size();
        std::string line = content.substr(pos, nl - pos);
        if (!line.empty() && line.back() == '\r') line.pop_back();
        pos = nl + 1;

        size_t eq = line.find('=');
        if (eq == std::string::npos) continue;
        std::string k = line.substr(0, eq);
        std::string v = line.substr(eq + 1);
        if (k == "version") {
            if (v.empty()) continue;
            bool ok_digits = true;
            for (char ch : v) {
                if (!std::isdigit(static_cast<unsigned char>(ch))) {
                    ok_digits = false;
                    break;
                }
            }
            if (ok_digits) {
                parsed.version = std::strtoull(v.c_str(), nullptr, 10);
                has_ver = true;
            }
        } else if (k == "file") {
            parsed.bin_filename = v;
        } else if (k == "source") {
            parsed.source = v;
        } else if (k == "cong") {
            parsed.cong_filename = v;
        }
    }

    if (!has_ver || !isSafeRelativeFilename(parsed.bin_filename)) {
        return fail("invalid pointer file content: " + ptr_path);
    }
    if (!parsed.cong_filename.empty() && !isSafeRelativeFilename(parsed.cong_filename)) {
        parsed.cong_filename.clear();
    }

    out_ptr = std::move(parsed);
    if (out_error) out_error->clear();
    return true;
}

uint64_t computeCCHTopologyChecksum(const CCHTopology& topo) {
    if (topo.cached_topo_checksum != 0) {
        return topo.cached_topo_checksum;
    }
    uint64_t h = 14695981039346656037ULL;
    h = fnv1aUpdateBytes(h, &topo.num_nodes, sizeof(topo.num_nodes));
    h = fnv1aUpdateBytes(h, &topo.num_arcs, sizeof(topo.num_arcs));
    h = fnv1aUpdateVec(h, topo.order);
    h = fnv1aUpdateVec(h, topo.up_offsets);
    h = fnv1aUpdateVec(h, topo.up_tail);
    h = fnv1aUpdateVec(h, topo.up_head);
    topo.cached_topo_checksum = h;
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

bool loadCCHArcClassesMapped(
    const CCHTopology& topo,
    VecOrSpan<uint8_t>& out_class_u,
    VecOrSpan<uint8_t>& out_class_d,
    const std::string& filepath,
    std::string* out_error)
{
    auto fail = [&](const std::string& msg) -> bool {
        if (out_error) *out_error = msg;
        return false;
    };

    if (isRoutingMmapEnabled()) {
        std::string map_err;
        auto mf = MappedFile::openReadOnly(filepath, &map_err);
        if (!mf) return fail("cannot open arc class file: " + filepath);
        if (mf->size() < sizeof(CCHArcClassHeader)) {
            return fail("truncated header in arc class file: " + filepath);
        }

        CCHArcClassHeader hdr{};
        std::memcpy(&hdr, mf->data(), sizeof(hdr));
        if (std::memcmp(hdr.magic, CCH_ARC_CLASS_MAGIC, 4) != 0) {
            return fail("invalid magic in arc class file: " + filepath);
        }
        if (hdr.version != CCH_ARC_CLASS_VERSION) {
            return fail("unsupported version in arc class file: " + std::to_string(hdr.version));
        }
        if (hdr.num_nodes != topo.num_nodes || hdr.num_arcs != topo.num_arcs) {
            return fail("arc class count mismatch: file=(" + std::to_string(hdr.num_nodes) + ","
                        + std::to_string(hdr.num_arcs) + ") vs topo=("
                        + std::to_string(topo.num_nodes) + "," + std::to_string(topo.num_arcs) + ")");
        }
        uint64_t expected_ck = computeCCHTopologyChecksum(topo);
        topo.releaseColdPages();
        if (hdr.topo_checksum != expected_ck) {
            return fail("topology checksum mismatch in arc class file");
        }

        const size_t m = static_cast<size_t>(hdr.num_arcs);
        const size_t expected_total = sizeof(CCHArcClassHeader) + 2ULL * m;
        if (mf->size() < expected_total) {
            return fail("truncated body in arc class file: " + filepath);
        }
        if (mf->size() > expected_total) {
            return fail("unexpected trailing bytes in arc class file: " + filepath);
        }

        const uint8_t* cu_ptr = mf->data() + sizeof(CCHArcClassHeader);
        const uint8_t* cd_ptr = cu_ptr + m;
        if (!validateArcClassBytes(cu_ptr, cd_ptr, hdr.num_arcs, out_error)) {
            return false;
        }

        VecOrSpan<uint8_t> cu, cd;
        if (!cu.bindMapped(mf, cu_ptr, m) || !cd.bindMapped(mf, cd_ptr, m)) {
            return fail("failed binding mmap span for arc class file");
        }
        out_class_u = std::move(cu);
        out_class_d = std::move(cd);
        if (out_error) out_error->clear();
        return true;
    }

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
    topo.releaseColdPages();
    if (hdr.topo_checksum != expected_ck) {
        std::fclose(f);
        return fail("topology checksum mismatch in arc class file");
    }

    std::vector<uint8_t> cu, cd;
    bool ok = readVecStd(f, cu, hdr.num_arcs) && readVecStd(f, cd, hdr.num_arcs);
    int extra = std::fgetc(f);
    std::fclose(f);

    if (!ok) {
        return fail("truncated body in arc class file: " + filepath);
    }
    if (extra != EOF) {
        return fail("unexpected trailing bytes in arc class file: " + filepath);
    }
    if (!validateArcClassBytes(cu.data(), cd.data(), hdr.num_arcs, out_error)) {
        return false;
    }

    out_class_u = std::move(cu);
    out_class_d = std::move(cd);
    if (out_error) out_error->clear();
    return true;
}

bool loadCCHArcClasses(
    const CCHTopology& topo,
    std::vector<uint8_t>& out_class_u,
    std::vector<uint8_t>& out_class_d,
    const std::string& filepath,
    std::string* out_error)
{
    VecOrSpan<uint8_t> cu, cd;
    if (!loadCCHArcClassesMapped(topo, cu, cd, filepath, out_error)) {
        return false;
    }
    out_class_u = cu.toVector();
    out_class_d = cd.toVector();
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

    std::vector<uint64_t> bitset_vec((m + 63u) / 64u, 0ULL);
    std::vector<ArcRestrictionEntry> entries_vec;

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
        entries_vec.push_back(rec);
        bitset_vec[a >> 6] |= (1ULL << (a & 63u));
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

    out_restr.has_attr_bitset = std::move(bitset_vec);
    out_restr.entries = std::move(entries_vec);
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

    if (isRoutingMmapEnabled()) {
        std::string map_err;
        auto mf = MappedFile::openReadOnly(filepath, &map_err);
        if (!mf) return fail("cannot open arc restrictions file: " + filepath);
        if (mf->size() < sizeof(CCHArcRestrHeader)) {
            return fail("truncated header in arc restrictions file: " + filepath);
        }

        CCHArcRestrHeader hdr{};
        std::memcpy(&hdr, mf->data(), sizeof(hdr));
        if (std::memcmp(hdr.magic, CCH_ARC_RESTR_MAGIC, 4) != 0) {
            return fail("invalid magic in arc restrictions file: " + filepath);
        }
        if (hdr.version != CCH_ARC_RESTR_VERSION) {
            return fail("unsupported version in arc restrictions file: " + std::to_string(hdr.version));
        }
        if (hdr.num_nodes != topo.num_nodes || hdr.num_arcs != topo.num_arcs) {
            return fail("arc restrictions count mismatch");
        }
        uint64_t expected_ck = computeCCHTopologyChecksum(topo);
        topo.releaseColdPages();
        if (hdr.topo_checksum != expected_ck) {
            return fail("topology checksum mismatch in arc restrictions file");
        }

        const size_t expected_bits_words = (static_cast<size_t>(hdr.num_arcs) + 63u) / 64u;
        const size_t bitset_bytes = expected_bits_words * sizeof(uint64_t);
        const size_t entries_bytes = static_cast<size_t>(hdr.num_entries) * sizeof(ArcRestrictionEntry);
        const size_t expected_total = sizeof(CCHArcRestrHeader) + bitset_bytes + entries_bytes;
        if (mf->size() < expected_total) {
            return fail("truncated body in arc restrictions file: " + filepath);
        }
        if (mf->size() > expected_total) {
            return fail("unexpected trailing bytes in arc restrictions file: " + filepath);
        }

        const uint8_t* bits_ptr = mf->data() + sizeof(CCHArcRestrHeader);
        const uint8_t* ent_ptr  = bits_ptr + bitset_bytes;

        CCHArcRestrictions tmp;
        tmp.num_arcs = hdr.num_arcs;
        tmp.mapped_file = mf;
        if (!tmp.has_attr_bitset.bindMapped(mf, bits_ptr, expected_bits_words) ||
            !tmp.entries.bindMapped(mf, ent_ptr, hdr.num_entries)) {
            return fail("alignment failure binding arc restrictions mmap");
        }

        out_restr = std::move(tmp);
        if (out_error) out_error->clear();
        return true;
    }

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
    uint64_t expected_ck = computeCCHTopologyChecksum(topo);
    topo.releaseColdPages();
    if (hdr.topo_checksum != expected_ck) {
        std::fclose(f);
        return fail("topology checksum mismatch in arc restrictions file");
    }

    size_t expected_bits_words = (static_cast<size_t>(hdr.num_arcs) + 63u) / 64u;
    CCHArcRestrictions tmp;
    tmp.num_arcs = hdr.num_arcs;
    bool ok = readVecSpan(f, tmp.has_attr_bitset, expected_bits_words)
        && readVecSpan(f, tmp.entries, hdr.num_entries);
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
