#define NOMINMAX
#include "osm_parser.h"
#include "routing/cch_restrictions.h"
#include "geocoding_db.h"
#include "address_parser.h"
#include <iostream>
#include <chrono>
#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdlib>
#include <cstring>

#include <osmium/handler.hpp>
#include <osmium/io/pbf_input.hpp>
#include <osmium/osm/node.hpp>
#include <osmium/osm/way.hpp>
#include <osmium/visitor.hpp>

// Pending addr:interpolation range (cần resolve tọa độ sau Pass 2)
struct AddrInterp {
    int64_t     node_start = 0;   // OSM node ID đầu way
    int64_t     node_end   = 0;   // OSM node ID cuối way
    std::string street;           // addr:street gốc
    int         num_start  = -1;  // addr:housenumber của node_start
    int         num_end    = -1;  // addr:housenumber của node_end
    std::string interp_type;      // "all", "even", "odd"
};

struct PendingStreetPOI {
    POIData poi;
    int64_t rep_node_id = 0;
};

namespace {

bool tagIsNo(const char* v) {
    if (!v) return false;
    std::string s(v);
    for (char& c : s) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    return s == "no" || s == "false" || s == "agricultural" || s == "forestry";
}

bool tagIsDest(const char* v) {
    if (!v) return false;
    std::string s(v);
    for (char& c : s) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    return s == "destination" || s == "delivery" || s == "customers" || s == "private";
}

bool tagIsYes(const char* v) {
    if (!v) return false;
    std::string s(v);
    for (char& c : s) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    return s == "yes" || s == "true" || s == "1" || s == "designated";
}

} // namespace

// ============================================================
// Pass 1: Scan Ways — collect highway ways and their node IDs
// ============================================================
class HighwayWayHandler : public osmium::handler::Handler {
public:
    std::vector<int64_t>         valid_nodes;
    std::vector<WayData>         ways;
    std::vector<AddrInterp>      pending_interps;  // addr:interpolation ways
    std::vector<PendingStreetPOI> pending_streets; // street POIs (resolved after Pass 2)
    GeocodingDB* geo_db;

    HighwayWayHandler(GeocodingDB* db) : geo_db(db) {
        // Reserve memory to prevent massive reallocations (Culprit 3)
        valid_nodes.reserve(45000000);
        ways.reserve(3000000);
        pending_interps.reserve(500000);
    }

