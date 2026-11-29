#define NOMINMAX
#include <iostream>
#include <string>
#include <filesystem>
#include <chrono>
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

int main(int argc, char* argv[]) {
    std::string input_file = (argc >= 2) ? argv[1] : "data/washington-261127.osm.pbf";
    std::string data_dir   = (argc >= 3) ? argv[2] : "data";

    fs::create_directories(data_dir);
    std::string db_path         = data_dir + "/database.sqlite";
    std::string cch_topo_path   = data_dir + "/cch_topo.bin";
    std::string cch_metric_path = data_dir + "/cch_metric.bin";
    std::string snap_path       = data_dir + "/snap_tree.bin";

    auto total_start = std::chrono::steady_clock::now();

    std::cout << "============================================\n";
    std::cout << "  SOOSLEMAP CCH - OFFLINE PREPROCESSING\n";
    std::cout << "  (Skipping CH -> Pure CCH + Hybrid Triangles)\n";
    std::cout << "============================================\n";
    std::cout << "Input:  " << input_file                       << "\n";
    std::cout << "Output: " << fs::absolute(data_dir).string() << "\n\n";

    try {
        // ===================================================
        // Step 1: Initialize Clean Geocoding DB
        // ===================================================
        std::cout << "=== Step 1: Initializing Clean Geocoding Database ===\n";
        fs::remove(db_path);
        GeocodingDB geo_db(db_path);
        geo_db.beginTransaction();
        std::cout << "  DB path: " << db_path << "\n\n";

        // ===================================================
        // Step 2: Parse OSM (2-pass: ways + nodes + POIs)
        // ===================================================
        std::cout << "=== Step 2: Parsing OSM Data ===\n";
        ParsedData parsed = parseOSM(input_file, &geo_db);

        geo_db.commitTransaction();
        geo_db.finalizeFTS();
        std::cout << "  Geocoding DB: " << geo_db.getInsertedCount() << " POIs\n\n";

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

        // Extract compact directed edges & coordinates, then free CHGraph pools
        uint32_t num_nodes = graph.num_nodes;
        std::vector<double> lat = std::move(graph.lat);
        std::vector<double> lon = std::move(graph.lon);

        std::vector<std::pair<uint32_t, uint32_t>> dir_pairs;
        std::vector<uint32_t> weights_ds;
        std::vector<std::tuple<uint32_t, uint32_t, uint32_t, uint8_t>> oracle_edges;

        size_t total_fwd = graph.fwd_edges.size();
        dir_pairs.reserve(total_fwd);
        weights_ds.reserve(total_fwd);
        oracle_edges.reserve(total_fwd);

        for (uint32_t u = 0; u < num_nodes; ++u) {
            for (uint32_t e = graph.first_fwd[u]; e != NO_EDGE; e = graph.fwd_edges[e].next) {
                const auto& ce = graph.fwd_edges[e];
                dir_pairs.emplace_back(u, ce.target);
                // Nạp metric mặc định cho MODE_CAR (tránh dẫn ô tô vào footway/steps)
                weights_ds.push_back((ce.transport_mode & MODE_CAR) ? ce.weight_ds : W_INF);
                oracle_edges.emplace_back(u, ce.target, ce.weight_ds, ce.transport_mode);
            }
        }

        graph.fwd_edges.clear();  graph.fwd_edges.shrink_to_fit();
        graph.bwd_edges.clear();  graph.bwd_edges.shrink_to_fit();
        graph.first_fwd.clear();  graph.first_fwd.shrink_to_fit();
        graph.first_bwd.clear();  graph.first_bwd.shrink_to_fit();
        graph.osm_id.clear();     graph.osm_id.shrink_to_fit();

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

        std::cout << "  Saving " << cch_topo_path << " & " << cch_metric_path << "...\n";
        if (!saveCCHTopology(*topo, lat, lon, cch_topo_path)) {
            throw std::runtime_error("Failed to save CCH topology");
        }
        if (!saveCCHMetric(*metric, cch_metric_path)) {
            throw std::runtime_error("Failed to save CCH metric");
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
        std::cout << "    " << fs::absolute(db_path).string()         << "\n";
        std::cout << "    " << fs::absolute(cch_topo_path).string()   << "\n";
        std::cout << "    " << fs::absolute(cch_metric_path).string() << "\n";
        std::cout << "    " << fs::absolute(snap_path).string()       << "\n";
        std::cout << "============================================\n";

    } catch (const std::exception& e) {
        std::cerr << "\nFATAL ERROR: " << e.what() << "\n";
        return 1;
    }

    return 0;
}
