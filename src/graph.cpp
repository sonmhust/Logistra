#include "graph.h"
#include "haversine.h"
#include "osm_parser.h"
#include "routing/weather_grid.h"
#include <iostream>
#include <algorithm>
#include <chrono>
#include <cmath>

void buildGraph(CHGraph& graph, const ParsedData& data) {
    auto t0 = std::chrono::steady_clock::now();
    std::cout << "=== Building Graph ===\n";

    uint32_t n = static_cast<uint32_t>(data.node_ids.size());
    std::cout << "  Initializing " << n << " nodes...\n";
    graph.resize(n);

    for (uint32_t i = 0; i < n; i++) {
        graph.lat[i] = data.node_coords[i].lat;
        graph.lon[i] = data.node_coords[i].lon;
        graph.osm_id[i] = data.node_ids[i];
    }
    std::cout << "  Mapped " << n << " nodes to compact indices\n";

    std::cout << "  Building edges from " << data.ways.size() << " ways...\n";
    size_t edge_count = 0;
    size_t skipped = 0;

    for (const auto& way : data.ways) {
        uint8_t mode = getTransportMode(way.highway_type);
        float speed_kmh = getSpeedKmh(way.highway_type);
        uint8_t rclass = static_cast<uint8_t>(classifyWeatherRoad(way.highway_type));

        for (size_t i = 0; i + 1 < way.node_ids.size(); i++) {
            auto it_u = std::lower_bound(data.node_ids.begin(), data.node_ids.end(), way.node_ids[i]);
            auto it_v = std::lower_bound(data.node_ids.begin(), data.node_ids.end(), way.node_ids[i + 1]);

            if (it_u == data.node_ids.end() || *it_u != way.node_ids[i] ||
                it_v == data.node_ids.end() || *it_v != way.node_ids[i + 1]) {
                skipped++;
                continue;
            }

            uint32_t u = static_cast<uint32_t>(std::distance(data.node_ids.begin(), it_u));
            uint32_t v = static_cast<uint32_t>(std::distance(data.node_ids.begin(), it_v));
            
            if (u == v) continue;

            double dist_m = haversine(graph.lat[u], graph.lon[u],
                                      graph.lat[v], graph.lon[v]);
            // P1.2: trọng số lưu dạng uint32_t DECISECONDS
            // w_ds = max(1, round(dist_m * 36.0 / speed_kmh))
            // = max(1, round(dist_m / (speed_kmh / 3.6) * 10))
            // = max(1, round(thời_gian_giây * 10))
            uint32_t weight_ds = static_cast<uint32_t>(
                std::max(1.0, std::round(dist_m * 36.0 / speed_kmh)));
            // Giới hạn không vượt W_INF (phòng tránh tràn số)
            if (weight_ds > W_INF) weight_ds = W_INF;

            auto makeMeta = [&](uint32_t a, uint32_t b, uint16_t base_flags) -> EdgeRestrictionMeta {
                EdgeRestrictionMeta m;
                m.max_height_cm = way.max_height_cm;
                m.max_weight_100kg = way.max_weight_100kg;
                m.max_length_cm = way.max_length_cm;
                m.flags = base_flags;
                if (mode & MODE_CAR) {
                    double lat_u = graph.lat[a], lon_u = graph.lon[a];
                    double lat_v = graph.lat[b], lon_v = graph.lon[b];
                    double lat_mid = 0.5 * (lat_u + lat_v);
                    double lon_mid = 0.5 * (lon_u + lon_v);
                    // Cutline WSDOT 1: Cầu SR-520 (motorway/trunk)
                    if (rclass <= 1 && lat_mid >= 47.635 && lat_mid <= 47.648 &&
                        ((lon_u < -122.255 && lon_v >= -122.255) || (lon_u >= -122.255 && lon_v < -122.255))) {
                        m.gantry_id = GANTRY_SR520;
                        m.flags |= ARC_RESTR_TOLL;
                    }
                    // Cutline WSDOT 2: Hầm SR-99 (motorway/trunk)
                    else if (rclass <= 1 && lon_mid >= -122.348 && lon_mid <= -122.336 &&
                             ((lat_u < 47.610 && lat_v >= 47.610) || (lat_u >= 47.610 && lat_v < 47.610))) {
                        m.gantry_id = GANTRY_SR99_TUNNEL;
                        m.flags |= (ARC_RESTR_TOLL | ARC_RESTR_HAZMAT_NO | ARC_RESTR_TUNNEL);
                    }
                    // Cutline WSDOT 3: Cầu Tacoma Narrows (chỉ chiều sang Đông)
                    else if (rclass <= 1 && lat_mid >= 47.262 && lat_mid <= 47.276 &&
                             (lon_u < -122.551 && lon_v >= -122.551)) {
                        m.gantry_id = GANTRY_TACOMA_NARROWS_EB;
                        m.flags |= ARC_RESTR_TOLL;
                    }
                    // I-405 ETL & SR-167 HOT
                    else if (rclass <= 1 && (m.flags & ARC_RESTR_TOLL)) {
                        if (lat_mid >= 47.55 && lat_mid <= 47.84 && lon_mid >= -122.24 && lon_mid <= -122.15) {
                            m.gantry_id = GANTRY_I405_ETL;
                            m.flags |= ARC_RESTR_ETL_10K_LB;
                        } else if (lat_mid >= 47.24 && lat_mid <= 47.49 && lon_mid >= -122.26 && lon_mid <= -122.20) {
                            m.gantry_id = GANTRY_SR167_HOT;
                            m.flags |= ARC_RESTR_ETL_10K_LB;
                        } else {
                            m.gantry_id = GANTRY_GENERIC_OSM_TOLL;
                        }
                    }
                }
                return m;
            };

            // Forward edge u -> v
            graph.addFwdEdge(u, v, weight_ds, NO_SHORTCUT, mode, rclass, makeMeta(u, v, way.fwd_flags));
            graph.addBwdEdge(v, u, weight_ds, NO_SHORTCUT, mode, rclass);
            edge_count++;

            // Reverse edge if not oneway
            if (!way.oneway) {
                graph.addFwdEdge(v, u, weight_ds, NO_SHORTCUT, mode, rclass, makeMeta(v, u, way.bwd_flags));
                graph.addBwdEdge(u, v, weight_ds, NO_SHORTCUT, mode, rclass);
                edge_count++;
            }
        }
    }

    auto t1 = std::chrono::steady_clock::now();
    double elapsed = std::chrono::duration<double>(t1 - t0).count();

    std::cout << "  Created " << edge_count << " edges (" << skipped << " skipped)\n";
    std::cout << "  Total forward edges: " << graph.countEdges() << "\n";
    std::cout << "  Edge Pool capacity: " << graph.fwd_edges.capacity() << " (fwd) / " << graph.bwd_edges.capacity() << " (bwd)\n";
    std::cout << "=== Graph built in " << elapsed << " seconds ===\n\n";
}
