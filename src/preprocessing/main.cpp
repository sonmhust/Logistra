#define NOMINMAX
#include <iostream>
#include <string>
#include <filesystem>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <random>
#include <tuple>
#include <vector>
#include <cassert>

#include "osm_parser.h"
#include "geocoding_db.h"
#include "graph.h"
#include "snap_tree.h"
#include "routing/cch_order.h"
#include "routing/cch_topology.h"
#include "routing/cch_metric.h"
#include "routing/cch_backend.h"
#include "routing/cch_serializer.h"
#include "routing/dijkstra_backend.h"

namespace fs = std::filesystem;

namespace {

// Đọc phần khung cốt lõi của cch_topo.bin (bỏ qua down_entries & pre_triangles ~1.2GB)
// để gắn loại đường cực nhẹ RAM (< 2 GB) khi đã có sẵn cch_topo.bin & cch_metric.bin.
bool loadCCHTopologySkeleton(
    const std::string& filepath,
    CCHTopology& topo,
    std::vector<double>& lat_r,
    std::vector<double>& lon_r)
{
    struct Hdr {
        char     magic[4];
        uint32_t version;
        uint32_t num_nodes;
        uint32_t num_arcs;
        uint32_t level_threshold;
        uint32_t max_level;
        uint64_t num_pre_triangles;
    };
    FILE* f = std::fopen(filepath.c_str(), "rb");
    if (!f) return false;
    Hdr hdr{};
    if (std::fread(&hdr, sizeof(hdr), 1, f) != 1 ||
        std::memcmp(hdr.magic, "CCHT", 4) != 0 || hdr.version != 1) {
        std::fclose(f);
        return false;
    }
    topo.num_nodes = hdr.num_nodes;
    topo.num_arcs  = hdr.num_arcs;
    topo.level_threshold = hdr.level_threshold;
    topo.max_level = hdr.max_level;
    uint32_t n = hdr.num_nodes;
    uint32_t m = hdr.num_arcs;

    auto rvec = [&](auto& v, size_t cnt) -> bool {
        v.resize(cnt);
        return cnt == 0 || std::fread(v.data(), sizeof(v[0]), cnt, f) == cnt;
    };
    bool ok = rvec(lat_r, n)
        && rvec(lon_r, n)
        && rvec(topo.order, n)
        && rvec(topo.rank, n)
        && rvec(topo.up_offsets, n + 1)
        && rvec(topo.up_tail, m)
        && rvec(topo.up_head, m);
    std::fclose(f);
    return ok;
}

} // namespace