    void way(const osmium::Way& way) {
        // -----------------------------------------------
        // Handle addr:interpolation ways
        // -----------------------------------------------
        const char* interp = way.tags().get_value_by_key("addr:interpolation");
        if (interp && way.nodes().size() >= 2) {
            const char* street = way.tags().get_value_by_key("addr:street");
            if (street) {
                // Tọa độ sẽ được resolve sau Pass 2
                // Số nhà nằm trên 2 node đầu/cuối của way này
                AddrInterp ai;
                ai.node_start  = way.nodes().front().ref();
                ai.node_end    = way.nodes().back().ref();
                ai.street      = street;
                ai.interp_type = interp;
                // num_start/num_end sẽ được lấy từ node tags trong Pass 2
                // Lưu node IDs vào valid_nodes để Pass 2 đọc tọa độ
                valid_nodes.push_back(ai.node_start);
                valid_nodes.push_back(ai.node_end);
                pending_interps.push_back(ai);
            }
            return;  // không phải highway
        }

        // -----------------------------------------------
        // Handle highway ways (existing logic)
        // -----------------------------------------------
        const char* highway = way.tags().get_value_by_key("highway");
        if (!highway) return;

        std::string hw_type(highway);
        if (ACCEPTED_HIGHWAYS.find(hw_type) == ACCEPTED_HIGHWAYS.end()) return;

        WayData wd;
        wd.highway_type = hw_type;

        // Check oneway
        // Check oneway
        bool is_reverse = false;
        const char* oneway = way.tags().get_value_by_key("oneway");
        if (oneway) {
            std::string ow(oneway);
            if (ow == "-1" || ow == "reverse") {
                wd.oneway = true;
                is_reverse = true;
            } else {
                wd.oneway = (ow == "yes" || ow == "1" || ow == "true");
            }
        }
        
        const char* junction = way.tags().get_value_by_key("junction");
        if (junction && std::string(junction) == "roundabout") {
            wd.oneway = true; // Roundabouts are implicitly oneway
        }
        if (hw_type == "motorway" || hw_type == "motorway_link") {
            wd.oneway = true;
        }

        // Collect physical & legal restrictions from OSM tags
        const char* mh = way.tags().get_value_by_key("maxheight");
        if (!mh) mh = way.tags().get_value_by_key("maxheight:physical");
        wd.max_height_cm = parseOsmHeightCm(mh);

        const char* mw = way.tags().get_value_by_key("maxweight");
        if (!mw) mw = way.tags().get_value_by_key("maxweightrating");
        wd.max_weight_100kg = parseOsmWeight100Kg(mw);

        const char* ml = way.tags().get_value_by_key("maxlength");
        wd.max_length_cm = parseOsmLengthCm(ml);

        uint16_t common_flags = 0;
        const char* hgv = way.tags().get_value_by_key("hgv");
        const char* goods = way.tags().get_value_by_key("goods");
        const char* access = way.tags().get_value_by_key("access");
        const char* motor_veh = way.tags().get_value_by_key("motor_vehicle");

        if (tagIsNo(hgv) || (!hgv && tagIsNo(goods)) ||
            (!hgv && !tagIsYes(hgv) && (tagIsNo(access) || tagIsNo(motor_veh)))) {
            common_flags |= ARC_RESTR_HGV_NO;
        } else if (tagIsDest(hgv) || (!hgv && (tagIsDest(access) || tagIsDest(motor_veh) || tagIsDest(goods)))) {
            common_flags |= ARC_RESTR_HGV_DEST;
        }

        const char* hazmat = way.tags().get_value_by_key("hazmat");
        const char* hazmat_water = way.tags().get_value_by_key("hazmat:water");
        if (tagIsNo(hazmat) || tagIsNo(hazmat_water)) {
            common_flags |= ARC_RESTR_HAZMAT_NO;
        }

        const char* toll = way.tags().get_value_by_key("toll");
        const char* toll_hgv = way.tags().get_value_by_key("toll:hgv");
        if (tagIsYes(toll) || tagIsYes(toll_hgv)) {
            common_flags |= ARC_RESTR_TOLL;
        }

        const char* hov = way.tags().get_value_by_key("hov");
        const char* express = way.tags().get_value_by_key("expressway");
        if ((common_flags & ARC_RESTR_TOLL) && (hov || express || hw_type == "motorway")) {
            // I-405 / SR-167 ETL/HOT lanes are tagged toll=yes + hov/express
            if (hov && std::string(hov) == "designated") {
                common_flags |= ARC_RESTR_ETL_10K_LB;
            }
        }

        const char* bridge = way.tags().get_value_by_key("bridge");
        if (bridge && std::string(bridge) != "no") common_flags |= ARC_RESTR_BRIDGE;
        const char* tunnel = way.tags().get_value_by_key("tunnel");
        if (tunnel && std::string(tunnel) != "no") common_flags |= ARC_RESTR_TUNNEL;

        uint16_t f_flags = common_flags;
        uint16_t b_flags = common_flags;

        if (tagIsNo(way.tags().get_value_by_key("hgv:forward"))) f_flags |= ARC_RESTR_HGV_NO;
        if (tagIsNo(way.tags().get_value_by_key("hgv:backward"))) b_flags |= ARC_RESTR_HGV_NO;
        if (tagIsDest(way.tags().get_value_by_key("hgv:forward"))) f_flags |= ARC_RESTR_HGV_DEST;
        if (tagIsDest(way.tags().get_value_by_key("hgv:backward"))) b_flags |= ARC_RESTR_HGV_DEST;
        if (tagIsNo(way.tags().get_value_by_key("hazmat:forward"))) f_flags |= ARC_RESTR_HAZMAT_NO;
        if (tagIsNo(way.tags().get_value_by_key("hazmat:backward"))) b_flags |= ARC_RESTR_HAZMAT_NO;
        if (tagIsYes(way.tags().get_value_by_key("toll:forward"))) f_flags |= ARC_RESTR_TOLL;
        if (tagIsYes(way.tags().get_value_by_key("toll:backward"))) b_flags |= ARC_RESTR_TOLL;

        // Collect node IDs
        for (const auto& node_ref : way.nodes()) {
            int64_t nid = node_ref.ref();
            wd.node_ids.push_back(nid);
            valid_nodes.push_back(nid);
        }

        // Reverse if oneway=-1 (swap directional flags as well)
        if (is_reverse) {
            std::reverse(wd.node_ids.begin(), wd.node_ids.end());
            std::swap(f_flags, b_flags);
        }
        wd.fwd_flags = f_flags;
        wd.bwd_flags = b_flags;

        int64_t rep_node_id = wd.node_ids[wd.node_ids.size() / 2];
        ways.push_back(std::move(wd));

        // Defer street POI until Post-Pass 2 so we have real midpoint lat/lon
        if (geo_db) {
            const char* name    = way.tags().get_value_by_key("name");
            const char* name_vi = way.tags().get_value_by_key("name:vi");
            if (name || name_vi) {
                POIData poi;
                poi.osm_id    = way.id();
                if (name)    poi.name    = name;
                if (name_vi) poi.name_vi = name_vi;
                poi.name_norm = normalizeVietnamese(
                    poi.name_vi.empty() ? poi.name : poi.name_vi);
                poi.type = std::string("street:") + hw_type;
                poi.lat  = 0.0;
                poi.lon  = 0.0;
                pending_streets.push_back({std::move(poi), rep_node_id});
            }
        }
    }
};

