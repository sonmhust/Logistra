#pragma once
#include <cstdint>
#include <string>
#include <utility>
#include <vector>

enum class WeatherRoadClass : uint8_t {
    MOTORWAY_TRUNK       = 0,
    PRIMARY_SECONDARY    = 1,
    TERTIARY_RESIDENTIAL = 2,
    OTHER                = 3
};

inline WeatherRoadClass classifyWeatherRoad(const std::string& highway_type) {
    if (highway_type == "motorway" || highway_type == "motorway_link" ||
        highway_type == "trunk" || highway_type == "trunk_link") {
        return WeatherRoadClass::MOTORWAY_TRUNK;
    }
    if (highway_type == "primary" || highway_type == "primary_link" ||
        highway_type == "secondary" || highway_type == "secondary_link") {
        return WeatherRoadClass::PRIMARY_SECONDARY;
    }
    if (highway_type == "tertiary" || highway_type == "tertiary_link" ||
        highway_type == "residential" || highway_type == "unclassified" ||
        highway_type == "living_street") {
        return WeatherRoadClass::TERTIARY_RESIDENTIAL;
    }
    return WeatherRoadClass::OTHER;
}

struct WeatherCellBBox {
    uint32_t cell_id = 0;
    double min_lat = 0.0;
    double min_lon = 0.0;
    double max_lat = 0.0;
    double max_lon = 0.0;
    double center_lat = 0.0;
    double center_lon = 0.0;
};

// Lưới ô không gian cố định phủ vùng bản đồ phục vụ (P5.1).
// Mặc định cell_size_deg = 0.1° (~11 km, khớp ERA5-Land / Open-Meteo).
struct WeatherGrid {
    double min_lat = 0.0;
    double max_lat = 0.0;
    double min_lon = 0.0;
    double max_lon = 0.0;
    double cell_size_deg = 0.1;
    uint32_t rows = 0;
    uint32_t cols = 0;

    static WeatherGrid build(double min_la, double max_la,
                             double min_lo, double max_lo,
                             double cell_deg = 0.1);

    uint32_t numCells() const { return rows * cols; }

    // Ánh xạ tọa độ bất kỳ vào cell_id hợp lệ [0, numCells() - 1]
    uint32_t getCellId(double lat, double lon) const;

    WeatherCellBBox getCellBBox(uint32_t cell_id) const;

    // Gán danh sách cạnh (theo tọa độ trung điểm) vào cell_id
    std::vector<uint32_t> assignEdges(const std::vector<std::pair<double, double>>& edge_midpoints) const;
};