int main(int argc, char* argv[]) {
    std::string input_file = "data/washington-261127.osm.pbf";
    std::string data_dir   = "data";
    bool skip_geocoding    = false;
    bool arc_class_only    = false;
    bool arc_restr_only    = false;

    std::vector<std::string> pos_args;
    for (int i = 1; i < argc; ++i) {
        if (std::strcmp(argv[i], "--skip-geocoding") == 0) {
            skip_geocoding = true;
        } else if (std::strcmp(argv[i], "--emit-arc-class-only") == 0) {
            arc_class_only = true;
            skip_geocoding = true;
        } else if (std::strcmp(argv[i], "--emit-arc-restrictions-only") == 0) {
            arc_restr_only = true;
            skip_geocoding = true;
        } else {
            pos_args.emplace_back(argv[i]);
        }
    }
    if (pos_args.size() >= 1) input_file = pos_args[0];
    if (pos_args.size() >= 2) data_dir   = pos_args[1];

    fs::create_directories(data_dir);
    std::string cch_arc_restr_path = (fs::path(data_dir) / "cch_arc_restrictions.bin").string();
    std::string db_path            = data_dir + "/database.sqlite";
    std::string cch_topo_path      = data_dir + "/cch_topo.bin";
    std::string cch_metric_path    = data_dir + "/cch_metric.bin";
    std::string cch_arc_class_path = data_dir + "/cch_arc_class.bin";
    std::string snap_path          = data_dir + "/snap_tree.bin";

    auto total_start = std::chrono::steady_clock::now();

    std::cout << "============================================\n";
    std::cout << "  SOOSLEMAP CCH - OFFLINE PREPROCESSING\n";
    std::cout << "  (Skipping CH -> Pure CCH + Hybrid Triangles)\n";
    std::cout << "============================================\n";
    std::cout << "Input:  " << input_file                       << "\n";
    std::cout << "Output: " << fs::absolute(data_dir).string() << "\n\n";

    try {
        // ===================================================
        // Step 1 & 2: Geocoding DB (optional) + Parse OSM
        // ===================================================
        ParsedData parsed;
        if (skip_geocoding) {
            std::cout << "=== Step 1: Skipping Geocoding DB ===\n\n";
            std::cout << "=== Step 2: Parsing OSM Data ===\n";
            parsed = parseOSM(input_file, nullptr);
        } else {
            std::cout << "=== Step 1: Initializing Clean Geocoding Database ===\n";
            fs::remove(db_path);
            GeocodingDB geo_db(db_path);
            geo_db.beginTransaction();
            std::cout << "  DB path: " << db_path << "\n\n";

            std::cout << "=== Step 2: Parsing OSM Data ===\n";
            parsed = parseOSM(input_file, &geo_db);

            geo_db.commitTransaction();
            geo_db.finalizeFTS();
            std::cout << "  Geocoding DB: " << geo_db.getInsertedCount() << " POIs\n\n";
        }

        // ===================================================
        // Step 3: Build Base Graph (deciseconds)
        // ===================================================
        std::cout << "=== Step 3: Building Base Graph ===\n";
        CHGraph graph;
        buildGraph(graph, parsed);

        parsed.node_ids.clear();    parsed.node_ids.shrink_to_fit();
        parsed.node_coords.clear(); parsed.node_coords.shrink_to_fit();
        parsed.ways.clear();        parsed.ways.shrink_to_fit();
        std::cout << "  Freed parsed data\n\n";

        if (!arc_class_only) {
            // ===================================================
            // Step 4: Build STR-Tree (Snap-to-Edge) directly from base graph
            // ===================================================
            std::cout << "=== Step 4: Building STR-Tree ===\n";
            auto snap_start = std::chrono::steady_clock::now();
            SnapTree snap_tree = buildSnapTree(graph);
            saveSnapTree(snap_tree, snap_path);
            double snap_sec = std::chrono::duration<double>(
                std::chrono::steady_clock::now() - snap_start).count();
            std::cout << "  Edges indexed : " << snap_tree.num_graph_edges << "\n";
            std::cout << "  STR nodes     : " << snap_tree.nodes.size()    << "\n";
            std::cout << "  Build time    : " << snap_sec << " s\n\n";
            snap_tree.nodes.clear(); snap_tree.nodes.shrink_to_fit();
        }

        // Extract compact directed edges & coordinates, then free CHGraph pools
        uint32_t num_nodes = graph.num_nodes;
        std::vector<double> lat = std::move(graph.lat);
        std::vector<double> lon = std::move(graph.lon);

        std::vector<std::pair<uint32_t, uint32_t>> dir_pairs;
        std::vector<uint32_t> weights_ds;
        std::vector<uint8_t> road_classes;
        std::vector<EdgeRestrictionMeta> edge_metas;
        std::vector<std::tuple<uint32_t, uint32_t, uint32_t, uint8_t>> oracle_edges;

        size_t total_fwd = graph.fwd_edges.size();
        dir_pairs.reserve(total_fwd);
        weights_ds.reserve(total_fwd);
        road_classes.reserve(total_fwd);
        edge_metas.reserve(total_fwd);
        if (!arc_class_only && !arc_restr_only) {
            oracle_edges.reserve(total_fwd);
        }

        for (uint32_t u = 0; u < num_nodes; ++u) {
            for (uint32_t e = graph.first_fwd[u]; e != NO_EDGE; e = graph.fwd_edges[e].next) {
                const auto& ce = graph.fwd_edges[e];
                dir_pairs.emplace_back(u, ce.target);
                // Nạp metric mặc định cho MODE_CAR (tránh dẫn ô tô vào footway/steps)
                weights_ds.push_back((ce.transport_mode & MODE_CAR) ? ce.weight_ds : W_INF);
                road_classes.push_back(ce.road_class);
                edge_metas.push_back(e < graph.fwd_restrictions.size() ? graph.fwd_restrictions[e] : EdgeRestrictionMeta{});
                if (!arc_class_only && !arc_restr_only) {
                    oracle_edges.emplace_back(u, ce.target, ce.weight_ds, ce.transport_mode);
                }
            }
        }

        graph.fwd_edges.clear();        graph.fwd_edges.shrink_to_fit();
        graph.fwd_restrictions.clear(); graph.fwd_restrictions.shrink_to_fit();
        graph.bwd_edges.clear();        graph.bwd_edges.shrink_to_fit();
        graph.first_fwd.clear();        graph.first_fwd.shrink_to_fit();
        graph.first_bwd.clear();        graph.first_bwd.shrink_to_fit();
        graph.osm_id.clear();           graph.osm_id.shrink_to_fit();

        if (arc_class_only || arc_restr_only) {
            std::cout << "=== Fast Sidecar Mode: Matching OSM Edges to Existing cch_topo.bin & cch_metric.bin ===\n";
            CCHTopology topo;
            std::vector<double> lat_r, lon_r;
            if (!loadCCHTopologySkeleton(cch_topo_path, topo, lat_r, lon_r)) {
                throw std::runtime_error("Failed to load skeleton of " + cch_topo_path);
            }
            if (topo.num_nodes != num_nodes) {
                throw std::runtime_error("Node count mismatch between PBF (" + std::to_string(num_nodes)
                                         + ") and cch_topo.bin (" + std::to_string(topo.num_nodes) + ")");
            }
            double max_coord_err = 0.0;
            for (uint32_t r = 0; r < num_nodes; ++r) {
                uint32_t old_id = topo.order[r];
                max_coord_err = std::max(max_coord_err, std::abs(lat_r[r] - lat[old_id]));
                max_coord_err = std::max(max_coord_err, std::abs(lon_r[r] - lon[old_id]));
            }
            lat_r.clear(); lat_r.shrink_to_fit();
            lon_r.clear(); lon_r.shrink_to_fit();
            lat.clear();   lat.shrink_to_fit();
            lon.clear();   lon.shrink_to_fit();
            if (max_coord_err > 1e-7) {
                throw std::runtime_error("Coordinate mismatch vs cch_topo.bin: max_err=" + std::to_string(max_coord_err));
            }
            std::cout << "  Verified 100% node ID & coordinate identity (max_err=" << max_coord_err << ")\n";

            auto emap = mapOriginalEdgesToCCH(topo, dir_pairs);
            dir_pairs.clear(); dir_pairs.shrink_to_fit();

            size_t unmapped_car = 0;
            std::vector<uint32_t> best_u(topo.num_arcs, W_INF);
            std::vector<uint32_t> best_d(topo.num_arcs, W_INF);
            for (size_t i = 0; i < emap.size(); ++i) {
                if (weights_ds[i] >= W_INF) continue;
                if (emap[i].arc_id == CCH_NO_ARC) {
                    ++unmapped_car;
                    continue;
                }
                if (emap[i].is_upward) {
                    best_u[emap[i].arc_id] = std::min(best_u[emap[i].arc_id], weights_ds[i]);
                } else {
                    best_d[emap[i].arc_id] = std::min(best_d[emap[i].arc_id], weights_ds[i]);
                }
            }
            if (unmapped_car > 0) {
                throw std::runtime_error("Found unmapped MODE_CAR edges vs cch_topo.bin: " + std::to_string(unmapped_car));
            }

            CCHMetric metric;
            if (!loadCCHMetric(metric, cch_metric_path)) {
                throw std::runtime_error("Failed to load " + cch_metric_path);
            }
            size_t w_mismatches = 0;
            for (uint32_t a = 0; a < topo.num_arcs; ++a) {
                if (metric.mid_u[a] == CCH_NO_NODE && metric.mu[a] < W_INF && metric.mu[a] != best_u[a]) {
                    ++w_mismatches;
                }
                if (metric.mid_d[a] == CCH_NO_NODE && metric.md[a] < W_INF && metric.md[a] != best_d[a]) {
                    ++w_mismatches;
                }
            }
            best_u.clear(); best_u.shrink_to_fit();
            best_d.clear(); best_d.shrink_to_fit();
            if (w_mismatches > 0) {
                throw std::runtime_error("Original arc weight mismatch vs cch_metric.bin: " + std::to_string(w_mismatches));
            }
            std::cout << "  Verified 100% original arc weight identity vs cch_metric.bin (0 mismatches across "
                      << topo.num_arcs << " arcs)\n";

            if (!arc_restr_only) {
                std::vector<uint8_t> arc_class_u, arc_class_d;
                buildCCHArcClasses(topo, emap, weights_ds, road_classes, metric, arc_class_u, arc_class_d);
                if (!saveCCHArcClasses(topo, arc_class_u, arc_class_d, cch_arc_class_path)) {
                    throw std::runtime_error("Failed to save " + cch_arc_class_path);
                }
                size_t cnt_cls[5] = {0, 0, 0, 0, 0};
                for (uint8_t c : arc_class_u) cnt_cls[c < 4 ? c : 4]++;
                for (uint8_t c : arc_class_d) cnt_cls[c < 4 ? c : 4]++;
                std::cout << "  Saved " << fs::absolute(cch_arc_class_path).string()
                          << " | class counts [0..3, shortcut]: "
                          << cnt_cls[0] << ", " << cnt_cls[1] << ", " << cnt_cls[2] << ", "
                          << cnt_cls[3] << ", " << cnt_cls[4] << "\n";
            }

            CCHArcRestrictions arc_restr;
            buildCCHArcRestrictions(topo, emap, weights_ds, edge_metas, metric, arc_restr);
            if (!saveCCHArcRestrictions(topo, arc_restr, cch_arc_restr_path)) {
                throw std::runtime_error("Failed to save " + cch_arc_restr_path);
            }
            size_t cnt_h = 0, cnt_w = 0, cnt_hgv = 0, cnt_dest = 0, cnt_haz = 0, cnt_gantry = 0;
            for (const auto& rec : arc_restr.entries) {
                if (rec.max_height_cm > 0) ++cnt_h;
                if (rec.max_weight_100kg > 0) ++cnt_w;
                if (rec.flags & ARC_RESTR_HGV_NO) ++cnt_hgv;
                if (rec.flags & ARC_RESTR_HGV_DEST) ++cnt_dest;
                if (rec.flags & ARC_RESTR_HAZMAT_NO) ++cnt_haz;
                if (rec.gantry_id > 0) ++cnt_gantry;
            }
            double total_sec = std::chrono::duration<double>(
                std::chrono::steady_clock::now() - total_start).count();
            std::cout << "  Saved " << fs::absolute(cch_arc_restr_path).string()
                      << " | entries=" << arc_restr.entries.size()
                      << " (height=" << cnt_h << ", weight=" << cnt_w
                      << ", hgv_no=" << cnt_hgv << ", hgv_dest=" << cnt_dest
                      << ", hazmat_no=" << cnt_haz << ", toll_gantry=" << cnt_gantry
                      << ") | Time: " << total_sec << " s\n";
            return 0;
        }

        // ===================================================
        // Step 5: CCH Ordering (Nested Dissection + ID Reorder)
        // ===================================================
        std::cout << "=== Step 5: Computing CCH Nested Dissection Order ===\n";
        auto ord_start = std::chrono::steady_clock::now();
        CCHOrder ord = computeNestedDissectionOrder(num_nodes, dir_pairs, lat, lon, 32);
        double ord_sec = std::chrono::duration<double>(
            std::chrono::steady_clock::now() - ord_start).count();
        std::cout << "  Order valid: " << (validateCCHOrder(ord) ? "YES" : "NO")
                  << " | Time: " << ord_sec << " s\n\n";

        // ===================================================
        // Step 6: CCH Topology & Hybrid Lower-Triangle Storage
        // ===================================================
        constexpr uint32_t HYBRID_LEVEL_THRESH = 16;
        std::cout << "=== Step 6: Building CCH Topology (Hybrid L_thresh=" << HYBRID_LEVEL_THRESH << ") ===\n";
        auto topo_start = std::chrono::steady_clock::now();
        auto topo = std::make_shared<CCHTopology>(
            buildCCHTopology(num_nodes, dir_pairs, ord, HYBRID_LEVEL_THRESH));
        double topo_sec = std::chrono::duration<double>(
            std::chrono::steady_clock::now() - topo_start).count();

        std::cout << "  Nodes             : " << topo->num_nodes << "\n";
        std::cout << "  Upward CCH arcs   : " << topo->num_arcs  << "\n";
        std::cout << "  Max DAG level     : " << topo->max_level << "\n";
        std::cout << "  Precomputed tris  : " << topo->pre_triangles.size() << "\n";
        std::cout << "  Build time        : " << topo_sec << " s\n\n";

        // ===================================================
        // Step 7: Basic Customization & Serialization
        // ===================================================
        std::cout << "=== Step 7: CCH Basic Customization (Hybrid) ===\n";
        auto emap = mapOriginalEdgesToCCH(*topo, dir_pairs);
        auto metric = std::make_shared<CCHMetric>();
        loadRespectingMetric(*topo, emap, weights_ds, *metric);

        auto cust_start = std::chrono::steady_clock::now();
        customizeBasic(*topo, *metric);
        double cust_ms = std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - cust_start).count();
        std::cout << "  Customization time: " << cust_ms << " ms\n";

        std::vector<uint8_t> arc_class_u, arc_class_d;
        buildCCHArcClasses(*topo, emap, weights_ds, road_classes, *metric, arc_class_u, arc_class_d);

        std::cout << "  Saving " << cch_topo_path << ", " << cch_metric_path
                  << " & " << cch_arc_class_path << "...\n";
        if (!saveCCHTopology(*topo, lat, lon, cch_topo_path)) {
            throw std::runtime_error("Failed to save CCH topology");
        }
        if (!saveCCHMetric(*metric, cch_metric_path)) {
            throw std::runtime_error("Failed to save CCH metric");
        }
        if (!saveCCHArcClasses(*topo, arc_class_u, arc_class_d, cch_arc_class_path)) {
            throw std::runtime_error("Failed to save CCH arc classes");
        }

        // ===================================================
        // Step 8: Spot-Check CCH vs Dijkstra Oracle (Teacher) on Real Map
        // ===================================================
        std::cout << "\n=== Step 8: Verifying CCH vs Dijkstra Oracle (20 random pairs) ===\n";
        DijkstraBackend teacher;
        teacher.build(num_nodes, oracle_edges);
        CchBackend cch(topo, metric);

        std::mt19937 rng(20261129);
        std::uniform_int_distribution<uint32_t> nd(0, num_nodes - 1);
        int mismatches = 0;
        double cch_total_us = 0.0;
        for (int i = 0; i < 20; ++i) {
            uint32_t s = nd(rng);
            uint32_t t = nd(rng);
            uint32_t d_oracle = teacher.dist_nodes(s, t);
            auto q0 = std::chrono::steady_clock::now();
            uint32_t d_cch = cch.dist_nodes(s, t);
            cch_total_us += std::chrono::duration<double, std::micro>(
                std::chrono::steady_clock::now() - q0).count();
            if (d_oracle != d_cch) {
                std::cerr << "  MISMATCH (" << s << "->" << t << "): oracle="
                          << d_oracle << " cch=" << d_cch << "\n";
                mismatches++;
            }
        }
        std::cout << "  Mismatches: " << mismatches << " / 20"
                  << " | Avg CCH query: " << (cch_total_us / 20.0) << " us\n";

        double total_sec = std::chrono::duration<double>(
            std::chrono::steady_clock::now() - total_start).count();

        std::cout << "\n============================================\n";
        std::cout << "  CCH PREPROCESSING COMPLETE\n";
        std::cout << "============================================\n";
        std::cout << "  Total time: " << total_sec << " s\n";
        std::cout << "  Files:\n";
        std::cout << "    " << fs::absolute(db_path).string()            << "\n";
        std::cout << "    " << fs::absolute(cch_topo_path).string()      << "\n";
        std::cout << "    " << fs::absolute(cch_metric_path).string()    << "\n";
        std::cout << "    " << fs::absolute(cch_arc_class_path).string() << "\n";
        std::cout << "    " << fs::absolute(snap_path).string()          << "\n";
        std::cout << "============================================\n";

    } catch (const std::exception& e) {
        std::cerr << "\nFATAL ERROR: " << e.what() << "\n";
        return 1;
    }

    return 0;
}