// ============================================================
// Pass 2: Scan Nodes — get coordinates for valid nodes + POIs
// ============================================================
class NodeCoordHandler : public osmium::handler::Handler {
    const std::vector<int64_t>& valid_nodes; // Must be sorted
    GeocodingDB* geo_db;

public:
    std::vector<LatLon>& node_coords;
    int coord_count = 0;

    NodeCoordHandler(const std::vector<int64_t>& vn, std::vector<LatLon>& nc, GeocodingDB* db)
        : valid_nodes(vn), geo_db(db), node_coords(nc) {}

    void node(const osmium::Node& node) {
        double lat = node.location().lat();
        double lon = node.location().lon();

        // Sovereignty data labeling
        const char* name = node.tags().get_value_by_key("name");
        std::string final_name = name ? name : "";
        std::string final_name_vi = "";
        const char* name_vi_tag = node.tags().get_value_by_key("name:vi");
        if (name_vi_tag) final_name_vi = name_vi_tag;

        if (isInHoangSa(lat, lon)) {
            final_name = "Quần đảo Hoàng Sa";
            final_name_vi = "Quần đảo Hoàng Sa";
        } else if (isInTruongSa(lat, lon)) {
            final_name = "Quần đảo Trường Sa";
            final_name_vi = "Quần đảo Trường Sa";
        }

        // Match against valid_nodes
        auto it = std::lower_bound(valid_nodes.begin(), valid_nodes.end(), node.id());
        if (it != valid_nodes.end() && *it == node.id()) {
            size_t idx = std::distance(valid_nodes.begin(), it);
            node_coords[idx] = {lat, lon};
            coord_count++;
        }

        // Stream POI directly to SQLite (Culprit 2)
        if (geo_db) {
            const char* amenity = node.tags().get_value_by_key("amenity");
            const char* shop    = node.tags().get_value_by_key("shop");
            const char* tourism = node.tags().get_value_by_key("tourism");

            // Đọc addr:housenumber để sau này gán vào AddrInterp
            const char* housenumber = node.tags().get_value_by_key("addr:housenumber");
            (void)housenumber; // reserved for future use in Pass 2 node handler

            bool has_poi_tag = (amenity || shop || tourism);
            bool has_name    = !final_name.empty();

            if (has_name || has_poi_tag) {
                POIData poi;
                poi.osm_id    = node.id();
                poi.name      = final_name;
                poi.name_vi   = final_name_vi;
                poi.name_norm = normalizeVietnamese(
                    final_name_vi.empty() ? final_name : final_name_vi);
                poi.lat  = lat;
                poi.lon  = lon;

                if (amenity)      poi.type = amenity;
                else if (shop)    poi.type = std::string("shop:") + shop;
                else if (tourism) poi.type = std::string("tourism:") + tourism;
                else              poi.type = "place";

                geo_db->insertPOI(poi);
            }
        }
    }
};

// ============================================================
// Main parsing function
// ============================================================
ParsedData parseOSM(const std::string& input_file, GeocodingDB* geo_db) {
    ParsedData data;
    auto t0 = std::chrono::steady_clock::now();

    // === PASS 1: Scan Ways ===
    std::cout << "=== PASS 1: Scanning Ways ===\n";
    HighwayWayHandler way_handler(geo_db);
    {
        osmium::io::Reader reader(input_file, osmium::osm_entity_bits::way);
        osmium::apply(reader, way_handler);
        reader.close();
    }
    std::cout << "  Found " << way_handler.ways.size() << " highway ways\n";

    // Sort and deduplicate node IDs
    std::cout << "  Sorting and deduplicating node IDs...\n";
    std::sort(way_handler.valid_nodes.begin(), way_handler.valid_nodes.end());
    way_handler.valid_nodes.erase(
        std::unique(way_handler.valid_nodes.begin(), way_handler.valid_nodes.end()),
        way_handler.valid_nodes.end()
    );
    std::cout << "  Found " << way_handler.valid_nodes.size() << " unique node IDs\n";

    auto t1 = std::chrono::steady_clock::now();
    double pass1_sec = std::chrono::duration<double>(t1 - t0).count();
    std::cout << "  Pass 1 completed in " << pass1_sec << " seconds\n\n";

    // Transfer node_ids and initialize coords
    data.node_ids = std::move(way_handler.valid_nodes);
    data.node_coords.resize(data.node_ids.size(), {0.0, 0.0});

    // === PASS 2: Scan Nodes ===
    std::cout << "=== PASS 2: Scanning Nodes ===\n";
    NodeCoordHandler node_handler(data.node_ids, data.node_coords, geo_db);
    {
        osmium::io::Reader reader(input_file, osmium::osm_entity_bits::node);
        osmium::apply(reader, node_handler);
        reader.close();
    }
    std::cout << "  Parsed " << node_handler.coord_count << " highway node coordinates\n";

    auto t2 = std::chrono::steady_clock::now();
    double pass2_sec = std::chrono::duration<double>(t2 - t1).count();
    std::cout << "  Pass 2 completed in " << pass2_sec << " seconds\n\n";

    data.ways = std::move(way_handler.ways);

    // ===================================================
    // Post-Pass 2a: Resolve street POI midpoint coordinates
    // ===================================================
    if (geo_db && !way_handler.pending_streets.empty()) {
        std::cout << "=== Resolving " << way_handler.pending_streets.size()
                  << " street POI coordinates ===\n";
        size_t street_resolved = 0;
        for (auto& ps : way_handler.pending_streets) {
            auto it = std::lower_bound(data.node_ids.begin(), data.node_ids.end(), ps.rep_node_id);
            if (it == data.node_ids.end() || *it != ps.rep_node_id) continue;
            size_t idx = std::distance(data.node_ids.begin(), it);
            double la = data.node_coords[idx].lat;
            double lo = data.node_coords[idx].lon;
            if (la == 0.0 && lo == 0.0) continue;
            ps.poi.lat = la;
            ps.poi.lon = lo;
            geo_db->insertPOI(ps.poi);
            ++street_resolved;
        }
        std::cout << "  Resolved " << street_resolved << " street POIs with real coordinates\n";
    }

    // ===================================================
    // Post-Pass 2: Resolve addr:interpolation ranges
    // node_ids đã có tọa độ → lookup node_start/end → insert addr_ranges
    // ===================================================
    if (geo_db && !way_handler.pending_interps.empty()) {
        std::cout << "=== Resolving " << way_handler.pending_interps.size()
                  << " addr:interpolation ranges ===\n";
        int resolved = 0;
        for (const auto& ai : way_handler.pending_interps) {
            // Binary search node_start trong data.node_ids
            auto lookup = [&](int64_t nid, double& lat_out, double& lon_out) -> bool {
                auto it = std::lower_bound(data.node_ids.begin(), data.node_ids.end(), nid);
                if (it == data.node_ids.end() || *it != nid) return false;
                size_t idx = std::distance(data.node_ids.begin(), it);
                lat_out = data.node_coords[idx].lat;
                lon_out = data.node_coords[idx].lon;
                return true;
            };

            double lat_s, lon_s, lat_e, lon_e;
            if (!lookup(ai.node_start, lat_s, lon_s)) continue;
            if (!lookup(ai.node_end,   lat_e, lon_e)) continue;
            if (ai.num_start < 0 || ai.num_end < 0)   continue;
            if (ai.num_start >= ai.num_end)            continue;

            AddrRange range;
            range.street      = ai.street;
            range.street_norm = normalizeVietnamese(ai.street);
            range.num_start   = ai.num_start;
            range.num_end     = ai.num_end;
            range.lat_start   = lat_s;
            range.lon_start   = lon_s;
            range.lat_end     = lat_e;
            range.lon_end     = lon_e;
            range.interp_type = ai.interp_type;
            geo_db->insertAddrRange(range);
            resolved++;
        }
        std::cout << "  Resolved and inserted " << resolved << " addr ranges\n\n";
    }

    auto t3 = std::chrono::steady_clock::now();
    double total_sec = std::chrono::duration<double>(t3 - t0).count();
    std::cout << "=== OSM Parsing complete in " << total_sec << " seconds ===\n\n";

    return data;
}

